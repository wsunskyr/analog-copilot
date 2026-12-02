---
name: postlayout-degradation-closure
description: "Diagnose pre-sim vs DSPF post-sim metric deltas (UGBW, phase margin, offset/CMRR, gain, slew), isolate dominant offending parasitic nets, and close the loop via layout fixes or schematic re-centering using workflow_stage, virtuoso_vxl, and analog_optimize."
preferred: true
required_tools:
  - workflow_stage
  - virtuoso_vxl
  - analog_optimize
  - eda_state_card
examples:
  - "Compare pre-sim vs DSPF post-sim results, diagnose why UGBW and phase margin dropped, identify the offending parasitic nets, and close the loop."
  - "帮我对比前仿与 DSPF 后仿的性能退化（GBW、相位裕度、失调和压降），定位主导寄生网络并通过版图优化或电路重居中完成收敛。"
metadata:
  stage: pv_pex_postsim
  domain: analog
---

# Post-Layout Degradation Diagnosis & Closure

## When to Use
- After an isolated DSPF post-layout simulation completes and reveals performance deltas (`UGBW`, `phase_margin_deg`, `dc_gain_db`, `dc_offset_v`, `slew_rate_vus`, `settling_time_s`, `idd`) compared to pre-layout schematic simulation.
- When isolating which exact parasitic nets (`C_ground`, `C_coupling`, or `R_wire`) caused a spec regression and deciding between a layout fix vs schematic re-centering.
- When closing the final `layout -> drc -> lvs -> pex -> post_sim` loop and archiving the verified sign-off bundle.

## Engineering Principles & Criteria

### Apples-to-Apples Pre/Post Delta Rule
Compare pre-sim and post-sim strictly on the **same** frozen testbench snapshot, stimulus, corner, model closure, and calculator measurement definition (`DeltaRow`: `pre`, `post`, `delta_abs`, `delta_rel`, `delta_margin`). Never compare a DSPF run at one corner/load against a nominal pre-sim baseline.

### Physics-Based Degradation Signature Map
| Observed Post-Sim Delta | Primary Parasitic Root Cause | First-Order Physical Mechanism |
| --- | --- | --- |
| **`UGBW` drop (`> 10-15%`)** | Excess `C_p` on dominant compensation node, input gates, or mirror/output nodes | `f_u ≈ gm1 / (2*pi*(Cc + Cp_eff))`; parasitic load on Miller or output node lowers crossover frequency. |
| **`Phase Margin` drop (`> 5-10 deg`)** | `C_p` or `R_p*C_p` on non-dominant output/cascode/mirror nodes; `C_cc` bypassing `R_z` | Non-dominant pole `w_p2 = gm2 / (C_L + C_p,out)` shifts down toward `UGBW`, or coupling `C_cc` injects RHP zero / extra phase lag. |
| **`DC Offset` / `CMRR` / `PSRR` degradation** | Asymmetric `R_wire` on diff-pair/mirror branches; asymmetric `C_cc` to `INP`/`INN`; rail IR skew | `dV_os ≈ I_branch * dR_wire`; unbalanced coupling from output/clock into one input breaks differential rejection. |
| **`DC Gain` or headroom loss** | High `R_wire` / single-via IR drop on `VDD`/`VSS` trunks or tail/cascode nodes | `dV_IR = I * R_trunk` shrinks `Vds - Vdsat`, pushing output or cascode FETs toward triode (`gds` rises). |
| **`Slew Rate` / settling degradation** | Extra internal/load `C_p` at fixed tail current, or high gate `R_g` delay | `SR = I_tail / (Cc + Cp)`; parasitic RC slows large-signal recovery and adds ringing. |

### Deciding Layout Fix vs Schematic Re-Centering
1. **Fix in Layout first (`virtuoso_vxl`)** when parasitic attribution points to avoidable geometry overhead:
   - Asymmetric differential routing (`dC` or `dR` mismatch between `INP`/`INN` or mirror legs) -> equalize layer/length/via symmetry and add grounded shields.
   - High supply/tail IR drop -> widen `VDD`/`VSS` trunks on upper metal and upgrade single vias to redundant `>= 2x2` via arrays.
   - Excess `C_p` on cascode or output drains -> abut cascode diffusions, shorten high-Z routes, move long buses to upper metal (lower `C_to_sub`), and clear unnecessary metal overlaps over gates.
