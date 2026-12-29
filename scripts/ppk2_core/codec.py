# -*- coding: utf-8 -*-
"""PPK2 binary stream codec: incremental framing, bit unpacking, calibration, and conversion.

Pure NumPy. Each 4-byte little-endian unsigned word packs:
- bits 0..13 : ADC reading (scaled x4)
- bits 14..16: range code (0..4 valid)
- bit 17     : reserved
- bits 18..23: modulo-64 sample counter
- bits 24..31: 8-channel digital logic bitmap (D0..D7)
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 100_000
ADC_MULT = 1.8 / 163840
CONVERTER_VERSION = 1

_ALPHA = 0.18
_ALPHA4 = 0.06
_SPIKE_SAMPLES = 3
_CAL_PREFIXES = ("R", "GS", "GI", "O", "S", "I", "UG")

# Minimum consecutive counter-valid samples required to trust a run
MIN_TRUSTED_RUN = 32


class CalibrationError(ValueError):
    """Invalid PPK2 metadata or calibration parameters."""


@dataclass
class Calibration:
    """Five-range PPK2 calibration coefficients plus original metadata text."""

    r: np.ndarray
    gs: np.ndarray
    gi: np.ndarray
    o: np.ndarray
    s: np.ndarray
    i: np.ndarray
    ug: np.ndarray
    hw: str
    ia: str
    calibrated: bool
    raw_text: str


def parse_metadata(text: str) -> Calibration:
    """Parse key-value metadata terminated by END; rejects incomplete or invalid values."""
    values: dict[str, str] = {}
    ended = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "END":
            ended = True
            break
        key, sep, val = stripped.partition(":")
        if sep:
            values[key.strip()] = val.strip()
    if not ended:
        raise CalibrationError("Metadata missing END marker")

    arrays: dict[str, np.ndarray] = {}
    for prefix in _CAL_PREFIXES:
        arr: np.ndarray = np.empty(5, dtype=np.float64)
        for k in range(5):
            key = f"{prefix}{k}"
            if key not in values:
                raise CalibrationError(f"Calibration missing {key}")
            try:
                v = float(values[key])
            except ValueError as exc:
                raise CalibrationError(f"Invalid numeric value for {key}: {values[key]!r}") from exc
            if not math.isfinite(v):
                raise CalibrationError(f"{key} must be finite: {values[key]!r}")
            if prefix == "R" and v <= 0:
                raise CalibrationError(f"{key} resistance must be positive: {v}")
            arr[k] = v
        arrays[prefix] = arr

    calibrated = values.get("Calibrated", "").lower() in ("1", "true")
    return Calibration(
        r=arrays["R"],
        gs=arrays["GS"],
        gi=arrays["GI"],
        o=arrays["O"],
        s=arrays["S"],
        i=arrays["I"],
        ug=arrays["UG"],
        hw=values.get("HW", ""),
        ia=values.get("IA", ""),
        calibrated=calibrated,
        raw_text=text,
    )


@dataclass
class CaptureBlock:
    """Aligned block of decoded samples starting at absolute index `first_index`."""

    segment_id: int
    first_index: int
    raw_u32: np.ndarray
    current_A: np.ndarray
    logic_u8: np.ndarray
    valid_I: np.ndarray
    valid_D: np.ndarray


class FrameDecoder:
    """Incremental 4-byte little-endian word framer preserving 0..3 remainder bytes."""

    def __init__(self) -> None:
        self._remainder = b""

    def feed(self, data: bytes) -> np.ndarray:
        buf = self._remainder + data
        n_words = len(buf) // 4
        if n_words == 0:
            self._remainder = buf
            return np.empty(0, dtype=np.uint32)
        consumed = n_words * 4
        words = np.frombuffer(buf[:consumed], dtype="<u4").copy()
        self._remainder = buf[consumed:]
        return words

    @property
    def remainder_len(self) -> int:
        return len(self._remainder)

    def reset(self) -> None:
        self._remainder = b""


@dataclass
class WordFields:
    """Unpacked sample word fields."""

    adc_x4: np.ndarray
    range_code: np.ndarray
    counter: np.ndarray
    logic: np.ndarray
    bit17: np.ndarray


def decode_words(words: np.ndarray) -> WordFields:
    """Vectorized unpacking of 32-bit PPK2 sample words."""
    w = np.asarray(words, dtype=np.uint32)
    return WordFields(
        adc_x4=(w & 0x3FFF) << 2,
        range_code=((w >> 14) & 0x7).astype(np.uint8),
        counter=((w >> 18) & 0x3F).astype(np.uint8),
        logic=((w >> 24) & 0xFF).astype(np.uint8),
        bit17=((w >> 17) & 0x1).astype(np.uint8),
    )


class CurrentConverter:
    """Convert calibrated ADC samples to amperes with range-switching rolling filter.

    Invalid range codes (>4) emit NaN without advancing filter state.
    Firmware self-calibration placeholders (adc_x4 == 0) hold the previous valid
    current without advancing filter state and are reported via `placeholder_runs`.
    """

    def __init__(self, cal: Calibration, vdd_mv: float) -> None:
        if not math.isfinite(vdd_mv) or vdd_mv <= 0:
            raise CalibrationError(f"VDD must be finite and > 0 mV: {vdd_mv}")
        self._cal = cal
        self._scale = ADC_MULT / cal.r
        self._bias = cal.s * (vdd_mv / 1000.0) + cal.i
        self.reset()

    def reset(self) -> None:
        self._started = False
        self._avg = 0.0
        self._avg4 = 0.0
        self._prev_range = -1
        self._consecutive = 0
        self._after_spike = 0
        self._last_valid = float("nan")

    def convert(
        self, range_code: np.ndarray, adc_x4: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        rc = np.asarray(range_code, dtype=np.uint8)
        ax = np.asarray(adc_x4, dtype=np.uint32)
        n = rc.shape[0]
        current = np.full(n, np.nan, dtype=np.float64)
        settling = np.zeros(n, dtype=bool)
        valid = rc <= 4
        if not np.any(valid):
            return current, settling

        r_v = rc[valid]
        rwg = (ax[valid].astype(np.float64) - self._cal.o[r_v]) * self._scale[r_v]
        cal = self._cal
        raw = cal.ug[r_v] * (
            rwg * (cal.gs[r_v] * rwg + cal.gi[r_v]) + self._bias[r_v]
        )
        raw_full = np.full(n, np.nan, dtype=np.float64)
        raw_full[valid] = raw

        for k, r, x in zip(
            np.flatnonzero(valid).tolist(),
            r_v.tolist(),
            raw_full[valid].tolist(),
        ):
            if ax[k] == 0:
                current[k] = self._last_valid
                continue
            prev_avg, prev_avg4 = self._avg, self._avg4
            if self._started:
                self._avg = _ALPHA * x + (1 - _ALPHA) * self._avg
                self._avg4 = _ALPHA4 * x + (1 - _ALPHA4) * self._avg4
            else:
                self._avg = x
                self._avg4 = x
                self._started = True
                self._prev_range = r

            if self._prev_range != r or self._after_spike > 0:
                if self._prev_range != r:
                    self._consecutive = 0
                    self._after_spike = _SPIKE_SAMPLES
                else:
                    self._consecutive += 1
                if r == 4:
                    if self._consecutive < 2:
                        self._avg = prev_avg
                        self._avg4 = prev_avg4
                    out = self._avg4
                else:
                    out = self._avg
                self._after_spike -= 1
                settling[k] = True
            else:
                out = x
            self._prev_range = r
            current[k] = out
            self._last_valid = out
        return current, settling


@dataclass
class CounterEvent:
    """Modulo-64 counter discontinuity event."""

    index: int
    prev: int
    now: int
    kind: str  # gap | repeat_or_ambiguous
    min_missing: int


def counter_runs(
    counters: np.ndarray, prev: int | None
) -> tuple[list[tuple[int, int]], list[CounterEvent], int | None]:
    """Split counters into maximal continuous runs [a, b); 63 -> 0 wraps cleanly."""
    runs: list[tuple[int, int]] = []
    events: list[CounterEvent] = []
    start = 0
    for i, now in enumerate(np.asarray(counters).tolist()):
        if prev is None:
            prev = now
            continue
        r = (now - prev - 1) % 64
        if r != 0:
            if 1 <= r <= 62:
                events.append(CounterEvent(i, prev, now, "gap", r))
            else:
                events.append(CounterEvent(i, prev, now, "repeat_or_ambiguous", 0))
            runs.append((start, i))
            start = i
        prev = now
    runs.append((start, len(np.asarray(counters))))
    return runs, events, prev


def placeholder_runs(
    range_code: np.ndarray, adc_x4: np.ndarray
) -> list[tuple[int, int]]:
    """Return [a, b) runs where firmware emitted adc=0 self-cal placeholders."""
    ph = (np.asarray(adc_x4) == 0) & (np.asarray(range_code) <= 4)
    dz = np.diff(np.concatenate(([0], ph.view(np.int8), [0])))
    starts = np.flatnonzero(dz == 1)
    ends = np.flatnonzero(dz == -1)
    return list(zip(starts.tolist(), ends.tolist()))
