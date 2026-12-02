---
name: postlayout-parasitic-closure
description: Require SHA-256 revision binding across GDS, auCdl, DRC, LVS, DSPF PEX, and frozen-testbench post-layout simulation delta closure.
patterns: [drc, lvs, pex, dspf, post-sim, post_sim, parasitic, pre_vs_post, layout closure, 后仿, 寄生, 抽取, 物理验证, 退化]
---

Physical sign-off and post-layout simulation must bind every artifact to the exact same saved layout and schematic revision SHA-256: published `auCdl` netlist, VXL layout connectivity check (`check_binding`), exported GDS, Calibre DRC receipt, clean Calibre LVS receipt, and extracted `rcc`/`rc` DSPF netlist (`virtuoso_pv`). Never run PEX or post-sim against a stale GDS or a failing LVS receipt.

Before launching post-layout simulation, verify DSPF port order, case sensitivity, units, and net mapping against the DUT pin contract, and match supply current probes consistently (`abs(IDC("/<VSRC>/PLUS"))` in pre-sim vs `<VSRC>:p` or `<VSRC>:1` in post-sim). Replay the exact frozen `test_plan`, corners, loads, and accuracy presets from `pre_baseline` via `workflow_stage`, and report a paired `pre_vs_post` scalar delta table; if parasitic capacitance or wire resistance degrades UGBW, phase margin, offset, or settling beyond spec, isolate the offending nets and close the loop from layout or schematic.
