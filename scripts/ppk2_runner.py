# -*- coding: utf-8 -*-
"""Headless Nordic PPK II capture and analysis engine for AI debugging.

Self-contained pure Python + NumPy + pyserial (no GUI or external project
dependencies). Supports 100 kS/s current + 8-channel Digital IO (D0-D7)
capture, digital/current triggering, delayed power-on capture, crash-recoverable
native sessions, A/B comparison, and CSV/VCD export.
"""

from __future__ import annotations

import json
import logging
import math
import os
import queue
import re
import shutil
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np

from ppk2_core import codec
from ppk2_core import logic_analysis as la
from ppk2_core.capture_store import (
    MANIFEST_FILE,
    CaptureReader,
    CaptureWriter,
    check_disk_space,
    estimate_session_bytes,
    export_edges_csv,
    export_samples_csv,
    export_vcd,
    new_session_dir,
)
from ppk2_core.driver import PPK2
from ppk2_core.serial_backend import (
    list_serial_ports,
    normalize_port_name,
    open_serial,
)

logger = logging.getLogger(__name__)

RESULTS_ROOT = os.environ.get("PPK2_RESULTS_DIR") or os.path.join(os.getcwd(), "Results")

_PPK2_DESC_PREFIX = "nRF Connect USB CDC ACM"
_NORDIC_VID = 0x1915
_PPK2_PID = 0xC00A

# Streaming & data integrity parameters
READ_CHUNK_BYTES = 16384
QUEUE_MAX_CHUNKS = 64
MAX_PRE_TRIGGER_BYTES = 32 * 1024 * 1024
DISK_CHECK_INTERVAL_S = 1.0
TAIL_DRAIN_DEADLINE_S = 0.5
DISK_LOW_BYTES = 64 * 1024 * 1024
STALL_TIMEOUT_S = 5.0
_STARTUP_VALID_RUN = 1024
_STARTUP_BUF_CAP = 200_000
_ANALYSIS_CHUNK = 131_072
_EXACT_PERCENTILE_LIMIT = 2_000_000
_SPARK_CHARS = "▁▂▃▄▅▆▇█"


def default_results_root() -> str:
    return os.environ.get("PPK2_RESULTS_DIR") or os.path.join(os.getcwd(), "Results")


# ---------------------------------------------------------------------------
# Device discovery & connection helpers
# ---------------------------------------------------------------------------

