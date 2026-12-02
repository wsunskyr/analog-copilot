---
name: analog-copilot
description: >-
  Run local or remote analog and mixed-signal IC flows through Analog Copilot
  MCP: Virtuoso schematic entry, Maestro/Spectre simulation, VXL layout,
  Calibre DRC/LVS/PEX sign-off, parasitic post-sim, PVT/Monte Carlo verification,
  and progressive native skill/KB routing.
metadata:
  stage: general
  origin: original-project-instructions
---

# Analog Copilot Operational Contract

Use the attached `analog_copilot` MCP server as the source of truth for live
design state, PDK profiles, bounded tool execution, and verification receipts.

## 1. Progressive Disclosure & On-Demand Discovery
- Call `eda_state_card` first for `run_id`, active cellview, revisions, `interaction_mode`, and open prompts.
- Discover MCP resources on demand via `resources/list` and `resources/read`: `analog-copilot://runtime/policy`, `analog-copilot://pdk/<id>`, and `analog-copilot://skills/catalog`.
- Route stage expertise with `skill_search(query=..., stage=...)` and load full guides in 1 call via `skill_read(name=...)` (returns full Markdown up to 32,000 chars by default, `truncated=false`; pass `resource=...` for `workflows/analog-closure.md`, `workflows/sizing-and-pvt.md`, or `references/measurements.md`). Use `eda_kb_search` / `eda_kb_read` for user docs, knowledge graphs, and layered rules.

## 2. Never Inspect Server Source During Design Sessions
- When running circuit design, simulation, layout, PV, or verification workflows, **NEVER** read, grep, or inspect Analog Copilot server implementation files (`edastack/*.py`, `scripts/`, `.runtime/state.sqlite3`) to debug tool usage or work around errors.
- Work strictly through MCP tool schemas, structured tool diagnostics (`recommended_skills`), `skill_read(name=...)` (full body in 1 call), `eda_kb_search` / `eda_kb_read`, and `analog-copilot://*` resources (`analog-copilot://skills/catalog`, `analog-copilot://pdk/<pdk>`, `analog-copilot://runtime/policy`).
- If an internal server defect blocks progress, report the exact `job_id` and error instead of reading server Python code.

## 3. Native Skill Stage Checkpoints (Load Only Current Stage)
| Stage (`stage` filter) | Native Skills (`skill_read`) |
|---|---|
| `architecture_sizing` | `gmid-device-characterization`, `opamp-compensation-sizing`, `bandgap-ldo-bias-design` |
| `schematic_testbench` | `schematic-cdf-pitfalls`, `schematic-layout-craftsmanship`, `analog-testbench-stimulus`, `schematic-connectivity-audit`, `ams-behavioral-binding` |
| `maestro_measurements` | `maestro-measurement-formulas`, `maestro-calcval-cross-test`, `dcop-headroom-audit` |
| `simulation_debug` | `maestro-error-triage`, `spectre-convergence-debug`, `leakage-power-debug` |
| `pvt_mc_verification` | `pvt-corner-closure`, `montecarlo-mismatch-yield`, `electrical-assertions-signoff` |
| `layout_matching_vxl` | `analog-matching-constraints`, `modgen-common-centroid`, `diffusion-abutment-chaining`, `guardring-substrate-isolation`, `vxl-connectivity-flightlines` |
| `pv_pex_postsim` | `calibre-drc-triage`, `calibre-lvs-debug`, `dspf-parasitic-integrity`, `postlayout-degradation-closure` |

## 4. Interaction Mode, Execution & Sign-Off Gates
- Respect `interaction_mode` / `suppress_user_prompt` from `eda_state_card` or `analog-copilot://runtime/policy` and verify `.cdslck` state before mutation.
- In `interactive` mode, surface `action_required` cards via host prompt tools (`ask_question` / `request_user_input` / `AskUserQuestion`) and resume with `prompt_id`, `decision`, and `context_snapshot_sha256`; in `autonomous` mode, never block on modal prompts.
- Execute bounded core tools (`eda_preflight`, `virtuoso_session_ensure`, `virtuoso_gui_handoff`, `virtuoso_schematic_draw`, `virtuoso_maestro`, `virtuoso_vxl`, `virtuoso_pv`, `workflow_stage`, `analog_optimize`, `verification_pvt`, `verification_mc`, `verification_dcop`, `ams_bind`); track async runs via `job_status` / `eda_job_list` before retrying.
- **Serial EDA lane**: serialize heavy Virtuoso/Spectre/VXL/Calibre calls one at a time per library/cell; never run `workflow_stage` in parallel with `virtuoso_pv`, `virtuoso_vxl`, or `virtuoso_maestro`.
- Sign off strictly on receipts: distinguish `native` vs `behavioral` evidence, preserve `failed`/`partial`/`not_evaluated` verbatim, and require `schCheck=0/0`, Rule-B compact scalars, and same-revision SHA-256 DRC/LVS/DSPF receipts.
