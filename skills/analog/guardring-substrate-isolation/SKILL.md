---
name: guardring-substrate-isolation
description: "Design P+ substrate and N-well guard rings, double guard rings, and deep N-well isolation to prevent CMOS latch-up and block substrate noise coupling between switching and sensitive analog stages via virtuoso_vxl and virtuoso_pv."
preferred: true
required_tools:
  - virtuoso_vxl
  - virtuoso_pv
  - eda_state_card
examples:
  - "Plan P+ and N-well guard rings plus double isolation between our comparator/clock block and OTA input stage, then verify latch-up DRC and bulk LVS."
  - "帮我规划 NMOS/PMOS 保护环（guard ring）、双保护环和深 N 阱隔离，满足防闩锁（latch-up）间距规则并通过 DRC/LVS 验证。"
metadata:
  stage: layout_matching_vxl
  domain: analog
---

# Guard Rings & Substrate Isolation

## When to Use
- When placing well/substrate taps and protective guard rings around NMOS, PMOS, matched differential pairs, bandgap cores, or high-impedance analog blocks.
- When isolating noisy switching/clock/digital circuits (comparators, charge pumps, level shifters, output drivers) from sensitive analog inputs on the same die.
- When resolving Calibre DRC latch-up / maximum tap-spacing violations or LVS floating-well / soft-connection errors.

## Engineering Principles & Criteria

### 1. Latch-Up & Substrate Coupling Physics
CMOS structures contain parasitic lateral/vertical bipolar transistors (`PNP` + `NPN`) forming a silicon-controlled rectifier (SCR) between `VDD` and `VSS`. If substrate or well current creates a local IR drop exceeding one diode turn-on (`R_sub * I_inj >= 0.6-0.7 V` or `R_well * I_inj >= 0.6-0.7 V`), the SCR triggers destructive latch-up. Simultaneously, high-`dV/dt` digital/clock nodes inject AC currents through junction capacitances into the common P-substrate, corrupting sensitive analog nodes via body effect (`g_mb * v_sub`).

### 2. Single Guard Rings (Baseline Analog Block Rule)
- **NMOS arrays (`P+` substrate tap ring)**: Surround every NMOS group with a continuous `P+` active-in-P-substrate ring packed with dense contacts (`CO`) and strapped on `M1` (or `M1+M2`), tied cleanly to quiet analog `VSS`/`AVSS`.
- **PMOS arrays (`N+` in N-well tap ring)**: Surround every PMOS group inside its shared N-well with a continuous `N+` tap ring packed with dense contacts, tied cleanly to quiet analog `VDD`/`AVDD`.
- **Minimum latch-up tap spacing**: Ensure **every** active NMOS/PMOS diffusion lies within the PDK's maximum tap-to-active distance (commonly `<= 15-30 um`, stricter near I/O or high-current drivers). For wide arrays, insert periodic interior substrate/well tap strips in addition to the outer ring.

### 3. Double Guard Rings & Deep N-Well (DNW) Isolation
When noisy switching blocks (clocks, comparators, digital logic, switching regulators) coexist with precision analog blocks:
- **Double guard ring**: Place a `P+` majority-carrier collector ring (tied to clean `AVSS`) **plus** an adjacent `N-well / N+` minority-carrier collector ring (tied to clean `AVDD`) around the aggressor, the victim, or both.
- **Deep N-Well (`DNW`) / triple-well isolation** (when supported by the PDK): Place sensitive NMOS stages (or noisy digital blocks) inside a `DNW`-isolated local P-well. Tie the outer `DNW` perimeter ring to clean `AVDD` and the inner isolated P-well tap ring to dedicated clean `AVSS`. This breaks the low-impedance direct P-substrate noise path.
- **Star-connected clean return**: Never route high-current switching return paths through an analog guard ring! Give guard rings dedicated low-impedance Kelvin/star connections back to the quiet `AVSS`/`AVDD` pad or trunk so the ring acts as a sink, not a noise radiator.

