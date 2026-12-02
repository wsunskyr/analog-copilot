---
name: calibre-drc-triage
description: "Run Calibre DRC in block mode, triage violations into hard geometric fixes, antenna rules, and documented block-level density waivers, and handle interactive RVE inspection handoff (open_rve_and_pause) via virtuoso_pv and workflow_stage."
preferred: true
required_tools:
  - virtuoso_pv
  - workflow_stage
  - eda_state_card
  - job_status
examples:
  - "Run Calibre DRC on our layout, classify real geometric/antenna errors vs waivable block-level density warnings, and open RVE if needed."
  - "帮我跑 Calibre DRC 并分类排查违例，区分必须修复的几何/天线规则和模块级可豁免密度警告，交互模式下按需拉起 RVE。"
metadata:
  stage: pv_pex_postsim
  domain: analog
---

# Calibre DRC Triage & Sign-Off Closure

## When to Use
- After VXL routing and `export_gds` produce a saved layout candidate ready for physical rule checking.
- When triaging a Calibre DRC report containing mixed geometric errors, antenna warnings, and block-level density/boundary rules.
- When deciding whether to fix layout geometry, open native Calibre RVE (`open_rve_and_pause`), or apply documented block-level waivers before PEX.

## Engineering Principles & Criteria

### Four-Bucket DRC Triage Taxonomy
Never treat all DRC rule hits equally; classify every violation before editing layout or issuing waivers:

| Bucket | Typical Rules | Disposition |
| --- | --- | --- |
| **1. Hard Geometric / Manufacturing** | Min width, min spacing, end-of-line spacing, `CO`/`VIA` metal enclosure, min area, active/poly notch, well/implant overlap, off-grid shapes, latch-up tap spacing | **MUST FIX** in layout before LVS/PEX. Never waive. |
| **2. Process Antenna** | Long floating upper-metal segments (`M2`/`M3`/`M4`) connected to thin-oxide transistor gates exceeding metal-to-gate area ratio | **MUST FIX** before sign-off via metal jumper (`M_top` bridge near gate) or reverse-biased antenna diode tied to `VSS`. |
| **3. Block-Level Density & Chip-Edge** | Min/max metal, poly, or `OD` density, seal-ring, die-boundary, or chip-frame rules that only close after full-chip tiling/dummy fill | **WAIVABLE at block level ONLY** if listed in the PDK's registered block-mode waiver contract and explicitly documented. |
| **4. Setup / Export Faults** | Missing layer map, empty GDS top cell, missing auxiliary deck files, or stale GDS from prior revision | **FIX INFRASTRUCTURE** immediately; re-export GDS and re-run DRC. |

### Resource & Admission Guardrails
- `virtuoso_pv` enforces safe execution bounds (`free -m >= 3072 MB`, `turbo <= 2`) and stamps input/deck SHA-256 fingerprints so DRC receipts bind to the exact saved GDS.
- Always run with `block_mode=true` for standalone analog macro sign-off so registered block-level chip-boundary rules are distinguished cleanly from hard geometric errors.

### Interactive RVE Handoff vs Autonomous Mode
- When `workflow_stage` or PV gating detects minor/waivable DRC warnings in `interactive` mode, it returns a non-blocking `action_required` card with three options: `confirm_waive_and_proceed`, `open_rve_and_pause`, or `abort`.
- Choosing `open_rve_and_pause` (or calling `virtuoso_pv` with `open_rve=true` and `results_db`) launches native Calibre RVE on the desktop for visual polygon inspection while holding PEX paused.
- In `autonomous` mode (`suppress_user_prompt=true`), hard geometric/antenna errors still block progression automatically; only registered waivable block-level warnings may be logged and passed.

## Step-by-Step Analog Copilot MCP Workflow
1. **Verify active revision & policy**: Call `eda_state_card` to confirm `lib`, `cell`, `pdk`, `interaction_mode`, and latest layout OA revision.
2. **Execute Calibre DRC**:
   - Call `virtuoso_pv` (`action="drc"`, `lib`, `cell`, `pdk`, `view="layout"`, `block_mode=true`, `turbo=2`), or advance the `drc` stage through `workflow_stage`.
   - Poll `job_status` until terminal; do not resubmit while a Calibre run is active.
3. **Triage violations by bucket**:
   - Separate non-zero rule hits into Bucket 1 (hard geometric), Bucket 2 (antenna), Bucket 3 (registered block-level density/boundary waivers), and Bucket 4 (setup).
   - Rank Bucket 1/2 rules by root-cause cluster (e.g., one tight routing channel causing 20 spacing/enclosure errors).
4. **Inspect visually in RVE when ambiguous (interactive mode)**:
   - If polygon geometry is unclear, call `virtuoso_pv` (`action="drc"`, `open_rve=true`, `results_db=<remote_db_path>`, `rve_title="<cell> DRC"`) or select `open_rve_and_pause` on the `workflow_stage` card.
5. **Fix and close loop**:
   - Repair Bucket 1/2 violations in layout (via `virtuoso_vxl` routing/pin/spacing updates and fresh `export_gds`), then re-run `virtuoso_pv` (`action="drc"`) until zero non-waived violations remain.
   - Only proceed to LVS/PEX once the fresh DRC receipt matches the current GDS SHA-256.

## Diagnostic & Verification Checklist
- [ ] DRC ran with `block_mode=true`, `turbo <= 2`, and verified PDK runset/deck SHA-256.
- [ ] Zero hard geometric, via-enclosure, off-grid, well-spacing, or latch-up violations remain.
- [ ] Zero unresolved process-antenna violations on thin-oxide gates.
- [ ] Any remaining warnings strictly belong to the PDK's documented block-level density/frame waiver list and are recorded in the sign-off bundle.
- [ ] DRC receipt GDS hash matches the exact layout revision handed to LVS and PEX.

## Common Pitfalls
- **Waiving `VIA` enclosure or min-spacing errors as "minor warnings"**: Manufacturing geometry failures cause open circuits or shorts in silicon and must never be waived.
- **Ignoring antenna violations on small analog blocks**: Long upper-metal routes to small input gates can exceed plasma-etch charge ratios even inside a compact OTA; drop a brief higher-metal jumper directly beside the gate.
- **Re-running DRC against an old `gds_path`**: After editing layout, always regenerate GDS from the saved OA view so DRC verifies the latest geometry.
- **Opening RVE in `autonomous` mode**: Respect `interaction_mode`; do not block autonomous pipelines waiting on interactive GUI review.
- **Fixing symptoms one polygon at a time**: When dozens of spacing errors appear in one channel, widen `channel_spacing_um` or shift the trunk cleanly instead of adding jagged local jogs that create new notch errors.
