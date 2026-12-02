---
name: bandgap-ldo-bias-design
description: "Architect and size bandgap references (PTAT/CTAT, startup), LDO regulators (pass FET, PSRR, load-step stability), and constant-gm/cascode bias networks."
preferred: true
required_tools:
  - topology_search
  - topology_resolve
  - virtuoso_maestro
  - verification_dcop
  - verification_pvt
  - analog_optimize
examples:
  - "Design a 1.2V bandgap reference with startup circuit and <25 ppm/C temperature coefficient"
  - "设计带隙基准 BGR、低压差稳压器 LDO 或恒跨导偏置电路并检查启动与 PSRR"
metadata:
  stage: architecture_sizing
  domain: analog
---

# Bandgap Reference, LDO Regulator & Bias Network Design

Use this guide when designing self-biased analog infrastructure blocks (`BGR_REF`, `LDO_REG`, constant-`gm` / beta-multiplier / wide-swing cascode bias generators) where startup, zero-current dead states, PSRR, and load/temperature sweeps dominate sign-off.

## 1. Bandgap Reference (BGR) Design Equations & Checklist

- **First-order temperature cancellation**:
  `Vref = Vbe + K * Vt * ln(N)` where `Vt = k*T/q ≈ 25.85 mV` at `300 K`, `dVbe/dT ≈ -1.8 to -2.0 mV/K`, `dVt/dT ≈ +0.086 mV/K`.
  Choose `K = R2 / R1` and BJT emitter area ratio `N` (commonly `N = 8` for symmetric 3x3 common-centroid BJT array with center unit!) so `K * ln(N) ≈ 21–23`, giving `Vref ≈ 1.18–1.24 V` (or current-mode Banba divider for sub-1V supplies: `Vref = R3 * (Vbe/R_ctat + Vt*ln(N)/R_ptat)`).
- **Error amplifier offset amplification**:
  Input offset `Vos` scales to output as `delta_Vref ≈ (1 + R2/R1) * Vos`. Keep `N >= 8` to reduce required `R2/R1`, size error-amp diff pair with large `W*L`, and validate offset spread with `verification_mc`.
- **Mandatory Startup & Zero-State Verification**:
  - Self-biased PTAT loops ALWAYS have a stable zero-current operating point.
  - Include a startup injector that turns OFF cleanly once the core reaches nominal bias (verify startup leakage `< 1%` of core current at `ff` 125 °C).
  - Verify startup in transient with **slow VDD ramp** (e.g., `0 -> VDD` over `100 us` and `1 ms`) AND **fast VDD step** (`100 ns`), plus `ss` cold (`-40 °C`, `0.9*VDD`) — never rely on DC operating point alone!
- **Temperature Coefficient (TC)**:
  `TC (ppm/C) = (Vref_max - Vref_min) / (Vref_nom * (Tmax - Tmin)) * 1e6`.
  Sweep `-40 °C` to `125 °C` (`step <= 5 °C`) across `tt/ss/ff/sf/fs` via `verification_pvt`.

## 2. LDO Regulator Sizing & Stability Closure

- **Pass Transistor Sizing**:
  Size PMOS (or NMOS with charge pump) pass device for maximum load current `Iload_max` at minimum dropout `Vdo = Vin_min - Vout` at `ss` hot/cold worst case while maintaining `Vds_pass >= Vdsat_pass` (or documenting triode operation and degraded loop gain/PSRR).
- **Dominant vs. Load-Dependent Poles**:
  - Output pole `p_out = 1 / (2 * pi * (R_load || rds_pass) * C_out)` moves over decades from `Iload_min` (no-load!) to `Iload_max` (full-load!).
  - Pass-gate pole `p_gate = 1 / (2 * pi * R_ea * C_gate_pass)` can be large because `C_gate_pass` is big (`pF–10s of pF`).
  - **ESR zero** (cap-based LDO): `z_esr = 1 / (2 * pi * R_esr * C_out)` stabilizes the loop if placed near `GBW`, but excessive ESR worsens load-step droop; too little ESR collapses phase margin.
  - **Capless / internal-Miller LDO**: Check stability at **both** `Iload = Imin` (often `0` or `10 uA`, worst phase margin because `p_out` moves low) AND `Iload = Imax` (worst headroom & high-frequency pole).
- **Mandatory LDO Sign-Off Sweeps**:
  1. `stb` loop gain & phase margin across `(Iload_min, Iload_mid, Iload_max)` × `PVT`.
  2. Transient load step (`Imin -> Imax -> Imin`, fast edge e.g. `100 ns`) measuring undershoot, overshoot, and settling time.
  3. Line regulation (DC sweep of `Vin`) and AC **PSRR** (`10 Hz` to `100 MHz`) at `Iload_min` and `Iload_max`.
  4. Quiescent current (`Iq`) at zero load.

## 3. Constant-gm & Wide-Swing Cascode Bias Generators

- **Beta-multiplier (`gm = 2*(1 - 1/sqrt(K)) / R`)**:
  Verify loop gain of positive feedback path is `< 1` (by making `K = (W/L)_2 / (W/L)_1 = 4` with explicit resistor `R`) and add a startup circuit + bypass cap to avoid high-frequency instability.
- **Wide-swing cascode bias**:
  Generate `Vbias_casc` so main mirror transistors sit just above saturation (`Vds = Vdsat + 80–120 mV`) across `ss/ff`, preserving maximum output swing while maintaining cascode output impedance `gm * ro^2`.

## 4. Workflow Integration

1. Search reference seeds first via `topology_search` / `topology_resolve` (`BGR_REF`, `LDO_REG`).
2. Verify all branch currents and `Vds - Vdsat` margins with `verification_dcop`.
3. Run `virtuoso_maestro` for DC temp sweep, multi-load `stb`, transient startup/load-step, and PSRR; close corners with `verification_pvt` and center trim/compensation with `analog_optimize`.
