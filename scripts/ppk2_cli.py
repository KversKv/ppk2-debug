#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""JSON-first CLI for the Nordic PPK II AI Debug Skill.

All structured results are emitted to stdout as UTF-8 JSON (`{"ok": true, ...}`
or `{"ok": false, "error": "..."}`). Diagnostic logs go strictly to stderr so
stdout remains safely machine-parseable.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import ppk2_runner as runner  # noqa: E402

logger = logging.getLogger(__name__)


def _configure_stderr_logging(verbose: bool) -> None:
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    level = logging.DEBUG if verbose else logging.WARNING
    root.setLevel(level)
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter(
            "[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    root.addHandler(handler)


def _parse_channel(value: str) -> int:
    text = str(value).strip().upper()
    if text.startswith("D"):
        text = text[1:]
    try:
        ch = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid channel {value!r}; expected 0..7 or D0..D7"
        ) from exc
    if not 0 <= ch <= 7:
        raise argparse.ArgumentTypeError(f"Channel out of range 0..7: {value!r}")
    return ch


def _parse_channel_list(value: str | None) -> list[int] | None:
    if value is None:
        return None
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        return None
    return [_parse_channel(p) for p in parts]


def _emit_json(payload: dict[str, Any], compact: bool = False) -> None:
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _cmd_list(args: argparse.Namespace) -> dict[str, Any]:
    return runner.list_devices(mock=args.mock)


def _cmd_info(args: argparse.Namespace) -> dict[str, Any]:
    return runner.get_device_info(port=args.port, mock=args.mock)


def _cmd_power(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "hold", False):
        def _emit_ready(payload: dict[str, Any]) -> None:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()

        return runner.hold_power(
            port=args.port,
            mode=args.mode,
            vdd_mv=args.vdd_mv,
            on=(args.state == "on"),
            cycle_off_ms=int(getattr(args, "cycle_off_ms", 0) or 0),
            off_on_exit=not bool(getattr(args, "no_off_on_exit", False)),
            mock=args.mock,
            on_ready=_emit_ready,
        )
    return runner.set_power(
        port=args.port,
        mode=args.mode,
        vdd_mv=args.vdd_mv,
        on=(args.state == "on"),
        mock=args.mock,
    )


def _cmd_capture(args: argparse.Namespace) -> dict[str, Any]:
    cfg = runner.SkillCaptureConfig(
        port=args.port,
        mock=args.mock,
        mode=args.mode,
        vdd_mv=args.vdd_mv,
        power=args.power,
        keep_power=args.keep_power,
        power_on_after_ms=args.power_on_after_ms,
        settle_ms=args.settle_ms,
        capture=args.capture,
        duration_s=args.duration,
        trigger_channel=args.trigger_ch,
        trigger_edge=args.trigger_edge,
        threshold_ma=args.threshold_ma,
        debounce_us=args.debounce_us,
        pre_trigger_ms=args.pre_ms,
        post_trigger_ms=args.post_ms,
        trigger_timeout_s=args.timeout,
        logic_verified=not args.unverified_logic,
        out_dir=args.out_dir,
        results_root=args.results_dir or runner.default_results_root(),
    )
    summary = runner.run_capture(cfg)
    result: dict[str, Any] = {
        "session_dir": summary["session_dir"],
        "mode": summary["mode"],
        "vdd_mv": summary["vdd_mv"],
        "power_action": summary["power_action"],
        "end_reason": summary["end_reason"],
        "sample_count": summary["sample_count"],
        "trigger_index": summary["trigger_index"],
        "quality_events_count": summary["quality_events_count"],
        "output_closed": summary["output_closed"],
        "incomplete": summary["incomplete"],
    }
    if not args.no_summary and summary["sample_count"] > 0:
        result["analysis"] = runner.analyze_session(
            summary["session_dir"],
            buckets=args.buckets,
            channels=_parse_channel_list(args.channels),
            burst_threshold_ma=args.burst_threshold_ma,
        )
    return result


def _cmd_sessions(args: argparse.Namespace) -> dict[str, Any]:
    root = args.results_dir or runner.default_results_root()
    return {
        "results_dir": root,
        "sessions": runner.list_sessions(results_root=root, limit=args.limit),
    }


def _cmd_analyze(args: argparse.Namespace) -> dict[str, Any]:
    sdir = runner.resolve_session_dir(
        args.session_dir,
        latest=args.latest,
        results_root=args.results_dir or runner.default_results_root(),
    )
    return runner.analyze_session(
        sdir,
        start_ms=args.start_ms,
        end_ms=args.end_ms,
        time_ref=args.time_ref,
        buckets=args.buckets,
        channels=_parse_channel_list(args.channels),
        burst_threshold_ma=args.burst_threshold_ma,
    )


