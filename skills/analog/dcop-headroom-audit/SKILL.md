---
name: dcop-headroom-audit
description: "Audit transistor DC operating points (region, Vds - Vdsat saturation margin, overdrive Vov, branch currents, common-mode headroom) via verification_dcop before trusting AC/Tran results."
preferred: true
required_tools:
  - verification_dcop
  - virtuoso_maestro
  - analog_optimize
examples:
  - "Audit transistor DC operating points, saturation margins, and branch currents across corners"
  - "审查晶体管直流工作点 DCOP、饱和区裕量（Vds - Vdsat）、过驱动电压与支路电流"
metadata:
  stage: maestro_measurements
  domain: analog
---

# DC Operating Point (DCOP) & Headroom Audit

A small-signal AC or STB simulation linearized around a crushed or triode operating point is meaningless. Always run `verification_dcop` at nominal and corner extremes before optimizing AC/transient metrics.

## 1. Operating-Region Classification & Thresholds

| Device Role | Expected Region | Saturation Margin (`|Vds| - |Vdsat|`) | Overdrive (`|Vov| = |Vgs| - |Vth|`) | Red Flag |
|---|---|---|---|---|
| Input differential pair | Saturation (`region = 2`) | `>= 80–100 mV` (`>= 50 mV` worst corner) | `50–150 mV` (moderate inversion) | Triode (`region = 1`) or deep cutoff (`region = 0`, `Id ~ pA`) |
| Current mirrors / tail sources | Saturation (`region = 2`) | `>= 80–120 mV` | `120–250 mV` (stronger inversion for matching) | Tail FET in triode collapses CMRR and slew symmetry |
| Cascode devices | Saturation (`region = 2`) | `>= 60–80 mV` | `80–150 mV` | Cascode in triode destroys `gm*ro` gain boost |
| Output stage (class-A/AB) | Saturation (`region = 2`) | Must cover `Vout_swing_max` + `80 mV` | `100–200 mV` | Output node pinned near `VDD` or `VSS` |
| Switches / triode nulling `Rz` | Triode (`region = 1`) | Explicitly exempt from saturation | `|Vgs| - |Vth| >= 250 mV` for low `Ron` | High `Ron` drift at `ss` cold (`0.9*VDD`, `-40 °C`) |

## 2. Systematic DCOP Audit Workflow

1. **Run `verification_dcop`** on the closed-loop nominal point (`RFB="1"`, `CFB="0"`).
2. **Check KCL & mirror ratios**:
   - Verify total `Idd` equals the sum of all bias, stage-1, and stage-2 branch currents (detects unintended ESD/bulk/startup leakage).
   - Verify mirror branch currents match intended `(W*m)/(W_ref*m_ref)` ratios within `~5–10%` (larger error signals `Vds` mismatch / channel-length modulation or a crushed current source!).
3. **Inspect headroom stack bottom-to-top**:
   - Sum minimum rail budget: `V_stack_min = sum(|Vdsat_i| + margin_i)` plus `|Vth|` where diode-connected loads appear.
   - Check the **worst-case headroom corner**: `ss` process + `-40 °C` (highest `|Vth|`) + `VDD_min` (`-10%`)!
4. **Verify common-mode input range (`ICMR`)**:
   - Sweep `VCM` across `[VCM_min, VCM_max]` and confirm input diff pair and tail current source remain in saturation across the full specified range.
5. **Check bulk-junction & oxide stress**:
   - Ensure `|Vgs|`, `|Vgd|`, `|Vds| <= VDD_max_safe` for thin-oxide core devices.
   - Confirm zero forward-biased source/drain-to-bulk junctions (`Vbs <= 0.3 V` for NMOS, `Vsb <= 0.3 V` for PMOS).

## 3. Root-Cause Remediation Matrix

| DCOP Failure | Likely Root Cause | Targeted Fix |
|---|---|---|
| Tail current source in triode (`Vds < Vdsat`) | `VCM` too low (NMOS pair) or input pair `W/L` too small (high `Vgs`) | Increase input pair `W` (lower `Vgs`), raise `VCM_min`, or switch to folded/PMOS input |
| Output pinned to `VDD` or `VSS` | Systematic offset in two-stage opamp or open feedback loop | Match `(W/L)_M6 / (W/L)_M4 = 2*Id2/Itail`; verify closed-loop `RFB="1"` |
| Zero current across all branches | Missing startup circuit, reversed `idc` polarity, or unconnected bias net | Inspect `idc` direction, verify `IBIAS` net in `auCdl`, add startup injector |
| Mirror current off by `>20%` | Different `Vds` across short-`L` mirror devices or wrong `fingers`/`m` CDF | Increase mirror `L`, add cascode, or audit `w`/`fw`/`fingers` CDF |
