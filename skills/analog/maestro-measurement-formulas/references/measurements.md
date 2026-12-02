# Analog Copilot Maestro Measurement Reference

Clean-room standard Maestro / Spectre calculator formulas for analog IC verification across DC, AC, STB, Transient, Noise, PSRR, and CMRR. Always bind expressions to explicit analysis results and verify units before freezing into `pre_baseline`.

---

## 1. DC & Operating Point Measurements (`dc` / `dcOp`)

| Metric | Expression | Units / Notes |
|---|---|---|
| Supply current (`Idd`) | `abs(IDC("/VDD_SRC/PLUS"))` | `A`; post-sim DSPF uses `abs(i("<VDD_SRC>:p"))` or `<VDD_SRC>:1` |
| Quiescent power (`P_dc`) | `abs(IDC("/VDD_SRC/PLUS")) * VDC("/VDD")` | `W` |
| DC output node voltage | `VDC("/VOUT")` | `V`; compare against `VCM` to check systematic offset |
| Closed-loop DC offset (`Vos_dc`) | `VDC("/VOUT") - VDC("/VINP")` | `V` (in unity-gain follower mode `RFB="1"`, `CFB="0"`) |
| Bandgap reference TC (`ppm/C`) | `((ymax(VS("/VREF")) - ymin(VS("/VREF"))) / (value(VS("/VREF") 27) * (125 - (-40)))) * 1e6` | `ppm/°C` from DC temperature sweep (`-40` to `125 °C`) |
| Line regulation (`mV/V`) | `(value(VS("/VOUT") vdd_max) - value(VS("/VOUT") vdd_min)) / (vdd_max - vdd_min) * 1e3` | `mV/V` from DC `VDD` sweep |
| Load regulation (`mV/mA`) | `(value(VS("/VOUT") iload_min) - value(VS("/VOUT") iload_max)) / ((iload_max - iload_min) * 1e3) * 1e3` | `mV/mA` from DC `ILOAD` sweep |

---

## 2. Open-Loop AC Measurements (`ac`, with `RFB="1G"`, `CFB="1"`)

Assume differential small-signal input has AC magnitude `1 V` (`VF("/VINP") - VF("/VINN") = 1` at midband):

| Metric | Expression | Units / Notes |
|---|---|---|
| Differential transfer (`Av`) | `VF("/VOUT") / (VF("/VINP") - VF("/VINN"))` | Complex ratio; insensitive to input divider attenuation |
| Low-frequency DC gain (`A0_dB`) | `value(dB20(VF("/VOUT") / (VF("/VINP") - VF("/VINN"))) 10)` | `dB` evaluated at `10 Hz` (or lowest valid passband frequency above `1/(2*pi*RFB*CFB)`) |
| Unity-gain bandwidth (`UGBW`) | `cross(dB20(VF("/VOUT") / (VF("/VINP") - VF("/VINN"))) 0 1 "falling")` | `Hz`; verify DC gain `> 0 dB` before trusting crossing |
| `-3 dB` dominant pole (`f_3dB`) | `bandwidth(VF("/VOUT") 3 "low")` | `Hz` |
| Open-loop phase at `UGBW` | `180 + value(phaseDegUnwrapped(VF("/VOUT") / (VF("/VINP") - VF("/VINN"))) cross(dB20(VF("/VOUT") / (VF("/VINP") - VF("/VINN"))) 0 1 "falling"))` | `deg`; use `stb` for authoritative closed-loop stability |

---

## 3. Closed-Loop Stability Measurements (`stb`, with `RFB="1"`, `CFB="0"` and `IPRB0`)

| Metric | Expression | Units / Notes |
|---|---|---|
| Loop gain DC magnitude | `value(dB20(getData("loopGain" ?result "stb")) 10)` | `dB` |
| Loop UGBW (gain crossover) | `getData("phaseMarginFreq" ?result "stb_margin")` | `Hz` (equivalent to `cross(dB20(loopGain) 0 1 "falling")`) |
| Phase margin (`PM`) | `getData("phaseMargin" ?result "stb_margin")` | `deg`; target `>= 60 deg` nominal (`>= 45–50 deg` worst PVT/post-sim) |
| Gain margin (`GM`) | `getData("gainMargin" ?result "stb_margin")` | `dB`; see Section 4 below for `nil` / `eval err` interpretation! |
| Gain margin frequency | `getData("gainMarginFreq" ?result "stb_margin")` | `Hz`; `nil` if phase never crosses `-180 deg` |
| Minimum unwrapped loop phase | `ymin(phaseDegUnwrapped(getData("loopGain" ?result "stb")))` | `deg`; diagnostic check when `gainMargin` is `nil` |

---

## 4. Explaining `gainMargin` = `nil` or `eval err` (No Phase Crossover)

Why does `getData("gainMargin" ?result "stb_margin")` or `gainMargin(getData("loopGain" ?result "stb"))` frequently return `nil` or `eval err` on healthy analog circuits?

