---
name: schematic-layout-craftsmanship
description: "Author clean, hierarchical, engineer-grade Virtuoso schematics and testbenches via virtuoso_schematic_draw: sub-cell partitioning (>12-15 devices), compact signal-flow placement, symmetry, local_label_nets bias/stimulus continuations, and visual/electrical acceptance."
preferred: true
required_tools:
  - virtuoso_schematic_draw
  - eda_state_card
  - workflow_stage
examples:
  - "Organize a 22-device folded-cascode opamp hierarchically with clean compact placement and local_label_nets for bias rails"
  - "原理图美化、整理、排版与层次化拆分：避免走线杂乱和画布拉长，合理配置 local_label_nets 与测试台分区"
metadata:
  stage: schematic_testbench
  domain: analog
---

# Analog Schematic Layout Craftsmanship & Hierarchy

A good analog schematic communicates circuit function in under 10 seconds with zero electrical ambiguity. Never sacrifice readability by cramming 20+ devices onto one flat sheet or by inflating row/column gaps until the page becomes an unreadable strip.

## 1. Hierarchy-First Decomposition (Rule of 12–15 Devices)

When a block exceeds roughly **12–15 physical devices** (for example a folded-cascode or two-stage op-amp with its own bias generator, startup, or CMFB), split it into functional sub-cells before drawing:

| Sub-Block | Typical Scope | Integration Pattern |
|---|---|---|
| `bias_gen` / `ptat_core` | Current-mirror bias ladder, startup, diode stacks (5–10 devices) | Generate clean `symbol` with explicit bias outputs (`vbnc`, `vbpc`, `nb1`, `VDD`, `VSS`) |
| `opamp_core` / `comp_core` | Differential input pair, cascode/folded load, tail, compensation (8–15 devices) | Keep primary signal path physically continuous left-to-right |
| `output_buf` / `cmfb_amp` | Class-AB stage, common-mode feedback loop | Instantiate alongside core at top level |
| Top cell (`<dut>`) | Instantiates sub-cell symbols left-to-right (`bias_gen` → `core` → `buffer`) | Clean schematic overview + matching hierarchical `auCdl` |

Each sub-cell stays compact, easy to inspect, and directly reusable across simulations and VXL layout.

## 2. Signal-Flow Zoning, Symmetry & Compact Grid Discipline

1. **Primary flow**: Inputs on the left, gain/differential/cascode core in the center, compensation and outputs on the right; high-potential supply (`VDD`) at the top, ground/return (`VSS`) at the bottom; bias/clock/control nets in dedicated corridors.
2. **Electrical symmetry = visual symmetry**:
   - **Differential pairs**: Same `row`, mirrored orientations (`R0` left, `MY` right), tail current source centered directly below, active loads aligned directly above.
   - **Series stacks (cascodes / complementary output pairs)**: Align series D/S paths on the same `col` so vertical current paths read straight through without doglegs.
   - **Current mirrors**: Place the diode-connected reference adjacent to its mirrored branches and declare them in `placement_groups`. Omitting `ratios` defaults to `[1, ..., 1]`, and externally-biased mirrors (all members sharing a common gate, source, bulk, and master without an internal diode-connected device, such as cascode limbs or subcell-biased loads) are accepted directly.
   - **Device rotations (`orient` / `rotation`)**: Supports `R0`, `R90`, `R180`, `R270`, `MX`, `MY`, `MXR90`, and `MYR90` with full pin/bounding-box transformation and own-text escape.
   - **Hard safety rule**: Never swap terminals, differential polarities, capacitor top/bottom plates, or bulk ties just to make wires look symmetric; never hide, resize, or alter native PDK symbol text or CDF.
3. **Compact consecutive coordinates**:
   - Use **consecutive integer rows** (`0, 1, 2, 3`) and compact `col` steps (`0, 1, 2, 3...` or `0.5` offsets for centered tails).
   - **Never** double row indices (`0, 2, 4, 6`) or leave multi-column empty gaps (`4.5 → 7`, `12 → 19`) to dodge a label collision — `virtuoso_schematic_draw` maps coordinates linearly (`PITCH_X`, `PITCH_Y`), so skipped rows/columns stretch the page into an ugly `4:1+` strip and explode wire lengths.
   - Target a balanced canvas aspect ratio (roughly `1.3:1` to `2.2:1`), leaving deliberate whitespace only between distinct functional zones.

## 3. Wiring Hygiene: Continuous Signal Trunks + `local_label_nets`

Use `placement_groups` together with `wire_policy` in `virtuoso_schematic_draw`:

- **Keep main analog/RF signal paths physically continuous** (`mode: "trunks"`, enabled automatically with `placement_groups`): differential inputs, folded/cascode internal nodes, feedback/Miller compensation paths, and direct output stages must stay visibly wired with orthogonal routes, unambiguous T-junctions (never 4-way crosses), and zero unused wire tails.
- **Prevent cross-sheet spiderwebs with `wire_policy.local_label_nets`**:
  - List high-fanout or cross-zone bias, clock, enable, or testbench stimulus nets in `wire_policy.local_label_nets` (for example `["nb1", "vbnc", "vbpc", "IBIAS"]` on a flat multi-zone block, or stimulus/control nets in a testbench).
  - Each terminal on a `local_label_nets` net (and its cell port, if ported) gets a clean short outward stub with an unobstructed exact net label, while same-device MOS bulk-to-source ties remain directly wired.
  - Do **not** put primary stage-to-stage analog signal nodes (e.g., `vtail`, `n1`, `fold_l`, `VOUT`) into `local_label_nets`—those belong as continuous physical wires.

## 4. Testbench First-Pass Organization

1. Place the **DUT and its immediate local load/feedback** (`CL`, `RL`, `RFB`, `CFB`, `iprobe`) centrally as one compact group; for RF/S-parameter testbenches, keep input/output `port` instances directly on the left/right main path.
2. Place **DC supplies, bias current sources, clocks, and stimulus sources** (`vdc`, `idc`, `vsin`, `vpulse`) in clean banks to the left or below the DUT so support banks never visually overwhelm the DUT.
3. Use `wire_policy.local_label_nets` for repeated testbench stimulus/supply/clock continuations whenever long physical distribution buses would dominate the canvas, while keeping the main DUT-to-load/feedback path physically wired.

## 5. Dual Acceptance Gate (Electrical + Visual)

Never treat a pretty drawing as proof of electrical correctness, and never stop at `schCheck=0/0` if the drawing is visually unreadable:

- **Electrical (mandatory)**: `schCheck` reports **0 errors / 0 warnings**, exact symbol-to-schematic port parity, all 4-terminal bulk pins explicitly bound, and `auCdl` netlist matches every device master and effective `W/L/nf/m/R/C`.
- **Visual self-review**: Primary signal path traceable in `<10 s`, balanced aspect ratio (no `4:1+` stretched noodles), matched pairs aligned, zero overlapping labels or obscured PDK text, zero unused dangling tails, and clean separation between signal paths and bias/support banks.
