---
name: analog-matching-constraints
description: "Enforce analog layout matching constraints: symmetry axes, identical gate orientation (never mix R0/R180), thermal and STI/WPE/LOD gradient cancellation, and symmetric routing via virtuoso_vxl and virtuoso_schematic_draw."
preferred: true
required_tools:
  - virtuoso_vxl
  - virtuoso_schematic_draw
  - eda_state_card
examples:
  - "Define differential-pair and current-mirror matching constraints, check gate orientation uniformity, and verify VXL layout symmetry."
  - "帮我规划模拟版图的匹配约束，包括对称轴、栅极同向摆放、WPE/LOD 边界间距和差分对称走线。"
metadata:
  stage: layout_matching_vxl
  domain: analog
---

# Analog Layout Matching Constraints

## When to Use
- Before launching VXL layout generation (`gen_from_source` or `promote_pulsic`) for differential pairs, current mirrors, bandgap cores, DAC unit cells, or balanced passive networks.
- When reviewing an existing analog placement for systematic mismatch sources (orientation errors, thermal gradients, well-proximity shifts, asymmetric routing parasitics).
- When capturing schematic matching intent (`placement_groups` and `wire_policy`) so layout generation preserves differential symmetry automatically.

## Engineering Principles & Criteria

### 1. Symmetry Axis Placement
- Establish one primary vertical symmetry axis (`X = X_sym`) for differential signal paths (`INP`/`INN`, differential loads, cross-coupled latches).
- Place self-symmetric devices (tail current source, bias reference, compensation network) centered on `X_sym`; mirror left/right matched pairs symmetrically across `X_sym`.
- Keep signal flow monotonic (e.g., input pair -> cascode -> active load -> output stage) so sensitive input gates never cross high-swing output nodes.

### 2. Identical Gate Orientation (Critical Lithography & Implant Rule)
- Every transistor in a matched pair or mirror MUST share the exact same gate orientation (e.g. all `R0` with parallel vertical poly fingers).
- **Never mix `R0` and `R180`, and never rotate one half by `90 deg` (`R90`/`R270`)**: tilted ion-implant shadowing, photo-lithography coma, and anisotropic crystal stress (`<110>` vs `<100>`) create systematic `Vth` and mobility offsets even when `W` and `L` are identical.
- If a schematic uses `MY` for visual readability, enforce uniform physical gate direction (`R0`) on matched layout devices (flip metal routing rather than flipping poly/implant direction when drain/source asymmetry matters).

### 3. Thermal & Mechanical Stress Gradient Cancellation
- Locate high-power dissipators (output drivers, LDO pass FETs, power clamps) symmetrically above or below the symmetry axis so isothermal contours run perpendicular to `X_sym` and heat both matched devices identically.
- Avoid placing matched precision devices adjacent to die corners, scribe-line stress zones, or large bond-pad stress fields.

### 4. WPE (Well Proximity Effect) & LOD (Length of Diffusion) Control
- **WPE**: Threshold voltage shifts sharply within `~1-2 um` of an N-well or P-well edge due to implant scatter off photoresist sidewalls. Keep matched devices at equal, generous distance (`>= 1.5-2.0 um` where area permits) from well boundaries, or share one continuous oversized well with symmetric guard-ring margins.
- **LOD (STI stress)**: Shallow Trench Isolation compresses active silicon; `Vth` and mobility depend on distances `SA` and `SB` from gate edge to active edge. Enforce identical unit finger width `W_f`, identical poly pitch, and uniform outer active extensions (using flanking dummies) across all matched fingers.

### 5. Symmetric Routing & Coupling Environment
- Route differential pairs (`INP`/`INN`, `OUTP`/`OUTN`) on identical metal layers with matched trace widths, matched lengths, identical via counts, and mirror-symmetric adjacent neighbors.
- Never route an asymmetric clock, bias, or output trace over only one half of a differential pair; if a crossing is unavoidable, cross both halves identically at 90 degrees on an upper metal layer with grounded shielding underneath.

## Step-by-Step Analog Copilot MCP Workflow
1. **Check active design context**: Call `eda_state_card` to verify `lib`, `cell`, `pdk`, and saved schematic revision SHA-256.
2. **Capture schematic matching intent (if not yet declared)**:
   - Use `virtuoso_schematic_draw` with `placement_groups` (`differential_pair` with `pattern="ABBA"`, `axis="vertical"`, `shared_net`; `current_mirror` with `ratios` and `reference`; `compensation_network`) and `wire_policy` (`symmetric_nets`, `sensitive_nets`, `supply_nets`, `ground_nets`).
   - Verify `schCheck` returns zero errors and zero warnings before layout.
3. **Generate or promote bound VXL placement**:
   - Close any open layout window on the target view, then call `virtuoso_vxl` (`action="gen_from_source"`, `channel_spacing_um >= 1.5` for clean routing channels) or `virtuoso_vxl` (`action="promote_pulsic"`, passing verified `source_revision` and `expected_endpoint` SHA-256).
4. **Verify binding and pin symmetry**:
   - Call `virtuoso_vxl` (`action="check_binding"`) to confirm 1:1 schematic-to-layout instance binding and parameter parity (`w`, `l`, `fingers`, `m`).
   - Call `virtuoso_vxl` (`action="place_pins"`) placing paired inputs/outputs symmetrically on opposite sides of the symmetry axis on the registered `pin_layer`.
5. **Route matched nets first**:
   - Call `virtuoso_vxl` (`action="route"`, passing `nets` for critical differential pairs first, then remaining signal and rail nets) and audit unresolved nets or asymmetry before `export_gds`.

## Diagnostic & Verification Checklist
- [ ] All matched pairs and current mirrors share identical gate orientation (zero mixed `R0`/`R180` or `90 deg` rotations).
- [ ] Unit finger width `W_f`, channel length `L`, and poly pitch match across every member of each matched group.
- [ ] Matched devices sit at symmetric distances from N-well edges (WPE), active edges (LOD), and high-power heat sources.
- [ ] Differential pins and routes (`INP`/`INN`, `OUTP`/`OUTN`) match in metal layer, width, length, and via stack.
- [ ] `virtuoso_vxl` `check_binding` reports zero unbound instances, zero parameter mismatches, and clean revision parity.

## Common Pitfalls
- **Mirroring layout instances with `MY` on asymmetric devices without checking flow direction**: For sensitive high-precision pairs, opposite drain-to-source current flow directions (`+X` vs `-X`) can expose subtle tilt-implant asymmetry; keep current flow or common-centroid cancellation balanced.
- **Placing one side of a mirror right next to the N-well edge**: Even `0.5 um` WPE asymmetry can shift `Vth` by several millivolts in advanced CMOS nodes, breaking `Cpk` on post-layout verification.
- **Matching devices carefully while routing asymmetrically**: A `10-20 fF` parasitic imbalance or asymmetric `R_wire` on input/drain nets easily dominates over well-matched transistors.
- **Packing routing channels too tight (`channel_spacing_um` too small)**: Forces detour jogs and extra vias on one differential branch, destroying electrical symmetry.
