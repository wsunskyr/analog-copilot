---
name: dspf-parasitic-integrity
description: "Select Calibre PEX extraction modes (rcc/rc/c) after an LVS-clean gate and audit DSPF parasitic netlists for port order/case alignment, unit scaling, NaN/island anomalies, and verified Spectre binding via virtuoso_pv and workflow_stage."
preferred: true
required_tools:
  - virtuoso_pv
  - workflow_stage
  - eda_state_card
  - job_status
examples:
  - "Run rcc parasitic extraction after LVS clean and audit the DSPF port order, net mapping, unit scaling, and Spectre binding before post-layout simulation."
  - "LVS 通过后帮我执行 RCC 寄生参数提取（PEX），并在后仿前核查 DSPF 的端口顺序、单位缩放、空/断孤岛与网表绑定完整性。"
metadata:
  stage: pv_pex_postsim
  domain: analog
---

# DSPF Parasitic Extraction & Integrity Audit

## When to Use
- Immediately after achieving a verified `LVS CORRECT` receipt on the current GDS and CDL revision.
- When choosing between `rcc`, `rc`, and `c` parasitic extraction modes for analog blocks.
- Before launching post-layout Spectre simulation — to guarantee the extracted `.pex.dspf` netlist is structurally valid, port-aligned, and truly bound (never silently falling back to schematic).

## Engineering Principles & Criteria

### 1. Mandatory LVS-to-PEX Hard Gate
Never run parasitic extraction on a dirty or stale layout:
- The `lvs_receipt` must report `verdict="correct"` (`verification_status="passed"`) with SHA-256 hashes matching the exact current GDS and CDL files.
- Any layout or schematic edit invalidates both the LVS receipt and any previously extracted DSPF file; re-run LVS before re-extracting.

### 2. PEX Extraction Mode Selection (`extract_type`)
| Mode | Extracted Elements | Best Use Case | Analog Blind Spot |
| --- | --- | --- | --- |
| `c` | Ground + coupled capacitances (`C`, `CC`) | Fast sanity check of capacitive loading on `UGBW` / slew rate | Misses wire `R`, IR drop, and distributed `RC` non-dominant poles |
| `rc` | Distributed `R` + lumped/ground `C` | Quick check of supply IR drop and series resistance | Misses crosstalk & differential/Miller cross-coupling (`CC`) |
| `rcc` *(recommended default)* | Distributed `R` + ground `C` + cross-coupling `CC` | Analog sign-off (`OTA`, bandgap, comparator, PLL, ADC) | Slightly larger netlist; essential for accurate `PM`, `CMRR`, and coupling |

### 3. Five-Point Pre-Postsim DSPF Integrity Audit
Before trusting any post-layout waveform, verify all five integrity criteria on the generated DSPF:
1. **Subckt Name, Port Order & Case Alignment**:
   - Confirm `.SUBCKT <cell> <pin1> <pin2> ...` matches the schematic/CDL pin contract (`ordered_pins`) with exact port count and unambiguous mapping (`exact`, `case_insensitive`, or registered `profile_alias`).
   - Use `port_order=sch` when stitching `dspf_include` in an isolated post-sim testbench so positional port mismatches never silently swap `INP`/`INN` or `VDD`/`VSS`.
2. **Source-Named Net Mapping**:
   - Confirm Calibre xRC ran with source-based naming (`naming="source"`) so `*|NET` entries map cleanly back to schematic net names for parasitic ranking and post-sim attribution.
   - Verify expected reference ground node (`VSS`/`AVSS`/`0`) matches the testbench ground convention.
3. **Unit Scaling & Double-Counting Check**:
   - Inspect sample extracted `R` (Ohms) and `C` (Farads) lines and device `W`/`L` units for sensible physical magnitudes (e.g., `fF`-`pF` capacitances, `mOhm`-`kOhm` wire segments — never `1e6x` unit-scaling errors).
   - Confirm device intrinsic junction parasitics (`AS`/`AD`/`PS`/`PD`) are not double-counted alongside extracted diffusion capacitance per the PDK's PEX profile.
