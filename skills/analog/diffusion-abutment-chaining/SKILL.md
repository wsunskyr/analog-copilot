---
name: diffusion-abutment-chaining
description: "Optimize analog transistor diffusion abutment and chaining to cut junction capacitance (Cj/Cjsw) and area while preserving LOD stress balance, S/D permutation symmetry, and LVS cleanliness via virtuoso_vxl and virtuoso_pv."
preferred: true
required_tools:
  - virtuoso_vxl
  - virtuoso_pv
  - eda_state_card
examples:
  - "Decide which transistors should use diffusion abutment vs separate active islands to cut parasitic capacitance without hurting matching."
  - "帮我评估哪些晶体管适合做扩散区共享（abutment/chaining）来降低寄生电容，哪些场景应该避免共享扩散区。"
metadata:
  stage: layout_matching_vxl
  domain: analog
---

# Diffusion Abutment & Chaining

## When to Use
- When folding multi-finger transistors or compacting common-source, tail-node, or cascode-stack layouts in VXL.
- When reducing drain/source junction capacitance (`Cj`, `Cjsw`) on high-speed internal nodes (cascode intermediate nodes, mirror nodes, output drains).
- When troubleshooting LVS series/parallel reduction mismatches or post-layout mismatch caused by asymmetric diffusion sharing.

## Engineering Principles & Criteria

### Physics of Diffusion Sharing
Separating two adjacent MOS fingers forces two full source/drain active areas, active-to-active spacing, and extra metal bridging. Abutting (chaining) two compatible diffusions merges them into one shared active region:
- **Area & capacitance reduction**: Bottom-plate junction capacitance (`Cj * A_diff`) and sidewall perimeter capacitance (`Cjsw * P_diff`) drop by **`~30-50%`** on the shared node.
- **Even-finger drain shielding**: For a folded device with even fingers `N_f`, arrange terminals as `S - D - S - D - S` (putting the **Source** on the outer ends and **Drain** on interior shared diffusions). This minimizes drain area (`AD`) and perimeter (`PD`) — critical for high-impedance output and mirror drains!
- **Active-area parasitic summary (`N_f` fingers, `N_f` even)**:
  - Unfolded (`1` wide finger): `1` full outer drain diffusion + long gate `R_g`.
  - Even folded (`S-D-S-D-S`): `N_f / 2` interior shared drains (`min AD/PD`, zero outer drain perimeter) and `N_f / 2 + 1` sources on the low-impedance rail/tail node.
  - Odd folded (`S-D-S-D`): `(N_f - 1) / 2` interior drains plus `1` outer drain — breaks symmetric drain loading unless intentionally paired with a mirrored counterpart.

### Abutment Decision Matrix
| Circuit Structure | Abut? | Key Control Requirement |
| --- | --- | --- |
| Single multi-finger MOSFET (`N_f >= 2`) | **Yes** | Use even `N_f` (`S-D-S-D-S`) so drains sit inside and sources sit outside. |
| Cascode stack (`M_in` drain -> `M_cas` source) | **Yes** | Match `W_f` exactly; omit middle contacts only if strictly 2-terminal and LVS-supported. |
| Shared `TAIL` or `VDD`/`VSS` source in `ABBA` | **Yes** | Enforce identical shared/outer `S/D` counts and contact counts on both `A` and `B`. |
| Devices with different `W_f`, well, or `Vth` flavor | **No** | Keep separate active islands and connect with symmetric metal to avoid LOD/DRC jogs. |

### Where Diffusion Abutment Helps Strongly
1. **Multi-finger folding of a single MOSFET**: Always fold wide devices into uniform fingers sharing alternating `S/D` diffusions (`S-D-S-D-S`) rather than placing disconnected parallel strips.
2. **Cascode stacks (high-frequency pole boost)**: Directly abutting the drain of the bottom transconductance FET to the source of the cascode FET slashes intermediate-node capacitance `C_cas`, pushing the non-dominant cascode pole (`gm_cas / C_cas`) higher and improving phase margin. (Note: omit contacts on the internal un-tapped node only if allowed by the PDK and LVS deck; otherwise retain minimal symmetric contacts.)
3. **Shared low-impedance supply/tail nodes**: Sharing `VDD`/`VSS` source diffusions in current mirrors or sharing the `TAIL` source node of an `ABBA` differential pair saves area and lowers source inductance/resistance.

