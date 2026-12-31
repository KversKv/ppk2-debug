# -*- coding: utf-8 -*-
"""Standalone unit & CLI integration tests for ppk2-debug (hardware-free via MockPPK2)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import ppk2_cli  # noqa: E402
import ppk2_runner as runner  # noqa: E402
from ppk2_core.capture_store import CaptureReader  # noqa: E402

CLI_PATH = SCRIPTS / "ppk2_cli.py"


def _run_subprocess_cli(*args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def _run_cli(capsys, *args: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = ppk2_cli.main(list(args))
    return code, json.loads(capsys.readouterr().out)


def test_subprocess_cli_smoke_pure_json():
    code, res = _run_subprocess_cli("list", "--mock")
    assert code == 0 and res["ok"] is True
    assert res["devices"][0]["port"] == "MOCK_PPK2"

    code, err = _run_subprocess_cli(
        "power", "--mock", "--mode", "source", "--vdd-mv", "5500", "--state", "on"
    )
    assert code == 1 and err["ok"] is False
    assert "800..5000" in err["error"]


def test_info_and_power_mock(capsys):
    code, info = _run_cli(capsys, "info", "--mock")
    assert code == 0 and info["ok"] is True
    assert info["calibrated"] is True
    assert info["hw"] == "MOCK"
    assert len(info["ranges_r_ohm"]) == 5

    code, res = _run_cli(
        capsys, "power", "--mock", "--mode", "source", "--vdd-mv", "3300", "--state", "on"
    )
    assert code == 0 and res["ok"] is True
    assert res["dut_power_on"] is True
    assert res["vdd_mv"] == 3300


def test_timed_capture_analysis_compare_and_export(tmp_path, capsys):
    results_dir = str(tmp_path / "Results")
    code, cap = _run_cli(
        capsys,
        "capture",
        "--mock",
        "--mode", "source",
        "--vdd-mv", "3300",
        "--power", "on",
        "--duration", "0.25",
        "--results-dir", results_dir,
    )
    assert code == 0 and cap["ok"] is True
    assert cap["mode"] == "source"
    assert cap["vdd_mv"] == 3300
    assert cap["power_action"] == "enabled_and_closed"
    assert cap["end_reason"] == "completed"
    assert cap["output_closed"] is True
    assert cap["sample_count"] == 25_000

    sdir = cap["session_dir"]
    reader = CaptureReader(sdir)
    try:
        assert reader.sample_count == 25_000
    finally:
        reader.close()

    ana = cap["analysis"]
    assert ana["quality"]["clean"] is True
    assert len(ana["current"]["sparkline"]) > 0
    assert ana["bursts"]["count"] >= 2
    state_hexes = {s["hex"] for s in ana["digital_summary"]["logic_states"]}
    assert {"0x00", "0x01", "0x03"}.issubset(state_hexes)

    # window, edges, correlate, export
    code, win = _run_cli(
        capsys,
        "window", sdir, "--start-ms", "88", "--end-ms", "102",
        "--channels", "D0,D1", "--raw-samples", "--max-raw", "50",
    )
    assert code == 0 and win["ok"] is True
    assert win["window"]["sample_count"] == 1400
    assert len(win["edges"]) > 0

    code, edg = _run_cli(
        capsys,
        "edges", sdir, "--channels", "D0,D1",
        "--from-ch", "D0", "--from-edge", "rising",
        "--to-ch", "D1", "--to-edge", "rising",
    )
    assert code == 0 and edg["ok"] is True
    assert edg["delay"]["matched_count"] >= 1

    code, cor = _run_cli(capsys, "correlate", sdir, "--channel", "D0", "--level", "1")
    assert code == 0 and cor["ok"] is True
    assert cor["summary"]["pulse_count"] >= 2

    for fmt in ("samples-csv", "edges-csv", "vcd"):
        code, exp = _run_cli(capsys, "export", sdir, "--format", fmt, "--channels", "D0,D1")
        assert code == 0 and exp["ok"] is True
        assert all(os.path.isfile(f) and os.path.getsize(f) > 0 for f in exp["files"])

    # compare
    code, cap2 = _run_cli(
        capsys,
        "capture", "--mock", "--mode", "source", "--vdd-mv", "3300",
        "--duration", "0.15", "--results-dir", results_dir, "--no-summary",
    )
    assert code == 0 and cap2["ok"] is True
    code, cmp_res = _run_cli(capsys, "compare", sdir, cap2["session_dir"], "--channels", "D0,D1")
    assert code == 0 and cmp_res["ok"] is True
    assert cmp_res["warnings"] == []
    assert len(cmp_res["digital_diff"]) == 2


def test_digital_and_current_triggers_and_delayed_power_on(tmp_path):
    # Digital edge trigger
    s1 = runner.run_capture(
        runner.SkillCaptureConfig(
            mock=True,
            mode="ammeter",
            vdd_mv=3300,
            capture="triggered",
            trigger_channel=0,
            trigger_edge="rising",
            pre_trigger_ms=20.0,
            post_trigger_ms=40.0,
            trigger_timeout_s=5.0,
            results_root=str(tmp_path),
        )
    )
    assert s1["end_reason"] == "completed"
    assert s1["sample_count"] == 6000
    assert s1["trigger_index"] is not None

    # Current threshold trigger + time_ref="trigger"
    s2 = runner.run_capture(
        runner.SkillCaptureConfig(
            mock=True,
            mode="ammeter",
            vdd_mv=3300,
            capture="current-trigger",
            threshold_ma=5.0,
            trigger_edge="rising",
            debounce_us=50.0,
            pre_trigger_ms=20.0,
            post_trigger_ms=40.0,
            trigger_timeout_s=5.0,
            results_root=str(tmp_path),
        )
    )
    assert s2["end_reason"] == "completed"
    assert s2["sample_count"] == 6000
    win = runner.query_window(s2["session_dir"], -0.5, 0.5, time_ref="trigger")
    assert win["window"]["sample_count"] == 100

    # Delayed power-on capture
    s3 = runner.run_capture(
        runner.SkillCaptureConfig(
            mock=True,
            mode="source",
            vdd_mv=3300,
            power_on_after_ms=30.0,
            duration_s=0.15,
            results_root=str(tmp_path),
        )
    )
    assert s3["end_reason"] == "completed"
    assert s3["power_action"] == "delayed_on_and_closed"
    assert s3["output_closed"] is True


def test_power_hold_mock():
    proc = subprocess.run(
        [
            sys.executable,
            str(CLI_PATH),
            "--compact",
            "power",
            "--mock",
            "--mode",
            "source",
            "--vdd-mv",
            "3800",
            "--state",
            "on",
            "--hold",
            "--cycle-off-ms",
            "10",
        ],
        input="off\n",
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert len(lines) == 2
    assert lines[0]["ok"] is True and lines[0]["ready"] is True and lines[0]["holding_port"] is True
    assert lines[0]["vdd_mv"] == 3800 and lines[0]["cycle_off_ms"] == 10
    assert lines[1]["ok"] is True and lines[1]["ready"] is False and lines[1]["off_on_exit"] is True

    proc_keep = subprocess.run(
        [
            sys.executable,
            str(CLI_PATH),
            "--compact",
            "power",
            "--mock",
            "--mode",
            "source",
            "--vdd-mv",
            "3800",
            "--state",
            "on",
            "--hold",
        ],
        input="keep\n",
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc_keep.returncode == 0
    lines_keep = [json.loads(ln) for ln in proc_keep.stdout.strip().splitlines() if ln.strip()]
    assert len(lines_keep) == 2
    assert lines_keep[1]["off_on_exit"] is False


def test_vdi_passthrough_port_discovery_and_env_port(monkeypatch, capsys):
    from ppk2_core.serial_backend import SerialPortInfo, normalize_port_name

    # Windows port normalization
    if sys.platform == "win32":
        assert normalize_port_name("3") == "COM3"
        assert normalize_port_name("com12") == "COM12"

    # Simulate VDI passthrough ports with no USB VID/PID/description metadata
    fake_ports = [
        SerialPortInfo("COM3", "", "", None, None, None, None),
        SerialPortInfo("COM4", "", "", None, None, None, None),
    ]
    monkeypatch.setattr(runner, "list_serial_ports", lambda: fake_ports)
    monkeypatch.delenv("PPK2_PORT", raising=False)

    code, listed = _run_cli(capsys, "list")
    assert code == 0 and listed["ok"] is True
    assert listed["auto_detect_status"] == "unidentified_ports"
    assert listed["needs_user_port"] is True
    assert listed["available_ports"] == ["COM3", "COM4"]

    # Calling info without --port or PPK2_PORT emits structured PortSelectionRequiredError
    code, err = _run_cli(capsys, "info")
    assert code == 1 and err["ok"] is False
    assert err["error_code"] == "port_selection_required"
    assert err["action_required"] == "ask_user_for_port"
    assert err["reason"] == "unidentified_ports"
    assert err["available_ports"] == ["COM3", "COM4"]

    # Setting PPK2_PORT resolves without requiring --port
    monkeypatch.setenv("PPK2_PORT", "com4" if sys.platform == "win32" else "/dev/ttyACM1")
    resolved_port, serial8 = runner.resolve_port(None, mock=False)
    assert resolved_port == ("COM4" if sys.platform == "win32" else "/dev/ttyACM1")
    assert serial8 == ""
    assert runner._port_device_key(resolved_port) in ("COM4", "ttyACM1")

