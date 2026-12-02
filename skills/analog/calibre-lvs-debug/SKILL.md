---
name: calibre-lvs-debug
description: "Systematically debug Calibre LVS mismatches using a six-step root-cause ladder covering pin labels, bulk/well ties, open/shorted rails, finger/multiplier extraction, terminal swaps, and device recognition via virtuoso_pv and virtuoso_vxl."
preferred: true
required_tools:
  - virtuoso_pv
  - virtuoso_vxl
  - eda_state_card
  - job_status
examples:
  - "Calibre LVS failed with net/device mismatches; systematically debug pin labels, bulk ties, open rails, and finger/multiplier properties until LVS is clean."
  - "Calibre LVS 报网表和器件不匹配，帮我按排查阶梯定位引脚标签、衬底连接、电源开短路和手指/倍乘参数差异，直到 LVS Clean。"
metadata:
  stage: pv_pex_postsim
  domain: analog
---

# Calibre LVS Debug Ladder

## When to Use
- Whenever Calibre LVS reports `INCORRECT`, port/net count discrepancies, device count/property mismatches, bad components, or soft-connection/ERC errors.
- Before PEX extraction — a verified `LVS CORRECT` receipt bound to the exact current GDS and CDL SHA-256 is a mandatory hard gate for parasitic extraction.

## Engineering Principles & Criteria

### Prerequisite: Source Revision Synchronization
Before chasing netlist diffs, confirm GDS (`strmout`) and CDL (`auCdl`) were exported from the **same** saved layout and schematic revisions and that `virtuoso_vxl` `check_binding` passes. Debugging LVS on stale CDL or GDS wastes entire iterations.

### Six-Step LVS Root-Cause Debug Ladder
Always resolve structural connectivity faults **top-down** — a single power short or missing pin cascades into dozens of phantom device mismatches:

1. **Missing, Off-Shape, or Wrong-Layer Pin Labels**:
   - *Symptom*: Port count mismatch, `MISSING PORT`, or isolated single-pin nets.
   - *Cause*: Label placed on drawing layer instead of registered `pin`/`text` purpose, label origin outside metal shape, case mismatch (`vdd` vs `VDD`), or missing supply pin text.
   - *Fix*: Re-place pins via `virtuoso_vxl` (`action="place_pins"`) on the registered `pin_layer` and verify exact case match against schematic pins.
2. **Net Shorts & Open Power/Ground Rails** *(debug shorts BEFORE device properties!)*:
   - *Symptom*: Layout has fewer nets than schematic (short) or many extra fragmented nets (open `VDD`/`VSS` island).
   - *Cause*: Accidental same-layer metal overlap, wrong via drop onto crossing track, broken power strap, or missing virtual-connect handling in block mode.
   - *Fix*: Inspect Calibre short isolation trace (or open RVE in interactive mode), clear the shorting metal/via, and verify continuous multi-via rail straps.
3. **Bulk / Well Tie Swaps & Floating Wells**:
   - *Symptom*: Bulk pin mismatch (`B` connected to wrong rail), `SOFTCHK` / stamping conflict, or missing substrate/well tap.
   - *Cause*: PMOS N-well tied to `VSS` or un-tapped, NMOS inside isolated well missing `P+` tap, or `DNW` outer ring left floating.
   - *Fix*: Add continuous `P+` (`VSS`) and `N+` (`VDD`) guard-ring taps and confirm well shapes isolate distinct bulk potentials cleanly.
4. **Finger / Multiplier (`w`, `l`, `fingers`, `m`) & Series/Parallel Reduction Discrepancies**:
   - *Symptom*: Correct connectivity, but `PROPERTY ERROR` on `W`/`L` or `DEVICE COUNT` mismatch (`1` vs `N` devices).
   - *Cause*: Schematic total width (`wf = w * fingers`) vs per-finger `w` mismatch, parallel/series MOSFET reduction blocked by intermediate net label or missing contact, rail-tied dummy transistors not filtered by LVS deck, or unmatched passive arrays (`2x2` MIM / multi-segment resistor).
   - *Fix*: Align `w`, `l`, `fingers`, `m` via `virtuoso_vxl` (`check_binding`), ensure series chains share clean unbranched internal nodes, and verify dummy filtering or explicit schematic dummy instantiation.