1. **Mathematical definition**:
   Gain margin is computed at the **phase crossover frequency** `f_pc` where the loop phase reaches `-180 deg` (or `0 deg` in shifted phase-margin coordinates):
   `GM_dB = -20 * log10(|LG(f_pc)|)`
2. **When `f_pc` does not exist**:
   - In a clean single-pole OTA (`OTA5T`), a heavily Miller-compensated opamp with an LHP nulling zero (`Rz > 1/gm2`), or a low-frequency sweep stop (e.g., `f_stop = 100 MHz`), the total phase lag never reaches `-180 deg` within `[f_start, f_stop]`.
   - Because there is **no crossing point** `f_pc`, the `gainMargin` evaluator cannot sample `|LG(f_pc)|` and outputs `nil` or `eval err`.
3. **How to verify it is benign vs. broken**:
   - **Benign (unconditionally stable)**: `phaseMargin` is a finite positive number (e.g. `65–89 deg`), `loopGain` DC value is healthy (`> 20 dB`), and `ymin(phaseDegUnwrapped(loopGain))` stays strictly above the `-180 deg` crossing across the sweep. Report `gain_margin = "no_phase_crossover"` (or `> sweep_bound`), NEVER invent a fake number like `999 dB` or treat it as a broken run.
   - **Broken testbench**: If BOTH `phaseMargin` AND `gainMargin` are `nil`/`eval err`, check:
     1. Is `loopGain` DC magnitude `< 0 dB` (wrong polarity / open loop / `CFB="1"` left enabled)?
     2. Is `iprobe` (`IPRB0`) actually inside the active feedback loop and referenced accurately in the `stb` analysis `probe` field?
     3. Is the loop positive-feedback (inverted `VINP`/`VINN` polarity, making low-frequency phase `0 deg` instead of `-180 deg` / reversed sign)?

---

## 5. Transient Measurements (`tran`, with `RFB="1"`, `CFB="0"`)

Always apply `clip(VT("/VOUT") t_start t_stop)` to isolate the specific rising or falling edge window and avoid measuring initial DC startup transients!

| Metric | Expression | Units / Notes |
|---|---|---|
| Rising slew rate (`SR+`) | `slewRate(VT("/VOUT") t_rise_start nil t_rise_end nil 20 80 nil "time")` | `V/s` (divide by `1e6` for `V/us`); uses 20%–80% linear region |
| Falling slew rate (`SR-`) | `abs(slewRate(VT("/VOUT") t_fall_start nil t_fall_end nil 20 80 nil "time"))` | `V/s`; take `abs()` for positive magnitude comparison |
| Rise time (10%–90%) | `riseTime(VT("/VOUT") t_rise_start nil t_rise_end nil 10 90 nil "time")` | `s` |
| Overshoot (%) | `overshoot(clip(VT("/VOUT") t_rise_start t_rise_end) v_init v_final)` | `%` of step amplitude |
| Settling time (e.g., 0.1%) | `settlingTime(clip(VT("/VOUT") t_rise_start t_rise_end) t_step_edge nil t_rise_end nil 0.1 nil "time")` | `s`; verify `t_rise_end` is long enough for full settling |
| Ring oscillator frequency | `frequency(clip(VT("/CLK_OUT") t_settle t_stop))` | `Hz`; skip startup cycles before `t_settle` |
| Propagation delay (`tpd`) | `delay(?wf1 VT("/IN") ?value1 vdd/2 ?edge1 "rising" ?nth1 1 ?wf2 VT("/OUT") ?value2 vdd/2 ?edge2 "falling" ?nth2 1)` | `s` |

---

## 6. Noise, PSRR & CMRR Measurements

| Metric | Analysis | Expression | Units / Notes |
|---|---|---|---|
| Spot input-referred noise | `noise` | `value(getData("in" ?result "noise") f_spot)` | `V/sqrt(Hz)` (e.g., `f_spot = 1k` for `1/f` corner, `1M` for thermal floor) |
| Integrated output RMS noise | `noise` | `sqrt(integ(getData("out" ?result "noise")**2 f_low f_high))` | `Vrms` |
| Integrated input-referred RMS noise | `noise` | `sqrt(integ(getData("in" ?result "noise")**2 f_low f_high))` | `Vrms` |
| `PSRR+` (positive rail, dB) | `ac` (`VDD` `ac=1`, `VIN` `ac=0`) | `-dB20(VF("/VOUT"))` *(unity-gain closed-loop)* or `dB20(Av_diff) - dB20(VF("/VOUT"))` *(open-loop)* | `dB` (positive number means stronger rejection; check at DC, `10 kHz`, `1 MHz`) |
| `CMRR` (dB) | `ac` (diff test + CM test, or `calcVal`) | `dB20(Av_diff) - dB20(Av_cm)` | `dB` (positive number; verify `Av_cm` test drives `VINP` and `VINN` identically with `ac=1`) |