4. **Numerical & Topological Sanity**:
   - Verify zero `NaN`, `Inf`, negative resistances/capacitances, or unexpected `0 Ohm` short artifacts.
   - Verify zero disconnected parasitic islands, floating sub-nodes, or missing active devices compared against the LVS-verified CDL device count.
5. **Verified Spectre DSPF Admission (Zero Silent Fallback)**:
   - Confirm the Spectre log reports clean `spfchecker` completion and explicit DSPF file binding for the DUT instance, with **zero `SFE-2957` or fallback-to-schematic warnings**.

## Step-by-Step Analog Copilot MCP Workflow
1. **Verify LVS gate & revision hashes**: Call `eda_state_card` to confirm `lvs` is in `completed_stages` with matching GDS/CDL SHA-256 hashes.
2. **Run report-level xRC check (optional fast inspection)**:
   - Call `virtuoso_pv` (`action="pex"`, `lib`, `cell`, `pdk`, `extract_type="rcc"`, `block_mode=true`, `turbo=2`) and poll `job_status` to obtain quick Calibre xRC extraction evidence and parasitic summaries.
3. **Generate & validate sign-off DSPF via `workflow_stage`**:
   - Advance the `pex` stage using `workflow_stage` (`op="prepare"` / `op="advance"`), which enforces the SHA-256-bound LVS hard gate, runs the four PEX phases (`prepare_lvs` -> `pdb` -> `fmt` -> `check`), validates the `PinContract` and `PexManifest`, and publishes a verified source-named `.pex.dspf` artifact.
4. **Audit the PEX manifest & parasitic rankings**:
   - Inspect the returned `PexManifest` (`naming="source"`, `pin_contract_sha256`, `dspf_path`, `excluded_nets`, top-ranked `C`/`CC`/`R` nets) before triggering post-layout simulation.
5. **Hand off cleanly to post-sim**:
   - Copy the verified `published_outputs` DSPF reference into the `post_sim` stage via `workflow_stage` (preserving the golden schematic and Maestro views untouched).

## Diagnostic & Verification Checklist
- [ ] `LVS CORRECT` receipt SHA-256 matches the exact GDS and CDL inputs used by PEX.
- [ ] Extraction used `extract_type="rcc"` (or explicitly justified `rc`) with `turbo <= 2` and `naming="source"`.
- [ ] `.SUBCKT` pin count, pin names, and `port_order=sch` binding match the schematic symbol with zero unmapped ports.
- [ ] Zero `NaN`/`Inf` values, zero disconnected parasitic islands, and physically realistic `R`/`C` magnitudes.
- [ ] Device count in extracted DSPF matches LVS-verified schematic count without missing instances or double-counted `AS`/`AD`.
- [ ] Spectre admission confirms DSPF binding with zero `SFE-2957` or schematic-fallback warnings.

## Common Pitfalls
- **Accepting a post-sim run that silently fell back to schematic**: If port names or subckt names mismatch, Spectre may emit a warning (`SFE-2957`) and simulate the ideal schematic instead of the DSPF, yielding suspiciously identical `0.0%` pre/post delta! Always verify the DSPF binding log marker.
- **Extracting with `c`-only mode for analog sign-off**: Misses series poly/metal resistance (`R_wire`) on current mirrors, supply rails, and Miller compensation paths, hiding IR drop and offset degradation.
- **Editing the golden schematic or Maestro view to include DSPF**: Always stage post-layout simulation in an isolated copy (`workflow_stage` `post_sim`) so the golden pre-sim baseline stays lossless and reproducible.
- **Running PEX with mismatched ground naming**: Coupling all parasitic capacitors to a floating or misspelled ground label (`gnd!` vs `VSS`) creates floating capacitive matrices and convergence failures in Spectre.
