---
name: opamp-compensation-sizing
description: "Design and size single-stage, folded-cascode, and two-stage Miller operational amplifiers with pole-zero compensation, slew rate, and stability closure."
preferred: true
required_tools:
  - topology_search
  - topology_resolve
  - eda_architecture_select
  - analog_optimize
  - virtuoso_maestro
examples:
  - "Size a two-stage Miller opamp for 60 dB DC gain, 20 MHz GBW, and >60 deg phase margin"
  - "设计二级米勒补偿运放并计算补偿电容 Cc、调零电阻 Rz 与偏置电流"
metadata:
  stage: architecture_sizing
  domain: analog
---

# OpAmp Architecture Selection, Compensation & Sizing

Use this methodology to select an amplifier topology, derive closed-form compensation targets, and converge on robust stability across PVT and post-layout parasitics.

## 1. Topology Selection Matrix

Query `topology_search` / `topology_resolve` (and `eda_architecture_select` when user approval is needed) using these trade-offs:

| Topology | DC Gain | Output Swing | Load Drive | Compensation Complexity | Best Fit |
|---|---|---|---|---|---|
| 5-Transistor OTA (`OTA5T`) | Low–Moderate (`25–40 dB`) | Wide (`VDD - 2*Vov`) | Capacitive | Self-compensated by `CL` | High-speed buffers, comparators, coarse loops |
| Telescopic Cascode | High (`55–75 dB`) | Narrow (4–5 stacked `Vov`) | Capacitive | Self-compensated by `CL` | Low-power, high-speed, limited swing |
| Folded Cascode | High (`55–75 dB`) | Moderate (`VDD - 4*Vov`) | Capacitive | Self-compensated by `CL` | Wide input CM range + high gain + single-pole stability |
| Two-Stage Miller (`Cc + Rz`) | High (`65–95 dB`) | Rail-to-rail (`VDD - 2*Vov`) | Capacitive / moderate resistive | Requires `Cc` + RHP-zero nulling `Rz` | General-purpose high-gain + wide-swing opamps |

## 2. Two-Stage Miller Compensation Equations

Let stage-1 transconductance be `gm1`, stage-2 transconductance be `gm2`, output load be `CL`, stage-1 output capacitance be `C1`, and compensation network be series `Cc` + `Rz`:

- **Gain-Bandwidth Product**:
  `GBW = gm1 / (2 * pi * Cc)`
- **Dominant Pole**:
  `p1 ≈ 1 / (2 * pi * R1 * gm2 * R2 * Cc)`
- **Non-Dominant Output Pole**:
  `p2 ≈ gm2 / (2 * pi * (CL + C1 + CL*C1/Cc))`  (simplifies to `gm2 / (2 * pi * CL)` when `Cc >> C1`)
- **Feedforward Zero (with nulling resistor `Rz`)**:
  `z1 = 1 / (2 * pi * Cc * (1/gm2 - Rz))`
  - Without `Rz` (`Rz = 0`): RHP zero at `+gm2 / (2*pi*Cc)` adds **negative phase shift**, severely degrading phase margin.
  - Infinite-zero cancellation: `Rz = 1 / gm2` removes the RHP zero.
  - LHP pole-zero cancellation: `Rz ≈ (1 / gm2) * (1 + (CL + C1) / Cc)` moves `z1` into the LHP to cancel `p2`, boosting phase margin by `15–25 deg`.
- **Stability Ratio Guideline (for `PM >= 60 deg` across corners)**:
  - Set `p2 >= 2.2 * GBW` (target `3 * GBW` pre-layout to absorb post-layout parasitic capacitance).
  - Consequently: `gm2 / gm1 >= 2.5 * (CL / Cc)` (and choose `Cc >= 0.22 * CL` as a starting seed).
- **Slew Rate Constraint**:
  - `SR = Itail / Cc` (ensure `Id_stage2 >= SR * (CL + Cc)` so the second stage does not slew-limit asymmetrically).
- **Systematic Offset Elimination**:
  - Match stage-1 active load current density to stage-2 driver:
    `(W/L)_M6 / (W/L)_M4 = 2 * Id_stage2 / Itail` (so `Vds4 ≈ Vgs6` at zero differential input).

## 3. Sizing & Optimization Sequence

1. **Set budgets with margin**: Target `+6 dB` gain margin, `+10 deg` phase margin (`>= 65–70 deg` nominal for a `60 deg` sign-off spec), and `+20%` GBW margin to survive `ss` corner and PEX parasitics.
2. **Establish `gm/Id` seed**: Apply `gmid-device-characterization` to pick `L`, `gm/Id`, and widths for input pair, mirror loads, tail current source, and output stage.
3. **Verify DCOP & systematic offset**: Run `virtuoso_maestro` (`dc` + `stb` + `ac`) and `verification_dcop` before optimizing. Confirm every active device is in saturation (`Vds - Vdsat >= 80 mV`) and `Vout_dc` sits near mid-rail under unity-gain feedback.
4. **Check `Rz` tracking**: Implement `Rz` as a triode MOS or process-tracked resistor so `Rz * gm2` stays stable across `ss`/`ff` and temperature; verify `gainMargin` and `phaseMargin` across corners via `verification_pvt`.
5. **Center with `analog_optimize`**: Parameterize `W_in`, `W_out`, `Cc`, `Rz`, `Ibias` with hard constraints on `phase_margin_deg`, `dc_gain_db`, `ugbw_hz`, `idd`, and saturation margin.

## 4. Common Stability Pitfalls

- **Over-aggressive LHP zero**: Placing `z1` below `GBW` creates a pole-zero doublet that looks great in AC phase margin (`> 70 deg`) yet causes slow exponential settling tails in closed-loop step transient! Always verify step settling alongside `stb`.
- **Mirror pole neglect**: In 5T/Miller opamps, the current-mirror pole `p_mirror = gm_load / (2*pi*(Cgs3 + Cgs4))` degrades phase margin if `L_load` is excessively long. Keep `p_mirror >= 5 * GBW`.
- **Unrealistic `CL` or feedback loading**: Always include worst-case capacitive load and input-stage feedback loading in both `ac` and `stb` tests.