def _cmd_window(args: argparse.Namespace) -> dict[str, Any]:
    sdir = runner.resolve_session_dir(
        args.session_dir,
        latest=args.latest,
        results_root=args.results_dir or runner.default_results_root(),
    )
    return runner.query_window(
        sdir,
        start_ms=args.start_ms,
        end_ms=args.end_ms,
        time_ref=args.time_ref,
        buckets=args.buckets,
        channels=_parse_channel_list(args.channels),
        raw_samples=args.raw_samples,
        max_raw=args.max_raw,
    )


def _cmd_edges(args: argparse.Namespace) -> dict[str, Any]:
    sdir = runner.resolve_session_dir(
        args.session_dir,
        latest=args.latest,
        results_root=args.results_dir or runner.default_results_root(),
    )
    return runner.query_edges(
        sdir,
        channels=_parse_channel_list(args.channels),
        start_ms=args.start_ms,
        end_ms=args.end_ms,
        time_ref=args.time_ref,
        direction=args.direction,
        limit=args.limit,
        from_ch=args.from_ch,
        from_edge=args.from_edge,
        to_ch=args.to_ch,
        to_edge=args.to_edge,
    )


def _cmd_correlate(args: argparse.Namespace) -> dict[str, Any]:
    sdir = runner.resolve_session_dir(
        args.session_dir,
        latest=args.latest,
        results_root=args.results_dir or runner.default_results_root(),
    )
    return runner.correlate_channel(
        sdir,
        channel=args.channel,
        level=args.level,
        start_ms=args.start_ms,
        end_ms=args.end_ms,
        time_ref=args.time_ref,
        limit=args.limit,
    )


def _cmd_export(args: argparse.Namespace) -> dict[str, Any]:
    sdir = runner.resolve_session_dir(
        args.session_dir,
        latest=args.latest,
        results_root=args.results_dir or runner.default_results_root(),
    )
    return runner.export_session(
        sdir,
        fmt=args.format,
        out_path=args.out,
        start_ms=args.start_ms,
        end_ms=args.end_ms,
        time_ref=args.time_ref,
        channels=_parse_channel_list(args.channels),
    )