### Isolation Selection Guide
| Scenario | Recommended Guard Structure | Bias / Return Connection |
| --- | --- | --- |
| Standalone analog NMOS array | Continuous `P+` substrate ring (`CO` + `M1`) | Star-connect to quiet `AVSS` |
| Standalone analog PMOS N-well | Continuous `N+` well tap ring (`CO` + `M1`) | Star-connect to quiet `AVDD` |
| Analog input adjacent to clock/comparator | Double ring (`P+` + `N-well/N+`) on aggressor & victim | Separate `DVSS`/`AVSS` return trunks |
| High-precision NMOS on noisy SoC die | `DNW` isolated local P-well + outer `N-well/N+` ring | Inner P-well -> `AVSS`; outer `DNW` -> `AVDD` |

### 4. Continuity & WPE Margin Rules
- Keep guard rings unbroken around sensitive blocks; where signal wires must cross on `M1`, bridge the guard-ring metal cleanly over/under with redundant multi-via drops (`M1-VIA1-M2`) rather than cutting the diffusion ring.
- Maintain symmetric spacing (`>= 1.5-2.0 um` where area allows) between matched active transistors and the N-well/guard-ring edge to avoid asymmetric WPE (`Vth` shift).

## Step-by-Step Analog Copilot MCP Workflow
1. **Review active state & PDK rules**: Call `eda_state_card` and inspect `analog-copilot://pdk/<id>` (or `eda_kb_search`) for PDK-specific maximum tap distance, well-enclosure rules, and DNW availability.
2. **Verify schematic bulk nets**: Confirm every MOSFET bulk (`B`) terminal in the schematic explicitly connects to its intended supply/well net (`AVSS`, `AVDD`, or isolated `VSSA_ISO`), with zero floating bulks.
3. **Build and check VXL layout**:
   - Generate or promote the layout via `virtuoso_vxl` (`gen_from_source` or `promote_pulsic`), confirm `check_binding`, place pins (`place_pins`), route trunks and signals (`route`), and run `export_gds`.
4. **Verify DRC latch-up & well rules**:
   - Call `virtuoso_pv` (`action="drc"`, `block_mode=true`, `turbo<=2`) and confirm zero latch-up tap-distance, `NWELL` width/spacing, `P+`/`N+` implant enclosure, or `DNW` overlap errors.
5. **Verify LVS bulk connectivity & soft-connect**:
   - Call `virtuoso_pv` (`action="lvs"`) and confirm `LVS CORRECT` with zero floating wells, zero bulk-to-wrong-rail swaps, and zero soft-connection warnings.

## Diagnostic & Verification Checklist
- [ ] Every NMOS group has a continuous `P+` tap ring (`AVSS`), and every PMOS N-well has a continuous `N+` tap ring (`AVDD`).
- [ ] All active diffusions satisfy PDK maximum active-to-tap distance rules (with interior tap straps for large arrays).
- [ ] Noisy clock/switching blocks are separated from sensitive analog inputs by double guard rings or `DNW` isolation.
- [ ] Guard rings are star-connected to quiet supply trunks and do not carry noisy digital load currents.
- [ ] `virtuoso_pv` reports zero DRC latch-up/well violations and `LVS CORRECT` with zero floating-well or bulk-swap errors.

## Common Pitfalls
- **Using a single minimal contact on a large N-well**: High well sheet resistance (`R_well`) makes remote PMOS devices vulnerable to latch-up and noise bounce; always strap guard rings with continuous dense contact rows.
- **Sharing a guard ring's metal strap as a high-current power bus**: Voltage drop along the bus modulates the local substrate/well potential of all enclosed analog devices, degrading PSRR and creating offset.
- **Forgetting to tie the outer `DNW` ring to `VDD`**: A floating Deep N-Well acts as a capacitive antenna and can forward-bias, worsening noise coupling and failing LVS/DRC.
- **Cutting a guard ring's diffusion to squeeze a horizontal wire**: Breaks the continuous collector barrier and introduces asymmetric WPE stress on neighboring matched devices.
- **Placing `P+` and `N+` guard rings too close without respecting N-well-to-active spacing**: Triggers immediate DRC well-to-diffusion spacing errors.
