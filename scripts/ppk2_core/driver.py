# -*- coding: utf-8 -*-
"""Clean-room Nordic Power Profiler Kit II (PPK2) USB CDC serial driver.

Requires an opened serial transport (duck-typed `serial.Serial`). `connect()`
only identifies the device and reads calibration metadata; it never switches
power mode, sets regulator voltage, or enables DUT power.
"""

from __future__ import annotations

import logging
import math
import struct
import time
from typing import Any

logger = logging.getLogger(__name__)

# Firmware protocol opcodes
_CMD_AVERAGE_START = 0x06
_CMD_AVERAGE_STOP = 0x07
_CMD_DEVICE_RUNNING_SET = 0x0C
_CMD_REGULATOR_SET = 0x0D
_CMD_SET_POWER_MODE = 0x11
_CMD_GET_META_DATA = 0x19

# Source-mode output voltage limits (integer mV, strict validation)
_VDD_MIN_MV = 800
_VDD_MAX_MV = 5000
_META_TIMEOUT_S = 2.0
_META_MAX_BYTES = 16384


class PPK2Error(RuntimeError):
    """Base error for PPK2 driver operations."""


class PPK2ConnectionError(PPK2Error):
    """Raised when transport connection, handshake, or serial I/O fails."""


class PPK2MeasurementError(PPK2Error):
    """Raised when measurement prerequisites are not met."""


