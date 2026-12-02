---
name: pvt-corner-closure
description: "Plan, prune, execute, and close 5-process x supply x temperature PVT verification matrices (up to 45 corners) and re-center failing analog designs using verification_pvt, virtuoso_maestro, and analog_optimize."
preferred: true
required_tools:
  - verification_pvt
  - virtuoso_maestro
  - analog_optimize
  - eda_state_card
examples:
  - "Run a 45-corner PVT verification across tt/ff/ss/fs/sf, +/-10% VDD, and -40C to 125C, then re-center any failing corners."
  - "帮我规划并收敛模拟电路的 PVT 全工艺角验证矩阵，先筛最差工艺角再补齐45角签核。"
metadata:
  stage: pvt_mc_verification
  domain: analog
---

# PVT Corner Closure

## When to Use
- After nominal (`TT`, `27C`, `1.0x VDD`) schematic simulation meets target specs and DC operating points are healthy.
- When verifying process (`tt`, `ff`, `ss`, `fs`, `sf`), supply (`+/-10% VDD`), and temperature (`-40C`, `27C`, `125C`) robustness across all analog metrics.
- When diagnosing corner failures (`UGBW`, `phaseMargin`, DC gain, headroom, slew rate, power) and deciding between targeted re-centering vs topology adjustments.

## Engineering Principles & Criteria
A complete analog PVT cube spans `5 process x 3 supply x 3 temperature = 45 corners`. Always map logical corners (`TT/SS/FF/SF/FS`) through the active PDK profile (`analog-copilot://pdk/<id>`) rather than hardcoding model section names (for example, skewed sections differ across foundries).

### Worst-Case Physics by Metric
| Metric / Failure Mode | Primary Worst-Case Corner | Underlying Device Physics |
| --- | --- | --- |
| DC headroom / cascode saturation | `ss`, `-40C`, `0.9x VDD` | Maximum `|Vth|` (negative `d|Vth|/dT`) + minimum supply crushes `Vds - Vdsat`. |
| Minimum `UGBW` & slew rate | `ss`, `125C`, `0.9x VDD` | Lowest carrier mobility (`mu(T) ~ T^-1.5`) reduces `gm` and available drive current. |
| Phase margin (`PM`) & peaking | `ff`, `-40C` or `125C`, `1.1x VDD` | High `gm` pushes `UGBW` toward non-dominant poles; high `T` degrades `ro` and pole separation. |
| Static power (`Idd`) & leakage | `ff`, `125C`, `1.1x VDD` | Minimum `|Vth|`, peak supply, and exponential subthreshold leakage maximize current. |
| Systematic offset / CM shift | `fs`, `sf` at `-40C` & `125C` | NMOS-vs-PMOS strength skew shifts trip points, output DC bias, and mirror balance. |

### Smart Pruning vs Full 45-Corner Matrix
1. **Screening phase (7-11 corners during sizing)**: Run `TT/27C/1.0x`, `SS/-40C/0.9x`, `SS/125C/0.9x`, `FF/-40C/1.1x`, `FF/125C/1.1x`, `FS/27C/1.0x`, `SF/27C/1.0x` (add `FS/SF` at `-40C`/`125C` for comparators, bandgaps, and CMFB loops).
2. **Sign-off phase (full 45 corners)**: Expand to all `5 x 3 x 3` points only after the pruned screening set passes with margin (`>= 10%` on bandwidth/slew, `>= 5 deg` on phase margin, `>= 50 mV` on `Vds - Vdsat`).
3. **Temperature & supply interaction check**: Never assume worst-case temperature is monotonic (`-40C` vs `125C`): zero-temperature-coefficient (ZTC) crossover points mean high-overdrive stages can slow down at `125C` while low-overdrive stages lose current at `-40C`, so always evaluate both extremes.

