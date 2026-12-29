# -*- coding: utf-8 -*-
"""Pure-NumPy PPK2 logic analysis: edges, triggers, pulses, charge, and bucketing."""

from __future__ import annotations

from typing import Any

import numpy as np

from .codec import SAMPLE_RATE

_DIRECTIONS = ("rising", "falling", "either")


def _bit_levels(logic: np.ndarray, bit: int) -> np.ndarray:
    if not 0 <= bit <= 7:
        raise ValueError(f"bit must be 0..7: {bit}")
    arr = np.asarray(logic, dtype=np.uint8)
    return ((arr >> bit) & 1).astype(bool)


def bit_edges(
    logic: np.ndarray,
    bit: int,
    direction: str = "either",
    prev_state: int | None = None,
) -> np.ndarray:
    """Return sample indices where `bit` transitions; index 0 fires only with prev_state."""
    if direction not in _DIRECTIONS:
        raise ValueError(f"Invalid direction: {direction}")
    now = _bit_levels(logic, bit)
    if now.size == 0:
        return np.empty(0, dtype=np.int64)
    prev = np.empty_like(now)
    prev[0] = now[0] if prev_state is None else bool(prev_state)
    prev[1:] = now[:-1]
    changed = now != prev
    if direction == "rising":
        mask = changed & now
    elif direction == "falling":
        mask = changed & prev
    else:
        mask = changed
    return np.flatnonzero(mask).astype(np.int64)


def trigger_index(
    logic: np.ndarray,
    bit: int,
    direction: str,
    prev_state: int | None = None,
) -> int | None:
    """First matching edge index, or None."""
    edges = bit_edges(logic, bit, direction, prev_state)
    return int(edges[0]) if edges.size else None


def pulse_measurements(levels: np.ndarray, fs: float = SAMPLE_RATE) -> dict[str, Any]:
    """Measure complete and partial pulse widths, period, frequency, and duty cycle."""
    lv = np.asarray(levels) != 0
    n = lv.size
    result: dict[str, Any] = {
        "high_widths_s": [],
        "low_widths_s": [],
        "partial_high_s": [],
        "partial_low_s": [],
        "periods_s": [],
        "frequency_hz": None,
        "duty": None,
        "edge_count": 0,
        "high_fraction": None,
    }
    if n == 0:
        return result
    bounds: np.ndarray = np.flatnonzero(lv[1:] != lv[:-1]) + 1
    starts = np.concatenate((np.array([0], dtype=np.int64), bounds))
    ends = np.concatenate((bounds, np.array([n], dtype=np.int64)))
    vals = lv[starts]
    widths = (ends - starts) / fs
    interior = (starts > 0) & (ends < n)
    result["high_widths_s"] = widths[vals & interior].tolist()
    result["low_widths_s"] = widths[~vals & interior].tolist()
    result["partial_high_s"] = widths[vals & ~interior].tolist()
    result["partial_low_s"] = widths[~vals & ~interior].tolist()
    rises = starts[vals & (starts > 0)]
    if rises.size >= 2:
        periods = np.diff(rises) / fs
        result["periods_s"] = periods.tolist()
        result["frequency_hz"] = float(1.0 / np.median(periods))
        a, b = int(rises[0]), int(rises[-1])
        result["duty"] = float(np.count_nonzero(lv[a:b]) / (b - a))
    result["edge_count"] = int(bounds.size)
    result["high_fraction"] = float(np.count_nonzero(lv) / n)
    return result


def edge_delay_samples(src_index: int, dst_edges: np.ndarray) -> int | None:
    """Samples from src_index to first dst_edge >= src_index, or None."""
    dst = np.asarray(dst_edges, dtype=np.int64)
    ok = dst[dst >= src_index]
    return int(ok[0] - src_index) if ok.size else None


