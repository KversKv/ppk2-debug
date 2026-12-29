---
name: ppk2-debug
description: >-
  Use this skill to control a Nordic Power Profiler Kit II (PPK II / PPK2) to
  capture 100 kS/s current waveforms and 8-channel Digital IO (D0-D7) in
  real time, trigger on GPIO edges or current spikes, correlate power with
  firmware events, compare A/B captures, and analyze saved PPK2 sessions to
  assist hardware/firmware debugging.
metadata:
  author: KversK
---

# Nordic PPK II Debug Skill

Capture synchronized **100 kS/s current (10 us resolution)** and **8-channel Digital IO (`D0`-`D7`)** from a Nordic Power Profiler Kit II (PPK II) via CLI, and inspect the trace with structured JSON analysis.

Self-contained pure Python (`pyserial` + `numpy`). Sessions are saved under `Results/PPK2_<serial>_<ts>/` (`raw.bin`, `current.bin`, `blocks.jsonl`, `manifest.json`).

## Invocation

Run `scripts/ppk2_cli.py` relative to this skill directory (or `ppk2-debug` if installed with `pip install -e .`). Every command prints machine-parseable JSON (`{"ok": true, ...}` or `{"ok": false, "error": "..."}`) to `stdout`; diagnostic logs go to `stderr`.

```bash
python scripts/ppk2_cli.py list
```

Pass `--mock` on `list` / `info` / `power` / `capture` to dry-run the entire workflow without hardware attached.

## Hardware Safety Rules (Mandatory)

1. **Confirm mode and voltage before energizing**:
   - **`ammeter`** (default, safest): External supply connects to PPK2 `VIN`, `VOUT` to DUT; `--vdd-mv` is calibration math only (never drives regulator).
   - **`source`**: `VIN` MUST NOT have an external supply; `VOUT` drives DUT at `--vdd-mv` (strict integer `800..5000` mV; confirm target voltage with the user if unsure).
2. **Explicit power control**:
   - `info` connects, reads calibration, and disconnects with **zero power change**.
   - `capture` defaults to `--power unchanged` (never toggles DUT power unexpectedly).
   - Passing `--power on` turns power/path ON for the capture and **automatically turns it OFF on exit** unless `--keep-power` is set.
   - **Important (Nordic PPK II USB CDC power hold)**: Nordic PPK II firmware cuts `VOUT` when the USB CDC serial port closes. `power --state on` without `--hold` closes the port immediately; pass **`power --state on --hold [--cycle-off-ms 800]`** to keep the port open and hold `Vsys` continuously energized until `stdin` closes (send `off` or `keep` on `stdin`, or close `stdin`, to exit).
3. **Digital IO reference**: `D0`-`D7` require the logic cable `GND` tied to DUT ground and `VCC` tied to DUT I/O rail (`1.6-5.5 V` input reference, not a power output). Pass `--unverified-logic` if the logic cable is not connected.

## Standard Debug Loop

1. **Discover & verify device**:
   ```bash
   python scripts/ppk2_cli.py list
   python scripts/ppk2_cli.py info
   ```
2. **Capture a trace** (inline JSON summary is returned automatically):
   - **Timed capture** (steady-state or periodic activity):
     ```bash
     python scripts/ppk2_cli.py capture --mode ammeter --vdd-mv 3300 --duration 2.0
     ```
   - **Digital-IO edge trigger** (capture around wakeup / IRQ / GPIO marker on `D0`):
     ```bash
     python scripts/ppk2_cli.py capture --mode ammeter --vdd-mv 3300 --capture triggered --trigger-ch D0 --trigger-edge rising --pre-ms 50 --post-ms 250 --timeout 15
     ```
   - **Current-threshold trigger** (capture when a spike exceeds 15 mA):
     ```bash
     python scripts/ppk2_cli.py capture --mode ammeter --vdd-mv 3300 --capture current-trigger --threshold-ma 15 --trigger-edge rising --debounce-us 50 --pre-ms 50 --post-ms 250 --timeout 15
     ```
   - **Power-on / boot inrush capture** (starts measuring with DUT OFF, enables power after 50 ms):
     ```bash
     python scripts/ppk2_cli.py capture --mode source --vdd-mv 3300 --power-on-after-ms 50 --duration 1.5
     ```
3. **Inspect overview & compare regressions**:
   - Check `power_action` / `output_closed`, `analysis.quality.clean`, `analysis.current` (`min/p5/median/mean/p99/max`, `sparkline`, charge, estimated energy), `analysis.bursts`, `analysis.digital_summary` (`active_channels`, `static_levels`, `logic_states` per bit-pattern avg current & time share), `analysis.digital`, and `analysis.profile`.
   - Re-analyze or A/B compare saved sessions:
     ```bash
     python scripts/ppk2_cli.py sessions
     python scripts/ppk2_cli.py analyze --latest --buckets 80
     python scripts/ppk2_cli.py compare Results/PPK2_<baseline> --latest
     ```
4. **Drill down at full 10 us resolution**:
   - **Zoom into a time window** (add `--raw-samples` for sample-by-sample rows; use `--time-ref trigger` on triggered captures to zoom with negative/positive ms around the trigger point):
     ```bash
     python scripts/ppk2_cli.py window --latest --start-ms 88 --end-ms 105 --channels D0,D1
     python scripts/ppk2_cli.py window --latest --time-ref trigger --start-ms -0.2 --end-ms 0.5 --channels D0,D1 --raw-samples
     ```
   - **List digital edges & measure inter-channel latency** (e.g. `D0` wakeup rising -> `D1` RF active rising):
     ```bash
     python scripts/ppk2_cli.py edges --latest --channels D0,D1 --from-ch D0 --from-edge rising --to-ch D1 --to-edge rising
     ```
   - **Per-pulse energy correlated with a GPIO pin** (charge/energy of every `D0 == 1` active window):
     ```bash
     python scripts/ppk2_cli.py correlate --latest --channel D0 --level 1
     ```
5. **Export when needed** (defaults inside the session folder under `Results/`):
   ```bash
   python scripts/ppk2_cli.py export --latest --format vcd --channels D0,D1
   python scripts/ppk2_cli.py export --latest --format edges-csv --channels D0,D1
   python scripts/ppk2_cli.py export --latest --format samples-csv --start-ms 88 --end-ms 105
   ```

## Interpreting Data Quality Fields

Always check `quality` before drawing conclusions:
- `quality.clean == true`: Zero counter gaps, zero gated burst frames, and normal completion.
- `quality.event_counts.gap` / `invalid_run`: Non-zero means USB stream had dropped or corrupted bytes; gated spans are masked as `NaN` so they never fabricate fake current spikes. Report `valid_i_coverage_pct` in your diagnosis.
- `quality.placeholder_hold_ms`: Firmware self-calibration (`adc=0`) periods held at last valid current. If significant during a timed capture, increase `--settle-ms` (e.g. `500`) and recapture.
- `quality.startup_trimmed_samples`: Leading calibration transient automatically trimmed before `t = 0`.

## Detailed Reference

For wiring checklists, firmware GPIO-marker debugging patterns, A/B regression workflows, and PPK2 hardware limits, read [references/debug_workflows.md](./references/debug_workflows.md).
