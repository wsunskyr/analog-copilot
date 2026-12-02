# Transistor Sizing, PVT, Monte Carlo & Post-Sim Workflow

Structured optimization and robustness sign-off workflow (`analog_optimize`, `verification_dcop`, `verification_pvt`, `verification_mc`, `ams_bind`) for analog blocks.
Discover installed stage playbooks via `analog-copilot://skills/catalog` or
`skill_search(stage=...)` (`skill_read(name=...)` returns the full skill Markdown in
one call by default, up to 32,000 chars).

> **Design-Session Guardrail**: Never read, grep, or inspect Analog Copilot server
> implementation files (`edastack/*.py`, `scripts/`, `.runtime/state.sqlite3`) during
> sizing or verification sessions. Use MCP tool schemas, structured tool diagnostics
> (`recommended_skills`), `skill_read`, `eda_kb_search` / `eda_kb_read`, and
> `analog-copilot://*` resources; report the exact `job_id` and error if an internal
> server defect blocks progress.

## 1. PDK Profile, `gm/Id` Seed & Operating Point Baseline

1. Read `analog-copilot://pdk/<pdk_id>` (or query `eda_kb_search(query="<pdk>", scope="pdk")`)
   to confirm supply rails, device masters, model sections, and nominal/corner sets.
2. Consult `gmid-device-characterization`, `opamp-compensation-sizing`, or
   `bandgap-ldo-bias-design` via `skill_read` to establish an analytically grounded seed
   with stability and headroom margin.
3. Run `verification_dcop` (guided by `dcop-headroom-audit`) on the nominal schematic
   point to verify region of operation (`Vds - Vdsat`, overdrive `Vov`, branch currents,
   and headroom) before optimizing.
4. Check local project/user design rules and knowledge-graph constraints via
   `eda_kb_search(query="<block>", scope="graph")` and `scope="rules"`.

## 2. Iterative Sizing Optimization (`analog_optimize`)

1. Start from a PDK-neutral topology skeleton (`OPAMP_2STG_MILLER`, `OTA_FC`, `OTA_TEL`, `BGR_REF`, `LDO_REG`)
   and verify measurement formulas using `maestro-measurement-formulas`
   (`resource="references/measurements.md"`) and `maestro-calcval-cross-test`.
2. Define explicit parameter bounds (`W`, `L`, `M`/`fingers`, compensation `Cc`/`Rz`, `Ibias`)
   and scalar objective/constraint targets (`dc_gain_db`, `ugbw_hz`, `phase_margin_deg`, `idd`, `slew_rate`).
3. Run `analog_optimize` using built-in strategies or custom local optimizers placed in
   `.analog-copilot/optimizers/*.py` or `~/.analog-copilot/optimizers/*.py`.
4. On simulation or convergence issues, load `maestro-error-triage`,
   `spectre-convergence-debug`, or `leakage-power-debug` before tuning solver tolerances.
5. Retain per-iteration simulation evidence; never claim convergence from surrogate predictions alone.

## 3. Multi-Corner PVT, Monte Carlo & Electrical Assertions

1. **PVT matrix (`verification_pvt` + `pvt-corner-closure`)**: Plan corners across process
   (`tt`, `ss`, `ff`, `sf`, `fs`), supply scaling, and temperature extremes. Use
   `smart_prune=true` for fast design-loop triage and the full 45-corner matrix before sign-off.
2. **Mismatch & Yield (`verification_mc` + `montecarlo-mismatch-yield`)**: Evaluate mean,
   sigma, `Cp`, `Cpk`, outliers, and specification yield. Keep `not_evaluated` when sample
   counts are below the required minimum.
3. **Electrical assertions (`electrical-assertions-signoff`)**: Verify oxide SOA,
   reverse-biased bulk junctions, and worst-corner saturation margin via `verification_dcop`.
4. **AMS top-down binding (`ams_bind` + `ams-behavioral-binding`)**: Bind behavioral views
   (`.va`, `.vams`, `.v`), schematic, and extracted views to one block contract; clearly label
   behavioral checks as `evidence_level="behavioral"`.

## 4. Layout, Physical Sign-Off & Parasitic Post-Sim Closure

- Execute VXL matching and connectivity (`analog-matching-constraints`,
  `modgen-common-centroid`, `diffusion-abutment-chaining`,
  `guardring-substrate-isolation`, `vxl-connectivity-flightlines`) via `virtuoso_vxl`.
- Close DRC/LVS/PEX (`calibre-drc-triage`, `calibre-lvs-debug`,
  `dspf-parasitic-integrity`) via `virtuoso_pv`.
- Replay frozen `pre_baseline` in `post_sim` (`postlayout-degradation-closure`) and
  inspect UGBW, phase margin, settling time, offset, and current deltas; if parasitic
  degradation violates specs, isolate offending nets and re-close from `layout` or `schematic`.
