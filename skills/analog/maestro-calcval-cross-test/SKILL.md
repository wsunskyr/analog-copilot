---
name: maestro-calcval-cross-test
description: "Compose cross-test Maestro calculations using calcVal (CMRR, PSRR, bias calibration, pre-vs-post deltas) while avoiding dependency cycles, corner misalignment, and nil propagation."
preferred: true
required_tools:
  - virtuoso_maestro
  - verification_pvt
  - workflow_stage
examples:
  - "Combine AC differential gain and common-mode gain across two Maestro tests using calcVal for CMRR"
  - "使用 calcVal 在 Maestro 跨测试计算 CMRR、PSRR 或前一级直流偏置校准值"
metadata:
  stage: maestro_measurements
  domain: analog
---

# Cross-Test Calculations (`calcVal`) in Maestro

Use `calcVal` to combine outputs across separate Maestro tests (for example, `CMRR = Av_diff - Av_cm`, `PSRR = Av_diff - Av_vdd`, or passing a calibrated `Vbias` / `Vos` from a `dc` calibration test into `ac`/`tran` tests) without duplicating schematics.

## 1. Standard `calcVal` Syntax & Patterns

- **Cross-test scalar reference**:
  `calcVal("Av_diff_dB" "AC_DIFF_TEST") - calcVal("Av_cm_dB" "AC_CM_TEST")`
- **Corner-aligned cross-test combination** (for multi-corner PVT):
  Maestro automatically matches each corner point of the consumer test with the identically named corner point of the producer test when both tests share the same corner set.
- **Explicit corner override** (e.g., comparing worst corner against nominal baseline):
  `calcVal("UGBW" "STB_TEST") / calcVal("UGBW" "STB_TEST" ?cornerName "Nominal")`
- **Variable calibration injection**:
  Bind a downstream test variable (e.g., `VOS_COMP`) to `calcVal("Vos_dc" "DC_CAL_TEST")` so `tran` or `ac` runs automatically after `DC_CAL_TEST` completes.

## 2. Five `calcVal` Traps & Mandatory Guards

1. **Unaligned corner or sweep grids**:
   - If `AC_DIFF_TEST` runs corners `{tt, ss, ff}` and `AC_CM_TEST` runs only `{tt}`, `calcVal` returns `eval err` on `ss` and `ff`.
   - **Fix**: Keep identical corner lists and sweep variables across all coupled tests, or pass explicit `?cornerName` / `?matchParams` when intentionally referencing a single nominal anchor.
2. **Waveform vs. scalar mismatch**:
   - Subtracting two AC waveforms across tests (`calcVal("Av_diff_wf" ...)` - `calcVal("Av_cm_wf" ...)`) fails or produces NaN if their frequency grids (`start`, `stop`, `dec`) differ!
   - **Fix**: Either match frequency grids identically OR reduce each producer output to a clean scalar first (e.g., `Av_diff_dc_dB`, `Av_cm_dc_dB`, `Av_cm_1MHz_dB`) before combining via `calcVal` (preferred under Rule-B!).
3. **Circular test dependencies**:
   - Test A referencing `calcVal(..., "Test_B")` while Test B references `calcVal(..., "Test_A")` deadlocks scheduling.
   - **Fix**: Keep the test graph a strict DAG: `DC_CAL -> AC/STB/CMRR/PSRR/TRAN -> SUMMARY`.
4. **Silent `nil` / `eval err` propagation**:
   - If the upstream test fails or its output name is misspelled (case-sensitive!), every downstream `calcVal` expression fails with `eval err`.
   - **Fix**: Verify the exact producer test name and output name in `virtuoso_maestro` setup readback before launching multi-corner sweeps.
5. **Disabled upstream test**:
   - Disabling `AC_DIFF_TEST` while leaving `CMRR_TEST` enabled breaks `calcVal` unless referencing a specific prior history (`?historyName`). Keep upstream dependencies enabled in every active run plan.

## 3. Verification Checklist

- Confirm DAG ordering and exact output names via `virtuoso_maestro`.
- Run a single nominal point first to verify all `calcVal` expressions evaluate to finite numbers before expanding to full `verification_pvt` or `verification_mc` matrices.
- Never extrapolate or synthesize missing `calcVal` corners; report failed or missing producer points verbatim.
