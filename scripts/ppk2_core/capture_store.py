# -*- coding: utf-8 -*-
"""PPK2 native session storage: block writer, CRC crash recovery, memmap reader, and CSV/VCD export."""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import zlib
from collections.abc import Callable
from datetime import datetime
from typing import Any

import numpy as np

from .codec import SAMPLE_RATE, CaptureBlock
from .logic_analysis import bit_edges

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
RAW_FILE = "raw.bin"
CURRENT_FILE = "current.bin"
BLOCKS_FILE = "blocks.jsonl"
MANIFEST_FILE = "manifest.json"

SAMPLES_CSV_TAG = "PPK2 Samples CSV v1"
EDGES_CSV_TAG = "PPK2 Edges CSV v1"
VCD_VERSION_TAG = "PPK2 VCD v1"

_SAMPLE_COLUMNS = (
    "Segment,SampleIndex,Time_s,Current_A,LogicHex,"
    "D0,D1,D2,D3,D4,D5,D6,D7,Quality"
)
_EDGE_COLUMNS = "Segment,SampleIndex,Time_s,Channel,Edge,Current_A,Quality"

_EXPORT_CHUNK = 65536
_VCD_TICKS_PER_SAMPLE = 10
_INDEX_KEYS = (
    "segment_id",
    "first_index",
    "count",
    "raw_offset",
    "current_offset",
    "crc32",
)


