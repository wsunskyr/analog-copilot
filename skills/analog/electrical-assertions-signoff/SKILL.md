---
name: electrical-assertions-signoff
description: "Audit transistor electrical assertions across corners: gate-oxide SOA (|Vgs|, |Vgd| <= VDD_max), bulk-junction forward-bias prevention, Vds - Vdsat >= 50-80 mV headroom, and EM current density via verification_dcop."
preferred: true
required_tools:
  - verification_dcop
  - virtuoso_maestro
  - eda_state_card
examples:
  - "Check DC operating points, oxide SOA limits, bulk forward bias, and Vds-Vdsat >= 50 mV headroom across all transistors."
  - "帮我核查所有晶体管的直流工作点、栅氧 SOA 压降、衬底正偏风险、饱和区裕量（Vds-Vdsat）以及支路电迁移电流密度。"
metadata:
  stage: pvt_mc_verification
  domain: analog
---

# Electrical Assertions & Operating-Point Sign-Off

## When to Use
- Before freezing schematic sizing for layout, and again after major PVT re-centering or topology edits.
- Whenever verifying reliability assertions (gate-oxide stress, junction forward bias, electromigration readiness) alongside small-signal performance.
- When diagnosing degraded DC gain, unexpected distortion, or corner collapse caused by a single device slipping out of saturation.

## Engineering Principles & Criteria

### 1. Gate-Oxide & Terminal Safe Operating Area (SOA)
- Enforce `|Vgs|`, `|Vgd|`, `|Vgb|`, and `|Vds| <= VDD_max` (typically `1.10 * VDD_nom` for core thin-oxide devices, or the PDK thick-oxide rating for I/O devices) across DC, startup, and fast switching transients.
- Watch level shifters, charge pumps, bootstrapped switches, and inductive/switched nodes where transient overshoot can exceed static `VDD_max` even when DC voltages look safe.

### 2. Drain-Bulk & Source-Bulk Forward-Bias Prevention
- Keep pn junctions reverse-biased (or safely below turn-on):
  - NMOS (P-substrate / P-well): `V_B - V_D < 0.3 V` and `V_B - V_S < 0.3 V` (nominally `<= 0 V`).
  - PMOS (N-well): `V_D - V_B < 0.3 V` and `V_S - V_B < 0.3 V` (nominally `<= 0 V`).
- Forward-biasing even one source/drain diode injects minority carriers into the substrate, corrupting neighboring analog nodes and risking CMOS latch-up.

### 3. Saturation Region & Headroom Margin
- Every active gain, cascode, tail, and current-mirror transistor must stay in `saturation` (`region == 2` in standard MOSFET op-point reporting) with:
  `|Vds| - |Vdsat| >= 50 mV` minimum floor (`>= 80 mV` recommended at nominal `TT/27C` so `SS/-40C/0.9x VDD` stays `>= 50 mV`).
- Check `gm / Id` efficiency against device role:
  - Input pairs: moderate inversion (`gm/Id ~ 10-18 V^-1`) for high gain/noise efficiency.
  - Current mirrors / bias sinks: stronger inversion (`gm/Id ~ 6-12 V^-1`) for matching and headroom trade-off.
  - Flag `low_headroom`, `crushed_cascode`, `triode_current_mirror`, `subthreshold`, `cutoff`, or `low_gm_id` alerts from `verification_dcop`.

### 4. Branch Current Density & Electromigration (EM) Awareness
- Estimate steady-state DC (`I_avg`) and dynamic RMS (`I_rms`) current per branch at worst-case `FF/125C/1.1x VDD` before layout.
- Compare branch current against PDK metal and via EM rules at `T_max` (typically `125C`):
  `W_metal_min >= I_avg / J_dc_max(layer, T_max)` and `N_via_min >= ceil(I_avg / I_via_max(T_max))`.
- Flag high-current output drivers, tail trunks, and shared supply buses early so layout routes wide upper-metal trunks with redundant via arrays.