class PPK2:
    """Nordic PPK2 driver: 100 kS/s current measurement + 8-channel digital logic input."""

    def __init__(self, transport: Any = None) -> None:
        self._transport = transport
        self.metadata_text: str = ""
        self.mode: str | None = None
        self._vdd_mv: int | float | None = None
        self._dut_power_on = False
        self._measuring = False

    def connect(self) -> bool:
        """Drain residual input and read calibration metadata without changing power state."""
        transport = self._transport
        if transport is None or not transport.is_open:
            raise PPK2ConnectionError("PPK2 transport is not open")
        try:
            self._drain_input()
            self._write_cmd((_CMD_GET_META_DATA,))
            deadline = time.monotonic() + _META_TIMEOUT_S
            buf = b""
            while time.monotonic() < deadline:
                chunk = transport.read(transport.in_waiting or 1)
                if chunk:
                    buf += chunk
                    if b"END" in buf:
                        self.metadata_text = buf.decode("utf-8", errors="replace")
                        logger.info("PPK2 metadata received (%d bytes)", len(buf))
                        return True
                    if len(buf) > _META_MAX_BYTES:
                        raise PPK2ConnectionError(
                            "PPK2 metadata handshake aborted (received >16 KB without END marker)"
                        )
                else:
                    time.sleep(0.01)
            raise PPK2ConnectionError(
                "PPK2 metadata handshake timed out (no END marker)"
            )
        except PPK2ConnectionError:
            raise
        except Exception as exc:
            logger.error("PPK2 connect failed", exc_info=True)
            raise PPK2ConnectionError(f"PPK2 connect failed: {exc}") from exc

    def disconnect(self) -> None:
        """Stop measurement if active and close transport (idempotent)."""
        transport = self._transport
        if transport is None:
            self._measuring = False
            return
        if self._measuring:
            try:
                self.stop_measuring()
            except Exception:
                logger.warning("PPK2 stop during disconnect failed", exc_info=True)
        try:
            transport.close()
        except Exception:
            logger.warning("PPK2 transport close failed", exc_info=True)
        self._measuring = False

    def is_connected(self) -> bool:
        return self._transport is not None and bool(self._transport.is_open)

    def identify(self) -> str:
        if not self.is_connected() or not self.metadata_text:
            return "Nordic PPK2"
        summary = [
            line.strip()
            for line in self.metadata_text.splitlines()
            if line.split(":", 1)[0].strip() in ("HW", "IA")
        ]
        if summary:
            return "Nordic PPK2 " + ", ".join(summary)
        return "Nordic PPK2"

    def set_mode(self, mode: str) -> None:
        key = str(mode).strip().lower()
        if key == "ammeter":
            arg = 0x01
        elif key == "source":
            arg = 0x02
        else:
            raise ValueError(f"Unknown PPK2 mode: {mode}")
        self._write_cmd((_CMD_SET_POWER_MODE, arg))
        self.mode = key

    def set_source_voltage_mv(self, mv: int) -> None:
        """Set regulated source output voltage (integer 800..5000 mV)."""
        if self.mode != "source":
            raise PPK2Error("set_source_voltage_mv requires source mode")
        if isinstance(mv, bool) or not isinstance(mv, int):
            raise ValueError(f"Source voltage must be an integer mV value: {mv}")
        if not _VDD_MIN_MV <= mv <= _VDD_MAX_MV:
            raise ValueError(
                f"Source voltage {mv} mV out of range [{_VDD_MIN_MV}, {_VDD_MAX_MV}]"
            )
        delta = mv - _VDD_MIN_MV + 32
        b1 = 3 + delta // 256
        b2 = delta % 256
        self._write_cmd((_CMD_REGULATOR_SET, b1, b2))
        self._vdd_mv = mv

    def set_external_voltage_mv(self, mv: float) -> None:
        """Record external supply voltage for ammeter calibration math (no serial write)."""
        if self.mode != "ammeter":
            raise PPK2Error("set_external_voltage_mv requires ammeter mode")
        value = float(mv)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"External voltage must be finite and > 0 mV: {mv}")
        self._vdd_mv = value

    @property
    def vdd_mv(self) -> int | float | None:
        return self._vdd_mv

    def dut_power(self, on: bool) -> None:
        self._write_cmd((_CMD_DEVICE_RUNNING_SET, 1 if on else 0))
        self._dut_power_on = bool(on)

    def start_measuring(self) -> None:
        if self._vdd_mv is None:
            raise PPK2MeasurementError(
                "VDD unknown: set source/external voltage before measuring"
            )
        self.stop_measuring()
        self._write_cmd((_CMD_AVERAGE_START,))
        self._measuring = True

    def stop_measuring(self) -> None:
        """Send stop command and drain residual bytes with bounded timeout."""
        self._write_cmd((_CMD_AVERAGE_STOP,))
        self._measuring = False
        self._drain_input(timeout_s=0.2)

    @property
    def measuring(self) -> bool:
        return self._measuring

    def read_available(self, max_bytes: int = 65536) -> bytes:
        """Read buffered bytes up to max_bytes, blocking briefly on first byte if empty."""
        transport = self._transport
        if transport is None or not transport.is_open:
            raise PPK2ConnectionError("PPK2 transport is not open")
        try:
            count = min(int(transport.in_waiting), max_bytes)
            if count <= 0:
                first = bytes(transport.read(1))
                if not first:
                    return b""
                extra = min(int(transport.in_waiting), max_bytes - len(first))
                if extra > 0:
                    return first + bytes(transport.read(extra))
                return first
            return bytes(transport.read(count))
        except Exception as exc:
            logger.error("PPK2 read failed", exc_info=True)
            raise PPK2ConnectionError(f"PPK2 read failed: {exc}") from exc

    def _write_cmd(self, cmd: tuple[int, ...]) -> None:
        transport = self._transport
        if transport is None or not transport.is_open:
            raise PPK2ConnectionError("PPK2 transport is not open")
        try:
            transport.write(struct.pack("B" * len(cmd), *cmd))
        except Exception as exc:
            logger.error("PPK2 write failed: cmd=%s", cmd, exc_info=True)
            raise PPK2ConnectionError(f"PPK2 write failed: {exc}") from exc

    def _drain_input(self, timeout_s: float = 0.5, max_rounds: int = 100) -> None:
        deadline = time.monotonic() + timeout_s
        for _ in range(max_rounds):
            if not self._transport.read_all():
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(0.005)
