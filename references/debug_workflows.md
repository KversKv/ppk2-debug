# PPK II Debug Workflows & Hardware Reference

Reference companion for [SKILL.md](../SKILL.md). Load when planning wiring, firmware instrumentation, or diagnosing subtle measurement artifacts.

## 1. PPK II Hardware Capabilities & Limits

| Parameter | Specification / Behavior | Debug Implication |
|---|---|---|
| Sample rate | Fixed `100 kS/s` (`10 us` / sample) | Good for MCU sleep/wake, RF bursts, audio frames, slow GPIO/UART (<= 9600 baud). Not suitable for 100 kHz I2C or MHz SPI decoding. |
| Current ranges | 5 auto-switched ranges (`R0`-`R4`), up to `1 A` | Single USB cable powers up to ~`500 mA`; `> 500 mA` requires external USB power port. |
| Source voltage | `800-5000 mV` integer | Strictly rejected outside range; no programmable current limit. |
| Digital inputs | `D0`-`D7` (8-bit bitmap per sample word) | Requires logic `GND` + `VCC` (`1.6-5.5 V` reference input). Never rely on floating pins. |
| Power persistence | PPK2 retains output/path state after serial close | Always run `power --state off` when finishing a `--keep-power` or `power --state on` session. |

## 2. Common Firmware / Hardware Debug Recipes

### A. Sleep Current Regression (Target uA Not Reached)
1. Capture 2-5 s in `ammeter` or `source` mode:
   ```bash
   python scripts/ppk2_cli.py capture --mode source --vdd-mv 3300 --power on --duration 3.0
   ```
2. Inspect `analysis.current`: compare `p5_ma` / `median_ma` (sleep floor) against `mean_ma` and `bursts`.
   - **High flat floor** (`p5_ma ~= mean_ma`, no bursts): Leakage path, un-gated peripheral, floating GPIO, pull-up fighting output, or debugger back-powering DUT.
   - **Clean floor + high mean**: Periodic wakeup too frequent or too long — check `analysis.bursts.median_period_ms` and `median_duration_ms`.
3. Zoom into a single wakeup burst with `window --latest --start-ms ... --end-ms ...` to check if current drops back to baseline immediately or has a long tail.

### B. Correlating Firmware States with GPIO Markers (`D0`-`D7`)
Instrument firmware to toggle spare GPIOs:
- `D0`: High while CPU is awake (low in deep sleep)
- `D1`: High during RF TX/RX or peripheral DMA
- `D2`: Pulse on IRQ / error handler / state transition

Then run:
1. Triggered capture on wakeup:
   ```bash
   python scripts/ppk2_cli.py capture --mode ammeter --vdd-mv 3300 --capture triggered --trigger-ch D0 --trigger-edge rising --pre-ms 20 --post-ms 80 --timeout 15
   ```
2. Measure per-wakeup charge & energy:
   ```bash
   python scripts/ppk2_cli.py correlate --latest --channel D0 --level 1
   ```
3. Measure latency from wakeup (`D0` rising) to RF active (`D1` rising):
   ```bash
   python scripts/ppk2_cli.py edges --latest --channels D0,D1 --from-ch D0 --from-edge rising --to-ch D1 --to-edge rising
   ```

### C. Catching Intermittent Current Spikes or Brownout/Reset Events
Use `current-trigger` when no spare GPIO is wired:
```bash
python scripts/ppk2_cli.py capture --mode ammeter --vdd-mv 3300 --capture current-trigger --threshold-ma 30 --trigger-edge rising --debounce-us 100 --pre-ms 50 --post-ms 200 --timeout 30
```
Follow up with `window --latest --time-ref trigger --start-ms -1 --end-ms 5 --raw-samples` to inspect the exact ramp profile and any coincident `D0`-`D7` transitions.

### D. Boot Sequence & Inrush Current Capture
Capture from cold power-off through power-on inrush and firmware bring-up:
```bash
python scripts/ppk2_cli.py capture --mode source --vdd-mv 3300 --power-on-after-ms 50 --duration 1.5
```
Check `t = 50 ms` onward with `window --latest --start-ms 45 --end-ms 150` to measure peak inrush, settling time, and first GPIO toggle latency after rail turn-on.

### E. A/B Firmware Power Regression Check
Capture baseline before a change, apply firmware tweak, capture again, then diff:
```bash
python scripts/ppk2_cli.py compare Results/PPK2_<baseline> --latest
```
Inspect `current_diff` (`p5_ma` sleep floor, `mean_ma`, `estimated_power_mw`), `burst_diff`, and `digital_diff` (per-GPIO duty and high/low current deltas). Also check `analysis.digital_summary.logic_states` when multiple GPIO pins encode a firmware state machine.

## 3. Known Hardware & Protocol Pitfalls (Handled by Engine)

1. **Counter-run gating**: Occasional non-sample USB byte bursts can mimic valid range codes and create fake mA/A spikes. The runner gates runs shorter than 32 consecutive modulo-64 counter samples and trims 32 edge words at discontinuities, marking them `gated` (`NaN`) rather than corrupting statistics.
2. **Self-calibration `adc=0` placeholders**: Sending `SET_POWER_MODE` / `REGULATOR_SET` triggers firmware self-calibration windows (~300 ms). The runner waits `--settle-ms` (default `350 ms`) before starting measurement, trims any remaining startup calibration prefix, and sample-holds unexpected mid-run placeholders while reporting `placeholder_hold_ms` in `quality`.
3. **Port selection on native OS & VDI passthrough**:
   - On native Windows/macOS/Linux, PPK2 exposes two USB CDC interfaces; `list` selects the primary data interface automatically and puts secondary interfaces in `other_candidates`. Pass `--port` explicitly if needed.
   - In **VDI / serial-port passthrough environments** (Citrix, VMware Horizon, RDP, Sangfor, etc.), redirected COM ports typically have **no USB VID/PID, description, or location metadata** (and may only appear in `HKLM\HARDWARE\DEVICEMAP\SERIALCOMM`). `list` returns all visible ports in `all_ports` / `available_ports` with `needs_user_port: true` without probing any port. Never blindly probe unknown COM ports — ask the user to specify the PPK2 port, then pass `--port COMx` (or set `PPK2_PORT=COMx`). If handshake fails on the chosen port, try the second COM port exposed by PPK2.
4. **Serial port exclusivity**: Close nRF Connect Power Profiler or any other serial client holding the PPK2 port before invoking `capture` / `info` / `power`. Offline analysis commands (`analyze`, `window`, `edges`, `correlate`, `compare`, `export`) work at any time without touching hardware.
