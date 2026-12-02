---
name: montecarlo-mismatch-yield
description: "Size analog devices for Pelgrom mismatch targets, execute Maestro Monte Carlo runs (N=30 screen to N=200 sign-off), and evaluate mean, sigma, Cp, Cpk >= 1.33, and yield via verification_mc."
preferred: true
required_tools:
  - verification_mc
  - virtuoso_maestro
  - eda_state_card
  - job_status
examples:
  - "Run a 200-sample Monte Carlo mismatch simulation on our OTA input offset and verify Cpk >= 1.33."
  - "帮我评估差分对和电流镜的失配方差，跑蒙特卡洛仿真并检查 mean、sigma、Cpk 和良率是否达标。"
metadata:
  stage: pvt_mc_verification
  domain: analog
---

# Monte Carlo Mismatch & Yield Verification

## When to Use
- When validating random offset (`Vos`), current-mirror ratio error, reference accuracy, CMRR/PSRR degradation, or yield of precision analog blocks.
- When sizing input differential pairs, active loads, and current mirrors to meet a specified `3-sigma` or `Cpk` yield budget before layout commitment.
- When distinguishing systematic bias asymmetry (`|mean|`) from random local device mismatch (`sigma`).

## Engineering Principles & Criteria

### Pelgrom Area-Scaling Law
Local random mismatch between identically laid-out devices scales inversely with the square root of active gate area (`W_eff * L_eff`):
- Threshold voltage mismatch: `sigma(dVth) = A_VT / sqrt(W_eff * L_eff)`
- Current-factor mismatch: `sigma(dBeta / Beta) = A_beta / sqrt(W_eff * L_eff)`
- Spatial separation adds a distance term (`S_VT * D`), which must be suppressed later via compact common-centroid layout.

### Dominant Circuit Contributors
1. **Differential pair with active current-mirror load** (input-referred offset variance):
   `sigma_Vos^2 ≈ sigma_dVth,in^2 + (Vov,in / 2)^2 * sigma_dBeta,in^2 + (gm,load / gm,in)^2 * [sigma_dVth,load^2 + (Vov,load / 2)^2 * sigma_dBeta,load^2]`
   - Keep `gm,load / gm,in` small (higher `Vov,load`, lower `Vov,in` in moderate inversion) so load mismatch is attenuated at the input.
   - Increase `W * L` on both the input pair and primary active load; increasing only `W` without sufficient `L` raises gate capacitance and hurts bandwidth for the same area gain.
2. **Current mirrors**:
   `sigma(dI / I)^2 ≈ sigma_dBeta^2 + (2 / Vov)^2 * sigma_dVth^2`
   - Increase `Vov` (`>= 150-250 mV` where headroom permits) and `L` (`>= 3x-5x L_min`) to suppress both `dVth` sensitivity and channel-length modulation (`lambda`) systematic error.

### Sample Sizing & Capability Gates
- **Quick screen (`N = 30`)**: Rapid early sanity check during sizing. Note that at `N = 30`, the 95% confidence interval on `sigma` is roughly `[0.80*s, 1.35*s]`, so never sign off on 30 samples alone.
- **Sign-off (`N >= 200`, low-discrepancy / Latin Hypercube sampling)**: Reliable tail and capability estimate.
- **Capability indices**:
  - `Cp = (USL - LSL) / (6 * sigma)` (spread relative to spec window)
  - `Cpk = min((USL - mean) / (3 * sigma), (mean - LSL) / (3 * sigma))` (accounts for centering)
  - Target `Cpk >= 1.33` (`4-sigma` margin, `>= 99.99%` projected yield) for production sign-off; `Cpk >= 1.0` (`3-sigma`, `99.73%`) as minimum prototype floor.

## PDK Statistical Model Requirements
- **Mismatch macro cells vs. plain primitives**:
  - Many PDKs attach statistical mismatch random variables only to dedicated mismatch macro cells (e.g., `<pdk>/nch_mismatch` and `<pdk>/pch_mismatch`) paired with the PDK's statistical mismatch model section.
  - Plain nominal MOS primitives can have **0 active mismatch random variables** (`SPECTRE-16010` / `Number of random variables: 0`), producing degenerate `std = 0.0` across all iterations.
  - Always choose the statistical section declared in the active PDK profile (`analog-copilot://pdk/<pdk_id>`) rather than a raw corner wrapper that omits the Spectre `stat` block declaration.
- **Composite multi-section PDK statistical models**:
  - When a PDK splits statistical models across active and passive sections (such as MOS mismatch plus companion resistor, capacitor, BJT, diode, and varactor sections), `virtuoso_maestro` preserves the configured companion sections automatically from the active PDK profile.
  - Verify that passive devices (e.g., poly/diff resistors and MOM/MIM capacitors) use symbol-backed PDK masters with valid CDF mappings and statistical model bindings.

