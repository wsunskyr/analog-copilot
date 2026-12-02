---
name: schematic-connectivity-audit
description: "Audit schematic connectivity, floating nodes, pin-direction contracts, symbol-to-schematic parity, and auCdl netlist integrity before simulation or layout."
preferred: true
required_tools:
  - virtuoso_schematic_draw
  - workflow_stage
  - eda_state_card
examples:
  - "Audit schematic connectivity, schCheck errors/warnings, symbol pin mismatch, and auCdl export"
  - "审查原理图连接性、悬空节点、端口方向与符号引脚一致性，确认 schCheck 零报错"
metadata:
  stage: schematic_testbench
  domain: analog
---

# Schematic Connectivity, Symbol Parity & Netlist Audit

Never proceed to `pre_sim` or `layout` with unresolved `schCheck` warnings, dangling stubs, or symbol/schematic port mismatches. Fix connectivity defects at the source revision before downstream stages inherit them.

## 1. Mandatory Pre-Publish Audit Gates

Run every gate in order after `virtuoso_schematic_draw`:

1. **`schCheck` Gate (`0 errors / 0 warnings`)**:
   - Any error blocks netlisting and layout binding.
   - Treat every warning as a defect unless explicitly justified: floating input pins, shorted supply nets, solder-dot missing at 4-way wire crossings, or unconnected bulk terminals frequently show up as warnings rather than errors.
2. **Pin & Port Contract Audit**:
   - Verify exact port names, case sensitivity, and directions (`input`, `output`, `inputOutput`) against the block specification (e.g., `VINP`, `VINN`, `VOUT`, `IBIAS`, `VDD`, `VSS`).
   - Confirm supply rails (`VDD`, `VSS`) are explicit ports (`inputOutput`) rather than hidden inherited globals (`vdd!`/`gnd!`) inside reusable DUT blocks, so multi-domain testbenches and Calibre LVS match port-for-port.
3. **Symbol-to-Schematic Parity & Pin Renames**:
   - Confirm the saved `symbol` view has the exact same pin set and names as the saved `schematic` view from the same revision.
   - When renaming, adding, or removing pins on an existing cell, pass `replace=true` with `symbol={"enabled": true, ...}`: the draft `schCheck` suppresses transient cross-view mismatch markers against stale sibling views, publishes the new `schematic`, regenerates `symbol`, and then runs full post-symbol `schCheck` to verify strict `schematic <-> symbol` parity.
   - Stale symbols after a schematic pin edit cause `Term not found` or swapped connections when instantiated in `<dut>_tb`.
4. **Reversed Bulk Polarity & Terminal Aliasing**:
   - `virtuoso_schematic_draw` rejects reversed MOS bulk-to-supply ties (NMOS bulk to `VDD*`/`VCC`, PMOS bulk to `VSS*`/`GND*`/`0`) before writing OA views, while allowing `B == S` and isolated well bias nets (`VBULK`/`NWELL`).
   - Unambiguous case-insensitive terminal matches (e.g. `in1` → `IN1` on `analogLib/diffstbprobe`) and 3-terminal bulk aliases (`B` → `BULK`/`SUB` on 3-terminal body-connected poly/diff resistors) are auto-mapped and reported in `mapped_terminal_aliases`.
4. **Net & Label Hygiene**:
   - Prefer continuous wire trunks for supply rails and key analog signals; avoid fragmented single-pin wire stubs with repeated labels (prone to typos like `VBIAS_N` vs `VBIASN` creating silent opens!).
   - Confirm no accidental short between distinct nets through overlapping labels or 4-way wire crosses.
5. **`auCdl` Netlist Verification**:
   - Inspect the published `auCdl` subcircuit header `.SUBCKT <cell> <pins...>` and device lines.
   - Verify every expected transistor, resistor, and capacitor appears with the right model name, 4th bulk terminal, `W`, `L`, `nf`/`m`, and zero floating nets (every internal net must touch at least two terminals).

## 2. Systematic Triage for Common `schCheck` Failures

| Marker / Symptom | Root Cause | Fix via `virtuoso_schematic_draw` |
|---|---|---|
| `Floating pin` / `Unconnected terminal` | Wire missed pin snap grid or bulk pin omitted | Snap wire endpoint to exact master pin coordinate; bind `B` to `VSS`/`VDD` |
| `Shorted output` / `Net name conflict` | Two labels placed on one contiguous wire or accidental cross-junction | Split crossing wires cleanly; keep at most one authoritative label per net |
| `Pin/Symbol mismatch` | Schematic pins changed without regenerating `symbol` | Regenerate symbol from saved schematic revision and re-check `<dut>_tb` |
| `Empty / missing device in auCdl` | Missing `auCdl` stop-view CDF mapping or wrong cell master | Verify master against `analog-copilot://pdk/<pdk>` and re-export `auCdl` |

## 3. Revision & Handoff Hygiene

- Check `eda_state_card` to confirm `.cdslck` status and revision SHA before saving.
- Advance `workflow_stage` past `schematic` only when `schCheck=0/0`, symbol parity passes, and the published `auCdl` matches the exact saved revision.