def new_session_dir(results_root: str, device_key: str) -> str:
    """Generate a unique Results/PPK2_<device_key>_<timestamp> path without creating it."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = os.path.join(results_root, f"PPK2_{device_key}_{stamp}")
    path = base
    seq = 1
    while os.path.exists(path):
        path = f"{base}_{seq}"
        seq += 1
    return path


def estimate_session_bytes(planned_samples: int) -> int:
    """Estimate bytes required (8 B/sample x 1.25 margin + 1 MB overhead)."""
    return int(planned_samples * 8 * 1.25) + 1024 * 1024


def check_disk_space(directory: str, needed_bytes: int) -> tuple[bool, int, int]:
    """Return (ok, free_bytes, needed_bytes)."""
    d = os.path.abspath(directory)
    while not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    try:
        free = int(shutil.disk_usage(d).free)
    except OSError:
        logger.warning("Disk usage query failed: %s", d, exc_info=True)
        return False, 0, needed_bytes
    return free >= needed_bytes, free, needed_bytes


class CaptureWriter:
    """Append-only block writer with CRC-protected index and atomic manifest commit."""

    def __init__(self, session_dir: str, meta: dict[str, Any]) -> None:
        self._dir = session_dir
        self._meta = dict(meta)
        os.makedirs(session_dir, exist_ok=True)
        self._raw = open(os.path.join(session_dir, RAW_FILE), "wb")
        self._cur = open(os.path.join(session_dir, CURRENT_FILE), "wb")
        self._idx = open(
            os.path.join(session_dir, BLOCKS_FILE),
            "w",
            encoding="utf-8",
            newline="\n",
        )
        self._sample_count = 0
        self._raw_bytes = 0
        self._cur_bytes = 0
        self._finalized = False

    @property
    def sample_count(self) -> int:
        return self._sample_count

    def write_block(self, block: CaptureBlock) -> None:
        n = len(block.raw_u32)
        if n == 0:
            return
        raw_bytes = np.asarray(block.raw_u32, dtype=np.uint32).astype("<u4").tobytes()
        cur_bytes = np.asarray(block.current_A, dtype=np.float64).astype("<f4").tobytes()
        entry = {
            "segment_id": int(block.segment_id),
            "first_index": int(block.first_index),
            "count": n,
            "raw_offset": self._raw_bytes,
            "current_offset": self._cur_bytes,
            "crc32": zlib.crc32(raw_bytes),
            "gated": bool(np.all(np.isnan(np.asarray(block.current_A, dtype=np.float64)))),
        }
        self._raw.write(raw_bytes)
        self._cur.write(cur_bytes)
        self._raw.flush()
        self._cur.flush()
        self._idx.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._idx.flush()
        self._raw_bytes += len(raw_bytes)
        self._cur_bytes += len(cur_bytes)
        self._sample_count += n

    def finalize(self, end_reason: str, extra: dict[str, Any]) -> dict[str, Any]:
        if not self._finalized:
            self._idx.close()
            self._raw.close()
            self._cur.close()
            self._finalized = True
        base = {
            "format_version": FORMAT_VERSION,
            "sample_count": self._sample_count,
            "end_reason": end_reason,
            "blocks_file": BLOCKS_FILE,
            "raw_file": RAW_FILE,
            "current_file": CURRENT_FILE,
        }
        manifest: dict[str, Any] = {**base, **extra, **self._meta}
        tmp = os.path.join(self._dir, MANIFEST_FILE + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(self._dir, MANIFEST_FILE))
        return manifest


class CaptureReader:
    """Memory-mapped session reader with CRC-verified continuous-prefix crash recovery."""

    def __init__(self, path: str) -> None:
        if os.path.isdir(path):
            self._dir = path
            manifest_path = os.path.join(path, MANIFEST_FILE)
        else:
            self._dir = os.path.dirname(os.path.abspath(path))
            manifest_path = path
        if not os.path.isdir(self._dir):
            raise FileNotFoundError(f"Session directory not found: {self._dir}")

        meta: dict[str, Any] = {}
        loaded: Any = None
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, encoding="utf-8") as f:
                    loaded = json.load(f)
            except (OSError, ValueError):
                logger.warning("PPK2 manifest unreadable: %s", manifest_path, exc_info=True)
        if isinstance(loaded, dict) and "format_version" in loaded:
            if loaded["format_version"] != FORMAT_VERSION:
                raise ValueError(f"Unsupported format_version: {loaded['format_version']}")
            if "sample_count" in loaded:
                meta = loaded

        self.blocks: list[dict[str, Any]] = self._load_blocks()
        if not meta:
            meta = {
                "format_version": FORMAT_VERSION,
                "end_reason": "incomplete",
                "recovered": True,
            }
        elif meta.get("sample_count") != sum(b["count"] for b in self.blocks):
            logger.warning(
                "PPK2 manifest sample_count mismatch; recovered prefix kept: %s",
                self._dir,
            )
        self.meta: dict[str, Any] = meta
        self.quality_events: list[dict[str, Any]] = list(meta.get("quality_events") or [])
        self._sample_count = sum(b["count"] for b in self.blocks)
        self._start = self.blocks[0]["first_index"] if self.blocks else 0
        self._end = (
            self.blocks[-1]["first_index"] + self.blocks[-1]["count"]
            if self.blocks
            else 0
        )
        self.segments: list[dict[str, int]] = []
        for b in self.blocks:
            if (
                self.segments
                and self.segments[-1]["segment_id"] == b["segment_id"]
                and self.segments[-1]["first_index"] + self.segments[-1]["count"]
                == b["first_index"]
            ):
                self.segments[-1]["count"] += b["count"]
            else:
                self.segments.append({
                    "segment_id": b["segment_id"],
                    "first_index": b["first_index"],
                    "count": b["count"],
                })

        self._raw_mm: np.memmap | None = None
        self._cur_mm: np.memmap | None = None
        raw_path = os.path.join(self._dir, RAW_FILE)
        cur_path = os.path.join(self._dir, CURRENT_FILE)
        if self._sample_count > 0:
            self._raw_mm = np.memmap(
                raw_path, dtype="<u4", mode="r", shape=(self._sample_count,)
            )
        if os.path.isfile(cur_path) and os.path.getsize(cur_path) >= 4:
            self._cur_mm = np.memmap(
                cur_path,
                dtype="<f4",
                mode="r",
                shape=(os.path.getsize(cur_path) // 4,),
            )

    def _load_blocks(self) -> list[dict[str, Any]]:
        raw_path = os.path.join(self._dir, RAW_FILE)
        cur_path = os.path.join(self._dir, CURRENT_FILE)
        idx_path = os.path.join(self._dir, BLOCKS_FILE)
        if not (os.path.isfile(raw_path) and os.path.isfile(idx_path)):
            return []
        raw_size = os.path.getsize(raw_path)
        cur_size = os.path.getsize(cur_path) if os.path.isfile(cur_path) else 0
        blocks: list[dict[str, Any]] = []
        exp_raw = 0
        exp_cur = 0
        cur_broken = False
        truncated = False
        with open(raw_path, "rb") as rf, open(idx_path, encoding="utf-8") as jf:
            for line in jf:
                line = line.strip()
                if not line:
                    truncated = True
                    break
                try:
                    entry = json.loads(line)
                    if not isinstance(entry, dict) or any(
                        k not in entry for k in _INDEX_KEYS
                    ):
                        truncated = True
                        break
                    count = int(entry["count"])
                    if (
                        count <= 0
                        or entry["raw_offset"] != exp_raw
                        or exp_raw + count * 4 > raw_size
                    ):
                        truncated = True
                        break
                    if blocks and entry["first_index"] != (
                        blocks[-1]["first_index"] + blocks[-1]["count"]
                    ):
                        truncated = True
                        break
                    rf.seek(exp_raw)
                    data = rf.read(count * 4)
                    if len(data) != count * 4 or zlib.crc32(data) != entry["crc32"]:
                        truncated = True
                        break
                except (ValueError, TypeError):
                    truncated = True
                    break
                cur_ok = (
                    not cur_broken
                    and entry["current_offset"] == exp_cur
                    and exp_cur + count * 4 <= cur_size
                )
                if cur_ok:
                    exp_cur += count * 4
                else:
                    cur_broken = True
                entry["current_available"] = cur_ok
                blocks.append(entry)
                exp_raw += count * 4
        if truncated:
            logger.warning(
                "PPK2 recovery stopped after %d valid blocks: %s",
                len(blocks),
                self._dir,
            )
        return blocks

    @property
    def sample_count(self) -> int:
        return self._sample_count

    def read_window(self, a: int, b: int) -> dict[str, Any]:
        """Read half-open absolute sample window [a, b)."""
        a = max(int(a), self._start)
        b = min(int(b), self._end)
        n = max(0, b - a)
        raw: np.ndarray = np.empty(n, dtype="<u4")
        cur: np.ndarray = np.full(n, np.nan, dtype=np.float64)
        seg: np.ndarray = np.empty(n, dtype=np.int32)
        gate: np.ndarray = np.zeros(n, dtype=bool)
        if n and self._raw_mm is not None:
            for blk in self.blocks:
                s = blk["first_index"]
                lo = max(a, s)
                hi = min(b, s + blk["count"])
                if hi <= lo:
                    continue
                off = blk["raw_offset"] // 4 + (lo - s)
                raw[lo - a : hi - a] = self._raw_mm[off : off + (hi - lo)]
                if blk["current_available"] and self._cur_mm is not None:
                    coff = blk["current_offset"] // 4 + (lo - s)
                    cur[lo - a : hi - a] = self._cur_mm[coff : coff + (hi - lo)]
                seg[lo - a : hi - a] = blk["segment_id"]
                if blk.get("gated"):
                    gate[lo - a : hi - a] = True
        logic = ((raw >> 24) & 0xFF).astype(np.uint8)
        valid_i = (((raw >> 14) & 0x7) <= 4) & ~gate
        cur[~valid_i] = np.nan
        valid_d = np.full(
            n, bool(self.meta.get("logic_verified", True)), dtype=bool
        ) & ~gate
        return {
            "first_index": a,
            "raw_u32": raw,
            "current_A": cur,
            "logic_u8": logic,
            "valid_I": valid_i,
            "valid_D": valid_d,
            "gated": gate,
            "segment_ids": seg,
        }

    def interval_stats(self, a: int, b: int) -> dict[str, Any]:
        """Exact full-resolution current stats over [a, b) accumulated in chunks."""
        a, b = _window_bounds(self, a, b)
        n_total = b - a
        n_valid = 0
        total = 0.0
        vmin = math.inf
        vmax = -math.inf
        for start in range(a, b, _EXPORT_CHUNK):
            end = min(start + _EXPORT_CHUNK, b)
            win = self.read_window(start, end)
            cur = win["current_A"]
            vals = cur[win["valid_I"] & np.isfinite(cur)]
            if vals.size:
                n_valid += int(vals.size)
                total += float(np.sum(vals, dtype=np.float64))
                vmin = min(vmin, float(vals.min()))
                vmax = max(vmax, float(vals.max()))
        if n_valid == 0:
            return {
                "n_total": n_total,
                "n_valid": 0,
                "min": None,
                "max": None,
                "avg": None,
                "q_c": None,
                "coverage": 0.0,
            }
        return {
            "n_total": n_total,
            "n_valid": n_valid,
            "min": vmin,
            "max": vmax,
            "avg": total / n_valid,
            "q_c": total / SAMPLE_RATE,
            "coverage": n_valid / n_total if n_total else 0.0,
        }

    def close(self) -> None:
        for mm in (self._raw_mm, self._cur_mm):
            if mm is not None:
                mapping = getattr(mm, "_mmap", None)
                if mapping is not None:
                    mapping.close()
        self._raw_mm = None
        self._cur_mm = None


def _check_cancel(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is not None and should_cancel():
        raise InterruptedError("Export cancelled")


def _window_bounds(
    reader: CaptureReader, a: int | None, b: int | None
) -> tuple[int, int]:
    lo = reader._start if a is None else max(int(a), reader._start)
    hi = reader._end if b is None else min(int(b), reader._end)
    return lo, max(lo, hi)


def _fmt_current(v: float) -> str:
    return f"{v:.9g}" if math.isfinite(v) else ""


def _fmt_time(index: int) -> str:
    return f"{index / SAMPLE_RATE:.6f}"


def _meta_header(reader: CaptureReader, tag: str, a: int, b: int) -> str:
    meta = reader.meta
    device = meta.get("device", "")
    if isinstance(device, dict):
        device = json.dumps(device, ensure_ascii=False)
    return (
        f"# {tag}\n"
        f"# device: {device}\n"
        f"# mode: {meta.get('mode', '')}\n"
        f"# vdd_mv: {meta.get('vdd_mv', '')}\n"
        f"# sample_rate: {meta.get('sample_rate', SAMPLE_RATE)}\n"
        f"# range: [{a},{b})\n"
        "# note: CSV does not contain full device calibration or raw words\n"
    )


def _gap_starts(reader: CaptureReader) -> set[int]:
    return {
        s["first_index"]
        for s in reader.segments
        if s["first_index"] != reader._start
    }


def export_samples_csv(
    reader: CaptureReader,
    path: str,
    a: int | None = None,
    b: int | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> None:
    """Export full or sliced samples to CSV in chunks."""
    a, b = _window_bounds(reader, a, b)
    gaps = _gap_starts(reader)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(_meta_header(reader, SAMPLES_CSV_TAG, a, b))
        f.write(_SAMPLE_COLUMNS + "\n")
        for start in range(a, b, _EXPORT_CHUNK):
            _check_cancel(should_cancel)
            end = min(start + _EXPORT_CHUNK, b)
            win = reader.read_window(start, end)
            cur = win["current_A"]
            logic = win["logic_u8"]
            valid = win["valid_I"]
            seg = win["segment_ids"]
            ph = ((win["raw_u32"] & 0x3FFF) == 0) & valid
            lines: list[str] = []
            for k in range(end - start):
                idx = start + k
                if not valid[k]:
                    quality = "invalid_range"
                elif ph[k]:
                    quality = "hold"
                elif idx in gaps:
                    quality = "gap"
                else:
                    quality = "ok"
                lg = int(logic[k])
                bits = ",".join(str((lg >> bit) & 1) for bit in range(8))
                lines.append(
                    f"{int(seg[k])},{idx},{_fmt_time(idx)},"
                    f"{_fmt_current(float(cur[k]))},{lg:02X},"
                    f"{bits},{quality}\n"
                )
            f.writelines(lines)


def export_edges_csv(
    reader: CaptureReader,
    path: str,
    channels: list[int],
    a: int | None = None,
    b: int | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> None:
    """Export digital edge transition table across selected channels."""
    a, b = _window_bounds(reader, a, b)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(_meta_header(reader, EDGES_CSV_TAG, a, b))
        f.write(_EDGE_COLUMNS + "\n")
        prev_logic: int | None = None
        prev_seg: int | None = None
        for start in range(a, b, _EXPORT_CHUNK):
            _check_cancel(should_cancel)
            end = min(start + _EXPORT_CHUNK, b)
            win = reader.read_window(start, end)
            logic = win["logic_u8"]
            seg = win["segment_ids"]
            cur = win["current_A"]
            valid = win["valid_I"]
            ph = ((win["raw_u32"] & 0x3FFF) == 0) & valid
            n = end - start
            same: np.ndarray = np.empty(n, dtype=bool)
            same[0] = prev_seg is not None and int(seg[0]) == prev_seg
            same[1:] = seg[1:] == seg[:-1]
            rows: list[tuple[int, int, str]] = []
            for bit in channels:
                prev_bit = None if prev_logic is None else (prev_logic >> bit) & 1
                edges = bit_edges(logic, bit, "either", prev_state=prev_bit)
                edges = edges[same[edges]]
                for k in edges.tolist():
                    idx = start + k
                    edge = "rising" if (int(logic[k]) >> bit) & 1 else "falling"
                    if not valid[k]:
                        quality = "invalid_range"
                    elif ph[k]:
                        quality = "hold"
                    else:
                        quality = "ok"
                    rows.append((
                        idx,
                        bit,
                        f"{int(seg[k])},{idx},{_fmt_time(idx)},D{bit},"
                        f"{edge},{_fmt_current(float(cur[k]))},{quality}\n",
                    ))
            rows.sort(key=lambda r: (r[0], r[1]))
            f.writelines(r[2] for r in rows)
            if n:
                prev_logic = int(logic[-1])
                prev_seg = int(seg[-1])


def export_vcd(
    reader: CaptureReader,
    path: str,
    channels: list[int],
    a: int | None = None,
    b: int | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> list[str]:
    """Export Value Change Dump (VCD, 1 us timescale, 10 ticks/sample)."""
    a, b = _window_bounds(reader, a, b)
    valid_sids = {
        blk["segment_id"] for blk in reader.blocks if not blk.get("gated")
    }
    seg_windows: list[tuple[int, int, int]] = []
    for s in reader.segments:
        if s["segment_id"] not in valid_sids:
            continue
        lo = max(a, s["first_index"])
        hi = min(b, s["first_index"] + s["count"])
        if hi > lo:
            seg_windows.append((s["segment_id"], lo, hi))
    if not seg_windows:
        return []
    for bit in channels:
        if not 0 <= bit <= 7:
            raise ValueError(f"Channel must be 0..7: {bit}")
    verified = bool(reader.meta.get("logic_verified", True))
    multi = len(seg_windows) > 1
    stem, _ext = os.path.splitext(path)
    ids = [chr(33 + j) for j in range(len(channels))]
    written: list[str] = []
    for sid, sa, sb in seg_windows:
        out = f"{stem}_seg{sid}.vcd" if multi else path
        with open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"$version {VCD_VERSION_TAG} $end\n")
            f.write("$timescale 1us $end\n")
            f.write("$scope module ppk2 $end\n")
            for j, bit in enumerate(channels):
                f.write(f"$var wire 1 {ids[j]} D{bit} $end\n")
            f.write("$upscope $end\n$enddefinitions $end\n")
            prev: int | None = None
            initialized = False
            for start in range(sa, sb, _EXPORT_CHUNK):
                _check_cancel(should_cancel)
                end = min(start + _EXPORT_CHUNK, sb)
                win = reader.read_window(start, end)
                logic = win["logic_u8"]
                vd = win["valid_D"]
                for k in range(end - start):
                    lg = int(logic[k])
                    ok = verified and bool(vd[k])
                    tick = (start + k - sa) * _VCD_TICKS_PER_SAMPLE
                    if not initialized:
                        f.write(f"#{tick}\n")
                        for j, bit in enumerate(channels):
                            val = str((lg >> bit) & 1) if ok else "x"
                            f.write(f"{val}{ids[j]}\n")
                        initialized = True
                        prev = lg if ok else None
                        continue
                    if not ok:
                        if prev is not None:
                            f.write(f"#{tick}\n")
                            for j in range(len(channels)):
                                f.write(f"x{ids[j]}\n")
                            prev = None
                        continue
                    if prev is None:
                        f.write(f"#{tick}\n")
                        for j, bit in enumerate(channels):
                            f.write(f"{(lg >> bit) & 1}{ids[j]}\n")
                    else:
                        changed = [
                            j
                            for j, bit in enumerate(channels)
                            if ((lg ^ prev) >> bit) & 1
                        ]
                        if changed:
                            f.write(f"#{tick}\n")
                            for j in changed:
                                f.write(f"{(lg >> channels[j]) & 1}{ids[j]}\n")
                    prev = lg
        written.append(out)
    return written