## Step-by-Step Analog Copilot MCP Workflow
1. **Verify baseline state**: Call `eda_state_card` to confirm the active cellview, nominal pre-sim pass, and interaction mode.
2. **Configure Monte Carlo in Maestro**:
   - Call `virtuoso_maestro` (`action="update"`) with `run_mode="Monte Carlo Sampling"` and `mc_options` specifying sample count (`N=30` for screening, `N=200` for sign-off), sampling method (Latin Hypercube / low-discrepancy), seed, and variation mode (`mismatch` first to isolate local matching, then `all` for process+mismatch sign-off).
   - Ensure outputs include the exact scalar metrics (`dc_offset_v`, `ugbw_hz`, `phase_margin_deg`, mirror current ratio).
3. **Execute & monitor**: Call `virtuoso_maestro` (`action="run"`), poll `job_status` until terminal (do not resubmit blindly on timeout), and retrieve sample arrays via `virtuoso_maestro` (`action="results"`).
4. **Compute statistical capability**: Call `verification_mc` with `samples` (or `values`), `metric`, and `lsl` / `usl` (default `min_samples=30`; pass an explicit smaller `min_samples` such as `min_samples=10` only for quick smoke screens; default `target_cpk=1.33` applies automatically whenever spec limits are provided). Zero-variance (`std == 0.0`) arrays fail by default (`mc_zero_variance`) unless `allow_zero_variance=True` is explicitly set. Inspect returned `mean`, `sigma`, `cp`, `cpk`, quantiles, outliers, and `yield` pass/fail verdict.
5. **Decompose and remediate failures**:
   - **Zero variance (`std == 0.0` / `Number of random variables: 0` / `SPECTRE-16010`)**: Replace non-mismatch primitives with the PDK's mismatch macro cells (per `analog-copilot://pdk/<pdk_id>`) and verify the PDK's statistical mismatch model section is active before re-running.
   - **High `|mean|`, acceptable `Cp`, low `Cpk`**: Systematic offset — fix asymmetric drain voltages (`Vds` mismatch across mirror/load), insufficient loop gain, or bias skew before enlarging area.
   - **Small `|mean|`, low `Cp` / large `sigma`**: Random mismatch — scale `W` and `L` together by factor `k` (reduces `sigma` by `1/k` while keeping `W/L` constant) on the dominant contributor (`input pair` or `mirror load`), then re-verify `UGBW` and `PM`.
6. **Confirm sign-off run**: Re-run `N >= 200` in `virtuoso_maestro` and confirm `verification_mc` passes both `yield_pass` and `cpk_pass`.

## Diagnostic & Verification Checklist
- [ ] Mismatch models and PDK mismatch macro devices (where required by the active PDK profile) are active (`std > 0`, no `Number of random variables: 0` or `SPECTRE-16010`).
- [ ] Systematic shift (`|mean|`) is `< 0.5 * sigma` or explicitly budgeted inside `Cpk`.
- [ ] Screening (`N = 30`) was followed by full sign-off (`N >= 200`) on the final frozen schematic.
- [ ] Both `Cp` and `Cpk` meet target (`Cpk >= 1.33` for sign-off), and outlier samples were inspected for non-Gaussian clipping or region collapse.
- [ ] Area upsizing for matching did not violate bandwidth, phase margin, or capacitive load specs across PVT.

## Common Pitfalls
- **Seeing `sigma == 0` and assuming perfect matching**: Both `virtuoso_maestro` and `verification_mc` now reject `std == 0.0` (`mc_zero_variance`); this usually means plain nominal primitives were instantiated instead of the PDK's mismatch macro cells or the required statistical mismatch section was omitted.
- **Passing `< 30` samples to `verification_mc` without setting `min_samples`**: Defaults to `min_samples=30` and returns `not_evaluated` (`insufficient_samples`); pass `min_samples` explicitly for small smoke runs (`N < 30`) or run `N >= 30` / `N >= 200`.
- **Scaling area to fix a systematic offset**: Enlarging `W * L` shrinks `sigma` but does not remove a non-zero `mean` caused by `Vds` mismatch or finite gain.
- **Forgetting non-Gaussian tails**: If a transistor enters triode on extreme samples, the distribution becomes skewed and normal `Cpk` overstates true yield; always check empirical sample yield and outlier count.
- **Doubling `W` alone while holding `L` at `L_min`**: Raises parasitic capacitance and increases `gds` mismatch; scale both `W` and `L` when area is needed for precision mirrors.
- **Signing off on `N = 30` samples**: Small-sample variance uncertainty easily hides a `Cpk = 0.9` design behind an apparent `1.3` point estimate.
