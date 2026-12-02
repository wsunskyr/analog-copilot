---
name: modgen-common-centroid
description: "Construct matched analog transistor arrays using 1D interdigitation (ABBA) or 2D common-centroid matrices, even finger splitting, rail-tied perimeter dummies, and compact aspect ratios via virtuoso_vxl."
preferred: true
required_tools:
  - virtuoso_vxl
  - eda_state_card
  - virtuoso_gui_handoff
examples:
  - "Organize our OTA input pair and current mirror into an ABBA / 2D common-centroid array with perimeter dummies tied to rails."
  - "帮我设计差分输入对和比例电流镜的共质心阵列（ABBA 或二维交叉阵列），并规范偶指拆分与外围 dummy 接法。"
metadata:
  stage: layout_matching_vxl
  domain: analog
---

# Modgen & Common-Centroid Array Design

## When to Use
- When laying out input differential pairs, precision current mirrors (`1:1` or `1:K` ratios), cross-coupled pairs, or matched capacitor/resistor arrays (`2x2` MIM arrays).
- When linear process, oxide-thickness, or thermal gradients across the block must be cancelled to preserve offset (`Vos`), CMRR, and mirror ratio accuracy.
- When choosing between 1D interdigitation (`ABBA`) and 2D cross-coupled common-centroid matrices.

## Engineering Principles & Criteria

### 1. 1D Interdigitation vs 2D Common-Centroid Matrices
Choose the array topology based on total finger count and sensitivity:
- **1D Interdigitated (`ABBA`, `ABBAABBA`)**:
  - Cancels linear 1D gradients along the X-axis while keeping wiring compact and low-capacitance.
  - Preferred for moderate-width pairs (`4` or `8` total active fingers) and low-area current mirrors where Y-axis span is small.
- **2D Cross-Coupled Common-Centroid**:
  - **1:1 pair (2 rows)**:
    `D  A  B  B  A  D`
    `D  B  A  A  B  D`
  - **1:2 ratio mirror (2 rows, `A` = ref, `B` = 2x copy)**:
    `D  B  A  B  D`
    `D  B  A  B  D` (or `D B A B D` / `D A B B A D` for 2:4 split)
  - Cancels linear gradients simultaneously in **both X and Y** (`centroid_x(A) == centroid_x(B)` and `centroid_y(A) == centroid_y(B)`).
  - Required for high-precision input pairs (`Vos < 1-2 mV`), bandgap BJTs/mirrors, and large-area devices whose height spans significant thermal or stress gradients.

### 2. Even Finger Splitting & Unit Sizing
- Split every matched device into an **even number of identical unit fingers** (`fingers = 2, 4, 6, 8, ...`) with equal `W_f` and `L`.
- For non-1:1 mirrors (`1:K`), choose a common unit width `W_unit` so both reference and mirror devices consist of integer multiples of the exact same unit transistor (never match a single wide finger against multiple narrow fingers).
- Keep `W_f` bounded (`~1-5 um` per finger depending on node) so poly gate resistance `R_g ~ R_sq,poly * W_f / (3 * L)` stays low and does not degrade thermal noise or high-frequency phase margin; use double-sided gate contacts when `W_f` is large.

### 3. Perimeter Dummy Devices (Mandatory Boundary Equalization)
- Place at least **one dummy finger column (`D`) on each left/right end** of every active row (`D ... D`), using the exact same `L`, `W_f`, and poly pitch as active fingers so outer active gates experience identical lithography etch loading and STI/LOD stress.
- For ultra-sensitive 2D arrays, add top/bottom dummy poly/active stripes as well.
- **Dummy terminal connections (never float!)**:
  - **NMOS dummies**: tie Gate, Drain, Source, and Bulk cleanly to quiet analog `VSS`/`AVSS` (device firmly OFF, zero leakage path, acts as quiet shield).
  - **PMOS dummies**: tie Gate, Drain, Source, and N-well cleanly to quiet analog `VDD`/`AVDD`.

### 4. Compact Aspect Ratio & Wiring Balance
- Target an overall array aspect ratio between **`1:1` and `2:1`**. Long, skinny strips enlarge the spatial span `D` (increasing gradient mismatch and cross-routing resistance) and create unbalanced wire capacitance between center and edge fingers.
- Route inter-row cross-connections with identical metal layers and equal via counts so `A` and `B` see identical parasitic `R` and `C` to ground and to each other.

## Step-by-Step Analog Copilot MCP Workflow
1. **Verify schematic finger & ratio readiness**: Call `eda_state_card` to inspect the active cell and confirm matched devices already use even finger counts and common unit `W_f`/`L` (if not, adjust schematic parameters cleanly before layout).
2. **Generate or promote VXL placement**:
   - Ensure the target layout view is closed, then run `virtuoso_vxl` (`action="gen_from_source"`, or `action="promote_pulsic"` with verified `source_revision` and `expected_endpoint` when promoting a placed common-centroid array).
3. **Validate binding and parameter parity**:
   - Call `virtuoso_vxl` (`action="check_binding"`) to verify all split fingers, matched groups, and unit devices bind 1:1 to the schematic with zero parameter drift.
4. **Interactive visual review / Modgen refinement (when needed)**:
   - Call `virtuoso_gui_handoff` (`action="preflight"` first to check `.cdslck` and unsaved state, then `action="handoff"` with `view="layout"`) if interactive GUI Modgen inspection or manual matrix fine-tuning is requested. Follow the active `interaction_mode` (`interactive` card vs `autonomous` draft).
5. **Pin placement, symmetric routing, and GDS export**:
   - Call `virtuoso_vxl` (`action="place_pins"`), then `virtuoso_vxl` (`action="route"`) prioritizing differential and mirror nets, and finish with `virtuoso_vxl` (`action="export_gds"`) before DRC/LVS.

## Diagnostic & Verification Checklist
- [ ] Every matched pair/mirror uses identical unit `W_f`, `L`, gate orientation, and an even finger split.
- [ ] Centroid coordinates `(x_bar, y_bar)` coincide for every paired device (`A` and `B`).
- [ ] Left/right perimeter dummy fingers (`D`) flank every active row with identical poly pitch.
- [ ] All NMOS dummy terminals (`G/D/S/B`) are tied to `VSS`, and all PMOS dummy terminals are tied to `VDD` (zero floating gates or diffusions).
- [ ] Array aspect ratio stays compact (`~1:1` to `2:1`) and cross-routing between rows has matched layer/via symmetry.

## Common Pitfalls
- **Leaving dummy gates or drains floating**: Floating dummies pick up capacitive charge, induce threshold drift, and trigger LVS floating-node or ERC antenna errors.
- **Forgetting to include dummies in the schematic when required by LVS**: If the LVS deck does not auto-filter rail-tied dummies, uninstantiated layout dummies cause extra-device LVS mismatches; confirm LVS dummy-filtering rules or instantiate them explicitly.
- **Using an odd finger count (`3` or `5`) on a differential pair**: Breaks exact `ABBA` mirror symmetry and forces unequal drain/source diffusion counts between `A` and `B`.
- **Over-fragmenting into huge 2D arrays on high-speed nodes**: Excessive inter-row cross-wiring adds heavy parasitic `C_gd`/`C_dd` and degrades `UGBW` and `PM`; balance gradient cancellation against routing capacitance.