## Step-by-Step Analog Copilot MCP Workflow
1. **Read current state**: Call `eda_state_card` to confirm active cell, PDK profile, and nominal supply (`VDD_nom`).
2. **Capture transistor operating points in Maestro**:
   - Call `virtuoso_maestro` (`action="update"`) to request `oppoint_devices` (all active MOSFETs in the DUT) and `oppoint_params`: `["ids", "vgs", "vds", "vth", "vdsat", "gm", "gds", "region"]` (plus `vbs`/`vbd` or node voltages for SOA/bulk checks).
   - Run across at least `TT/27C/1.0x`, `SS/-40C/0.9x` (tightest headroom), and `FF/125C/1.1x` (peak oxide voltage & peak EM current) via `virtuoso_maestro` (`action="run"` and `"results"`).
3. **Classify operating-point health**:
   - Pass the extracted device operating-point map into `verification_dcop` (`devices`, `headroom_floor_v=0.05` or `0.08` for nominal screening).
   - Review per-device `classification`, `vds_margin`, `gm_id`, `power_share_percent`, and `alerts`.
4. **Verify SOA, bulk bias, and EM budgets**:
   - Audit max `|Vgs|`, `|Vgd|`, `|Vds|` against `VDD_max` from the PDK profile (including transient peaks if switched).
   - Audit bulk-to-source/drain voltages (`Vbs`, `Vbd`) for zero forward-bias violations.
   - Record branch current budget (`I_avg` at `FF/125C/1.1x`) for layout metal-width and via-count sizing.
5. **Remediate alerts**:
   - `crushed_cascode` / `low_headroom`: reduce `Vov` (widen device) or shift cascode gate bias voltage.
   - `triode_current_mirror`: increase mirror `Vds` headroom or lower mirror `Vov` within mismatch limits.
   - Oxide SOA violation: insert cascode clamping or migrate stressed device to PDK thick-oxide flavor.
   - Bulk forward bias: tie bulk to the highest (PMOS) or lowest (NMOS) rail, or use isolated well bias.

## Diagnostic & Verification Checklist
- [ ] Zero devices report `cutoff`, `triode/linear` (unless intentional switch/resistor), `crushed_cascode`, or `triode_current_mirror` across PVT.
- [ ] Every active analog transistor satisfies `|Vds| - |Vdsat| >= 50 mV` at `SS/-40C/0.9x VDD` and across specified output swing.
- [ ] All terminal voltage differences (`|Vgs|`, `|Vgd|`, `|Vds|`, `|Vgb|`) remain within PDK oxide SOA at `FF/125C/1.1x VDD` and under transient switching.
- [ ] Zero drain-bulk or source-bulk forward bias (`< 0.3 V`) across DC and startup transients.
- [ ] High-current branches (`> 100 uA` or output drivers) have documented `I_avg`/`I_rms` targets for layout EM width and via sizing.

## Common Pitfalls
- **Checking DCOP only at quiescent zero-signal bias**: Output-stage devices often stay saturated at `Vout = Vcm` but crush into triode at full output swing (`Vout_min`/`Vout_max`); evaluate DCOP at swing extremes too.
- **Ignoring `Vgd` while checking `Vgs` and `Vds`**: In high-swing output stages or level shifters, `|Vgd| = |Vgs - Vds|` can exceed oxide limits when gate is high and drain swings low (or vice versa).
- **Leaving isolated-well bulks tied to a fixed mid-rail**: During power-up or supply ramp, mid-rail bulk ties can transiently forward-bias junctions.
- **Treating `region == 3` (subthreshold) as an error on ultra-low-power inputs**: Weak/moderate inversion can be intentional for input pairs; distinguish intentional subthreshold input biasing from unintentional cutoff or mirror collapse.
- **Deferring EM current checks until after layout routing**: Minimum-width `M1` taps with single vias on output stages frequently fail EM and force major layout rework if not budgeted upfront.
