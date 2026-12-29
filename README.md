# ppk2-debug

An AI Agent Skill and JSON-first CLI for **Nordic Power Profiler Kit II (PPK II / PPK2)** — capture synchronized **100 kS/s current waveforms** and **8-channel Digital IO (`D0`–`D7`)**, trigger on GPIO edges or current spikes, correlate firmware events with power consumption, and run A/B power regression diffs.

Zero GUI dependencies, zero GPL dependencies — built cleanly on `pyserial` and `numpy`, licensed under **MIT**.

---

## Features

- **Synchronized Current + 8-Channel Logic (`100 kS/s`, `10 us` resolution)**: Records raw 32-bit PPK2 words alongside calibrated amperes (`R0`–`R4` auto-range switching filter).
- **Clean Data Integrity**:
  - Modulo-64 counter-run gating (`>= 32` consecutive samples) rejects transient USB non-sample byte bursts instead of fabricating fake mA/A spikes.
  - Firmware self-calibration (`adc=0`) settle delay, startup prefix trim, and explicit `placeholder_hold` quality accounting.
  - Crash-recoverable binary sessions (`raw.bin`, `current.bin`, `blocks.jsonl` with per-block CRC32, atomic `manifest.json`).
- **Four Capture Modes**:
  - `timed` — fixed-duration capture
  - `triggered` — software edge trigger on `D0`–`D7` (`rising` / `falling` / `either`) with pre/post window
  - `current-trigger` — debounced current-threshold crossing trigger with pre/post window
  - `--power-on-after-ms N` — start measuring with DUT OFF, then energize DUT mid-capture to record cold-boot inrush and GPIO bring-up
- **AI-Ready Structured JSON Analysis**:
  - `analyze` — quality report, percentiles (`min`/`p5`/`median`/`mean`/`p95`/`p99`/`max`), Unicode sparkline, automatic burst detection (handles both sparse spikes and 50% duty-cycle loads), per-GPIO pulse/current stats, and multi-bit `logic_states` power breakdown
  - `window` — full 10 us drill-down with `--time-ref absolute|session|trigger` and optional `--raw-samples`
  - `edges` — edge event table + inter-channel propagation delay statistics (`--from-ch` -> `--to-ch`)
  - `correlate` — per-pulse duration, average/peak current, charge (`uC`), and energy (`uJ`) segmented by a GPIO pin
  - `compare` — A/B regression diff across two sessions (sleep floor, mean power, bursts, and GPIO deltas)
  - `export` — `samples-csv`, `edges-csv`, and `vcd` (1 us timescale)
- **Built-in Hardware-Free Mock (`--mock`)**: Test every CLI command and AI workflow without physical hardware attached.

---

## Installation

### 1. Python Dependencies

Requires Python `>= 3.10`.

```bash
git clone https://github.com/KversKv/ppk2-debug.git
cd ppk2-debug
pip install -r requirements.txt
```

Or install as an editable package with the `ppk2-debug` console command:

```bash
pip install -e .
```

### 2. Use as an AI Agent Skill

Compatible with Antigravity, Claude Code, Codex, Trae, Cursor, and any tool supporting the `SKILL.md` standard.

Copy or clone this repository into your workspace's skills directory (for example `.agents/skills/ppk2-debug/` or `.claude/skills/ppk2-debug/`):

```bash
git clone https://github.com/KversKv/ppk2-debug.git .agents/skills/ppk2-debug
```

Then ask your AI agent things like:
- *"Check if a PPK2 is connected and measure 2 seconds of sleep current in ammeter mode at 3300 mV."*
- *"Trigger on D0 rising edge with 20 ms pre-trigger and 80 ms post-trigger, then measure energy per wakeup pulse and latency from D0 rising to D1 rising."*
- *"Compare our baseline capture against the latest capture and tell me if sleep current improved."*

---

## Quick Start (CLI)

Try it immediately with `--mock` (no hardware needed):

```bash
# 1. List devices and read calibration metadata
python scripts/ppk2_cli.py list --mock
python scripts/ppk2_cli.py info --mock

# 2. Capture 0.5 s of simulated 100 kS/s current + D0/D1 activity
python scripts/ppk2_cli.py capture --mock --mode source --vdd-mv 3300 --power on --duration 0.5

# 3. Correlate per-pulse energy with D0 == 1
python scripts/ppk2_cli.py correlate --latest --channel D0 --level 1

# 4. Measure D0 rising -> D1 rising delay
python scripts/ppk2_cli.py edges --latest --channels D0,D1 --from-ch D0 --from-edge rising --to-ch D1 --to-edge rising

# 5. Export logic waveform to VCD (open in GTKWave / Surfer / PulseView)
python scripts/ppk2_cli.py export --latest --format vcd --channels D0,D1
```

On real PPK II hardware, simply drop `--mock`:

```bash
# Safe read-only discovery (zero power change)
python scripts/ppk2_cli.py list
python scripts/ppk2_cli.py info

# Source Meter capture at 3.3 V (auto-disables output on completion)
python scripts/ppk2_cli.py capture --mode source --vdd-mv 3300 --power on --duration 2.0

# Current-threshold trigger (30 mA rising) + zoom around trigger at 10 us resolution
python scripts/ppk2_cli.py capture --mode ammeter --vdd-mv 3300 --capture current-trigger --threshold-ma 30 --pre-ms 20 --post-ms 80
python scripts/ppk2_cli.py window --latest --time-ref trigger --start-ms -0.5 --end-ms 2.0 --raw-samples
```

---

## Hardware Safety Notes

- **Ammeter mode (`--mode ammeter`, default)**: External supply -> `VIN`, `VOUT` -> DUT; `--vdd-mv` is used only for ADC calibration math and never drives the PPK2 regulator.
- **Source Meter mode (`--mode source`)**: Do **not** connect an external power supply to `VIN`. `--vdd-mv` strictly enforces integer `800..5000` mV.
- **Power ownership & USB CDC power hold**: `capture` defaults to `--power unchanged`. When `--power on` (or `--power-on-after-ms`) is used, output is automatically disabled on exit unless `--keep-power` is explicitly passed. Note that Nordic PPK II firmware cuts `VOUT` when the USB CDC serial port closes — use `power --state on --hold [--cycle-off-ms 800]` to keep the port open and hold `VOUT` continuously energized until `stdin` closes (`off` / `keep`).
- **Digital IO (`D0`–`D7`)**: Connect logic `GND` to DUT ground and logic `VCC` to the DUT I/O rail (`1.6–5.5 V` reference input, not a power supply).

---

## Testing

```bash
pip install -e ".[dev]"
pytest -v
ruff check .
```

## License

[MIT License](./LICENSE) (c) 2026 KversKv.