### Where to Avoid or Strictly Control Abutment
1. **Mismatched finger widths (`W_f1 != W_f2`)**: Abutting unequal widths creates stepped active-area jogs (`OD` notches), triggers DRC min-step/notch violations, and introduces asymmetric STI/LOD stress across the channel. Break active and connect with metal instead.
2. **Different wells, bulks, or oxide/Vth flavors**: Devices with distinct bulk potentials, thick-vs-thin oxide, or different `Vth` implants (`HVT`/`RVT`/`LVT`) cannot safely abut without implant-spacing or well-break violations.
3. **Asymmetric S/D permutation on matched pairs**: If abutting an `ABBA` array puts `A`'s drain on a shared interior diffusion while `B`'s drain lands on an outer unshared diffusion, `A` and `B` suffer unequal `AD`/`PD` capacitance and asymmetric `SA`/`SB` LOD stress. Ensure both `A` and `B` have identical counts of shared vs outer drain/source diffusions and identical contact counts per diffusion.
4. **High-voltage / SOA-stressed nodes**: Avoid tight diffusion chaining where drain-to-drain punch-through or narrow active-spacing reliability rules apply.

## Step-by-Step Analog Copilot MCP Workflow
1. **Inspect design and matching groups**: Call `eda_state_card` to confirm the active cell, PDK, and schematic revision. Verify that chained partners share identical `W_f`, device master/flavor, and bulk net.
2. **Generate bound VXL layout**:
   - Call `virtuoso_vxl` (`action="gen_from_source"`, or `action="promote_pulsic"` for a pre-chained array) with the target layout closed.
   - Run `virtuoso_vxl` (`action="check_binding"`) to verify all chained fingers preserve exact schematic `w`, `l`, `fingers`, and `m` attributes.
3. **Complete pin placement, routing, and GDS export**:
   - Call `virtuoso_vxl` (`action="place_pins"`), then `virtuoso_vxl` (`action="route"`) to wire non-abutted terminals and trunks, and `virtuoso_vxl` (`action="export_gds"`).
4. **Verify extraction & physical rules**:
   - Call `virtuoso_pv` (`action="drc"`) to confirm zero active-notch, poly-to-contact spacing, or implant-enclosure errors around abutted diffusions.
   - Call `virtuoso_pv` (`action="lvs"`) to verify Calibre extracts the exact intended device widths, finger counts, and series/parallel connectivity on all chained nodes.
   - Call `virtuoso_pv` (`action="pex"`, `extract_type="rcc"`) to verify the expected reduction in drain/cascode node capacitance.

## Diagnostic & Verification Checklist
- [ ] Multi-finger transistors with even `fingers` place `Drain` on interior shared diffusions (`S-D-S-D-S`) to minimize `AD`/`PD`.
- [ ] Every abutted pair shares identical `W_f`, identical MOSFET flavor/implant, and identical bulk/well connection.
- [ ] Matched pairs (`A`/`B`) have identical S/D permutation parity, identical contact counts per diffusion, and equal `SA`/`SB` edge environments.
- [ ] High-current shared diffusions contain full vertical contact columns (never single-contact bottlenecks violating EM).
- [ ] `virtuoso_pv` reports clean DRC (no `OD` jog/notch errors) and `LVS CORRECT` (no merged-device width or series-chain discrepancies).

## Common Pitfalls
- **Odd-finger folding (`N_f = 3`) on a high-Z drain**: Leaves one extra drain diffusion exposed on the outer perimeter unless explicitly oriented, increasing output capacitance and breaking mirror symmetry.
- **Unintended net short via auto-abutment**: Abutting two diffusions that are supposed to sit on different nets merges them into a single net, causing catastrophic LVS short failures.
- **Dropping contacts on a chained cascode node that also connects to a test/bias tap**: Leaves a floating schematic net or open LVS branch; only omit middle contacts on strictly two-terminal internal series junctions.
- **Chaining across a dummy without matching `S/D` spacing**: Changes poly-to-poly pitch at the dummy boundary, creating an LOD stress jump on the outer active finger.