5. **Swapped Device Terminals (`D`/`S`/`G`)**:
   - *Symptom*: Exact device counts match, but two nets swap across a differential pair, mirror diode-connect, or cascode stack.
   - *Cause*: Symmetric `D`/`S` pin swap on asymmetric connections (e.g., diode-connected gate tied to source instead of drain, or mirrored `INP`/`INN` gates swapped).
   - *Fix*: Trace the mismatched pair in `virtuoso_vxl` and restore exact schematic terminal-to-net wiring.
6. **Device Flavor / Recognition Layer Mismatch**:
   - *Symptom*: Extracted device model name differs from schematic (e.g., `nch` vs `nch_hvt` / `nch_25`, or resistor/MIM cap missing completely).
   - *Cause*: Missing threshold/thick-oxide implant, resistor recognition (`RPO`/`RPDMY`), or MIM top-plate layer (`CTM`) in GDS stream-out map.
   - *Fix*: Verify PDK layer map and instance master binding (`check_binding`), then re-export GDS.

## Step-by-Step Analog Copilot MCP Workflow
1. **Check state & binding**: Call `eda_state_card` and `virtuoso_vxl` (`action="check_binding"`) to rule out obvious unbound instances or parameter drift first.
2. **Run Calibre LVS**:
   - Call `virtuoso_pv` (`action="lvs"`, `lib`, `cell`, `pdk`, `view="layout"`, `sch_view="schematic"`, `block_mode=true`, `turbo=2`), and poll `job_status` until complete.
3. **Read structured LVS diagnostics**:
   - Inspect returned verdict (`correct` vs `incorrect`), extracted vs source port/net/device counts, top discrepancies, and ERC/soft-connect summaries.
   - In `interactive` mode, if a short or complex swap is hard to isolate from text alone, launch RVE via `virtuoso_pv` (`action="lvs"`, `open_rve=true`, `results_db=<remote_lvs_db>`).
4. **Apply targeted layout fixes**:
   - Fix pins (`virtuoso_vxl` `place_pins`), fix opens/shorts (`virtuoso_vxl` `route` on offending `nets`), re-verify `check_binding`, and regenerate GDS (`virtuoso_vxl` `export_gds`).
5. **Re-verify until clean**:
   - Re-run `virtuoso_pv` (`action="lvs"`) and confirm `LVS CORRECT`, zero property errors, zero unmapped ports, and matching GDS/CDL SHA-256 hashes before authorizing PEX.

## Diagnostic & Verification Checklist
- [ ] GDS and CDL exports correspond to the exact latest saved layout and schematic OA revisions.
- [ ] Source and layout port counts, port names (exact case), net counts, and device counts match 100%.
- [ ] Zero shorts, zero opens, zero floating wells, and zero `SOFTCHK` / bulk-tie errors.
- [ ] Zero device property (`W`, `L`, `M`, `R`, `C`) tolerance violations.
- [ ] Calibre LVS receipt records `verdict="correct"` and passes the hard gate into PEX.

## Common Pitfalls
- **Chasing device property errors before fixing a rail short**: One `VDD`-to-signal short collapses net extraction and produces misleading property mismatches across the entire block; always fix shorts first.
- **Using virtual connect to hide a real open power rail**: Virtual connect merges identically labeled islands during LVS, masking an actual physical open metal trunk that will fail in silicon and break PEX IR modeling.
- **Ignoring case sensitivity in CDL vs layout labels**: Many LVS decks treat `vdd` and `VDD` as distinct nets unless explicitly case-folded; keep exact uppercase pin naming consistent across schematic, symbol, and layout.
- **Forgetting to re-export CDL after a schematic edit**: Editing a transistor finger count in schematic without refreshing CDL causes `LVS` to compare the new layout against the old schematic.