class PortSelectionRequiredError(RuntimeError):
    """Raised when a PPK2 COM port cannot be uniquely auto-identified."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        devices: list[dict[str, Any]],
        other_candidates: list[dict[str, Any]],
        all_ports: list[dict[str, Any]],
        hint: str,
    ) -> None:
        super().__init__(message)
        self.error_code = "port_selection_required"
        self.action_required = "ask_user_for_port"
        self.reason = reason
        self.devices = devices
        self.other_candidates = other_candidates
        self.all_ports = all_ports
        self.available_ports = [p["port"] for p in all_ports]
        self.hint = hint

    def to_error_payload(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "error_code": self.error_code,
            "action_required": self.action_required,
            "reason": self.reason,
            "devices": self.devices,
            "other_candidates": self.other_candidates,
            "all_ports": self.all_ports,
            "available_ports": self.available_ports,
            "hint": self.hint,
        }


def _get_env_port() -> str | None:
    raw = os.environ.get("PPK2_PORT", "").strip()
    return normalize_port_name(raw) if raw else None


def _port_device_key(port: str) -> str:
    """Build a safe short identifier for session folder naming when USB serial is absent."""
    cleaned = port.strip()
    if cleaned.startswith("\\\\.\\"):
        cleaned = cleaned[4:]
    cleaned = os.path.basename(cleaned)
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", cleaned).strip("_")
    return cleaned or "device"


def _is_primary_ppk2_port(port_info: Any) -> bool:
    """Identify the primary PPK2 data CDC interface across Windows/macOS/Linux."""
    desc = getattr(port_info, "description", None) or ""
    loc = getattr(port_info, "location", None) or ""
    vid = getattr(port_info, "vid", None)
    pid = getattr(port_info, "pid", None)
    if desc.startswith(_PPK2_DESC_PREFIX) and loc.endswith("1"):
        return True
    if vid == _NORDIC_VID and pid == _PPK2_PID:
        # PPK2 exposes two CDC interfaces; interface 0/1 is the data port
        if loc.endswith(".0") or loc.endswith(":1.0") or loc.endswith("1"):
            return True
    return False


def list_devices(mock: bool = False) -> dict[str, Any]:
    """Enumerate Nordic PPK2 USB CDC candidate ports and all system ports without probing."""
    if mock:
        mock_dev = {
            "port": "MOCK_PPK2",
            "serial": "MOCK0001",
            "description": f"{_PPK2_DESC_PREFIX} (Mock)",
            "location": "mock.1",
            "vid": f"0x{_NORDIC_VID:04X}",
            "pid": f"0x{_PPK2_PID:04X}",
            "hwid": "MOCK",
        }
        return {
            "mock": True,
            "devices": [mock_dev],
            "other_candidates": [],
            "all_ports": [mock_dev],
            "available_ports": ["MOCK_PPK2"],
            "env_port": None,
            "auto_detect_status": "ok",
            "needs_user_port": False,
            "hint": None,
        }

    env_port = _get_env_port()
    ports = list_serial_ports()
    devices: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    all_ports: list[dict[str, Any]] = []
    for p in ports:
        desc = p.description or ""
        loc = getattr(p, "location", None) or ""
        vid = getattr(p, "vid", None)
        pid = getattr(p, "pid", None)
        serial_num = getattr(p, "serial_number", None) or ""
        info = {
            "port": p.device,
            "serial": serial_num[:8],
            "description": desc,
            "location": loc,
            "vid": f"0x{vid:04X}" if vid is not None else None,
            "pid": f"0x{pid:04X}" if pid is not None else None,
            "hwid": getattr(p, "hwid", None) or "",
        }
        all_ports.append(info)
        if _is_primary_ppk2_port(p):
            devices.append(info)
        elif desc.startswith(_PPK2_DESC_PREFIX) or vid == _NORDIC_VID:
            others.append(info)

    available_ports = [p["port"] for p in all_ports]
    if len(devices) == 1:
        status = "ok"
        hint: str | None = (
            f"PPK2_PORT={env_port} is set and will be used by default (pass --port to override)."
            if env_port
            else None
        )
    elif len(devices) > 1:
        status = "multiple_ppk2"
        ports_str = ", ".join(
            f"{d['port']}({d['serial']})" if d["serial"] else d["port"] for d in devices
        )
        hint = (
            f"Multiple PPK2 devices detected ({ports_str}); ask the user to choose a COM port "
            "and pass --port <COMx> (or set PPK2_PORT)."
        )
    elif others:
        status = "nordic_nonstandard"
        ports_str = ", ".join(d["port"] for d in others)
        hint = (
            f"Found Nordic CDC port(s) without standard data-interface metadata ({ports_str}); "
            "ask the user to specify --port <COMx> (or set PPK2_PORT)."
        )
    elif all_ports:
        status = "unidentified_ports"
        ports_str = ", ".join(available_ports)
        hint = (
            "Could not auto-identify a PPK2 from USB metadata (typical in VDI / passthrough "
            f"serial port environments). Available ports: {ports_str}. Do NOT probe unrelated "
            "ports; ask the user to specify the PPK2 COM port and pass --port <COMx> "
            "(or set PPK2_PORT)."
        )
    else:
        status = "no_ports"
        hint = (
            "No serial ports detected. Check USB/VDI passthrough, or ask the user for the "
            "exact COM port number and pass --port <COMx>."
        )

    needs_user_port = (status != "ok") and (not env_port)
    if env_port and status != "ok":
        hint = (
            f"Auto-detection status is '{status}', using PPK2_PORT={env_port} as default "
            "(pass --port to override)."
        )

    return {
        "mock": False,
        "devices": devices,
        "other_candidates": others,
        "all_ports": all_ports,
        "available_ports": available_ports,
        "env_port": env_port,
        "auto_detect_status": status,
        "needs_user_port": needs_user_port,
        "hint": hint,
    }


def resolve_port(port: str | None, mock: bool = False) -> tuple[str, str]:
    """Resolve target port and 8-char serial.

    Priority: explicit `--port` > `PPK2_PORT` env var > single auto-detected PPK2.
    Raises `PortSelectionRequiredError` when manual user selection is required.
    """
    if mock:
        return (port or "MOCK_PPK2"), "MOCK0001"

    listing = list_devices(mock=False)
    devices = listing["devices"]
    others = listing["other_candidates"]
    all_ports = listing["all_ports"]

    explicit = (port or "").strip() or _get_env_port()
    if explicit:
        resolved = normalize_port_name(explicit)
        serial8 = next(
            (d["serial"] for d in devices if d["port"].upper() == resolved.upper()),
            "",
        )
        if not serial8:
            serial8 = next(
                (d["serial"] for d in others if d["port"].upper() == resolved.upper()),
                "",
            )
        if not serial8:
            serial8 = next(
                (d["serial"] for d in all_ports if d["port"].upper() == resolved.upper()),
                "",
            )
        return resolved, serial8

    if len(devices) == 1:
        return devices[0]["port"], devices[0]["serial"]

    status = listing["auto_detect_status"]
    hint = listing["hint"] or "Ask the user to specify --port <COMx> (or set PPK2_PORT)."
    if status == "multiple_ppk2":
        ports_str = ", ".join(
            f"{d['port']}({d['serial']})" if d["serial"] else d["port"] for d in devices
        )
        msg = f"Multiple PPK2 devices found ({ports_str}); specify --port explicitly"
    elif status == "nordic_nonstandard":
        ports_str = ", ".join(d["port"] for d in others)
        msg = f"Found non-standard Nordic CDC port(s) ({ports_str}); specify --port explicitly"
    elif status == "unidentified_ports":
        ports_str = ", ".join(listing["available_ports"])
        msg = (
            "Cannot auto-identify PPK2 port (serial ports lack USB VID/PID/description, "
            f"e.g. VDI passthrough). Available ports: {ports_str}; ask user to specify --port <COMx>"
        )
    else:
        msg = (
            "No PPK2 device or serial port detected; check connection/VDI passthrough "
            "or ask user to specify --port <COMx>"
        )

    raise PortSelectionRequiredError(
        msg,
        reason=status,
        devices=devices,
        other_candidates=others,
        all_ports=all_ports,
        hint=hint,
    )


def _open_ppk2(port: str | None, mock: bool = False):
    """Open and connect PPK2 (metadata handshake only, zero power change)."""
    resolved_port, serial8 = resolve_port(port, mock=mock)
    if mock:
        from ppk2_core.mock import MockPPK2

        driver = MockPPK2()
        driver.connect()
        cal = codec.parse_metadata(driver.metadata_text)
        return driver, cal, resolved_port, serial8

    try:
        transport = open_serial(
            resolved_port,
            1_000_000,
            timeout=0.05,
            write_timeout=1.0,
        )
    except Exception as exc:
        msg = str(exc)
        if (
            isinstance(exc, PermissionError)
            or "PermissionError" in msg
            or "Access is denied" in msg
            or "拒绝访问" in msg
            or "Resource busy" in msg
        ):
            raise RuntimeError(
                f"Port {resolved_port} is busy (in use by another application such as "
                f"nRF Connect Power Profiler); disconnect it first. ({msg})"
            ) from exc
        if (
            isinstance(exc, FileNotFoundError)
            or "FileNotFoundError" in msg
            or "找不到指定的文件" in msg
            or "cannot find the file" in msg.lower()
        ):
            raise RuntimeError(
                f"Serial port {resolved_port} does not exist or is not accessible. "
                f"Run `list` or ask the user to verify the COM port number. ({msg})"
            ) from exc
        raise
    try:
        driver = PPK2(transport=transport)
        driver.connect()
        cal = codec.parse_metadata(driver.metadata_text)
        return driver, cal, resolved_port, serial8
    except Exception as exc:
        try:
            transport.close()
        except Exception:
            logger.debug("Transport close after failed connect ignored", exc_info=True)
        raise RuntimeError(
            f"PPK2 handshake failed on {resolved_port}: {exc}. "
            f"Verify that {resolved_port} is the PPK2 data COM port "
            "(PPK2 exposes two USB CDC ports; in VDI passthrough, try the other COM port if unsure)."
        ) from exc


def get_device_info(port: str | None = None, mock: bool = False) -> dict[str, Any]:
    """Connect, read calibration metadata, and disconnect with zero power change."""
    driver, cal, resolved_port, serial8 = _open_ppk2(port, mock=mock)
    try:
        return {
            "port": resolved_port,
            "serial": serial8,
            "mock": mock,
            "identify": driver.identify(),
            "hw": cal.hw,
            "ia": cal.ia,
            "calibrated": cal.calibrated,
            "ranges_r_ohm": [round(float(x), 6) for x in cal.r.tolist()],
            "offsets": [round(float(x), 4) for x in cal.o.tolist()],
            "sample_rate_hz": codec.SAMPLE_RATE,
        }
    finally:
        driver.disconnect()


def set_power(
    *,
    port: str | None = None,
    mode: str = "ammeter",
    vdd_mv: int = 3300,
    on: bool = False,
    mock: bool = False,
) -> dict[str, Any]:
    """Explicitly configure PPK2 mode/voltage and set DUT power/path state."""
    mode = mode.strip().lower()
    if mode not in ("ammeter", "source"):
        raise ValueError(f"Invalid mode: {mode}")
    if mode == "source" and not (800 <= int(vdd_mv) <= 5000):
        raise ValueError("Source voltage must be integer 800..5000 mV")
    if int(vdd_mv) <= 0:
        raise ValueError("Voltage must be positive integer mV")

    driver, _cal, resolved_port, serial8 = _open_ppk2(port, mock=mock)
    try:
        driver.set_mode(mode)
        if mode == "source":
            driver.set_source_voltage_mv(int(vdd_mv))
        else:
            driver.set_external_voltage_mv(int(vdd_mv))
        driver.dut_power(bool(on))
        return {
            "port": resolved_port,
            "serial": serial8,
            "mock": mock,
            "identify": driver.identify(),
            "mode": mode,
            "vdd_mv": int(vdd_mv),
            "dut_power_on": bool(on),
            "note": (
                "DUT output/path enabled, then PPK2 serial port closed. "
                "NOTE: Nordic PPK2 USB CDC firmware cuts DUT VOUT on port close/DTR drop; "
                "use `power --state on --hold` to keep Vsys continuously energized."
                if on
                else "DUT output/path disabled."
            ),
        }
    finally:
        driver.disconnect()


def hold_power(
    *,
    port: str | None = None,
    mode: str = "ammeter",
    vdd_mv: int = 3300,
    on: bool = True,
    cycle_off_ms: int = 0,
    off_on_exit: bool = True,
    mock: bool = False,
    on_ready: Any = None,
) -> dict[str, Any]:
    """Keep PPK2 USB CDC handle OPEN while energizing DUT so PPK2 firmware never cuts VOUT on port close.

    Optionally performs an initial power-off discharge (`cycle_off_ms > 0`) before energizing.
    Invokes `on_ready(ready_payload)` as soon as Vsys is energized, then blocks until stdin
    receives EOF / 'quit' / 'off' (or SIGTERM/SIGINT).
    """
    mode = mode.strip().lower()
    if mode not in ("ammeter", "source"):
        raise ValueError(f"Invalid mode: {mode}")
    if mode == "source" and not (800 <= int(vdd_mv) <= 5000):
        raise ValueError("Source voltage must be integer 800..5000 mV")
    if int(vdd_mv) <= 0:
        raise ValueError("Voltage must be positive integer mV")

    driver, _cal, resolved_port, serial8 = _open_ppk2(port, mock=mock)
    t_energized: float | None = None
    final_off = bool(off_on_exit)
    try:
        driver.set_mode(mode)
        if mode == "source":
            driver.set_source_voltage_mv(int(vdd_mv))
        else:
            driver.set_external_voltage_mv(int(vdd_mv))
        if int(cycle_off_ms) > 0:
            driver.dut_power(False)
            time.sleep(int(cycle_off_ms) / 1000.0)
        driver.dut_power(bool(on))
        t_energized = time.monotonic()
        ready_payload = {
            "ok": True,
            "ready": True,
            "holding_port": True,
            "port": resolved_port,
            "serial": serial8,
            "mock": mock,
            "identify": driver.identify(),
            "mode": mode,
            "vdd_mv": int(vdd_mv),
            "cycle_off_ms": int(cycle_off_ms),
            "dut_power_on": bool(on),
        }
        if callable(on_ready):
            on_ready(ready_payload)

        # Hold USB CDC open until parent closes stdin or sends stop/off/keep
        try:
            for raw_line in sys.stdin:
                cmd = raw_line.strip().lower()
                if not cmd:
                    continue
                if cmd in ("off", "stop", "quit", "exit"):
                    final_off = True
                    break
                if cmd == "keep":
                    final_off = False
                    break
        except (KeyboardInterrupt, BrokenPipeError, OSError):
            pass

        held_s = round(time.monotonic() - t_energized, 3) if t_energized is not None else 0.0
        return {
            **ready_payload,
            "ready": False,
            "holding_port": False,
            "held_s": held_s,
            "off_on_exit": final_off,
        }
    finally:
        if final_off:
            try:
                driver.dut_power(False)
            except Exception:
                logger.debug("PPK2 dut_power(False) during hold_power exit ignored", exc_info=True)
        driver.disconnect()


# ---------------------------------------------------------------------------
# Headless capture configuration & worker pipeline
# ---------------------------------------------------------------------------

@dataclass
class SkillCaptureConfig:
    """Parameters for a single headless PPK2 capture session."""

    port: str | None = None
    mock: bool = False
    mode: str = "ammeter"  # ammeter | source
    vdd_mv: int = 3300
    power: str = "unchanged"  # unchanged | on | off
    keep_power: bool = False
    power_on_after_ms: float | None = None
    settle_ms: float = 350.0
    capture: str = "timed"  # timed | triggered | current-trigger
    duration_s: float = 1.0
    trigger_channel: int = 0
    trigger_edge: str = "rising"  # rising | falling | either
    threshold_ma: float | None = None
    debounce_us: float = 50.0
    pre_trigger_ms: float = 100.0
    post_trigger_ms: float = 500.0
    trigger_timeout_s: float = 30.0
    logic_verified: bool = True
    out_dir: str | None = None
    results_root: str = field(default_factory=default_results_root)

    @property
    def pre_samples(self) -> int:
        return max(0, int(round(self.pre_trigger_ms / 1000.0 * codec.SAMPLE_RATE)))

    @property
    def post_samples(self) -> int:
        return max(1, int(round(self.post_trigger_ms / 1000.0 * codec.SAMPLE_RATE)))

    @property
    def duration_samples(self) -> int:
        return max(1, int(round(self.duration_s * codec.SAMPLE_RATE)))

    @property
    def debounce_samples(self) -> int:
        return max(1, int(round(self.debounce_us / 1_000_000.0 * codec.SAMPLE_RATE)))

    def validate(self) -> None:
        self.mode = self.mode.strip().lower()
        self.power = self.power.strip().lower()
        self.capture = self.capture.strip().lower()
        self.trigger_edge = self.trigger_edge.strip().lower()
        if self.mode not in ("ammeter", "source"):
            raise ValueError(f"Invalid mode: {self.mode}")
        if isinstance(self.vdd_mv, bool) or not isinstance(self.vdd_mv, int) or self.vdd_mv <= 0:
            raise ValueError("vdd_mv must be a positive integer (mV)")
        if self.mode == "source" and not (800 <= self.vdd_mv <= 5000):
            raise ValueError("Source voltage must be within 800..5000 mV")
        if self.power not in ("unchanged", "on", "off"):
            raise ValueError(f"Invalid power option: {self.power}")
        if self.power_on_after_ms is not None:
            if not math.isfinite(self.power_on_after_ms) or self.power_on_after_ms < 0:
                raise ValueError("power_on_after_ms must be >= 0")
        if not math.isfinite(self.settle_ms) or self.settle_ms < 0:
            raise ValueError("settle_ms must be >= 0")
        if self.capture not in ("timed", "triggered", "current-trigger"):
            raise ValueError(f"Invalid capture mode: {self.capture}")
        if self.capture == "timed":
            if not math.isfinite(self.duration_s) or self.duration_s <= 0:
                raise ValueError("duration_s must be positive and finite")
        else:
            if self.trigger_edge not in ("rising", "falling", "either"):
                raise ValueError(f"Invalid trigger_edge: {self.trigger_edge}")
            if not math.isfinite(self.pre_trigger_ms) or self.pre_trigger_ms < 0:
                raise ValueError("pre_trigger_ms must be >= 0")
            if self.pre_samples * 4 > MAX_PRE_TRIGGER_BYTES:
                max_ms = MAX_PRE_TRIGGER_BYTES // 4 * 1000 // codec.SAMPLE_RATE
                raise ValueError(f"pre_trigger_ms exceeds budget; maximum {max_ms} ms")
            if not math.isfinite(self.post_trigger_ms) or self.post_trigger_ms <= 0:
                raise ValueError("post_trigger_ms must be > 0")
            if not math.isfinite(self.trigger_timeout_s) or self.trigger_timeout_s <= 0:
                raise ValueError("trigger_timeout_s must be > 0")
            if self.capture == "triggered":
                if not self.logic_verified:
                    raise ValueError("Digital triggered capture requires logic_verified=True")
                if not 0 <= self.trigger_channel <= 7:
                    raise ValueError("trigger_channel must be 0..7")
            else:
                if self.threshold_ma is None or not math.isfinite(self.threshold_ma):
                    raise ValueError("current-trigger requires finite threshold_ma")
                if not math.isfinite(self.debounce_us) or self.debounce_us < 0:
                    raise ValueError("debounce_us must be >= 0")


@dataclass
class _Control:
    stop: threading.Event = field(default_factory=threading.Event)
    reason: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def request_stop(self, reason: str) -> None:
        with self.lock:
            if self.reason is None:
                self.reason = reason
        self.stop.set()


def _trim_block(block: codec.CaptureBlock, start: int, stop: int) -> codec.CaptureBlock:
    a = max(0, start - block.first_index)
    b = min(len(block.raw_u32), stop - block.first_index)
    return codec.CaptureBlock(
        segment_id=block.segment_id,
        first_index=block.first_index + a,
        raw_u32=block.raw_u32[a:b],
        current_A=block.current_A[a:b],
        logic_u8=block.logic_u8[a:b],
        valid_I=block.valid_I[a:b],
        valid_D=block.valid_D[a:b],
    )


def _find_current_trigger(
    current_A: np.ndarray,
    valid_I: np.ndarray,
    threshold_a: float,
    direction: str,
    debounce: int,
    prev_above: bool | None,
    streak_dir: str | None,
    streak_len: int,
) -> tuple[int | None, bool | None, str | None, int]:
    """Detect current threshold crossing with debounce."""
    cur = np.asarray(current_A, dtype=np.float64)
    val = np.asarray(valid_I, dtype=bool) & np.isfinite(cur)
    n = cur.size
    if n == 0 or not np.any(val):
        return None, prev_above, streak_dir, streak_len

    above = cur >= threshold_a
    if debounce <= 1:
        idx_valid = np.flatnonzero(val)
        ab_v = above[idx_valid]
        prev = np.empty_like(ab_v)
        prev[0] = ab_v[0] if prev_above is None else prev_above
        prev[1:] = ab_v[:-1]
        if direction == "rising":
            hit = ab_v & ~prev
        elif direction == "falling":
            hit = ~ab_v & prev
        else:
            hit = ab_v != prev
        hits = np.flatnonzero(hit)
        last_ab = bool(ab_v[-1])
        if hits.size:
            return int(idx_valid[hits[0]]), last_ab, None, 0
        return None, last_ab, None, 0

    for k in np.flatnonzero(val).tolist():
        now_ab = bool(above[k])
        if prev_above is None:
            prev_above = now_ab
            continue
        if streak_dir is not None:
            want_ab = streak_dir == "rising"
            if now_ab == want_ab:
                streak_len += 1
                if streak_len >= debounce:
                    return k - debounce + 1, now_ab, None, 0
            else:
                streak_dir = None
                streak_len = 0
                prev_above = now_ab
            continue
        if now_ab != prev_above:
            edge = "rising" if now_ab else "falling"
            if direction == "either" or direction == edge:
                streak_dir = edge
                streak_len = 1
                if streak_len >= debounce:
                    return k, now_ab, None, 0
            else:
                prev_above = now_ab
    return None, prev_above, streak_dir, streak_len


class _HeadlessProcessor:
    """Sequential decoder, counter-run gate, startup trimmer, trigger, and writer."""

    def __init__(
        self,
        byte_queue: queue.Queue,
        control: _Control,
        cfg: SkillCaptureConfig,
        calibration: codec.Calibration,
        session_dir: str,
        meta: dict[str, Any],
    ) -> None:
        self._q = byte_queue
        self._control = control
        self._cfg = cfg
        self._session_dir = session_dir
        self._converter = codec.CurrentConverter(calibration, float(cfg.vdd_mv))
        self._writer = CaptureWriter(session_dir, meta)
        self._decoder = codec.FrameDecoder()
        self._recent: deque[codec.CaptureBlock] = deque()
        self._recent_samples = 0
        self._keep_samples = max(cfg.pre_samples, 10_000)
        self._prev_counter: int | None = None
        self._prev_logic: int | None = None
        self._prev_curr_above: bool | None = None
        self._curr_streak_dir: str | None = None
        self._curr_streak_len = 0
        self._pend_words: np.ndarray = np.empty(0, dtype=np.uint32)
        self._run_open = False
        self._valid_started = False
        self._startup_trimmed = 0
        self._startup_buf: list[np.ndarray] = []
        self._segment_id = 0
        self._next_index = 0
        self._quality_events: list[dict[str, Any]] = []
        self._armed = False
        self._trigger_index: int | None = None
        self._post_written = 0
        self._arm_deadline: float | None = None
        self._last_disk = 0.0
        self._reader_result: dict[str, Any] = {}
        self.summary: dict[str, Any] = {}

    def _push_recent(self, block: codec.CaptureBlock) -> None:
        if len(block.raw_u32) == 0:
            return
        self._recent.append(block)
        self._recent_samples += len(block.raw_u32)
        while self._recent_samples > self._keep_samples and self._recent:
            front = self._recent[0]
            excess = self._recent_samples - self._keep_samples
            if len(front.raw_u32) <= excess:
                self._recent.popleft()
                self._recent_samples -= len(front.raw_u32)
            else:
                self._recent[0] = _trim_block(
                    front,
                    front.first_index + excess,
                    front.first_index + len(front.raw_u32),
                )
                self._recent_samples -= excess

    def _make_blocks(self, words: np.ndarray) -> list[codec.CaptureBlock]:
        pend_n = len(self._pend_words)
        prev_before = self._prev_counter
        if pend_n:
            words = np.concatenate([self._pend_words, words])
        fields = codec.decode_words(words)
        runs, events, self._prev_counter = codec.counter_runs(
            fields.counter, self._prev_counter
        )
        base = self._next_index - pend_n
        self._next_index += len(words) - pend_n
        for ev in events:
            self._quality_events.append({
                "index": base + ev.index,
                "kind": ev.kind,
                "prev": ev.prev,
                "now": ev.now,
                "min_missing": ev.min_missing,
                "recv_time": time.time(),
            })
        blocks: list[codec.CaptureBlock] = []
        sid = self._segment_id
        run_open_at_entry = self._run_open
        leading_event = bool(events) and events[0].index == 0

        def _invalid(a0: int, b0: int) -> None:
            nonlocal sid
            sid += 1
            n0 = b0 - a0
            if n0 <= 0:
                return
            self._quality_events.append({
                "index": base + a0,
                "kind": "invalid_run",
                "length": n0,
                "recv_time": time.time(),
            })
            blocks.append(codec.CaptureBlock(
                segment_id=sid,
                first_index=base + a0,
                raw_u32=words[a0:b0],
                current_A=np.full(n0, np.nan),
                logic_u8=fields.logic[a0:b0],
                valid_I=np.zeros(n0, dtype=bool),
                valid_D=np.zeros(n0, dtype=bool),
            ))
            self._converter.reset()
            self._run_open = False

        for j, (a, b) in enumerate(runs):
            n = b - a
            if n == 0:
                continue
            last = j == len(runs) - 1
            if last and n < codec.MIN_TRUSTED_RUN:
                self._pend_words = words[a:b].copy()
                break
            lt = 0 if j == 0 else codec.MIN_TRUSTED_RUN
            rt = 0 if last else codec.MIN_TRUSTED_RUN
            if last:
                self._pend_words = words[b - codec.MIN_TRUSTED_RUN : b].copy()
                emit_end = b - codec.MIN_TRUSTED_RUN
            else:
                self._pend_words = np.empty(0, dtype=np.uint32)
                emit_end = b - rt
            if emit_end <= a:
                if not last:
                    _invalid(a, b)
                continue
            inner_a = a + lt
            inner_n = emit_end - inner_a
            if inner_n < codec.MIN_TRUSTED_RUN:
                _invalid(a, emit_end)
            else:
                if lt:
                    _invalid(a, inner_a)
                if j > 0 or leading_event or not run_open_at_entry:
                    sid += 1
                if j > 0 or not self._run_open:
                    self._converter.reset()
                current, _settling = self._converter.convert(
                    fields.range_code[inner_a:emit_end],
                    fields.adc_x4[inner_a:emit_end],
                )
                blocks.append(codec.CaptureBlock(
                    segment_id=sid,
                    first_index=base + inner_a,
                    raw_u32=words[inner_a:emit_end],
                    current_A=current,
                    logic_u8=fields.logic[inner_a:emit_end],
                    valid_I=fields.range_code[inner_a:emit_end] <= 4,
                    valid_D=np.full(inner_n, self._cfg.logic_verified, dtype=bool),
                ))
                for pa, pb in codec.placeholder_runs(
                    fields.range_code[inner_a:emit_end],
                    fields.adc_x4[inner_a:emit_end],
                ):
                    self._quality_events.append({
                        "index": base + inner_a + pa,
                        "kind": "placeholder_hold",
                        "length": pb - pa,
                        "recv_time": time.time(),
                    })
                self._run_open = True
            if not last:
                _invalid(emit_end, b)
        self._segment_id = sid
        if len(self._pend_words):
            boundary = len(words) - len(self._pend_words) - 1
            self._prev_counter = (
                int(fields.counter[boundary]) if boundary >= 0 else prev_before
            )
        return blocks

    def _flush_pending(self) -> None:
        if not self._valid_started and self._startup_buf:
            buffered = np.concatenate(self._startup_buf)
            self._startup_buf = []
            self._valid_started = True
            for part in self._make_blocks(buffered):
                self._route_block(part)
        words = self._pend_words
        if len(words) == 0:
            return
        self._pend_words = np.empty(0, dtype=np.uint32)
        n = len(words)
        fields = codec.decode_words(words)
        first = self._next_index - n
        if n >= codec.MIN_TRUSTED_RUN:
            if not self._run_open:
                self._segment_id += 1
            current, _settling = self._converter.convert(
                fields.range_code, fields.adc_x4
            )
            block = codec.CaptureBlock(
                segment_id=self._segment_id,
                first_index=first,
                raw_u32=words,
                current_A=current,
                logic_u8=fields.logic,
                valid_I=fields.range_code <= 4,
                valid_D=np.full(n, self._cfg.logic_verified, dtype=bool),
            )
            for pa, pb in codec.placeholder_runs(fields.range_code, fields.adc_x4):
                self._quality_events.append({
                    "index": first + pa,
                    "kind": "placeholder_hold",
                    "length": pb - pa,
                    "recv_time": time.time(),
                })
            self._run_open = True
        else:
            self._quality_events.append({
                "index": first,
                "kind": "invalid_run",
                "length": n,
                "recv_time": time.time(),
            })
            self._segment_id += 1
            block = codec.CaptureBlock(
                segment_id=self._segment_id,
                first_index=first,
                raw_u32=words,
                current_A=np.full(n, np.nan),
                logic_u8=fields.logic,
                valid_I=np.zeros(n, dtype=bool),
                valid_D=np.zeros(n, dtype=bool),
            )
        self._route_block(block)

    def _write_timed(self, block: codec.CaptureBlock) -> None:
        remaining = self._cfg.duration_samples - self._writer.sample_count
        if remaining <= 0:
            return
        if len(block.raw_u32) > remaining:
            block = _trim_block(
                block, block.first_index, block.first_index + remaining
            )
        self._writer.write_block(block)
        if self._writer.sample_count >= self._cfg.duration_samples:
            self._control.request_stop("completed")

    def _commit_trigger(self, block: codec.CaptureBlock, local: int) -> None:
        cfg = self._cfg
        k = block.first_index + local
        self._trigger_index = k
        if local > 0:
            self._push_recent(_trim_block(block, block.first_index, k))
        window_start = max(0, k - cfg.pre_samples)
        for b in list(self._recent):
            end = min(b.first_index + len(b.raw_u32), k)
            if end > window_start and b.first_index < k:
                part = _trim_block(b, max(b.first_index, window_start), end)
                if len(part.raw_u32):
                    self._writer.write_block(part)
        self._recent.clear()
        self._recent_samples = 0
        part = _trim_block(block, k, block.first_index + len(block.raw_u32))
        if len(part.raw_u32) > cfg.post_samples:
            part = _trim_block(part, part.first_index, part.first_index + cfg.post_samples)
        self._writer.write_block(part)
        self._post_written = len(part.raw_u32)
        if self._post_written >= cfg.post_samples:
            self._control.request_stop("completed")

    def _write_triggered(self, block: codec.CaptureBlock) -> None:
        cfg = self._cfg
        if self._trigger_index is not None:
            remaining = cfg.post_samples - self._post_written
            part = _trim_block(
                block, block.first_index, block.first_index + remaining
            )
            if len(part.raw_u32):
                self._writer.write_block(part)
                self._post_written += len(part.raw_u32)
            if self._post_written >= cfg.post_samples:
                self._control.request_stop("completed")
            return
        if not self._armed:
            self._push_recent(block)
            if self._recent_samples >= cfg.pre_samples:
                self._armed = True
                if self._arm_deadline is None:
                    self._arm_deadline = time.monotonic() + cfg.trigger_timeout_s
            return

        if cfg.capture == "triggered":
            if not np.any(block.valid_D):
                self._prev_logic = None
                self._recent.clear()
                self._recent_samples = 0
                self._armed = False
                if self._arm_deadline is not None and time.monotonic() > self._arm_deadline:
                    self._control.request_stop("no_trigger")
                return
            local = la.trigger_index(
                block.logic_u8,
                cfg.trigger_channel,
                cfg.trigger_edge,
                prev_state=self._prev_logic,
            )
        else:
            if not np.any(block.valid_I):
                self._prev_curr_above = None
                self._curr_streak_dir = None
                self._curr_streak_len = 0
                self._recent.clear()
                self._recent_samples = 0
                self._armed = False
                if self._arm_deadline is not None and time.monotonic() > self._arm_deadline:
                    self._control.request_stop("no_trigger")
                return
            assert cfg.threshold_ma is not None
            local, self._prev_curr_above, self._curr_streak_dir, self._curr_streak_len = (
                _find_current_trigger(
                    block.current_A,
                    block.valid_I,
                    cfg.threshold_ma / 1000.0,
                    cfg.trigger_edge,
                    cfg.debounce_samples,
                    self._prev_curr_above,
                    self._curr_streak_dir,
                    self._curr_streak_len,
                )
            )

        if local is None:
            self._push_recent(block)
            if self._arm_deadline is not None and time.monotonic() > self._arm_deadline:
                self._control.request_stop("no_trigger")
            return
        self._commit_trigger(block, local)

    def _maybe_disk(self, now: float) -> None:
        if now - self._last_disk < DISK_CHECK_INTERVAL_S:
            return
        self._last_disk = now
        try:
            free = shutil.disk_usage(self._session_dir).free
        except OSError:
            return
        if free < DISK_LOW_BYTES:
            self._control.request_stop("disk_low")

    def _consume(self, chunk: bytes) -> None:
        words = self._decoder.feed(chunk)
        if len(words) == 0:
            return
        if not self._valid_started:
            self._startup_buf.append(words)
            buf = np.concatenate(self._startup_buf)
            f = codec.decode_words(buf)
            v = ((f.range_code <= 4) & (f.adc_x4 > 0)).view(np.int8)
            dz = np.diff(np.concatenate(([0], v, [0])))
            starts = np.flatnonzero(dz == 1)
            lens = np.flatnonzero(dz == -1) - starts
            qualify = np.flatnonzero(lens >= _STARTUP_VALID_RUN)
            if len(qualify) == 0:
                if len(buf) <= _STARTUP_BUF_CAP:
                    return
                self._valid_started = True
                self._startup_buf = []
                words = buf
            else:
                k = int(starts[qualify[0]])
                self._startup_trimmed = k
                if k:
                    self._quality_events.append({
                        "index": 0,
                        "kind": "startup_trim",
                        "length": k,
                        "recv_time": time.time(),
                    })
                self._valid_started = True
                self._startup_buf = []
                words = buf[k:]
        for part in self._make_blocks(words):
            self._route_block(part)

    def _route_block(self, part: codec.CaptureBlock) -> None:
        if self._cfg.capture == "timed":
            if self._writer.sample_count < self._cfg.duration_samples:
                self._write_timed(part)
        else:
            self._write_triggered(part)
        if part.valid_D.any():
            self._prev_logic = int(part.logic_u8[-1])
        if part.valid_I.any() and self._cfg.capture == "timed":
            self._push_recent(part)

    def run(self) -> None:
        end_reason = "error"
        saw_sentinel = False
        try:
            while True:
                try:
                    item = self._q.get(timeout=0.1)
                except queue.Empty:
                    if self._control.stop.is_set():
                        break
                    if (
                        self._armed
                        and self._trigger_index is None
                        and self._arm_deadline is not None
                        and time.monotonic() > self._arm_deadline
                    ):
                        self._control.request_stop("no_trigger")
                        break
                    continue
                if item is None:
                    saw_sentinel = True
                    break
                if isinstance(item, tuple):
                    self._reader_result = item[1]
                    continue
                self._consume(item)
                self._maybe_disk(time.monotonic())
                if self._control.stop.is_set():
                    break
            if not saw_sentinel:
                while True:
                    try:
                        rest = self._q.get(timeout=2.0)
                    except queue.Empty:
                        break
                    if rest is None:
                        break
                    if isinstance(rest, tuple):
                        self._reader_result = rest[1]
                        continue
                    self._consume(rest)
            end_reason = self._control.reason or "stopped"
        except Exception as exc:
            logger.error("PPK2 headless processor failed: %s", exc, exc_info=True)
            end_reason = "error"
        finally:
            self._flush_pending()
            self._finalize(end_reason)

    def _finalize(self, end_reason: str) -> None:
        if end_reason == "no_trigger" and self._writer.sample_count == 0:
            for b in list(self._recent):
                self._writer.write_block(b)
        if self._decoder.remainder_len:
            self._quality_events.append({
                "index": self._next_index,
                "kind": "residual_bytes",
                "residual": self._decoder.remainder_len,
            })
        if self._reader_result.get("overflow"):
            end_reason = "overflow"
        elif self._reader_result.get("error") and end_reason not in ("completed", "stalled"):
            end_reason = "device_lost"
        extra = {
            "trigger_index": self._trigger_index,
            "quality_events": self._quality_events,
            "segments": self._segment_id + 1,
            "startup_trimmed": self._startup_trimmed,
            "reader": self._reader_result,
        }
        try:
            manifest = self._writer.finalize(end_reason, extra)
        except Exception as exc:
            logger.error("PPK2 finalize failed: %s", exc, exc_info=True)
            manifest = {"session_dir": self._session_dir, "error": str(exc)}
        triggered_early = (
            self._cfg.capture != "timed"
            and self._trigger_index is not None
            and self._post_written < self._cfg.post_samples
        )
        self.summary = {
            "session_dir": self._session_dir,
            "end_reason": end_reason,
            "sample_count": self._writer.sample_count,
            "trigger_index": self._trigger_index,
            "quality_events_count": len(self._quality_events),
            "output_closed": self._reader_result.get("output_closed"),
            "incomplete": (
                end_reason in ("overflow", "disk_low", "device_lost", "stalled", "error")
                or triggered_early
            ),
            "manifest": manifest,
        }


def run_capture(cfg: SkillCaptureConfig) -> dict[str, Any]:
    """Execute a complete headless PPK2 capture and return session summary."""
    cfg.validate()
    driver, cal, resolved_port, serial8 = _open_ppk2(cfg.port, mock=cfg.mock)
    owned_power = False
    try:
        driver.set_mode(cfg.mode)
        if cfg.mode == "source":
            driver.set_source_voltage_mv(cfg.vdd_mv)
        else:
            driver.set_external_voltage_mv(cfg.vdd_mv)

        if cfg.power_on_after_ms is not None:
            driver.dut_power(False)
            owned_power = True
        elif cfg.power == "on":
            driver.dut_power(True)
            owned_power = True
        elif cfg.power == "off":
            driver.dut_power(False)

        if cfg.settle_ms > 0 and not cfg.mock:
            time.sleep(cfg.settle_ms / 1000.0)

        session_dir = (
            os.path.abspath(cfg.out_dir)
            if cfg.out_dir
            else new_session_dir(cfg.results_root, serial8 or _port_device_key(resolved_port))
        )
        if cfg.capture == "timed":
            planned = cfg.duration_samples
        else:
            planned = (
                cfg.pre_samples
                + cfg.post_samples
                + int(cfg.trigger_timeout_s * codec.SAMPLE_RATE)
            )
        ok, free_b, need_b = check_disk_space(session_dir, estimate_session_bytes(planned))
        if not ok:
            raise RuntimeError(
                f"Insufficient disk space: need {need_b / 1e6:.0f} MB, free {free_b / 1e6:.0f} MB"
            )
        os.makedirs(session_dir, exist_ok=True)

        trigger_meta: dict[str, Any] | None = None
        if cfg.capture == "triggered":
            trigger_meta = {
                "kind": "digital",
                "channel": cfg.trigger_channel,
                "edge": cfg.trigger_edge,
                "pre_ms": cfg.pre_trigger_ms,
                "post_ms": cfg.post_trigger_ms,
                "timeout_s": cfg.trigger_timeout_s,
            }
        elif cfg.capture == "current-trigger":
            trigger_meta = {
                "kind": "current",
                "threshold_ma": cfg.threshold_ma,
                "edge": cfg.trigger_edge,
                "debounce_us": cfg.debounce_us,
                "pre_ms": cfg.pre_trigger_ms,
                "post_ms": cfg.post_trigger_ms,
                "timeout_s": cfg.trigger_timeout_s,
            }

        meta = {
            "device": {"identify": driver.identify(), "port": resolved_port},
            "start_time": datetime.now(timezone.utc).astimezone().isoformat(),
            "mode": cfg.mode,
            "voltage_source": "source" if cfg.mode == "source" else "external",
            "vdd_mv": cfg.vdd_mv,
            "calibration_raw": cal.raw_text,
            "converter_version": codec.CONVERTER_VERSION,
            "sample_rate": codec.SAMPLE_RATE,
            "capture": cfg.capture,
            "trigger": trigger_meta,
            "logic_verified": cfg.logic_verified,
            "channel_map": ["ppk2:I"] + [f"ppk2:D{i}" for i in range(8)],
            "keep_output_on_finish": cfg.keep_power,
            "source": "ppk2-debug",
        }

        control = _Control()
        byte_q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX_CHUNKS)
        processor = _HeadlessProcessor(byte_q, control, cfg, cal, session_dir, meta)

        driver.start_measuring()

        def _reader_loop() -> None:
            bytes_read = 0
            overflow = False
            error: str | None = None
            t_start = time.monotonic()
            deadline = (
                t_start + cfg.duration_s + 2.5 if cfg.capture == "timed" else None
            )
            power_on_at = (
                t_start + cfg.power_on_after_ms / 1000.0
                if cfg.power_on_after_ms is not None
                else None
            )
            power_triggered = False
            last_data = t_start
            try:
                while not control.stop.is_set():
                    now = time.monotonic()
                    if power_on_at is not None and not power_triggered and now >= power_on_at:
                        try:
                            driver.dut_power(True)
                            power_triggered = True
                        except Exception as exc:
                            logger.error("Delayed dut_power(True) failed: %s", exc, exc_info=True)
                            error = str(exc)
                            control.request_stop("device_lost")
                            break
                    if deadline is not None and now > deadline:
                        control.request_stop("completed")
                        break
                    try:
                        data = driver.read_available(max_bytes=READ_CHUNK_BYTES)
                    except Exception as exc:
                        logger.error("PPK2 read failed: %s", exc, exc_info=True)
                        error = str(exc)
                        control.request_stop("device_lost")
                        break
                    if not data:
                        if time.monotonic() - last_data > STALL_TIMEOUT_S:
                            error = "No data from PPK2 (stream stalled)"
                            control.request_stop("stalled")
                            break
                        time.sleep(0.001)
                        continue
                    last_data = time.monotonic()
                    bytes_read += len(data)
                    try:
                        byte_q.put(data, timeout=0.5)
                    except queue.Full:
                        overflow = True
                        control.request_stop("overflow")
                        break
            finally:
                try:
                    driver.stop_measuring()
                except Exception as exc:
                    logger.warning("PPK2 stop_measuring failed: %s", exc, exc_info=True)
                drain_end = time.monotonic() + TAIL_DRAIN_DEADLINE_S
                while time.monotonic() < drain_end:
                    try:
                        tail = driver.read_available(max_bytes=READ_CHUNK_BYTES)
                    except Exception:
                        break
                    if not tail:
                        break
                    bytes_read += len(tail)
                    try:
                        byte_q.put_nowait(tail)
                    except queue.Full:
                        overflow = True
                        break
                output_closed: bool | None = None
                if owned_power and not cfg.keep_power:
                    try:
                        driver.dut_power(False)
                        output_closed = True
                    except Exception as exc:
                        logger.error("PPK2 close output failed: %s", exc, exc_info=True)
                        output_closed = False
                res = {
                    "bytes_read": bytes_read,
                    "overflow": overflow,
                    "error": error,
                    "output_closed": output_closed,
                    "delayed_power_on": power_triggered,
                }
                try:
                    byte_q.put(("reader_result", res), timeout=1.0)
                except queue.Full:
                    pass
                byte_q.put(None)

        t_proc = threading.Thread(target=processor.run, name="ppk2-proc", daemon=True)
        t_read = threading.Thread(target=_reader_loop, name="ppk2-read", daemon=True)
        t_proc.start()
        t_read.start()
        t_read.join()
        t_proc.join()
        summary = processor.summary
        if cfg.power_on_after_ms is not None:
            power_action = "delayed_on_and_kept" if cfg.keep_power else "delayed_on_and_closed"
        elif cfg.power == "on":
            power_action = "enabled_and_kept" if cfg.keep_power else "enabled_and_closed"
        elif cfg.power == "off":
            power_action = "disabled"
        else:
            power_action = "unchanged"
        summary["mode"] = cfg.mode
        summary["vdd_mv"] = cfg.vdd_mv
        summary["power_action"] = power_action
        return summary
    finally:
        if owned_power and not cfg.keep_power:
            try:
                if driver.is_connected() and getattr(driver, "_dut_power_on", False):
                    driver.dut_power(False)
            except Exception:
                logger.warning("Safety dut_power(False) failed", exc_info=True)
        driver.disconnect()


# ---------------------------------------------------------------------------
# Session listing & resolution
# ---------------------------------------------------------------------------

def list_sessions(results_root: str | None = None, limit: int = 15) -> list[dict[str, Any]]:
    """List recent PPK2 session folders under results_root (newest first)."""
    root = results_root or default_results_root()
    if not os.path.isdir(root):
        return []
    candidates: list[tuple[float, str]] = []
    for name in os.listdir(root):
        if not name.startswith("PPK2_"):
            continue
        full = os.path.join(root, name)
        if not os.path.isdir(full):
            continue
        man_path = os.path.join(full, MANIFEST_FILE)
        raw_path = os.path.join(full, "raw.bin")
        if not (os.path.isfile(man_path) or os.path.isfile(raw_path)):
            continue
        candidates.append((os.path.getmtime(full), full))
    candidates.sort(key=lambda x: x[0], reverse=True)
    out: list[dict[str, Any]] = []
    for _mtime, path in candidates[: max(1, int(limit))]:
        man_path = os.path.join(path, MANIFEST_FILE)
        info: dict[str, Any] = {"session_dir": path, "name": os.path.basename(path)}
        if os.path.isfile(man_path):
            try:
                with open(man_path, encoding="utf-8") as f:
                    m = json.load(f)
                fs = float(m.get("sample_rate") or codec.SAMPLE_RATE)
                sc = int(m.get("sample_count") or 0)
                info.update({
                    "start_time": m.get("start_time"),
                    "mode": m.get("mode"),
                    "vdd_mv": m.get("vdd_mv"),
                    "capture": m.get("capture"),
                    "sample_count": sc,
                    "duration_ms": round(sc / fs * 1000.0, 3),
                    "end_reason": m.get("end_reason"),
                    "trigger_index": m.get("trigger_index"),
                })
            except (OSError, ValueError):
                info["end_reason"] = "unreadable_manifest"
        else:
            info["end_reason"] = "no_manifest"
        out.append(info)
    return out


def resolve_session_dir(
    session_dir: str | None,
    *,
    latest: bool = False,
    results_root: str | None = None,
) -> str:
    root = results_root or default_results_root()
    if latest or not session_dir:
        sessions = list_sessions(results_root=root, limit=1)
        if not sessions:
            raise FileNotFoundError(f"No PPK2 sessions found under {root}")
        return sessions[0]["session_dir"]
    if not os.path.exists(session_dir):
        raise FileNotFoundError(f"Session path does not exist: {session_dir}")
    return os.path.abspath(session_dir)


# ---------------------------------------------------------------------------
# AI-oriented analysis helpers
# ---------------------------------------------------------------------------

def _round_opt(val: float | None, digits: int = 4) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


def _ms_to_bounds(
    reader: CaptureReader,
    start_ms: float | None,
    end_ms: float | None,
    time_ref: str = "absolute",
) -> tuple[int, int]:
    ref = str(time_ref).strip().lower()
    if ref not in ("absolute", "session", "trigger"):
        raise ValueError(f"Invalid time_ref: {time_ref} (expected absolute|session|trigger)")
    fs = float(reader.meta.get("sample_rate") or codec.SAMPLE_RATE)
    if ref == "session":
        origin = reader._start
    elif ref == "trigger":
        trig = reader.meta.get("trigger_index")
        if trig is None:
            raise ValueError("time_ref='trigger' requires a triggered capture with trigger_index")
        origin = int(trig)
    else:
        origin = 0
    lo = (
        reader._start
        if start_ms is None
        else max(reader._start, origin + int(round(start_ms * fs / 1000.0)))
    )
    hi = (
        reader._end
        if end_ms is None
        else min(reader._end, origin + int(round(end_ms * fs / 1000.0)))
    )
    return lo, max(lo, hi)


def _parse_channels(channels: list[int] | None) -> list[int]:
    if channels is None:
        return list(range(8))
    out: list[int] = []
    for ch in channels:
        if not 0 <= int(ch) <= 7:
            raise ValueError(f"Channel out of range 0..7: {ch}")
        if int(ch) not in out:
            out.append(int(ch))
    return out


def _make_sparkline(profile: list[dict[str, Any]]) -> str:
    avgs = [b["avg_ma"] for b in profile]
    finite = [v for v in avgs if v is not None and math.isfinite(v)]
    if not finite:
        return ""
    lo, hi = min(finite), max(finite)
    span = hi - lo
    chars: list[str] = []
    for v in avgs:
        if v is None or not math.isfinite(v):
            chars.append(" ")
        elif span <= 1e-12:
            chars.append(_SPARK_CHARS[3])
        else:
            idx = int(round((v - lo) / span * (len(_SPARK_CHARS) - 1)))
            chars.append(_SPARK_CHARS[max(0, min(len(_SPARK_CHARS) - 1, idx))])
    return "".join(chars)


def _summarize_logic_states(
    cur: np.ndarray,
    vi: np.ndarray,
    logic: np.ndarray,
    vd: np.ndarray,
    channels: list[int],
    fs: float,
    max_states: int = 12,
) -> list[dict[str, Any]]:
    n = logic.size
    if n == 0 or not np.any(vd):
        return []
    mask = 0
    for ch in channels:
        mask |= 1 << ch
    masked = (logic & mask).astype(np.uint8)
    valid_logic = masked[vd]
    n_vd = valid_logic.size
    uniq, counts = np.unique(valid_logic, return_counts=True)
    order = np.argsort(-counts)
    out: list[dict[str, Any]] = []
    for idx in order[:max_states].tolist():
        val = int(uniq[idx])
        cnt = int(counts[idx])
        m = vd & (masked == val) & vi
        vals = cur[m]
        q_c = float(np.sum(vals, dtype=np.float64)) / fs if vals.size else None
        out.append({
            "hex": f"0x{val:02X}",
            "bits": {f"D{c}": (val >> c) & 1 for c in channels},
            "samples": cnt,
            "time_ms": round(cnt / fs * 1000.0, 4),
            "time_pct": round(cnt / n_vd * 100.0, 2),
            "avg_ma": round(float(vals.mean()) * 1000.0, 4) if vals.size else None,
            "charge_mc": round(q_c * 1000.0, 6) if q_c is not None else None,
        })
    return out


def _summarize_logic_states_chunked(
    reader: CaptureReader,
    a: int,
    b: int,
    channels: list[int],
    fs: float,
    max_states: int = 12,
) -> list[dict[str, Any]]:
    mask = 0
    for ch in channels:
        mask |= 1 << ch
    counts = np.zeros(256, dtype=np.int64)
    sums = np.zeros(256, dtype=np.float64)
    val_cnts = np.zeros(256, dtype=np.int64)
    for start in range(a, b, _ANALYSIS_CHUNK):
        end = min(start + _ANALYSIS_CHUNK, b)
        w = reader.read_window(start, end)
        vd = w["valid_D"]
        if not np.any(vd):
            continue
        masked = (w["logic_u8"] & mask).astype(np.uint8)
        counts += np.bincount(masked[vd], minlength=256)
        vi = vd & w["valid_I"] & np.isfinite(w["current_A"])
        if np.any(vi):
            m_vi = masked[vi]
            val_cnts += np.bincount(m_vi, minlength=256)
            sums += np.bincount(m_vi, weights=w["current_A"][vi], minlength=256)
    n_vd = int(counts.sum())
    if n_vd == 0:
        return []
    present = np.flatnonzero(counts > 0)
    order = present[np.argsort(-counts[present])]
    out: list[dict[str, Any]] = []
    for val in order[:max_states].tolist():
        cnt = int(counts[val])
        vc = int(val_cnts[val])
        out.append({
            "hex": f"0x{val:02X}",
            "bits": {f"D{c}": (val >> c) & 1 for c in channels},
            "samples": cnt,
            "time_ms": round(cnt / fs * 1000.0, 4),
            "time_pct": round(cnt / n_vd * 100.0, 2),
            "avg_ma": round((sums[val] / vc) * 1000.0, 4) if vc else None,
            "charge_mc": round((sums[val] / fs) * 1000.0, 6) if vc else None,
        })
    return out


def _detect_bursts(
    cur_a: np.ndarray,
    valid_i: np.ndarray,
    first_index: int,
    fs: float,
    vdd_v: float | None,
    threshold_ma: float | None,
    p5_ma: float,
    median_ma: float,
    p95_ma: float,
    p99_ma: float,
    max_ma: float,
    max_items: int = 20,
) -> dict[str, Any]:
    auto = threshold_ma is None
    if auto:
        span_95 = p95_ma - p5_ma
        span_max = max_ma - p5_ma
        is_bimodal = span_95 > max(0.05, 0.3 * max(abs(p5_ma), 1e-6))
        has_sparse_spikes = (
            span_max > 0.05
            and (max_ma > 2.0 * max(median_ma, 0.0) or (max_ma - median_ma) > 0.5)
        )
        if not is_bimodal and not has_sparse_spikes:
            return {
                "auto_threshold": True,
                "threshold_ma": None,
                "count": 0,
                "note": "Waveform is mostly flat; no distinct high-current bursts detected.",
                "bursts": [],
            }
        if is_bimodal:
            thr_ma = p5_ma + 0.5 * span_95
        else:
            ref_hi = p99_ma if (p99_ma - median_ma) > 0.05 else max_ma
            thr_ma = max(median_ma + 0.25 * (ref_hi - median_ma), median_ma + 0.05)
        if thr_ma >= max_ma:
            thr_ma = p5_ma + 0.5 * span_max
    else:
        thr_ma = float(threshold_ma)

    thr_a = thr_ma / 1000.0
    above = valid_i & np.isfinite(cur_a) & (cur_a >= thr_a)
    if not np.any(above):
        return {
            "auto_threshold": auto,
            "threshold_ma": round(thr_ma, 4),
            "count": 0,
            "bursts": [],
        }

    dz = np.diff(np.concatenate(([0], above.view(np.int8), [0])))
    starts = np.flatnonzero(dz == 1)
    ends = np.flatnonzero(dz == -1)

    merge_gap = max(1, int(round(0.0002 * fs)))
    merged_s: list[int] = [int(starts[0])]
    merged_e: list[int] = [int(ends[0])]
    for s, e in zip(starts[1:].tolist(), ends[1:].tolist()):
        if s - merged_e[-1] <= merge_gap:
            merged_e[-1] = e
        else:
            merged_s.append(s)
            merged_e.append(e)

    bursts: list[dict[str, Any]] = []
    durations: list[float] = []
    for s, e in zip(merged_s, merged_e):
        dur_ms = (e - s) / fs * 1000.0
        durations.append(dur_ms)
        if len(bursts) < max_items:
            seg = cur_a[s:e]
            v = valid_i[s:e] & np.isfinite(seg)
            vals = seg[v]
            q_c = float(np.sum(vals, dtype=np.float64)) / fs if vals.size else 0.0
            entry: dict[str, Any] = {
                "start_ms": round((first_index + s) / fs * 1000.0, 4),
                "end_ms": round((first_index + e) / fs * 1000.0, 4),
                "duration_ms": round(dur_ms, 4),
                "avg_ma": round(float(np.mean(vals)) * 1000.0, 4) if vals.size else None,
                "peak_ma": round(float(np.max(vals)) * 1000.0, 4) if vals.size else None,
                "charge_uc": round(q_c * 1e6, 4),
            }
            if vdd_v is not None:
                entry["energy_uj"] = round(q_c * vdd_v * 1e6, 4)
            bursts.append(entry)

    periods_ms = (
        [(merged_s[i + 1] - merged_s[i]) / fs * 1000.0 for i in range(len(merged_s) - 1)]
        if len(merged_s) >= 2
        else []
    )
    return {
        "auto_threshold": auto,
        "threshold_ma": round(thr_ma, 4),
        "count": len(merged_s),
        "truncated": len(merged_s) > max_items,
        "median_duration_ms": _round_opt(float(np.median(durations)), 4) if durations else None,
        "median_period_ms": _round_opt(float(np.median(periods_ms)), 4) if periods_ms else None,
        "bursts": bursts,
    }


def analyze_session(
    session_dir: str,
    *,
    start_ms: float | None = None,
    end_ms: float | None = None,
    time_ref: str = "absolute",
    buckets: int = 60,
    channels: list[int] | None = None,
    burst_threshold_ma: float | None = None,
) -> dict[str, Any]:
    """Produce a comprehensive, compact AI-ready debug summary of a PPK2 session."""
    ch_list = _parse_channels(channels)
    buckets = max(1, min(int(buckets), 500))
    reader = CaptureReader(session_dir)
    try:
        fs = float(reader.meta.get("sample_rate") or codec.SAMPLE_RATE)
        vdd_mv = reader.meta.get("vdd_mv")
        vdd_v = float(vdd_mv) / 1000.0 if vdd_mv is not None else None
        a, b = _ms_to_bounds(reader, start_ms, end_ms, time_ref=time_ref)
        n = b - a

        ev_counts = Counter(e.get("kind", "unknown") for e in reader.quality_events)
        hold_samples = sum(
            int(e.get("length", 0))
            for e in reader.quality_events
            if e.get("kind") == "placeholder_hold"
        )

        stats = reader.interval_stats(a, b)
        mean_a = stats["avg"]
        q_c = stats["q_c"]

        percentiles: dict[str, float | None] = {
            k: None for k in ("p5_ma", "p25_ma", "median_ma", "p75_ma", "p95_ma", "p99_ma")
        }
        percentiles_exact = True
        profile: list[dict[str, Any]] = []
        digital_summary: list[dict[str, Any]] = []
        logic_states: list[dict[str, Any]] = []
        bursts_info: dict[str, Any] = {"count": 0, "bursts": []}
        valid_d_count = 0

        if n > 0:
            if n <= _EXACT_PERCENTILE_LIMIT:
                win = reader.read_window(a, b)
                cur = win["current_A"]
                vi = win["valid_I"] & np.isfinite(cur)
                vd = win["valid_D"]
                logic = win["logic_u8"]
                valid_d_count = int(np.count_nonzero(vd))
                vals = cur[vi]
                if vals.size:
                    qs = np.percentile(vals * 1000.0, [5, 25, 50, 75, 95, 99])
                    for key, qv in zip(
                        ("p5_ma", "p25_ma", "median_ma", "p75_ma", "p95_ma", "p99_ma"),
                        qs.tolist(),
                    ):
                        percentiles[key] = round(qv, 4)
                    bursts_info = _detect_bursts(
                        cur,
                        vi,
                        a,
                        fs,
                        vdd_v,
                        burst_threshold_ma,
                        percentiles["p5_ma"] or 0.0,
                        percentiles["median_ma"] or 0.0,
                        percentiles["p95_ma"] or 0.0,
                        percentiles["p99_ma"] or 0.0,
                        float(stats["max"]) * 1000.0 if stats["max"] is not None else 0.0,
                    )
                profile = _build_profile(a, cur, vi, logic, vd, buckets, fs)
                digital_summary = _summarize_digital(cur, vi, logic, vd, ch_list, fs)
                logic_states = _summarize_logic_states(cur, vi, logic, vd, ch_list, fs)
            else:
                percentiles_exact = False
                stride = max(1, n // _EXACT_PERCENTILE_LIMIT)
                sampled_vals: list[np.ndarray] = []
                b_width = max(1, -(-n // buckets))
                for bi in range(buckets):
                    ba = a + bi * b_width
                    if ba >= b:
                        break
                    bb = min(ba + b_width, b)
                    w = reader.read_window(ba, bb)
                    c = w["current_A"]
                    v = w["valid_I"] & np.isfinite(c)
                    vals = c[v]
                    if vals.size:
                        sampled_vals.append(vals[::stride])
                    valid_d_count += int(np.count_nonzero(w["valid_D"]))
                    lb = la.logic_buckets(w["logic_u8"], w["valid_D"], 1)
                    profile.append({
                        "t_start_ms": round(ba / fs * 1000.0, 4),
                        "t_end_ms": round(bb / fs * 1000.0, 4),
                        "min_ma": round(float(vals.min()) * 1000.0, 4) if vals.size else None,
                        "avg_ma": round(float(vals.mean()) * 1000.0, 4) if vals.size else None,
                        "max_ma": round(float(vals.max()) * 1000.0, 4) if vals.size else None,
                        "logic_first": f"0x{int(lb['first'][0]):02X}",
                        "logic_last": f"0x{int(lb['last'][0]):02X}",
                        "logic_changed": f"0x{int(lb['changed'][0]):02X}",
                    })
                if sampled_vals:
                    all_s = np.concatenate(sampled_vals) * 1000.0
                    qs = np.percentile(all_s, [5, 25, 50, 75, 95, 99])
                    for key, qv in zip(
                        ("p5_ma", "p25_ma", "median_ma", "p75_ma", "p95_ma", "p99_ma"),
                        qs.tolist(),
                    ):
                        percentiles[key] = round(qv, 4)
                digital_summary = _summarize_digital_chunked(reader, a, b, ch_list, fs)
                logic_states = _summarize_logic_states_chunked(reader, a, b, ch_list, fs)
                bursts_info = {
                    "count": None,
                    "note": "Window exceeds 2M samples; zoom in with `window` or `analyze --start-ms/--end-ms` for exact burst extraction.",
                }

        trig_idx = reader.meta.get("trigger_index")
        current_block: dict[str, Any] = {
            "n_total": stats["n_total"],
            "n_valid": stats["n_valid"],
            "coverage_pct": round(stats["coverage"] * 100.0, 3),
            "min_ma": _round_opt(stats["min"] * 1000.0 if stats["min"] is not None else None),
            **percentiles,
            "mean_ma": _round_opt(mean_a * 1000.0 if mean_a is not None else None),
            "max_ma": _round_opt(stats["max"] * 1000.0 if stats["max"] is not None else None),
            "sparkline": _make_sparkline(profile),
            "percentiles_exact": percentiles_exact,
            "charge_mc": _round_opt(q_c * 1000.0 if q_c is not None else None, 6),
            "charge_uah": _round_opt(q_c / 3.6e-3 if q_c is not None else None, 6),
            "charge_mah": _round_opt(q_c / 3.6 if q_c is not None else None, 6),
            "voltage_source": reader.meta.get("voltage_source"),
            "estimated_power_mw": _round_opt(
                mean_a * vdd_v * 1000.0 if (mean_a is not None and vdd_v is not None) else None
            ),
            "estimated_energy_mj": _round_opt(
                q_c * vdd_v * 1000.0 if (q_c is not None and vdd_v is not None) else None, 6
            ),
            "estimated_energy_uwh": _round_opt(
                q_c * vdd_v / 3.6e-3 if (q_c is not None and vdd_v is not None) else None, 6
            ),
        }

        active_ch = [d["channel"] for d in digital_summary if d.get("active")]
        static_levels = {
            d["channel"]: d.get("initial_level")
            for d in digital_summary
            if not d.get("active")
        }
        digital_overview: dict[str, Any] = {
            "active_channels": active_ch,
            "static_levels": static_levels,
            "logic_states": logic_states,
        }
        if digital_summary and not active_ch:
            digital_overview["note"] = (
                "No digital edges observed; verify logic cable VCC (1.6-5.5 V) "
                "and GND if expecting GPIO activity."
            )

        end_reason = reader.meta.get("end_reason", "unknown")
        bad_events = (
            ev_counts.get("gap", 0)
            + ev_counts.get("repeat_or_ambiguous", 0)
            + ev_counts.get("invalid_run", 0)
        )
        return {
            "session": {
                "session_dir": os.path.abspath(session_dir),
                "device": reader.meta.get("device"),
                "start_time": reader.meta.get("start_time"),
                "mode": reader.meta.get("mode"),
                "vdd_mv": vdd_mv,
                "sample_rate_hz": int(fs),
                "capture": reader.meta.get("capture"),
                "trigger": reader.meta.get("trigger"),
                "trigger_index": trig_idx,
                "trigger_time_ms": round(trig_idx / fs * 1000.0, 4) if trig_idx is not None else None,
                "end_reason": end_reason,
                "logic_verified": bool(reader.meta.get("logic_verified", True)),
                "total_samples": reader.sample_count,
                "total_duration_ms": round(reader.sample_count / fs * 1000.0, 4),
                "window_start_ms": round(a / fs * 1000.0, 4),
                "window_end_ms": round(b / fs * 1000.0, 4),
                "window_duration_ms": round(n / fs * 1000.0, 4),
                "segments_count": len(reader.segments),
            },
            "quality": {
                "clean": bad_events == 0 and end_reason in ("completed", "stopped"),
                "valid_i_coverage_pct": round(stats["coverage"] * 100.0, 3),
                "valid_d_coverage_pct": round(valid_d_count / n * 100.0, 3) if n else 0.0,
                "event_counts": dict(ev_counts),
                "placeholder_hold_ms": round(hold_samples / fs * 1000.0, 3),
                "startup_trimmed_samples": int(reader.meta.get("startup_trimmed") or 0),
            },
            "current": current_block,
            "bursts": bursts_info,
            "digital_summary": digital_overview,
            "digital": digital_summary,
            "profile": profile,
        }
    finally:
        reader.close()


def _build_profile(
    first_index: int,
    cur: np.ndarray,
    vi: np.ndarray,
    logic: np.ndarray,
    vd: np.ndarray,
    buckets: int,
    fs: float,
) -> list[dict[str, Any]]:
    n = cur.size
    if n == 0:
        return []
    width = max(1, -(-n // buckets))
    starts = np.arange(0, n, width, dtype=np.int64)
    ends = np.minimum(starts + width, n)
    mm = la.current_minmax_buckets(cur, vi, buckets)
    lb = la.logic_buckets(logic, vd, buckets)
    out: list[dict[str, Any]] = []
    for i in range(len(starts)):
        s, e = int(starts[i]), int(ends[i])
        seg = cur[s:e]
        v = vi[s:e]
        avg_ma = round(float(np.mean(seg[v])) * 1000.0, 4) if np.any(v) else None
        lo_v = float(mm["min"][i]) * 1000.0
        hi_v = float(mm["max"][i]) * 1000.0
        out.append({
            "t_start_ms": round((first_index + s) / fs * 1000.0, 4),
            "t_end_ms": round((first_index + e) / fs * 1000.0, 4),
            "min_ma": round(lo_v, 4) if math.isfinite(lo_v) else None,
            "avg_ma": avg_ma,
            "max_ma": round(hi_v, 4) if math.isfinite(hi_v) else None,
            "logic_first": f"0x{int(lb['first'][i]):02X}",
            "logic_last": f"0x{int(lb['last'][i]):02X}",
            "logic_changed": f"0x{int(lb['changed'][i]):02X}",
        })
    return out


def _summarize_digital(
    cur: np.ndarray,
    vi: np.ndarray,
    logic: np.ndarray,
    vd: np.ndarray,
    channels: list[int],
    fs: float,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    n = logic.size
    if n == 0:
        return out
    for ch in channels:
        levels = ((logic >> ch) & 1).astype(bool)
        pm = la.pulse_measurements(levels, fs=fs)
        lc = la.level_charge_stats(cur, vi & vd, levels, 0, n, fs=fs)
        hi_n = int(np.count_nonzero(vi & vd & levels))
        lo_n = int(np.count_nonzero(vi & vd & ~levels))
        hi_mean_ma = (
            round(float(np.mean(cur[vi & vd & levels])) * 1000.0, 4) if hi_n else None
        )
        lo_mean_ma = (
            round(float(np.mean(cur[vi & vd & ~levels])) * 1000.0, 4) if lo_n else None
        )
        entry: dict[str, Any] = {
            "channel": f"D{ch}",
            "active": pm["edge_count"] > 0,
            "initial_level": int(levels[0]),
            "final_level": int(levels[-1]),
            "high_fraction": _round_opt(pm["high_fraction"], 4),
            "edge_count": pm["edge_count"],
            "avg_current_when_high_ma": hi_mean_ma,
            "avg_current_when_low_ma": lo_mean_ma,
            "charge_when_high_mc": _round_opt(
                lc["high"]["q_c"] * 1000.0 if lc["high"]["q_c"] is not None else None, 6
            ),
            "charge_when_low_mc": _round_opt(
                lc["low"]["q_c"] * 1000.0 if lc["low"]["q_c"] is not None else None, 6
            ),
        }
        if pm["edge_count"] > 0:
            entry["frequency_hz"] = _round_opt(pm["frequency_hz"], 3)
            entry["duty"] = _round_opt(pm["duty"], 4)
            hw = pm["high_widths_s"]
            lw = pm["low_widths_s"]
            if hw:
                entry["high_width_ms"] = {
                    "count": len(hw),
                    "min": round(min(hw) * 1000.0, 4),
                    "median": round(float(np.median(hw)) * 1000.0, 4),
                    "max": round(max(hw) * 1000.0, 4),
                }
            if lw:
                entry["low_width_ms"] = {
                    "count": len(lw),
                    "min": round(min(lw) * 1000.0, 4),
                    "median": round(float(np.median(lw)) * 1000.0, 4),
                    "max": round(max(lw) * 1000.0, 4),
                }
        out.append(entry)
    return out


def _summarize_digital_chunked(
    reader: CaptureReader,
    a: int,
    b: int,
    channels: list[int],
    fs: float,
) -> list[dict[str, Any]]:
    n = b - a
    high_cnt = {ch: 0 for ch in channels}
    edge_cnt = {ch: 0 for ch in channels}
    hi_sum = {ch: 0.0 for ch in channels}
    hi_n = {ch: 0 for ch in channels}
    lo_sum = {ch: 0.0 for ch in channels}
    lo_n = {ch: 0 for ch in channels}
    init_lvl: dict[int, int] = {}
    final_lvl: dict[int, int] = {}
    prev_logic: int | None = None
    for start in range(a, b, _ANALYSIS_CHUNK):
        end = min(start + _ANALYSIS_CHUNK, b)
        w = reader.read_window(start, end)
        lg = w["logic_u8"]
        cur = w["current_A"]
        v = w["valid_I"] & w["valid_D"] & np.isfinite(cur)
        for ch in channels:
            lv = ((lg >> ch) & 1).astype(bool)
            if ch not in init_lvl and lv.size:
                init_lvl[ch] = int(lv[0])
            if lv.size:
                final_lvl[ch] = int(lv[-1])
            high_cnt[ch] += int(np.count_nonzero(lv))
            pb = None if prev_logic is None else (prev_logic >> ch) & 1
            edge_cnt[ch] += int(la.bit_edges(lg, ch, "either", prev_state=pb).size)
            m_hi = v & lv
            m_lo = v & ~lv
            if np.any(m_hi):
                hi_sum[ch] += float(np.sum(cur[m_hi], dtype=np.float64))
                hi_n[ch] += int(np.count_nonzero(m_hi))
            if np.any(m_lo):
                lo_sum[ch] += float(np.sum(cur[m_lo], dtype=np.float64))
                lo_n[ch] += int(np.count_nonzero(m_lo))
        if lg.size:
            prev_logic = int(lg[-1])
    out: list[dict[str, Any]] = []
    for ch in channels:
        out.append({
            "channel": f"D{ch}",
            "active": edge_cnt[ch] > 0,
            "initial_level": init_lvl.get(ch),
            "final_level": final_lvl.get(ch),
            "high_fraction": round(high_cnt[ch] / n, 4) if n else None,
            "edge_count": edge_cnt[ch],
            "avg_current_when_high_ma": round(hi_sum[ch] / hi_n[ch] * 1000.0, 4) if hi_n[ch] else None,
            "avg_current_when_low_ma": round(lo_sum[ch] / lo_n[ch] * 1000.0, 4) if lo_n[ch] else None,
            "charge_when_high_mc": round(hi_sum[ch] / fs * 1000.0, 6) if hi_n[ch] else None,
            "charge_when_low_mc": round(lo_sum[ch] / fs * 1000.0, 6) if lo_n[ch] else None,
        })
    return out


def query_window(
    session_dir: str,
    start_ms: float,
    end_ms: float,
    *,
    time_ref: str = "absolute",
    buckets: int = 80,
    channels: list[int] | None = None,
    raw_samples: bool = False,
    max_raw: int = 300,
) -> dict[str, Any]:
    """Zoom into [start_ms, end_ms) at full 10 us resolution."""
    if end_ms <= start_ms:
        raise ValueError("end_ms must be > start_ms")
    ch_list = _parse_channels(channels)
    buckets = max(1, min(int(buckets), 500))
    reader = CaptureReader(session_dir)
    try:
        fs = float(reader.meta.get("sample_rate") or codec.SAMPLE_RATE)
        vdd_mv = reader.meta.get("vdd_mv")
        vdd_v = float(vdd_mv) / 1000.0 if vdd_mv is not None else None
        a, b = _ms_to_bounds(reader, start_ms, end_ms, time_ref=time_ref)
        stats = reader.interval_stats(a, b)
        win = reader.read_window(a, b)
        cur = win["current_A"]
        vi = win["valid_I"] & np.isfinite(cur)
        vd = win["valid_D"]
        logic = win["logic_u8"]
        n = b - a

        prev_logic: int | None = None
        if a > reader._start:
            left = reader.read_window(a - 1, a)
            if left["logic_u8"].size:
                prev_logic = int(left["logic_u8"][0])

        edges: list[dict[str, Any]] = []
        for ch in ch_list:
            pb = None if prev_logic is None else (prev_logic >> ch) & 1
            idxs = la.bit_edges(logic, ch, "either", prev_state=pb)
            for k in idxs.tolist()[:100]:
                edges.append({
                    "sample_index": a + k,
                    "time_ms": round((a + k) / fs * 1000.0, 4),
                    "channel": f"D{ch}",
                    "edge": "rising" if ((int(logic[k]) >> ch) & 1) else "falling",
                    "current_ma": _round_opt(
                        float(cur[k]) * 1000.0 if vi[k] else None, 4
                    ),
                })
        edges.sort(key=lambda r: (r["sample_index"], r["channel"]))

        result: dict[str, Any] = {
            "session_dir": os.path.abspath(session_dir),
            "time_ref": time_ref,
            "window": {
                "start_index": a,
                "end_index": b,
                "start_ms": round(a / fs * 1000.0, 4),
                "end_ms": round(b / fs * 1000.0, 4),
                "duration_ms": round(n / fs * 1000.0, 4),
                "sample_count": n,
            },
            "current": {
                "min_ma": _round_opt(stats["min"] * 1000.0 if stats["min"] is not None else None),
                "mean_ma": _round_opt(stats["avg"] * 1000.0 if stats["avg"] is not None else None),
                "max_ma": _round_opt(stats["max"] * 1000.0 if stats["max"] is not None else None),
                "charge_uc": _round_opt(stats["q_c"] * 1e6 if stats["q_c"] is not None else None),
                "energy_uj": _round_opt(
                    stats["q_c"] * vdd_v * 1e6
                    if (stats["q_c"] is not None and vdd_v is not None)
                    else None
                ),
                "coverage_pct": round(stats["coverage"] * 100.0, 3),
            },
            "digital": _summarize_digital(cur, vi, logic, vd, ch_list, fs),
            "edges": edges[:100],
            "edges_truncated": len(edges) > 100,
            "profile": _build_profile(a, cur, vi, logic, vd, buckets, fs),
        }
        if n == 0 and reader.sample_count > 0:
            s_lo = round(reader._start / fs * 1000.0, 4)
            s_hi = round(reader._end / fs * 1000.0, 4)
            trig = reader.meta.get("trigger_index")
            trig_hint = (
                f", trigger at {round(trig / fs * 1000.0, 4)} ms"
                if trig is not None
                else ""
            )
            result["warning"] = (
                f"Requested window [{start_ms}, {end_ms}] ms ({time_ref}) is outside "
                f"session range [{s_lo}, {s_hi}] ms{trig_hint}; use --time-ref session/trigger "
                f"or absolute range [{s_lo}, {s_hi}]."
            )

        if raw_samples:
            step = max(1, -(-n // max(1, int(max_raw)))) if n > max_raw else 1
            raw_u32 = win["raw_u32"]
            ph = ((raw_u32 & 0x3FFF) == 0) & win["valid_I"]
            samples_out: list[dict[str, Any]] = []
            for k in range(0, n, step):
                lg = int(logic[k])
                if not win["valid_I"][k]:
                    q = "invalid"
                elif ph[k]:
                    q = "hold"
                else:
                    q = "ok"
                samples_out.append({
                    "idx": a + k,
                    "t_ms": round((a + k) / fs * 1000.0, 4),
                    "i_ma": _round_opt(float(cur[k]) * 1000.0 if vi[k] else None, 4),
                    "logic": f"0x{lg:02X}",
                    "bits": {f"D{c}": (lg >> c) & 1 for c in ch_list},
                    "q": q,
                })
            result["raw_samples"] = samples_out
            result["raw_stride"] = step
        return result
    finally:
        reader.close()


def query_edges(
    session_dir: str,
    *,
    channels: list[int] | None = None,
    start_ms: float | None = None,
    end_ms: float | None = None,
    time_ref: str = "absolute",
    direction: str = "either",
    limit: int = 200,
    from_ch: int | None = None,
    from_edge: str = "rising",
    to_ch: int | None = None,
    to_edge: str = "rising",
) -> dict[str, Any]:
    """Extract digital edge events and optional inter-channel propagation delays."""
    if direction not in ("rising", "falling", "either"):
        raise ValueError(f"Invalid direction: {direction}")
    ch_list = _parse_channels(channels)
    if from_ch is not None and not 0 <= from_ch <= 7:
        raise ValueError(f"Invalid from_ch: {from_ch}")
    if to_ch is not None and not 0 <= to_ch <= 7:
        raise ValueError(f"Invalid to_ch: {to_ch}")

    reader = CaptureReader(session_dir)
    try:
        fs = float(reader.meta.get("sample_rate") or codec.SAMPLE_RATE)
        a, b = _ms_to_bounds(reader, start_ms, end_ms, time_ref=time_ref)
        events: list[dict[str, Any]] = []
        total_edges = 0

        need_delay = from_ch is not None and to_ch is not None
        src_by_seg: dict[int, list[int]] = {}
        dst_by_seg: dict[int, list[int]] = {}
        scan_channels = set(ch_list)
        if from_ch is not None:
            scan_channels.add(from_ch)
        if to_ch is not None:
            scan_channels.add(to_ch)

        prev_logic: int | None = None
        prev_seg: int | None = None
        if a > reader._start:
            left = reader.read_window(a - 1, a)
            if left["logic_u8"].size:
                prev_logic = int(left["logic_u8"][0])
                prev_seg = int(left["segment_ids"][0])

        for start in range(a, b, _ANALYSIS_CHUNK):
            end = min(start + _ANALYSIS_CHUNK, b)
            win = reader.read_window(start, end)
            logic = win["logic_u8"]
            seg = win["segment_ids"]
            cur = win["current_A"]
            vi = win["valid_I"]
            vd = win["valid_D"]
            ph = ((win["raw_u32"] & 0x3FFF) == 0) & vi
            n = end - start
            same = np.empty(n, dtype=bool)
            same[0] = prev_seg is not None and int(seg[0]) == prev_seg
            same[1:] = seg[1:] == seg[:-1]

            chunk_rows: list[tuple[int, int, dict[str, Any]]] = []
            for ch in sorted(scan_channels):
                pb = None if prev_logic is None else (prev_logic >> ch) & 1
                idxs = la.bit_edges(logic, ch, "either", prev_state=pb)
                idxs = idxs[same[idxs] & vd[idxs]]
                for k in idxs.tolist():
                    edge_name = "rising" if ((int(logic[k]) >> ch) & 1) else "falling"
                    abs_idx = start + k
                    seg_id = int(seg[k])
                    if need_delay:
                        if ch == from_ch and (from_edge == "either" or edge_name == from_edge):
                            src_by_seg.setdefault(seg_id, []).append(abs_idx)
                        if ch == to_ch and (to_edge == "either" or edge_name == to_edge):
                            dst_by_seg.setdefault(seg_id, []).append(abs_idx)
                    if ch in ch_list and (direction == "either" or edge_name == direction):
                        total_edges += 1
                        if len(events) + len(chunk_rows) < limit:
                            q = "invalid" if not vi[k] else ("hold" if ph[k] else "ok")
                            chunk_rows.append((
                                abs_idx,
                                ch,
                                {
                                    "segment": seg_id,
                                    "sample_index": abs_idx,
                                    "time_ms": round(abs_idx / fs * 1000.0, 4),
                                    "channel": f"D{ch}",
                                    "edge": edge_name,
                                    "current_ma": _round_opt(
                                        float(cur[k]) * 1000.0
                                        if (vi[k] and math.isfinite(float(cur[k])))
                                        else None,
                                        4,
                                    ),
                                    "quality": q,
                                },
                            ))
            chunk_rows.sort(key=lambda r: (r[0], r[1]))
            for _i, _c, row in chunk_rows:
                if len(events) < limit:
                    events.append(row)
            if n:
                prev_logic = int(logic[-1])
                prev_seg = int(seg[-1])

        out: dict[str, Any] = {
            "session_dir": os.path.abspath(session_dir),
            "window_ms": [round(a / fs * 1000.0, 4), round(b / fs * 1000.0, 4)],
            "total_edges": total_edges,
            "truncated": total_edges > len(events),
            "edges": events,
        }

        if need_delay:
            delays_ms: list[float] = []
            pairs: list[dict[str, Any]] = []
            for seg_id, src_list in sorted(src_by_seg.items()):
                dst_arr = np.asarray(dst_by_seg.get(seg_id, []), dtype=np.int64)
                for s_idx in src_list:
                    d_samp = la.edge_delay_samples(s_idx, dst_arr)
                    if d_samp is not None:
                        d_ms = d_samp / fs * 1000.0
                        delays_ms.append(d_ms)
                        if len(pairs) < 50:
                            pairs.append({
                                "segment": seg_id,
                                "from_ms": round(s_idx / fs * 1000.0, 4),
                                "to_ms": round((s_idx + d_samp) / fs * 1000.0, 4),
                                "delay_ms": round(d_ms, 4),
                                "delay_samples": d_samp,
                            })
            out["delay"] = {
                "from": f"D{from_ch}:{from_edge}",
                "to": f"D{to_ch}:{to_edge}",
                "matched_count": len(delays_ms),
                "min_ms": round(min(delays_ms), 4) if delays_ms else None,
                "median_ms": round(float(np.median(delays_ms)), 4) if delays_ms else None,
                "max_ms": round(max(delays_ms), 4) if delays_ms else None,
                "pairs": pairs,
            }
        return out
    finally:
        reader.close()


def correlate_channel(
    session_dir: str,
    channel: int,
    *,
    level: int = 1,
    start_ms: float | None = None,
    end_ms: float | None = None,
    time_ref: str = "absolute",
    limit: int = 50,
) -> dict[str, Any]:
    """Correlate current, charge, and energy with each pulse of D<channel>==level."""
    if not 0 <= int(channel) <= 7:
        raise ValueError(f"Channel must be 0..7: {channel}")
    if level not in (0, 1):
        raise ValueError("level must be 0 or 1")

    reader = CaptureReader(session_dir)
    try:
        fs = float(reader.meta.get("sample_rate") or codec.SAMPLE_RATE)
        vdd_mv = reader.meta.get("vdd_mv")
        vdd_v = float(vdd_mv) / 1000.0 if vdd_mv is not None else None
        a, b = _ms_to_bounds(reader, start_ms, end_ms, time_ref=time_ref)
        win = reader.read_window(a, b)
        cur = win["current_A"]
        vi = win["valid_I"] & np.isfinite(cur)
        vd = win["valid_D"]
        logic = win["logic_u8"]
        n = b - a
        if n == 0:
            return {"session_dir": os.path.abspath(session_dir), "channel": f"D{channel}", "pulses": []}

        bits = ((logic >> channel) & 1) == level
        target = bits & vd
        dz = np.diff(np.concatenate(([0], target.view(np.int8), [0])))
        starts = np.flatnonzero(dz == 1)
        ends = np.flatnonzero(dz == -1)

        pulses: list[dict[str, Any]] = []
        complete_charges_uc: list[float] = []
        complete_durs_ms: list[float] = []
        for s, e in zip(starts.tolist(), ends.tolist()):
            partial = s == 0 or e == n
            dur_ms = (e - s) / fs * 1000.0
            seg = cur[s:e]
            v = vi[s:e]
            vals = seg[v]
            q_c = float(np.sum(vals, dtype=np.float64)) / fs if vals.size else None
            if not partial and q_c is not None:
                complete_charges_uc.append(q_c * 1e6)
                complete_durs_ms.append(dur_ms)
            if len(pulses) < limit:
                p_info: dict[str, Any] = {
                    "start_ms": round((a + s) / fs * 1000.0, 4),
                    "end_ms": round((a + e) / fs * 1000.0, 4),
                    "duration_ms": round(dur_ms, 4),
                    "partial": partial,
                    "coverage_pct": round(int(np.count_nonzero(v)) / (e - s) * 100.0, 2),
                    "min_ma": round(float(vals.min()) * 1000.0, 4) if vals.size else None,
                    "avg_ma": round(float(vals.mean()) * 1000.0, 4) if vals.size else None,
                    "peak_ma": round(float(vals.max()) * 1000.0, 4) if vals.size else None,
                    "charge_uc": round(q_c * 1e6, 4) if q_c is not None else None,
                }
                if vdd_v is not None and q_c is not None:
                    p_info["energy_uj"] = round(q_c * vdd_v * 1e6, 4)
                pulses.append(p_info)

        active_vals = cur[vi & vd & bits]
        idle_vals = cur[vi & vd & ~bits]
        return {
            "session_dir": os.path.abspath(session_dir),
            "channel": f"D{channel}",
            "target_level": level,
            "window_ms": [round(a / fs * 1000.0, 4), round(b / fs * 1000.0, 4)],
            "summary": {
                "pulse_count": int(len(starts)),
                "complete_pulse_count": len(complete_durs_ms),
                "mean_current_target_ma": round(float(active_vals.mean()) * 1000.0, 4) if active_vals.size else None,
                "mean_current_other_ma": round(float(idle_vals.mean()) * 1000.0, 4) if idle_vals.size else None,
                "median_pulse_duration_ms": round(float(np.median(complete_durs_ms)), 4) if complete_durs_ms else None,
                "mean_pulse_charge_uc": round(float(np.mean(complete_charges_uc)), 4) if complete_charges_uc else None,
                "total_complete_charge_uc": round(float(np.sum(complete_charges_uc)), 4) if complete_charges_uc else None,
            },
            "truncated": len(starts) > len(pulses),
            "pulses": pulses,
        }
    finally:
        reader.close()


def export_session(
    session_dir: str,
    fmt: str,
    out_path: str | None = None,
    *,
    start_ms: float | None = None,
    end_ms: float | None = None,
    time_ref: str = "absolute",
    channels: list[int] | None = None,
) -> dict[str, Any]:
    """Export a PPK2 session to Samples CSV, Edges CSV, or VCD."""
    fmt = fmt.strip().lower()
    if fmt not in ("samples-csv", "edges-csv", "vcd"):
        raise ValueError(f"Unsupported export format: {fmt}")
    ch_list = _parse_channels(channels)
    reader = CaptureReader(session_dir)
    try:
        a, b = _ms_to_bounds(reader, start_ms, end_ms, time_ref=time_ref)
        if out_path is None:
            default_names = {
                "samples-csv": "samples.csv",
                "edges-csv": "edges.csv",
                "vcd": "logic.vcd",
            }
            out_path = os.path.join(os.path.abspath(session_dir), default_names[fmt])
        else:
            out_path = os.path.abspath(out_path)
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, exist_ok=True)

        files: list[str]
        if fmt == "samples-csv":
            export_samples_csv(reader, out_path, a=a, b=b)
            files = [out_path]
        elif fmt == "edges-csv":
            export_edges_csv(reader, out_path, ch_list, a=a, b=b)
            files = [out_path]
        else:
            files = export_vcd(reader, out_path, ch_list, a=a, b=b)

        return {
            "session_dir": os.path.abspath(session_dir),
            "format": fmt,
            "range_samples": [a, b],
            "files": files,
        }
    finally:
        reader.close()


def _diff_metric(base: float | None, target: float | None, digits: int = 4) -> dict[str, Any]:
    if base is None or target is None:
        return {"baseline": base, "target": target, "delta": None, "delta_pct": None}
    delta = target - base
    pct = (delta / base * 100.0) if abs(base) > 1e-12 else None
    return {
        "baseline": round(base, digits),
        "target": round(target, digits),
        "delta": round(delta, digits),
        "delta_pct": round(pct, 2) if pct is not None else None,
    }


def compare_sessions(
    baseline_dir: str,
    target_dir: str,
    *,
    channels: list[int] | None = None,
    burst_threshold_ma: float | None = None,
) -> dict[str, Any]:
    """Compare two PPK2 sessions (A/B regression diff for current, bursts, and Digital IO)."""
    base = analyze_session(
        baseline_dir, buckets=20, channels=channels, burst_threshold_ma=burst_threshold_ma
    )
    targ = analyze_session(
        target_dir, buckets=20, channels=channels, burst_threshold_ma=burst_threshold_ma
    )
    bc, tc = base["current"], targ["current"]
    bb, tb = base["bursts"], targ["bursts"]

    current_diff = {
        k: _diff_metric(bc.get(k), tc.get(k))
        for k in ("p5_ma", "median_ma", "mean_ma", "p95_ma", "max_ma", "estimated_power_mw")
    }
    burst_diff = {
        "count": _diff_metric(
            float(bb["count"]) if bb.get("count") is not None else None,
            float(tb["count"]) if tb.get("count") is not None else None,
            digits=1,
        ),
        "median_duration_ms": _diff_metric(
            bb.get("median_duration_ms"), tb.get("median_duration_ms")
        ),
        "median_period_ms": _diff_metric(
            bb.get("median_period_ms"), tb.get("median_period_ms")
        ),
    }

    bd_map = {d["channel"]: d for d in base["digital"]}
    td_map = {d["channel"]: d for d in targ["digital"]}
    digital_diff: list[dict[str, Any]] = []
    for ch in bd_map:
        d1, d2 = bd_map[ch], td_map.get(ch, {})
        if d1.get("active") or d2.get("active") or d1.get("initial_level") != d2.get("initial_level"):
            digital_diff.append({
                "channel": ch,
                "edge_count": _diff_metric(
                    float(d1.get("edge_count", 0)), float(d2.get("edge_count", 0)), digits=1
                ),
                "high_fraction": _diff_metric(d1.get("high_fraction"), d2.get("high_fraction")),
                "avg_current_when_high_ma": _diff_metric(
                    d1.get("avg_current_when_high_ma"), d2.get("avg_current_when_high_ma")
                ),
                "avg_current_when_low_ma": _diff_metric(
                    d1.get("avg_current_when_low_ma"), d2.get("avg_current_when_low_ma")
                ),
            })

    warnings: list[str] = []
    if base["session"]["mode"] != targ["session"]["mode"]:
        warnings.append(
            f"Mode differs: baseline={base['session']['mode']} vs target={targ['session']['mode']}"
        )
    if base["session"]["vdd_mv"] != targ["session"]["vdd_mv"]:
        warnings.append(
            f"VDD differs: baseline={base['session']['vdd_mv']} mV vs target={targ['session']['vdd_mv']} mV"
        )
    if not base["quality"]["clean"] or not targ["quality"]["clean"]:
        warnings.append("One or both sessions are not quality.clean; inspect quality details.")

    return {
        "baseline": {
            "session_dir": base["session"]["session_dir"],
            "mode": base["session"]["mode"],
            "vdd_mv": base["session"]["vdd_mv"],
            "duration_ms": base["session"]["total_duration_ms"],
            "clean": base["quality"]["clean"],
            "sparkline": bc.get("sparkline", ""),
        },
        "target": {
            "session_dir": targ["session"]["session_dir"],
            "mode": targ["session"]["mode"],
            "vdd_mv": targ["session"]["vdd_mv"],
            "duration_ms": targ["session"]["total_duration_ms"],
            "clean": targ["quality"]["clean"],
            "sparkline": tc.get("sparkline", ""),
        },
        "warnings": warnings,
        "current_diff": current_diff,
        "burst_diff": burst_diff,
        "digital_diff": digital_diff,
    }
