---
name: simulation-signoff-discipline
description: Enforce single-testbench RFB/CFB hygiene, Rule-B scalar evidence, DCOP verification, and faithful reporting of failed or non-crossing measurements.
patterns: [maestro, spectre, testbench, rfb, cfb, stb, gainMargin, phaseMargin, eval err, dcop, simulation, 仿真, 测试台, 测量, 增益裕度, 相位裕度, 工作点]
---

Use a single unified `<dut>_tb` across `pre_sim` and `post_sim`, setting `RFB` and `CFB` per test in `tests[].vars` so global variables never shadow per-test configuration: open-loop AC uses `RFB="1G"`, `CFB="1"`; closed-loop DC, STB, and transient use `RFB="1"`, `CFB="0"` (never leave `CFB="1"` in STB or transient). Verify transistor operating regions and `Vds - Vdsat` headroom with `verification_dcop` before trusting AC or transient metrics.

Record compact scalar measurements (Rule-B) with explicit units, test names, and corners; distinguish `native` Maestro/Spectre receipts from `behavioral` (`ams_bind`) or surrogate estimates, and never fabricate missing scalars. When `gainMargin` returns `nil` or `eval err` while `phaseMargin > 45 deg`, inspect `ymin(phaseDegUnwrapped(loopGain))` to distinguish a benign no-phase-crossover unconditionally stable loop from a testbench defect, and report `no_phase_crossover` faithfully rather than inventing a numeric dB value.