def _cmd_compare(args: argparse.Namespace) -> dict[str, Any]:
    root = args.results_dir or runner.default_results_root()
    base_dir = runner.resolve_session_dir(args.baseline_dir, results_root=root)
    target_dir = runner.resolve_session_dir(
        args.target_dir,
        latest=(args.latest or args.target_dir is None),
        results_root=root,
    )
    return runner.compare_sessions(
        base_dir,
        target_dir,
        channels=_parse_channel_list(args.channels),
        burst_threshold_ma=args.burst_threshold_ma,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ppk2-debug",
        description="Nordic PPK II AI Debug Skill CLI (100 kS/s Current + 8-ch Digital IO).",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable DEBUG logging to stderr")
    parser.add_argument("--compact", action="store_true", help="Emit single-line compact JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser(
        "list",
        help="List connected PPK2 USB CDC ports and all available serial ports (supports VDI passthrough)",
    )
    p_list.add_argument("--mock", action="store_true", help="Use MockPPK2 instead of hardware")
    p_list.set_defaults(func=_cmd_list)

    p_info = sub.add_parser("info", help="Read PPK2 metadata and calibration (zero power change)")
    p_info.add_argument(
        "--port",
        default=None,
        help="Serial port (e.g. COM3; auto-detected if single PPK2, or set PPK2_PORT env var)",
    )
    p_info.add_argument("--mock", action="store_true", help="Use MockPPK2")
    p_info.set_defaults(func=_cmd_info)

    p_pow = sub.add_parser("power", help="Configure mode/voltage and turn DUT power/path on or off")
    p_pow.add_argument(
        "--port",
        default=None,
        help="Serial port (e.g. COM3; auto-detected if single PPK2, or set PPK2_PORT env var)",
    )
    p_pow.add_argument("--mode", choices=("ammeter", "source"), default="ammeter")
    p_pow.add_argument("--vdd-mv", type=int, default=3300, help="Voltage in mV (source: 800..5000)")
    p_pow.add_argument("--state", choices=("on", "off"), required=True, help="Enable or disable DUT output/path")
    p_pow.add_argument(
        "--hold",
        action="store_true",
        help="Keep PPK2 USB CDC serial port open until stdin closes (prevents PPK2 from cutting VOUT on port close)",
    )
    p_pow.add_argument(
        "--cycle-off-ms",
        type=int,
        default=0,
        help="With --hold, cut DUT power OFF for N ms before energizing ON (cold discharge in one PPK2 session)",
    )
    p_pow.add_argument(
        "--no-off-on-exit",
        action="store_true",
        help="With --hold, do not explicitly send dut_power(False) before closing the port on exit",
    )
    p_pow.add_argument("--mock", action="store_true", help="Use MockPPK2")
    p_pow.set_defaults(func=_cmd_power)

    p_cap = sub.add_parser("capture", help="Capture 100 kS/s current + D0-D7 digital IO")
    p_cap.add_argument(
        "--port",
        default=None,
        help="Serial port (e.g. COM3; auto-detected if single PPK2, or set PPK2_PORT env var)",
    )
    p_cap.add_argument("--mock", action="store_true", help="Use MockPPK2")
    p_cap.add_argument("--mode", choices=("ammeter", "source"), default="ammeter")
    p_cap.add_argument("--vdd-mv", type=int, default=3300, help="Voltage in mV (source: 800..5000)")
    p_cap.add_argument(
        "--power",
        choices=("unchanged", "on", "off"),
        default="unchanged",
        help="DUT power/path control before capture (default: unchanged)",
    )
    p_cap.add_argument(
        "--keep-power",
        action="store_true",
        help="Keep DUT power/path ON after capture finishes (only applies when we enabled it)",
    )
    p_cap.add_argument(
        "--power-on-after-ms",
        type=float,
        default=None,
        help="Start capture with DUT OFF, then turn DUT power ON after N ms (for boot/inrush capture)",
    )
    p_cap.add_argument(
        "--settle-ms",
        type=float,
        default=350.0,
        help="Delay after configure before starting capture to skip self-cal transient (default: 350 ms)",
    )
    p_cap.add_argument(
        "--capture",
        choices=("timed", "triggered", "current-trigger"),
        default="timed",
        help="Capture mode (default: timed)",
    )
    p_cap.add_argument("--duration", type=float, default=1.0, help="Timed capture duration in seconds")
    p_cap.add_argument(
        "--trigger-ch",
        type=_parse_channel,
        default=0,
        help="Digital trigger channel (0..7 or D0..D7, default: D0)",
    )
    p_cap.add_argument(
        "--trigger-edge",
        choices=("rising", "falling", "either"),
        default="rising",
        help="Trigger edge or current crossing direction",
    )
    p_cap.add_argument(
        "--threshold-ma",
        type=float,
        default=None,
        help="Current threshold in mA (required for --capture current-trigger)",
    )
    p_cap.add_argument(
        "--debounce-us",
        type=float,
        default=50.0,
        help="Debounce time in us for current-trigger (default: 50 us)",
    )
    p_cap.add_argument("--pre-ms", type=float, default=100.0, help="Pre-trigger window in ms")
    p_cap.add_argument("--post-ms", type=float, default=500.0, help="Post-trigger window in ms")
    p_cap.add_argument("--timeout", type=float, default=30.0, help="Trigger wait timeout in seconds")
    p_cap.add_argument(
        "--unverified-logic",
        action="store_true",
        help="Mark digital logic wiring as unverified (D0-D7 not connected)",
    )
    p_cap.add_argument("--out-dir", default=None, help="Explicit output session directory")
    p_cap.add_argument("--results-dir", default=None, help="Override Results root directory")
    p_cap.add_argument("--buckets", type=int, default=40, help="Profile buckets in inline analysis")
    p_cap.add_argument("--channels", default=None, help="Comma-separated D channels for summary (e.g. D0,D1)")
    p_cap.add_argument("--burst-threshold-ma", type=float, default=None, help="Manual burst detection threshold (mA)")
    p_cap.add_argument("--no-summary", action="store_true", help="Skip inline post-capture analysis")
    p_cap.set_defaults(func=_cmd_capture)

    p_sess = sub.add_parser("sessions", help="List recent PPK2 sessions in Results/")
    p_sess.add_argument("--limit", type=int, default=15)
    p_sess.add_argument("--results-dir", default=None)
    p_sess.set_defaults(func=_cmd_sessions)

    def _add_session_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("session_dir", nargs="?", default=None, help="Path to PPK2 session directory")
        sp.add_argument("--latest", action="store_true", help="Use the newest PPK2 session in Results/")
        sp.add_argument("--results-dir", default=None, help="Override Results root when using --latest")
        sp.add_argument(
            "--time-ref",
            choices=("absolute", "session", "trigger"),
            default="absolute",
            help="Origin for --start-ms/--end-ms: absolute (default), session start, or trigger point",
        )

    p_ana = sub.add_parser("analyze", help="Analyze current, bursts, and D0-D7 stats for a session")
    _add_session_args(p_ana)
    p_ana.add_argument("--start-ms", type=float, default=None)
    p_ana.add_argument("--end-ms", type=float, default=None)
    p_ana.add_argument("--buckets", type=int, default=60)
    p_ana.add_argument("--channels", default=None, help="Comma-separated channels, e.g. D0,D1")
    p_ana.add_argument("--burst-threshold-ma", type=float, default=None)
    p_ana.set_defaults(func=_cmd_analyze)

    p_win = sub.add_parser("window", help="Zoom into a time slice [start-ms, end-ms) at full 10 us resolution")
    _add_session_args(p_win)
    p_win.add_argument("--start-ms", type=float, required=True)
    p_win.add_argument("--end-ms", type=float, required=True)
    p_win.add_argument("--buckets", type=int, default=80)
    p_win.add_argument("--channels", default=None)
    p_win.add_argument("--raw-samples", action="store_true", help="Include sample-by-sample table")
    p_win.add_argument("--max-raw", type=int, default=300, help="Max raw sample rows returned (default: 300)")
    p_win.set_defaults(func=_cmd_window)

    p_edg = sub.add_parser("edges", help="List digital edges and measure inter-channel delays")
    _add_session_args(p_edg)
    p_edg.add_argument("--channels", default=None, help="Comma-separated channels (default: D0..D7)")
    p_edg.add_argument("--start-ms", type=float, default=None)
    p_edg.add_argument("--end-ms", type=float, default=None)
    p_edg.add_argument("--direction", choices=("rising", "falling", "either"), default="either")
    p_edg.add_argument("--limit", type=int, default=200)
    p_edg.add_argument("--from-ch", type=_parse_channel, default=None, help="Source channel for delay measurement")
    p_edg.add_argument("--from-edge", choices=("rising", "falling", "either"), default="rising")
    p_edg.add_argument("--to-ch", type=_parse_channel, default=None, help="Target channel for delay measurement")
    p_edg.add_argument("--to-edge", choices=("rising", "falling", "either"), default="rising")
    p_edg.set_defaults(func=_cmd_edges)

    p_cor = sub.add_parser("correlate", help="Measure per-pulse current/charge/energy correlated with D0-D7")
    _add_session_args(p_cor)
    p_cor.add_argument("--channel", type=_parse_channel, required=True, help="Digital channel (0..7 or D0..D7)")
    p_cor.add_argument("--level", type=int, choices=(0, 1), default=1, help="Active level to segment (default: 1)")
    p_cor.add_argument("--start-ms", type=float, default=None)
    p_cor.add_argument("--end-ms", type=float, default=None)
    p_cor.add_argument("--limit", type=int, default=50)
    p_cor.set_defaults(func=_cmd_correlate)

    p_exp = sub.add_parser("export", help="Export session to Samples CSV, Edges CSV, or VCD")
    _add_session_args(p_exp)
    p_exp.add_argument("--format", choices=("samples-csv", "edges-csv", "vcd"), required=True)
    p_exp.add_argument("--out", default=None, help="Output path (defaults inside Results session dir)")
    p_exp.add_argument("--start-ms", type=float, default=None)
    p_exp.add_argument("--end-ms", type=float, default=None)
    p_exp.add_argument("--channels", default=None, help="Channels for edges-csv / vcd (default: D0..D7)")
    p_exp.set_defaults(func=_cmd_export)

    p_cmp = sub.add_parser("compare", help="A/B compare two sessions (current, bursts, and Digital IO deltas)")
    p_cmp.add_argument("baseline_dir", help="Baseline PPK2 session directory")
    p_cmp.add_argument("target_dir", nargs="?", default=None, help="Target session directory (defaults to --latest)")
    p_cmp.add_argument("--latest", action="store_true", help="Compare baseline against the newest session")
    p_cmp.add_argument("--results-dir", default=None, help="Override Results root when using --latest")
    p_cmp.add_argument("--channels", default=None, help="Comma-separated D channels to compare")
    p_cmp.add_argument("--burst-threshold-ma", type=float, default=None)
    p_cmp.set_defaults(func=_cmd_compare)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_stderr_logging(args.verbose)
    try:
        data = args.func(args)
        _emit_json({"ok": True, **data}, compact=args.compact)
        return 0
    except runner.PortSelectionRequiredError as exc:
        logger.warning("ppk2_cli requires explicit port: %s", exc)
        _emit_json({"ok": False, **exc.to_error_payload()}, compact=args.compact)
        return 1
    except Exception as exc:
        logger.error("ppk2_cli failed: %s", exc, exc_info=True)
        _emit_json({"ok": False, "error": str(exc)}, compact=args.compact)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
