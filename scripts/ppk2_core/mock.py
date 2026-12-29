# -*- coding: utf-8 -*-
"""Mock Nordic PPK2 transport and driver for hardware-free testing and dry runs.

Generates a deterministic 100 kS/s sample stream:
- Each 100 ms cycle: 90 ms sleep (range 0, low current, D0..D7 = 0)
- Followed by 10 ms active (range 2, ~35 mA, D0 = 1, D1 toggles every 1 ms)
"""

from __future__ import annotations

import struct
import time

from .driver import PPK2


class MockPPK2Transport:
    """In-memory serial transport simulating PPK2 commands and 100 kS/s framing."""

    _SAMPLE_RATE = 100_000
    _BACKLOG_LIMIT_S = 2.0
    _METADATA = (
        "Calibrated: 1\n"
        "R0: 1031.64\nR1: 101.65\nR2: 10.15\nR3: 0.94\nR4: 0.043\n"
        "GS0: 1\nGS1: 1\nGS2: 1\nGS3: 1\nGS4: 1\n"
        "GI0: 1\nGI1: 1\nGI2: 1\nGI3: 1\nGI4: 1\n"
        "O0: 0\nO1: 0\nO2: 0\nO3: 0\nO4: 0\n"
        "S0: 0\nS1: 0\nS2: 0\nS3: 0\nS4: 0\n"
        "I0: 0\nI1: 0\nI2: 0\nI3: 0\nI4: 0\n"
        "UG0: 1\nUG1: 1\nUG2: 1\nUG3: 1\nUG4: 1\n"
        "HW: MOCK\nIA: 0\nEND\n"
    )

    def __init__(self) -> None:
        self.is_open = True
        self.write_timeout: float | None = None
        self.command_log: list[bytes] = []
        self.dut_power_on = False
        self._rx = bytearray()
        self._running = False
        self._start_time = 0.0
        self._produced = 0

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.command_log.append(raw)
        if raw == b"\x19":
            self._rx.extend(self._METADATA.encode("utf-8"))
        elif raw == b"\x06":
            self._running = True
            self._start_time = time.monotonic()
            self._produced = 0
        elif raw == b"\x07":
            self._running = False
        elif len(raw) == 2 and raw[0] == 0x0C:
            self.dut_power_on = bool(raw[1])
        return len(raw)

    def _generate(self) -> None:
        if not self._running:
            return
        total = int((time.monotonic() - self._start_time) * self._SAMPLE_RATE)
        limit = int(self._BACKLOG_LIMIT_S * self._SAMPLE_RATE)
        if total - self._produced > limit:
            self._produced = total - limit
        words: list[int] = []
        for idx in range(self._produced, total):
            phase = idx % 10_000
            counter = idx % 64
            if phase < 9000:
                adc, rng, logic = 120, 0, 0
            else:
                adc, rng = 8000, 2
                d1 = (idx // 100) % 2
                logic = 1 | (d1 << 1)
            words.append(adc | (rng << 14) | (counter << 18) | (logic << 24))
        if words:
            self._rx.extend(struct.pack(f"<{len(words)}I", *words))
        self._produced = total

    @property
    def in_waiting(self) -> int:
        self._generate()
        return len(self._rx)

    def read(self, n: int = 1) -> bytes:
        self._generate()
        count = min(max(0, n), len(self._rx))
        out = bytes(self._rx[:count])
        del self._rx[:count]
        return out

    def read_all(self) -> bytes:
        self._generate()
        out = bytes(self._rx)
        self._rx.clear()
        return out

    def reset_input_buffer(self) -> None:
        self._rx.clear()
        if self._running:
            self._produced = int(
                (time.monotonic() - self._start_time) * self._SAMPLE_RATE
            )

    def close(self) -> None:
        self.is_open = False
        self._running = False
        self._rx.clear()


class MockPPK2(PPK2):
    """PPK2 driver backed by MockPPK2Transport."""

    def __init__(self) -> None:
        super().__init__(transport=MockPPK2Transport())

    @property
    def command_log(self) -> list[bytes]:
        return self._transport.command_log
