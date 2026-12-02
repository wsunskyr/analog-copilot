# Analog Full-Flow Closure Workflow

End-to-end 7-stage analog closure driven by `workflow_stage`:
`schematic -> pre_sim -> layout -> drc -> lvs -> pex -> post_sim`.

Use `analog-copilot://skills/catalog` or `skill_search(stage=...)` to load only the
native skill needed for the active stage (`skill_read(name=...)` returns the full skill
body in a single call by default, up to 32,000 chars).

> **Design-Session Guardrail**: Never read, grep, or inspect Analog Copilot server
> implementation files (`edastack/*.py`, `scripts/`, `.runtime/state.sqlite3`) during
> design sessions. Rely strictly on MCP tool schemas, structured tool diagnostics
> (`recommended_skills`), `skill_read`, `eda_kb_search` / `eda_kb_read`, and
> `analog-copilot://*` resources; report the exact `job_id` and error if an internal
> server defect blocks progress.

## 1. Compose & Cursor Discipline

1. Run `eda_preflight` and `eda_state_card` before composing a run.
2. Start with a concise `workflow_stage` compose payload (`stages`, `lib`, `cell`, `pdk`).
   Query `topology_search` / `topology_resolve` (and `eda_architecture_select` when
   interactive choice is required) when starting from a reference topology (LDO, ring VCO,
   bandgap reference, OTA).
3. For each stage, send `{"op": "prepare", "expected_version": N, "stage_options": {...}}`.
   Fill missing fields from the receipt, submitting full arrays when updating devices or tests.
4. Once `ready`, send `{"op": "advance", "expected_version": N}`.
5. On recovery, read `{"op": "status"}`; use `reconcile` when `reconcile_required`,
   inspect child jobs via `eda_job_list` / `job_status`, and call `{"op": "bundle"}`
   only after `plan_completed`.
6. **Serial EDA lane per library/cell**: execute heavy Virtuoso, Spectre/Maestro,
   VXL, and Calibre calls strictly one at a time per library/cell — wait for each
   job to finish before launching the next, and never run `workflow_stage` in
   parallel with `virtuoso_pv`, `virtuoso_vxl`, or `virtuoso_maestro`.

## 2. Stage Checkpoints, Native Skills & Exit Gates

| Stage | Native Skill Checkpoints (`skill_read`) | Primary Tool Action | Required Verification Receipt |
|---|---|---|---|
| **Architecture & Sizing** | `gmid-device-characterization`, `opamp-compensation-sizing`, `bandgap-ldo-bias-design` | `topology_search` / `topology_resolve`, `eda_architecture_select`, `analog_optimize` | Analytically grounded sizing seed and compensation targets with margin. |
| **`schematic`** | `schematic-cdf-pitfalls`, `schematic-layout-craftsmanship`, `schematic-connectivity-audit`, `ams-behavioral-binding` | Split >12-15 device blocks hierarchically (`bias_gen` / `core`); author via `virtuoso_schematic_draw` with compact grid, explicit PDK masters, CDF params, bulk ties, `placement_groups`, and `wire_policy.local_label_nets` for cross-zone bias/stimulus nets; regenerate symbol. | `schCheck=0/0`, clean symbol pin contract, balanced visual layout, published `auCdl`. |
| **`pre_sim`** | `analog-testbench-stimulus`, `maestro-measurement-formulas` (+ `references/measurements.md`), `maestro-calcval-cross-test`, `dcop-headroom-audit`; on failure: `maestro-error-triage`, `spectre-convergence-debug`, `leakage-power-debug` | Build single `<dut>_tb` and run `virtuoso_maestro` (`dc`, `ac`, `stb`, `tran`) + `verification_dcop` with frozen `test_plan`. | Native scalar metrics (Rule-B), `tb_snapshot`, `pre_baseline`, verified DCOP headroom. |
| **PVT & MC** | `pvt-corner-closure`, `montecarlo-mismatch-yield`, `electrical-assertions-signoff` | `verification_pvt`, `verification_mc`, `verification_dcop` | Explicit corner coverage, Cpk/yield stats, SOA & headroom sign-off. |
| **`layout`** | `analog-matching-constraints`, `modgen-common-centroid`, `diffusion-abutment-chaining`, `guardring-substrate-isolation`, `vxl-connectivity-flightlines` | `virtuoso_vxl` (`gen_from_source` -> `place_pins` -> `route` -> `check_binding`) and export GDS. | Clean VXL connectivity binding, symmetric matching, non-empty metal pins, saved revision GDS. |
| **`drc` / `lvs`** | `calibre-drc-triage`, `calibre-lvs-debug` | `virtuoso_pv(action="drc")` then `virtuoso_pv(action="lvs")` bound to the same revision GDS and `auCdl`. | SHA-256 bound clean DRC/LVS receipts matching the layout revision. |
| **`pex`** | `dspf-parasitic-integrity` | `virtuoso_pv` RC/RCC DSPF extraction bound to passing LVS receipt and `pin_contract`. | Verified `<cell>.pex.dspf` with port order, unit, and net mapping audit. |
| **`post_sim`** | `postlayout-degradation-closure` | Replay frozen `test_plan` with `dspf_include` and compare against `pre_baseline`. | Paired `pre_vs_post` scalar table with matching corners, loads, and units. |

## 3. Single-Testbench & Capacitor Array Practices

- **Feedback switching (`RFB` / `CFB`)**: Use `VOUT -> IPRB0 (iprobe) -> VINN`.
  Set `RFB`/`CFB` per test in `tests[].vars` so global variables never shadow test values:
  - Open-loop AC: `RFB="1G"`, `CFB="1"`.
  - Closed-loop DC / STB / Tran: `RFB="1"`, `CFB="0"` (or `"1a"`). Never leave `CFB="1"` in STB/Tran.
- **Supply current sign-off**: Measure `abs(IDC("/<VSRC>/PLUS"))` in pre-sim and match
  `<VSRC>:p` / `<VSRC>:1` in post-sim with consistent sign and units.
- **Physical MIM capacitor arrays**: Inspect target PCell CDF (`aryX`, `aryY`), confirm
  effective capacitance and plate polarity, and verify the same revision across LVS and PEX.