### Re-Centering Decision Rules
- **Headroom collapse at `SS/-40C/0.9x`**: Widen stacked devices (reduce `Vov`) or re-bias cascode gates; raising `Ibias` increases `Vdsat` and worsens headroom.
- **Simultaneous `SS/125C` UGBW miss and `FF/-40C` PM miss**: Adjust `Rz` zero tracking (using a matched diode/triode tracking resistor) and second-stage `gm2` rather than simply growing `Cc`.
- **Skew-corner DC output shift (`FS`/`SF`)**: Check PMOS-to-NMOS current-mirror tracking and increase CMFB loop gain or common-mode range.

## Step-by-Step Analog Copilot MCP Workflow
1. **Inspect active design state**: Call `eda_state_card` to confirm active `run_id`, `lib`/`cell`, PDK ID, and nominal pre-sim baseline.
2. **Generate the PVT plan**: Call `verification_pvt` with `pdk`, `vdd`, `process_corners`, `supply_scales` (`[0.9, 1.0, 1.1]`), `temperatures` (`[-40, 27, 125]`), and `specs` to construct the structured corner table.
3. **Configure and run Maestro corners**:
   - Call `virtuoso_maestro` (`action="update"`) to attach the pruned (or full 45) `corners` array (each specifying corner `name`, PDK model `section`, `temperature`, and scaled supply `vars`) without recreating the Maestro view.
   - Call `virtuoso_maestro` (`action="run"`), poll `job_status` until terminal, then fetch scalar metrics with `virtuoso_maestro` (`action="results"`).
4. **Aggregate and rank worst corners**: Pass extracted per-corner metrics into `verification_pvt` (`results`, `specs`) to obtain exact worst-case corner identification, margin per spec, and pass/fail verdicts.
5. **Targeted re-centering on failures**:
   - If `SS/-40C/0.9x` crushes headroom: lower `Vov` (widen devices or trim cascode bias voltage) rather than blindly raising tail current.
   - If `SS/125C/0.9x` misses `UGBW` while `FF/-40C/1.1x` loses `PM`: call `analog_optimize` with bounded `parameters` (`Ibias`, `Cc`, `Rz`, output stage `W/L`) and explicit corner-adjusted `specs` to widen the stability-bandwidth window.
   - If `FS`/`SF` fails DC output bias: rebalance PMOS/NMOS mirror ratios or strengthen common-mode feedback gain.
6. **Close full sign-off matrix**: Re-run `virtuoso_maestro` on all 45 corners and confirm `verification_pvt` reports zero failed corners and zero `not_evaluated` points.

## Diagnostic & Verification Checklist
- [ ] Logical corners (`TT/SS/FF/SF/FS`) match the active PDK's registered model section names.
- [ ] All 45 corners completed with native Spectre convergence (zero skipped or `not_evaluated` points).
- [ ] Worst-case `UGBW`, `DC gain`, `phaseMargin`, `gainMargin`, `slewRate`, and `Idd` each show positive margin.
- [ ] Transistor saturation headroom (`|Vds| - |Vdsat| >= 50 mV`) holds at `SS/-40C/0.9x VDD`.
- [ ] Skew corners (`FS`, `SF`) preserve output common-mode balance and DC operating point stability.
- [ ] Final corner receipts are recorded against the current schematic revision SHA-256.

## Common Pitfalls
- **Testing only `SS/125C` and skipping `SS/-40C`**: Cold temperature raises `|Vth|` and often creates the tightest headroom failure in low-`VDD` cascode stacks.
- **Confusing `SF` and `FS` foundry conventions**: Always verify which transistor type is slow vs fast in the PDK profile before interpreting skew failures.
- **Running 45 corners inside every inner sizing loop**: Wastes simulation budget; prune to 7-11 bounding corners during optimization, then run all 45 once converged.
- **Over-compensating on `TT` only**: Raising `Cc` fixes `FF` phase margin but can collapse `SS/125C` slew rate and `UGBW`; evaluate both corners together.
- **Ignoring bias generator PVT tracking**: Using an ideal constant `Ibias` during PVT hides real bias-current variation; include realistic PTAT/constant-gm bias variation when verifying standalone blocks.