2. **Re-center Schematic (`analog_optimize`)** when layout is already compact/symmetric and irreducible intrinsic + local routing parasitics consume pre-sim margin:
   - Margin `Cc`/`Rz` (or increase second-stage `gm2` / `Ibias`) so pre-sim carries enough phase-margin and bandwidth reserve (`+10-15% UGBW`, `+6-10 deg PM`) to absorb unavoidable extracted `RC`.

## Step-by-Step Analog Copilot MCP Workflow
1. **Read current run state & delta table**: Call `eda_state_card` and `workflow_stage` (`op="status"`) to inspect `post_sim` `DeltaRow` metrics, `comparison_status`, and pass/fail margin transitions (`passed -> failed`).
2. **Isolate top offending nets (Attribution)**:
   - Review the ranked parasitic attribution report (`top_n` nets by total ground `C`, coupling `CC`, and series `R`, plus targeted sensitivity variants if enabled in `post_sim`).
   - Map the top offending nets onto the Degradation Signature Map above (e.g., high `R` on `VDD`/`TAIL` vs high `C`/`CC` on `OUT`/`V_MILLER`).
3. **Execute targeted remediation**:
   - **Layout path**: Close open GUI layout, apply targeted fixes via `virtuoso_vxl` (`route` on offending `nets`, `place_pins`, widened channel spacing if congested, `export_gds`).
   - **Schematic re-centering path**: Run bounded optimization via `analog_optimize` with explicit parasitic-margin `specs` (`bounds`, `parameters`, `measurements`, `max_evaluations`), update schematic, and re-bind layout (`virtuoso_vxl` `check_binding`).
4. **Close the full physical-verification loop**:
   - Advance `workflow_stage` (`op="prepare"` / `op="advance"`) through `drc` -> `lvs` -> `pex` -> `post_sim` (respecting `max_layout_fix_iterations` and `run_budget`) until every post-sim spec passes on fresh SHA-256-bound DSPF receipts.
5. **Archive sign-off evidence**:
   - Call `workflow_stage` (`op="bundle"`) to package verified pre-sim, DRC, LVS, DSPF PEX, and post-sim receipts plus any documented block-level waivers.

## Diagnostic & Verification Checklist
- [ ] Pre-sim and post-sim comparisons share identical testbench snapshot, corner, model closure, and metric definitions.
- [ ] Spectre post-sim log confirms live DSPF binding (zero silent fallback to schematic).
- [ ] Dominant degradation contributors (`C`, `CC`, `R_wire`, IR drop) were identified quantitatively before editing layout or sizing.
- [ ] All target metrics (`dc_gain_db`, `ugbw_hz`, `phase_margin_deg`, `gain_margin_db`, `dc_offset_v`, `slew_rate_vus`, `idd`) pass on fresh post-layout DSPF receipts.
- [ ] Final sign-off receipts (`drc`, `lvs`, `pex`, `post_sim`) all bind to the same layout/schematic SHA-256 and are archived via `workflow_stage(op="bundle")`.

## Common Pitfalls
- **Blindly increasing `Ibias` to mask a layout bug**: Burning 2x power to compensate for a single bad via stack, an unshielded Miller overlap, or an un-abutted cascode wastes power and worsens IR drop.
- **Fixing layout without re-running the full `drc -> lvs -> pex -> post_sim` chain**: Stale DSPF files keep showing old degradation (or hide new DRC/LVS regressions introduced by the routing fix).
- **Chasing `< 2%` pre/post deltas on already-passing metrics**: Focus iterations on spec-threatening regressions or asymmetric mismatch shifts (`offset`/`CMRR`), not harmless minor capacitance loading.
- **Skipping worst-case PVT corners in post-sim**: A layout that barely passes `PM` at `TT/27C` post-sim frequently fails stability at `FF/-40C/1.1x` or bandwidth at `SS/125C/0.9x` once `RC` parasitics are included.
