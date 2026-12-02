---
name: analog-layout-matching
description: Enforce physical matching groups, common-centroid symmetry, diffusion sharing, capacitor array integrity, and guard-ring ties in analog layout.
patterns: [common centroid, common-centroid, interdigitat, finger ratio, abutment, diffusion sharing, unit capacitor, capacitor array, guard ring, modgen, 共质心, 交指, 叉指, 源漏拼接, 扩散共享, 电容阵列, 护环]
---

Read group members, nets, and unit ratios from the matching contract for the current schematic and PDK before layout placement. Use legal unit devices and integer finger ratios with identical gate orientation (never mix R0 and R180 across matched pairs). Surround matched arrays with tied perimeter dummy devices and place them away from STI/well edges to reduce WPE and LOD mismatch. For any declared common-centroid pattern, verify each group's weighted centroid aligns within one manufacturing grid.

Share diffusion only between compatible devices in the same well whose adjacent source/drain nets are identical; confirm PCell abutment parameters, legal orientation, and LVS netlist extraction. For physical MIM/MOM capacitors, inspect actual PDK CDF array fields (such as `aryX` and `aryY`), unit count, plate polarity (low-parasitic top plate on high-impedance nodes), and extracted total capacitance. Close P+ / N-well guard rings around sensitive analog blocks and verify substrate/well tie connectivity.

Execute placement, pin creation, routing, and connectivity binding through `virtuoso_vxl`, compare paired differential routes by layer sequence, via count, and length, and bind connectivity, GDS, DRC, LVS, and PEX receipts to the exact same layout revision.
