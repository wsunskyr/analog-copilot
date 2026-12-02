---
name: maestro-measurement-formulas
description: "Write robust Maestro calculator measurement expressions for DC, AC, STB, Transient, Noise, PSRR, and CMRR, and interpret gainMargin nil/eval-err on unconditionally stable loops."
preferred: true
required_tools:
  - virtuoso_maestro
  - workflow_stage
  - skill_read
examples:
  - "Write Maestro output expressions for DC gain, UGBW, phase margin, gain margin, slew rate, and Idd"
  - "编写 Maestro 测量公式（直流增益、单位增益带宽、相位裕度、增益裕度、摆率、PSRR/CMRR）并解释 gainMargin eval err"
metadata:
  stage: maestro_measurements
  domain: analog
---

# Maestro Measurement Formulas & Scalar Metric Discipline

Every simulation output used for optimization, PVT sign-off, or `pre_vs_post` comparison MUST evaluate to a **compact scalar** (Rule-B discipline) with unambiguous units, sign convention, and explicit edge-case handling.

> **Reference Table**: Call `skill_read(name="maestro-measurement-formulas", resource="references/measurements.md")` for the full copy-ready formula catalog across DC, AC, STB, Transient, Noise, PSRR, and CMRR.

## 1. Core Expression Hygiene Rules

1. **Always bind the analysis explicitly**: Use `VDC("/net")`, `IDC("/VSRC/PLUS")`, `VF("/net")` (AC), `VT("/net")` (Tran), and `getData("loopGain" ?result "stb")` rather than ambiguous unqualified `v("/net")` expressions when multiple analyses exist in one test.
2. **Match pre-sim and post-sim supply current probes**:
   - Pre-sim schematic: `abs(IDC("/<VSRC>/PLUS"))` (taking `abs()` removes source polarity sign ambiguity).
   - Post-sim DSPF / netlist: match the exact supply source instance terminal (`<VSRC>:p` or `<VSRC>:1`) and apply `abs(...)` in the same units (`A`).
3. **Avoid brittle zero-crossing failures**:
   - Check signal direction (`"rising"` vs `"falling"`), threshold midpoint (`(Vhigh + Vlow)/2`), and valid time window (`clip(VT("/VOUT") t_start t_stop)`) before calling `cross`, `delay`, `riseTime`, `slewRate`, or `settlingTime`.
   - For `unityGainFreq` / `bandwidth`, ensure the sweep range covers well below the dominant pole (`1 Hz` or `10 Hz`) and at least `5x–10x` above expected `UGBW` (`1 GHz–10 GHz`).

## 2. Why `gainMargin` Returns `nil` or `eval err` (CRITICAL!)

Do **NOT** panic or assume a broken testbench when `gainMargin` reports `nil` or `eval err` while `phaseMargin` is healthy (e.g., `65–89 deg`):

