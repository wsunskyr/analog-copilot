---
name: analog-testbench-stimulus
description: "Construct unified single-testbench (<dut>_tb) setups with RFB/CFB mode switching, iprobe STB loops, AC/DC/Tran/Noise/PSRR/CMRR stimuli, and consistent ground references."
preferred: true
required_tools:
  - virtuoso_schematic_draw
  - virtuoso_maestro
  - workflow_stage
examples:
  - "Build a single analog testbench with RFB/CFB feedback switching and iprobe for DC, AC, STB, and Tran"
  - "搭建运放单测试台，配置 RFB/CFB 开闭环切换、iprobe 环路稳定性探针与激励源"
metadata:
  stage: schematic_testbench
  domain: analog
---

# Analog Testbench Architecture & Stimulus Discipline

A single, deterministic `<dut>_tb` schematic shared across `pre_sim` and `post_sim` eliminates testbench drift and guarantees apples-to-apples parasitic comparison.

## 1. Unified Single-Testbench Topology (`<dut>_tb`)

For an operational amplifier or feedback block (`VINP`, `VINN`, `VOUT`, `IBIAS`, `VDD`, `VSS`):

1. **Ground & Supply Integrity**:
   - Connect `VSS` and all source negative terminals directly to ground net `"VSS"` or global `"gnd!"` (`ground_net="gnd!"`, Spectre node `0`) without needing a separate `analogLib/gnd` device instance.
   - Use exact `analogLib` CDF parameter names: `analogLib/vdc` uses `vdc="1.2"` (NOT `voltage`), `analogLib/cap` uses `c="1p"` (NOT `capacitance`), `analogLib/res` uses `r="10k"` (NOT `resistance`), and `analogLib/idc` uses `idc="20u"` (NOT `current`).
   - Instantiate named supply sources (`VDD_SRC` / `V0`, `VCM_SRC`, `VIN_DIFF`, `IBIAS_SRC`) so supply current probes (`/<VSRC>/PLUS` in pre-sim, `<VSRC>:p` or `<VSRC>:1` in post-sim) stay unambiguous.
   - Add an AC magnitude (`ac=1`, `dc=VDD`) on `VDD_SRC` only inside the dedicated PSRR test (keep `ac=0` during differential AC tests!).
