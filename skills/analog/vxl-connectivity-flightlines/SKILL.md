---
name: vxl-connectivity-flightlines
description: "Verify schematic-to-layout VXL binding integrity, resolve open/short markers and incomplete net flightlines, enforce pin-layer placement discipline, and route shielded differential nets and low-IR power trunks via virtuoso_vxl."
preferred: true
required_tools:
  - virtuoso_vxl
  - eda_state_card
  - job_status
examples:
  - "Check VXL binding, place grid-aligned pins on the block edges, resolve remaining flightlines, and route shielded differential nets and wide power trunks."
  - "帮我检查 VXL 原理图到版图的绑定一致性，排查未连通飞线和开短路标记，并完成引脚摆放、差分屏蔽走线和低阻电源主干布线。"
metadata:
  stage: layout_matching_vxl
  domain: analog
---

# VXL Connectivity, Flightlines & Analog Routing

## When to Use
- Immediately after `gen_from_source` or `promote_pulsic` to verify 1:1 schematic-to-layout binding before investing in detailed routing.
- When resolving incomplete net flightlines (`unresolved_nets`), open/short markers, or missing via drops during VXL routing.
- When establishing block-level pin placement, differential shielding, and wide low-IR power/ground trunks prior to GDS export and Calibre DRC/LVS.

## Engineering Principles & Criteria

### 1. Schematic-to-Layout Binder Integrity
Every layout instance, pin, and net must bind cleanly to the saved schematic revision (`source_revision` / `schematic_sha256`):
- **1:1 instance correspondence**: Zero unbound layout devices, zero missing schematic devices, zero extra unmapped dummies unless explicitly handled by the LVS deck.
- **Parameter synchronization**: `w`, `l`, `fingers`, `m` (and passive `r`/`c`/array dimensions) in layout must match schematic CDF parameters exactly; drift here produces silent LVS property failures later.

### 2. Pin Layer & Boundary Discipline
- Place all top-level block pins on a registered routing pin layer (`pin_layer`) with grid-aligned `pin_size` (`>=` minimum metal width, commonly `0.2 um` or PDK grid multiple) and matching text labels on the pin/text purpose.
- Follow clean boundary floorplanning:
  - **Left edge**: sensitive inputs (`INP`, `INN`, `VBIAS`) spaced symmetrically across the block centerline.
  - **Right edge**: outputs (`OUT`, `OUTP`, `OUTN`) separated from sensitive inputs to prevent parasitic feedback coupling.
  - **Top / Bottom edges**: wide power (`VDD`/`AVDD` top) and ground (`VSS`/`AVSS` bottom) trunk pins sized for multi-via top-level integration.
- Never bury top-level pins inside congested interior transistor rows where higher-level routers cannot access them without crossing sensitive gates.

### 3. Open/Short & Flightline Resolution Priority
Resolve connectivity in strict electrical priority order rather than routing everything blindly at once:
1. **Differential & high-impedance sensitive nets (`INP`/`INN`, Miller node, feedback taps)**: Route first with shortest symmetric paths, identical layer stacks, identical via counts, and optional grounded shield tracks (`AVSS`) flanking high-Z nodes.
2. **Wide power & ground trunks (`VDD`/`VSS`)**: Use wide upper-metal trunks (`M3`/`M4` or top-available local routing metal) sized for IR drop (`dV = I * R_sq * L / W <= 1-5 mV` on sensitive rails) and EM limits, tapping down to device rows through redundant multi-via arrays (`>= 2x2` vias).
3. **Bias & low-speed control nets**: Route through remaining channels without crossing over matched input gates.
4. **Unresolved flightlines (`unresolved_nets`)**: Inspect blocking metal shapes, narrow channel spacing (`channel_spacing_um`), or missing via drops between lower-metal device terminals (`M1`/`PO`) and upper routing tracks (`M2`/`M3`); widen channels or re-route blocking nets explicitly.

## Step-by-Step Analog Copilot MCP Workflow
1. **Check state & close open layout views**: Call `eda_state_card` to verify active `lib`, `cell`, `pdk`, and ensure no GUI lock (`.cdslck`) blocks headless VXL edits.
2. **Generate or promote placement**:
   - Run `virtuoso_vxl` (`action="gen_from_source"`, `channel_spacing_um=1.5` or larger for dense analog cells) or `virtuoso_vxl` (`action="promote_pulsic"`, passing verified `source_revision` and `expected_endpoint`).
3. **Verify schematic-layout binding**:
   - Call `virtuoso_vxl` (`action="check_binding"`, `lib`, `cell`, `sch_view="schematic"`, `layout_view="layout"`). Poll `job_status` if asynchronous. Fix any unbound instances or parameter mismatches before routing.
4. **Place grid-aligned pins**:
   - Call `virtuoso_vxl` (`action="place_pins"`, specifying `pin_layer`, `pin_size`, and explicit `pins` edge/coordinate assignments if needed) and verify readback coordinates align with the PDK manufacturing grid.
5. **Route iteratively & clear all flightlines**:
   - Call `virtuoso_vxl` (`action="route"`, passing `nets` for critical matched/sensitive nets first, then calling `action="route"` with `nets` omitted to complete all remaining multi-terminal nets).
   - Inspect the returned geometric connectivity check; if any `unresolved_nets` or short markers remain, resolve the specific nets with targeted `nets=[...]` calls or adjust `channel_spacing_um` and re-route.
6. **Export GDS for physical verification**:
   - Once `check_binding` is clean and zero unresolved nets remain, call `virtuoso_vxl` (`action="export_gds"`) to produce the verified GDS input for `virtuoso_pv`.

## Diagnostic & Verification Checklist
- [ ] `virtuoso_vxl` `check_binding` reports 100% bound instances and zero parameter mismatches against the saved schematic revision.
- [ ] Every schematic pin exists on the layout boundary with valid `pin_layer` shape, on-grid coordinates, and matching label.
- [ ] `virtuoso_vxl` `route` completes with zero `unresolved_nets` (no open flightlines) and zero geometric shorts.
- [ ] Differential nets have matched length/layer/via count and sensitive high-Z nets are shielded from switching aggressors.
- [ ] Power/ground trunks use wide metal with redundant multi-via arrays sized for IR drop and EM limits.
- [ ] `export_gds` succeeds from the exact saved layout OA revision.

## Common Pitfalls
- **Editing a layout while it is open in a GUI window**: Triggers `.cdslck` contention or stale-revision overwrites; close the layout or use `virtuoso_gui_handoff` preflight before mutating.
- **Treating a partial route response as complete**: `virtuoso_vxl` `route` explicitly lists `unresolved_nets` when a channel is blocked; never advance to DRC/LVS while any net remains unresolved.
- **Using single minimum-size vias on power trunks**: Creates high series resistance (`5-20 Ohm` per via in fine nodes), excessive IR drop, and EM failure risk.
- **Routing high-swing outputs directly over differential input gates**: Introduces asymmetric Miller feedback capacitance (`C_cc`) that degrades phase margin, CMRR, and post-layout offset.
- **Skipping `check_binding` after a schematic sizing tweak**: Leaving stale `w`/`fingers` in layout guarantees LVS property errors and wasted PV cycles.