- **Physics**: `gainMargin` is defined as `-|LG(f_180)|_dB` evaluated at the frequency `f_180` where loop phase crosses `-180 deg` (or `0 deg` in Maestro's shifted `180 + angle` convention).
- **Unconditionally stable / single-pole loops**: In a strongly dominant-pole OTA or heavily compensated Miller opamp, loop phase may asymptote toward `-90 deg` (or stay above `-175 deg` across the entire frequency sweep), **never crossing the phase-reversal point**!
- Because no crossing frequency `f_180` exists in the sweep range, the calculator's `gainMargin(...)` function has no intersection and returns `nil` / `eval err`.
- **Verification checklist**:
  1. Check `phaseMargin`, `loopGain_dc_dB`, and `UGBW` from the same `stb` result.
  2. Check minimum loop phase (`ymin(phaseDegUnwrapped(getData("loopGain" ?result "stb")))`) across the sweep: if phase never drops past `-180 deg` (and `phaseMargin > 45 deg`), the loop has **no phase crossover** (`gainMargin = no_phase_crossover / > sweep_bound`), NOT a simulation crash!
  3. Extend the `stb` stop frequency (e.g., to `10 GHz`) if you need to locate the high-frequency parasitic phase crossing explicitly; otherwise record `gain_margin_status = "no_phase_crossover"` faithfully without fabricating a numeric dB value.

## 3. Essential Quick-Reference Formulas (IC26.1 Verified)

| Metric | Analysis | Standard IC26.1 Verified Expression |
|---|---|---|
| Supply Current (un-swept DC OP) | `dc` (`saveOppoint: true`) | `abs(IDC("/V_VDD/PLUS"))` *(dataset `"dcOp"`; do NOT use `v(... ?result "dc")` or `VS(...)` without a sweep!)* |
| Static Power (un-swept DC OP) | `dc` (`saveOppoint: true`) | `abs(IDC("/V_VDD/PLUS")) * VDC("/VDD")` |
| Swept DC Node / Tracking Error | `dc` (`designVar: "VCM"`, `start/stop/step`) | `value(VS("/VOUT") 0.45)` and `ymax(abs(VS("/VOUT") - VS("/VINP")))` *(or `v("/VOUT" ?result "dc")`)* |
| Open-Loop DC Gain (dB) | `ac` | `value(dB20(VF("/VOUT") / (VF("/VINP") - VF("/VINN"))) 10)` or `ymax(dB20(VF("/VOUT")))` |
| Open-Loop UGBW (Hz) | `ac` | `cross(dB20(VF("/VOUT") / (VF("/VINP") - VF("/VINN"))) 0 1 "falling")` |
| STB Loop DC Gain (dB) | `stb` (`iprobe` or `diffstbprobe`) | `value(dB20(getData("loopGain" ?result "stb")) 10)` *(or `db(mag(getData("loopGain" ?result "stb")))`)* |
| STB Phase Margin (deg) | `stb` | `phaseMargin(getData("loopGain" ?result "stb"))` *(preferred on IC26.1; `getData("phaseMargin" ?result "stb_margin")` can return `eval err` when `stb_margin` has no margin summary)* |
| STB Loop UGBW (Hz) | `stb` | `cross(dB20(getData("loopGain" ?result "stb")) 0 1 "falling")` |
| STB Gain Margin (dB) | `stb` | `gainMargin(getData("loopGain" ?result "stb"))` *(may be `nil`/`eval err` if phase never crosses `-180 deg`; check `ymin(phaseDegUnwrapped(getData("loopGain" ?result "stb")))`)* |
| Output Spot Noise (V/rtHz) | `noise` (`outType: "voltage"`, `p`, `n`) | `value(getData("out" ?result "noise") 10k)` *(IC26.1 verified: `117.6 nV/rtHz`)* |
| Input-Referred Spot Noise (V/rtHz) | `noise` (requires `inType: "voltage"`, `inVsrc: "/V_IN_AC"`) | `value(getData("in" ?result "noise") 10k)` *(verify `iprobe=<VSRC>` appears in `input.scs`; if omitted, `"in"` gives `eval err`)* |
| Output Integrated RMS Noise (Vrms) | `noise` | `sqrt(integ(getData("out" ?result "noise")**2 1 10M))` *(IC26.1 verified: `66.28 uVrms`)* |
| Transient Overshoot (%) | `tran` | `((ymax(clip(VT("/VOUT") 50n 450n)) - value(VT("/VOUT") 440n)) / (value(VT("/VOUT") 440n) - value(VT("/VOUT") 40n))) * 100` |
| Max Rising / Falling Slew Rate (V/s) | `tran` | `ymax(deriv(clip(VT("/VOUT") 50n 100n)))` and `abs(ymin(deriv(clip(VT("/VOUT") 450n 500n))))` *(robust alternative when `slewRate(... nil ...)` returns `eval err`)* |
| Explicit-Threshold Rise / Settling Time (s) | `tran` | `cross(VT("/VOUT") v_90 1 "rising") - cross(VT("/VOUT") v_10 1 "rising")` and `cross(abs(VT("/VOUT") - v_final) tol_V 1 "falling") - t_step` |

## 4. IC26.1 Analysis Options & Parameter Sweeps Recipes

1. **DC Operating Point vs. Swept DC (`dc`)**:
   - Un-swept DC OP: `{"dc": {"saveOppoint": true}}` -> use `VDC(...)`, `IDC(...)`, `OP(...)` (dataset `"dcOp"`).
   - Design-variable DC sweep: `{"dc": {"designVar": "VCM", "start": "0.2", "stop": "0.7", "step": "0.025", "saveOppoint": true}}` -> ALWAYS use `"designVar"` (NOT `"param"`) to sweep a Maestro design variable!
   - `oppoint_devices`: at most **20** device paths per test (leading `/` auto-normalized; empty `[]` treated as omitted).
2. **STB Single-Ended vs. Differential (`stb`) & `iprobe` Polarity Sign Check**:
   - Single-ended (`analogLib/iprobe`, instance `IPRB0`): `{"stb": {"probe": "/IPRB0", "start": "1", "stop": "10G", "dec": "20"}}`.
   - **CRITICAL `iprobe` polarity sign convention**: Wire `IPRB0.PLUS` toward the low-impedance driver/output (`VOUT`) and `IPRB0.MINUS` toward the feedback network / inverting input (`FB_NODE -> VINN`). Reversing `PLUS`/`MINUS` negates the measured Tian/Middlebrook `loopGain` by **180°**, producing an apparent inverted low-frequency phase (`±180°` instead of `0°`) and a bogus/negative `phaseMargin` even on a stable loop! Always verify low-frequency phase with `value(phaseDeg(getData("loopGain" ?result "stb")) 10)` (should be near `0°` for negative feedback; if near `±180°`, flip `iprobe` `PLUS`/`MINUS` orientation and re-run).
   - Differential (`analogLib/diffstbprobe`, terminals `IN1`, `IN2`, `OUT1`, `OUT2`, instance `DIFFPRB0`):
     `{"stb": {"stbProbeMode": "differential", "probeType": "Probe Instance", "probe": "/DIFFPRB0", "localgnd": "/gnd!", "start": "1", "stop": "10G", "dec": "20"}}`.
   - Match the exact schematic instance name (`"/DIFFPRB0"`, never `:probe` or a guessed name).
3. **Noise Analysis (`noise`)**:
   - Voltage output + voltage input reference:
     `{"noise": {"start": "1", "stop": "100M", "dec": "20", "outType": "voltage", "p": "/VOUT", "n": "/gnd!", "inType": "voltage", "inVsrc": "/V_IN_AC"}}` (or `"oprobe"` for current noise output).
4. **Global Parameter `sweeps` (`virtuoso_maestro` top-level `sweeps`)**:
   - Range: `{"CL": {"start": "100f", "stop": "2p", "step": "100f"}}` (or `"100f:100f:2p"`).
   - List: `{"CL": ["100f", "500f", "2p"]}` (or `{"CL": {"values": ["100f", "500f", "2p"]}}`).
   - Do **not** also list a globally swept variable inside `tests[].vars` (single variable scope).

## 5. Verification Workflow

1. Configure outputs in `virtuoso_maestro` with explicit scalar names, units, and spec targets.
2. Run nominal verification first; any non-`gainMargin` `'eval err'` now fails verification explicitly (`eval_errors` + `verification_status="failed"`). Distinguish true expression bugs (wrong dataset `"dc"` vs `"dcOp"`, missing `iprobe`, `nil`-bound `riseTime`/`settlingTime`) from physical non-crossings (`unbounded_gain_margin_outputs`).
3. Freeze the exact expression set into `workflow_stage` (`pre_baseline`) before layout so `post_sim` evaluates identical formulas.