2. **Closed-Loop / Open-Loop Switching (`RFB` / `CFB`) + `iprobe`**:
   - Wire feedback path as: `VOUT -> IPRB0 (analogLib/iprobe) -> feedback_node -> RFB -> VINN`.
   - Connect `CFB` from `VINN` to `VCM` (or `gnd!` AC ground) so at DC the amplifier self-biases at its exact closed-loop operating point, while at AC frequencies above `1/(2*pi*RFB*CFB)` the loop opens cleanly!
   - **Per-test variable contract** (ALWAYS set `RFB` and `CFB` inside each test's `tests[].vars` so global variables never shadow per-test overrides):

| Test | `RFB` | `CFB` | Stimulus Source | Purpose |
|---|---|---|---|---|
| `dc` / `dcop` | `"1"` | `"0"` (or `"1a"`) | `VCM` DC bias, `VIN_AC=0` | Closed-loop operating point, headroom, `Idd`, offset |
| `stb` | `"1"` | `"0"` (or `"1a"`) | `iprobe` (`IPRB0`) | True Tian/Middlebrook loop gain, `phaseMargin`, `gainMargin`, `UGBW` |
| `ac_ol` | `"1G"` | `"1"` (`1 F`) | `VIN_AC` (`ac=1`) | Open-loop `DC_Gain`, `UGBW`, pole/zero inspection (`f_cut ≈ 0.16 nHz`) |
| `tran_step` | `"1"` | `"0"` (or `"1a"`) | `vpulse` on `VINP` (`100 mV` small-step & large-signal slew step) | Settling time, overshoot, slew rate (`SR+`, `SR-`) |
| `psrr` | `"1"` | `"0"` (or `"1a"`) | `VDD_SRC` (`ac=1`), `VIN_AC=0` | Closed-loop / open-loop supply rejection `VDD -> VOUT` |
| `cmrr` | `"1G"` (or matched bridge) | `"1"` | Common-mode `ac=1` on both `VINP` and `VINN` | Differential gain divided by common-mode gain |
| `noise` | `"1"` | `"0"` (or `"1a"`) | Output probe `VOUT`, input ref `VIN_AC` | Input-referred spot & integrated thermal + `1/f` noise |

> **CRITICAL RULE**: Never leave `CFB="1"` (`1 Farad`) active in `stb` or `tran` tests! A `1 F` capacitor shorts `VINN` to AC ground, killing closed-loop feedback and producing fake transient/STB results.

### 1.1 Differential Stability Probe (`analogLib/diffstbprobe`) & `noise` / `dc` Setup (Virtuoso / Spectre)

- **Single-ended `stb` (`analogLib/iprobe`)**:
  - Terminals: `PLUS`, `MINUS` (no CDF parameters). Wire `VOUT -> IPRB0.PLUS`, `IPRB0.MINUS -> FB_NODE` (driver/output on `PLUS`, feedback/inverting input on `MINUS`). Reversing `PLUS`/`MINUS` flips `loopGain` by 180° and corrupts `phaseMargin` — verify low-frequency loop phase is near `0°` (not `±180°`).
  - Maestro analysis dict: `{"stb": {"probe": "/IPRB0", "start": "1", "stop": "10G", "dec": "20"}}`.
- **Differential `stb` (`analogLib/diffstbprobe`)**:
  - **Exact OA terminal names are UPPERCASE**: `IN1`, `IN2`, `OUT1`, `OUT2` (NOT `in1`/`out1`).
  - Wire `IN1`/`IN2` to output feedback side (e.g. `VOUTP`/`VOUTN`, or `VOUT`/`VCM_NET`) and `OUT1`/`OUT2` to input feedback side (`VINN`/`VINP`).
  - Maestro analysis dict (probe MUST match exact schematic instance name, e.g. `DIFFPRB0` -> `"/DIFFPRB0"`, never `:probe`):
    ```json
    {"stb": {"stbProbeMode": "differential", "probeType": "Probe Instance", "probe": "/DIFFPRB0", "localgnd": "/gnd!", "start": "1", "stop": "10G", "dec": "20"}}
    ```
  - Measure loop gain with `value(dB20(getData("loopGain" ?result "stb")) 10)`, `phaseMargin(getData("loopGain" ?result "stb"))`, and `gainMargin(getData("loopGain" ?result "stb"))`.
- **Noise analysis (`noise`)**:
  - Voltage output (`p`, `n`) + voltage input source (`inVsrc`):
    `{"noise": {"start": "1", "stop": "100M", "dec": "20", "outType": "voltage", "p": "/VOUT", "n": "/gnd!", "inType": "voltage", "inVsrc": "/V_IN_AC"}}` (or `"oprobe"` for current noise output).
- **DC Operating Point vs. DC Variable Sweep (`dc`)**:
  - Un-swept DC OP: `{"dc": {"saveOppoint": true}}` (use `VDC(...)`, `IDC(...)`, `OP(...)`, max 20 `oppoint_devices` per test).
  - Swept DC design variable: `{"dc": {"designVar": "VCM", "start": "0.2", "stop": "0.7", "step": "0.025", "saveOppoint": true}}` (use `"designVar"`, NOT `"param"`!).
- **Global parameter `sweeps`**:
  - Range: `{"CL": {"start": "100f", "stop": "2p", "step": "100f"}}` or `"100f:100f:2p"`.
  - List: `{"CL": ["100f", "500f", "2p"]}` or `{"CL": {"values": ["100f", "500f", "2p"]}}`.
  - Keep swept variable out of `tests[].vars`.

## 2. Stimulus Source Configuration Pitfalls

- **`vsin` vs `vpulse` DC offset**: Always explicitly set the DC component (`dc=VCM`) on AC/transient sources (`vsin`, `vpulse`, `vpwl`). Leaving `dc` blank can default to `0 V`, collapsing the input stage into cutoff during DC/AC/STB!
- **Rise/fall time on `vpulse`**: Never use `tr=0` or `tf=0`; set realistic finite edges (`1 ns`–`10 ns`) to avoid numerical ringing and timestep-too-small errors.
- **Load realism**: Attach explicit capacitive load `CL` (and resistive load `RL` if specified) to `VOUT`, parameterized as testbench variables so corner/load sweeps never edit the schematic.
- **Current bias polarity (`idc`)**: Verify arrow direction (`PLUS -> MINUS`): an `idc` sourcing current INTO `IBIAS` connects `PLUS` to `VDD` and `MINUS` to `IBIAS`; sinking current connects `PLUS` to `IBIAS` and `MINUS` to `gnd!`. Verify sign in `verification_dcop` immediately!
- **PDK device & mismatch selection**: Before building Monte Carlo testbenches, check `analog-copilot://pdk/<pdk_id>` to confirm whether statistical simulation requires dedicated PDK mismatch macro cells (such as `<pdk>/nch_mismatch` and `<pdk>/pch_mismatch`) paired with the PDK's statistical mismatch section (plain nominal primitives can yield zero variance), and verify that passive cells (such as poly/diff resistors and MOM/MIM capacitors) have valid schematic symbols and CDF parameter mappings.

## 3. Freezing the Testbench Contract

1. Author `<dut>_tb` via `virtuoso_schematic_draw` and confirm `schCheck=0/0`.
2. Verify per-test variable readback in `virtuoso_maestro` (`RFB`, `CFB`, `VDD`, `VCM`, `CL`, `IBIAS`) before launching runs.
3. Freeze `tb_snapshot` and `pre_baseline` through `workflow_stage` so `post_sim` replays the exact same `<dut>_tb` with only the DUT view switched to extracted DSPF.