def charge_stats(
    current_A: np.ndarray,
    valid: np.ndarray,
    a: int,
    b: int,
    fs: float = SAMPLE_RATE,
) -> dict[str, Any]:
    """Integrate valid finite current samples in [a, b)."""
    if b <= a:
        return {
            "q_c": None,
            "i_avg_a": None,
            "mah": None,
            "coverage": 0.0,
            "n_valid": 0,
            "n_total": 0,
        }
    cur = np.asarray(current_A, dtype=np.float64)[a:b]
    v = np.asarray(valid, dtype=bool)[a:b]
    mask = v & np.isfinite(cur)
    n_valid = int(np.count_nonzero(mask))
    n_total = int(b - a)
    coverage = n_valid / (b - a)
    if n_valid == 0:
        return {
            "q_c": None,
            "i_avg_a": None,
            "mah": None,
            "coverage": coverage,
            "n_valid": 0,
            "n_total": n_total,
        }
    q = float(np.sum(cur[mask], dtype=np.float64)) / fs
    return {
        "q_c": q,
        "i_avg_a": q / ((b - a) / fs),
        "mah": q / 3.6,
        "coverage": coverage,
        "n_valid": n_valid,
        "n_total": n_total,
    }


def level_charge_stats(
    current_A: np.ndarray,
    valid: np.ndarray,
    levels: np.ndarray,
    a: int,
    b: int,
    fs: float = SAMPLE_RATE,
) -> dict[str, Any]:
    """Integrate charge split by digital level 1 vs 0."""
    v = np.asarray(valid, dtype=bool)
    hi = np.asarray(levels) != 0
    return {
        "high": charge_stats(current_A, v & hi, a, b, fs),
        "low": charge_stats(current_A, v & ~hi, a, b, fs),
        "total": charge_stats(current_A, v, a, b, fs),
    }


def _bucket_layout(n: int, n_buckets: int) -> tuple[np.ndarray, int]:
    if n_buckets < 1:
        raise ValueError(f"n_buckets must be >= 1: {n_buckets}")
    width = max(1, -(-n // n_buckets))
    return np.arange(0, n, width), width


def logic_buckets(
    logic: np.ndarray,
    valid: np.ndarray,
    n_buckets: int,
    prev_state: int | None = None,
) -> dict[str, np.ndarray]:
    """Bitwise logic bucket summaries preserving single-sample glitches."""
    arr = np.asarray(logic, dtype=np.uint8)
    v = np.asarray(valid, dtype=bool)
    if n_buckets < 1:
        raise ValueError(f"n_buckets must be >= 1: {n_buckets}")
    n = arr.size
    if n == 0:
        empty: dict[str, np.ndarray] = {
            k: np.empty(0, dtype=np.uint8)
            for k in ("first", "last", "and_", "or_", "changed")
        }
        empty["all_valid"] = np.empty(0, dtype=bool)
        return empty
    starts, width = _bucket_layout(n, n_buckets)
    ends = np.minimum(starts + width, n)
    dx = np.empty(n, dtype=np.uint8)
    dx[1:] = arr[1:] ^ arr[:-1]
    left0 = arr[0] if prev_state is None else np.uint8(prev_state)
    dx[0] = arr[0] ^ left0
    return {
        "first": arr[starts],
        "last": arr[ends - 1],
        "and_": np.bitwise_and.reduceat(arr, starts),
        "or_": np.bitwise_or.reduceat(arr, starts),
        "changed": np.bitwise_or.reduceat(dx, starts),
        "all_valid": np.logical_and.reduceat(v, starts),
    }


def current_minmax_buckets(
    current_A: np.ndarray, valid: np.ndarray, n_buckets: int
) -> dict[str, np.ndarray]:
    """Min/max envelope bucketing ignoring NaN/invalid samples."""
    cur = np.asarray(current_A, dtype=np.float64)
    v = np.asarray(valid, dtype=bool)
    if n_buckets < 1:
        raise ValueError(f"n_buckets must be >= 1: {n_buckets}")
    n = cur.size
    if n == 0:
        return {
            "min": np.empty(0, dtype=np.float64),
            "max": np.empty(0, dtype=np.float64),
        }
    starts, _width = _bucket_layout(n, n_buckets)
    vals = np.where(v & np.isfinite(cur), cur, np.nan)
    return {
        "min": np.fmin.reduceat(vals, starts),
        "max": np.fmax.reduceat(vals, starts),
    }
