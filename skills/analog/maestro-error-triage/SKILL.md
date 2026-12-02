---
name: maestro-error-triage
description: "Triage Maestro and Spectre simulation failures systematically across netlisting, model/corner bindings, simulator convergence, and expression eval errors."
preferred: true
required_tools:
  - virtuoso_maestro
  - job_status
  - eda_job_list
  - eda_state_card
examples:
  - "Triage why a Maestro simulation failed with netlist error, missing model section, or eval err"
  - "排查 Maestro/Spectre 仿真报错、网表失败、模型区段缺失或测量表达式 eval err"
metadata:
  stage: simulation_debug
  domain: analog
---

# Maestro & Spectre Simulation Error Triage Ladder

Do not blindly re-run failed simulations. Classify the failure into one of **five deterministic fault buckets** from the exact job receipt and log before editing anything.

## 1. Check Active Job & State First

1. Inspect active/recent jobs via `eda_job_list` and `job_status` before resubmitting any mutating run.
2. Check `eda_state_card` for stale locks (`.cdslck`), mismatched revisions, or partial corner receipts.

## 2. Five-Stage Fault Classification Ladder

Classify from earliest failing pipeline stage to latest:

| Stage | Signature in Maestro / Spectre Output | Root Cause | First Action |
|---|---|---|---|
| **1. Session / Environment / License** | Timeout connecting to bridge, license checkout failure, missing `cds.lib` library, read-only session | Unhealthy Virtuoso session or locked cellview | Run `eda_preflight` / `virtuoso_session_ensure`; check `.cdslck` in `eda_state_card` |
| **2. Netlisting (`si` / `auCdl` / Spectre netlist)** | `Terminal not found`, `Undefined subcircuit`, `Unresolved view`, `Illegal parameter` | Symbol/schematic pin drift, missing stop view, or bad CDF parameter syntax | Run `schematic-connectivity-audit` & `schematic-cdf-pitfalls`; verify `schCheck=0/0` |
| **3. Model & Corner Setup** | `Cannot open model file`, `Section 'ss' not defined`, `Undefined model 'nch'` | Wrong PDK model path or section name mismatch (e.g., `ss` vs `ff_25` vs `tt_pre`) | Read `analog-copilot://pdk/<pdk>` to verify exact `model_file` and `sections` names |
| **4. Simulator Runtime / Convergence** | `ERROR (SPECTRE-...)`, `No convergence in DC`, `Timestep too small`, `Singular matrix`, `KCL residual` | Floating node, ideal voltage loop, discontinuous behavioral model, or stiff transient | Load `spectre-convergence-debug` (`skill_read(name="spectre-convergence-debug")`) |
| **5. Output Expression (`eval err` / `nil`)** | Simulation status `finished` / `completed`, but one or more scalar outputs report `eval err` or `nil` | Wrong net/terminal name, wrong analysis result tag, unaligned `calcVal`, or non-crossing `gainMargin` | Check net names in netlist, check `maestro-measurement-formulas` (especially `gainMargin` no-crossover!) and `maestro-calcval-cross-test` |

## 3. Fast Diagnostic Checks for `eval err` & Common IC26.1 Failures

When Spectre finishes cleanly yet a measurement returns `eval err` (which now fails verification explicitly via `data.eval_errors`, `verification_status="failed"`, and `errors`):
1. **Verify the analysis & dataset name actually ran**:
   - Un-swept `dc` (`saveOppoint: true`) writes dataset `"dcOp"` (use `VDC("/VOUT")`, `IDC("/V_VDD/PLUS")`), NOT `"dc"` (`VS("/VOUT")` / `v("/VOUT" ?result "dc")` only exist when a DC sweep ran!).
   - To sweep a design variable in `dc`, use `"designVar": "VCM"` (NOT `"param": "VCM"`, which fails Spectre with 1 error unless a device `dev` is given).
2. **Verify `stb` probe binding (`iprobe` & `diffstbprobe`)**:
   - If `input.scs` shows `stb stb start=... stop=... annotate=status` with **no `probe=...`**, your `probe` path did not match the schematic instance name! Match the exact instance (`"/IPRB0"` or `"/DIFFPRB0"`, never `:probe` or a guessed name) and set `stbProbeMode: "differential"`, `probeType: "Probe Instance"` for `analogLib/diffstbprobe` (terminals `IN1`, `IN2`, `OUT1`, `OUT2`).
   - Prefer `phaseMargin(getData("loopGain" ?result "stb"))` and `cross(dB20(getData("loopGain" ?result "stb")) 0 1 "falling")` over `getData("phaseMargin" ?result "stb_margin")`, which can return `eval err` in IC26.1 even when `loopGain` is valid.
3. **Verify `noise` input/output probe options**:
   - Output noise (`value(getData("out" ?result "noise") 10k)`, `sqrt(integ(getData("out" ?result "noise")**2 1 10M))`) requires `outType: "voltage"`, `p: "/VOUT"`, `n: "/gnd!"` (or `oprobe`).
   - Input-referred noise (`getData("in" ?result "noise")`) requires `inType: "voltage"`, `inVsrc: "/V_IN_AC"` AND verifying `iprobe=<VSRC>` appears in `input.scs`; if Spectre omitted `iprobe`, `"in"` evaluates to `eval err`.
4. **Verify `tran` edge-function arguments**:
   - `riseTime`/`slewRate`/`settlingTime` with `nil` y-bounds frequently return `eval err` on clipped or ringing waveforms in IC26.1. Use `ymax(deriv(clip(VT("/VOUT") t1 t2)))`, `((ymax(clip(...)) - v_final) / (v_final - v_init)) * 100`, or explicit-threshold `cross(...)` expressions.
5. **Verify signal path syntax & `oppoint_devices` limits**:
   - Schematic node names use leading slash (`VDC("/VOUT")`); hierarchy uses `/I0/M1/D`.
   - Post-sim DSPF supply current uses `<VSRC>:p` or `<VSRC>:1`, NOT `/<VSRC>/PLUS` if flattened!
   - `oppoint_devices` allows at most **20** device paths per test (empty `[]` is treated as omitted; split >20 devices across tests or select critical bias/signal-path transistors).
6. **Check `RFB` / `CFB` shadowing**: Read back effective per-test variables in `virtuoso_maestro` — a global `CFB="1"` shadowing a test `CFB="0"` breaks `stb` and `tran` silently!
7. **Distinguish benign non-crossing**: If ONLY a Gain Margin output (`gm*`, `gain_margin*`, `stb_gm*`, or `gainMargin(...)` with no explicit spec) is `nil`/`eval err` while another output in the same `stb` test (e.g. `phaseMargin > 45 deg`) is finite, Maestro records it under `unbounded_gain_margin_outputs` (not `eval_errors`). Confirm via `ymin(phaseDegUnwrapped(getData("loopGain" ?result "stb")))` that loop phase never crossed `-180 deg`.

## 4. Reporting Discipline

- Always preserve exact error status (`failed`, `partial`, `eval_err`, `not_evaluated`) and quote the exact failing test, corner, and fault bucket.
- Never mask a failed corner by averaging only passing corners or fabricating fallback scalars.
