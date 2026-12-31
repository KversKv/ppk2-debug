# -*- coding: utf-8 -*-
"""Self-contained pyserial port enumeration and open helpers.

Includes a Windows registry fallback (`HKLM\\HARDWARE\\DEVICEMAP\\SERIALCOMM`)
so VDI / passthrough virtual COM ports that lack USB VID/PID metadata are still
discoverable without probing unknown ports.
"""

from __future__ import annotations

import re
import sys
from collections import namedtuple
from typing import Any

import serial
import serial.tools.list_ports

SerialPortInfo = namedtuple(
    "SerialPortInfo",
    ["device", "description", "hwid", "vid", "pid", "serial_number", "location"],
    defaults=[None, None, None, None],
)

_COM_RE = re.compile(r"(?i)^(\\\\\.\\)?COM(\d+)$")

DEFAULT_STOPBITS = serial.STOPBITS_ONE
DEFAULT_PARITY = serial.PARITY_NONE

_STOPBITS_BY_TEXT = {
    "1": serial.STOPBITS_ONE,
    "1.5": serial.STOPBITS_ONE_POINT_FIVE,
    "2": serial.STOPBITS_TWO,
}
_PARITY_BY_TEXT = {
    "None": serial.PARITY_NONE,
    "Even": serial.PARITY_EVEN,
    "Odd": serial.PARITY_ODD,
    "Mark": serial.PARITY_MARK,
    "Space": serial.PARITY_SPACE,
}


def stopbits_from_text(text: Any, default: Any = DEFAULT_STOPBITS) -> Any:
    if not isinstance(text, str):
        return default if text is None else text
    return _STOPBITS_BY_TEXT.get(text.strip(), default)


def parity_from_text(text: Any, default: Any = DEFAULT_PARITY) -> Any:
    if not isinstance(text, str):
        return default if text is None else text
    return _PARITY_BY_TEXT.get(text.strip(), default)


def normalize_port_name(port: str) -> str:
    """Normalize user-provided serial port name (e.g. '3' or 'com3' -> 'COM3' on Windows)."""
    text = str(port).strip()
    if not text:
        return text
    if sys.platform == "win32":
        if text.isdigit():
            return f"COM{int(text)}"
        m = _COM_RE.fullmatch(text)
        if m:
            prefix = m.group(1) or ""
            return f"{prefix}COM{int(m.group(2))}"
    return text


def _port_sort_key(info: SerialPortInfo) -> tuple[int, int, str]:
    m = _COM_RE.fullmatch(info.device or "")
    if m:
        return (0, int(m.group(2)), (info.device or "").upper())
    return (1, 0, (info.device or "").upper())


def _list_windows_registry_ports() -> list[str]:
    """Read HKLM\\HARDWARE\\DEVICEMAP\\SERIALCOMM to catch VDI/passthrough COM ports."""
    if sys.platform != "win32":
        return []
    try:
        import winreg

        ports: list[str] = []
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM"
        ) as key:
            idx = 0
            while True:
                try:
                    _name, value, _vtype = winreg.EnumValue(key, idx)
                    idx += 1
                    if isinstance(value, str) and value.strip():
                        ports.append(normalize_port_name(value))
                except OSError:
                    break
        return ports
    except OSError:
        return []


def list_serial_ports() -> list[SerialPortInfo]:
    """Enumerate system serial ports (including Windows VDI/passthrough registry ports)."""
    result: list[SerialPortInfo] = []
    seen: set[str] = set()
    for p in serial.tools.list_ports.comports():
        dev = normalize_port_name(p.device)
        key = dev.upper() if sys.platform == "win32" else dev
        if key in seen:
            continue
        seen.add(key)
        result.append(
            SerialPortInfo(
                dev,
                p.description,
                p.hwid,
                getattr(p, "vid", None),
                getattr(p, "pid", None),
                getattr(p, "serial_number", None),
                getattr(p, "location", None),
            )
        )
    for reg_dev in _list_windows_registry_ports():
        key = reg_dev.upper()
        if key in seen:
            continue
        seen.add(key)
        result.append(SerialPortInfo(reg_dev, "", "", None, None, None, None))
    result.sort(key=_port_sort_key)
    return result


def open_serial(
    port: str,
    baudrate: int,
    *,
    bytesize: int = 8,
    stopbits: Any = None,
    parity: Any = None,
    xonxoff: bool = False,
    rtscts: bool = False,
    timeout: float | None = 0.1,
    write_timeout: float | None = None,
) -> serial.Serial:
    """Open a serial port transport."""
    return serial.Serial(
        port=port,
        baudrate=baudrate,
        bytesize=bytesize,
        stopbits=stopbits_from_text(stopbits),
        parity=parity_from_text(parity),
        xonxoff=xonxoff,
        rtscts=rtscts,
        timeout=timeout,
        write_timeout=write_timeout,
    )
