---
name: leakage-power-debug
description: "Isolate excess quiescent current, subthreshold/gate/junction leakage, crowbar paths, and corner-driven power blowup using DCOP decomposition across PVT."
preferred: true
required_tools:
  - verification_dcop
  - virtuoso_maestro
  - verification_pvt
examples:
  - "Debug why quiescent supply current Idd is 5x higher than budget at ff 125C corner"
  - "排查静态功耗过高、漏电流异常、体端正偏或 ff 高温工艺角功耗飙升问题"
metadata:
  stage: simulation_debug
  domain: analog
---

# Quiescent Power & Leakage Current Debug

When measured `Idd` exceeds power budget—either at nominal or specifically at hot fast (`ff`, `125 °C`, `VDD_max`) or power-down (`EN=0`)—decompose current branch-by-branch before blindly shrinking transistors.

## 1. Branch-by-Branch KCL Decomposition

1. **Measure total rail current**: `I_total = abs(IDC("/VDD_SRC/PLUS"))` in `virtuoso_maestro` and compare against the sum of all intended bias and stage currents from `verification_dcop`.
2. **Classify the gap (`I_excess = I_total - I_design_sum`)**:

| Fault Signature | Dominant Physical Mechanism | Diagnostic Proof in `verification_dcop` | Engineering Fix |
|---|---|---|---|
| **Large excess even at `tt 27 °C`** | Crowbar / contention / shorted rail / wrong bias mirror ratio | One branch has `Id >> I_budget` or output stage both NMOS & PMOS strongly ON (`Vgs > Vth`) | Fix class-AB quiescent bias, check `w`/`fw`/`fingers`/`m` CDF, audit digital/enable inverter mid-rail input (`V_in ≈ VDD/2`!) |
| **Huge current into bulk terminal (`Ib`)** | Forward-biased drain/source-to-bulk diode (`Vbs > 0.4 V`) | Non-zero `Ib` (`uA–mA`) on one or more MOSFETs or resistors | Fix PMOS bulk tied to `VSS` or NMOS bulk tied to `VDD`; verify isolated N-well bias |
| **Explodes exponentially at `ff 125 °C`** | Subthreshold leakage (`I_sub ∝ (W/L) * exp(-Vth / (n*Vt))`) on LVT / short-`L` devices | `Vgs ≈ 0` yet `Id` jumps `10x–100x` from `27 °C` to `125 °C` | Replace LVT with SVT/HVT on sleep/power-down switches & large pass devices; increase `L` slightly (`1.2x–1.5x Lmin`) to curb DIBL |
| **High gate current (`Ig`) on large caps/FETs** | Gate oxide tunneling on thin-oxide MOSCAPs / huge pass FETs at `VDD_max` | Significant `Ig` in `verification_dcop` on thin-oxide devices | Use thick-oxide IO devices or MIM/MOM capacitors for large decoupling/compensation caps |
| **Startup circuit stays ON** | Bandgap / bias startup injector fails to cut off after core locks | Startup branch current `> 1%` of core bias at `ff 125 °C` | Raise startup turn-off threshold margin across `ss` and `ff` corners |
| **Power-down (`EN=0`) fails `nA` spec** | Floating internal gate drifts mid-rail when current source turns off | Internal bias node sits at `0.4–0.7 V` instead of clamped to `VDD`/`VSS` | Add explicit pull-up (PMOS bias) / pull-down (NMOS bias) clamp switches controlled by `EN` / `EN_B` |

## 2. Corner-Specific Power Verification Matrix

Never sign off quiescent or sleep current from `tt 27 °C` alone:
- **Worst-case active & leakage power**: `ff` process + `125 °C` + `VDD_max` (`+10%`).
- **Worst-case bias-current accuracy**: Check `ss` vs `ff` resistor/transistor process variation (`±20–30%` on poly resistors affects `I_bias = V / R` directly!).
- Run `verification_pvt` across both `EN=1` (active) and `EN=0` (power-down, if present) and verify `Idd` spec at every corner.

## 3. Pre-Sim vs. Post-Sim Current Sign-Off Consistency

- Ensure pre-sim (`abs(IDC("/<VSRC>/PLUS"))`) and post-sim (`abs(i("<VSRC>:p"))` or `<VSRC>:1`) measure the exact same supply source and exclude external testbench pull-ups/loads unless part of the DUT budget.
- If post-sim `Idd` jumps significantly over pre-sim, suspect an LVS-missed substrate tie, parasitic resistance IR drop shifting mirror `Vgs`, or a DSPF port swap—escalate immediately to `calibre-lvs-debug` and `dspf-parasitic-integrity`.
