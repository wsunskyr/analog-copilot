---
name: schematic-cdf-pitfalls
description: "Avoid PDK CDF parameter traps (w/fw/fingers/m, MIM capacitor array aryX/aryY, resistor segments, 4-terminal bulk ties) when authoring schematics via virtuoso_schematic_draw."
preferred: true
required_tools:
  - virtuoso_schematic_draw
  - eda_kb_search
  - workflow_stage
examples:
  - "Check MOS w vs fw vs fingers, bulk connection, and MIM capacitor CDF parameters before drawing"
  - "排查原理图器件 CDF 参数陷阱（总宽/单指宽/指数量/倍率、MIM 电容阵列、体端接法）"
metadata:
  stage: schematic_testbench
  domain: analog
---

# Schematic Authoring & PDK CDF Parameter Pitfalls

PDK component descriptions (CDF) differ across foundries and nodes. Silent unit or parameter mismatches produce schematics that pass connectivity checks yet simulate with `10x` wrong width, `1e6x` wrong capacitance, or floating wells.

## 1. Always Read the PDK Profile First

Before calling `virtuoso_schematic_draw`, read `analog-copilot://pdk/<pdk_id>` (or `eda_kb_search(query="<pdk>", scope="pdk")`) to verify:
- Exact library/cell master names (e.g., `nmos_core` vs `nmos_io` vs `<pdk_lib>/nmos_1v8`).
- Canonical CDF parameter names (`w`/`wf`/`fw`, `l`, `fingers`/`nf`, `m`/`multi`, `r`/`segW`/`segL`, `c`/`w`/`l`/`aryX`/`aryY`).
- Whether `w` represents **total width** (`w = fingers * fw`) or **per-finger width** (`W_eff = w * fingers * m`) in that PDK!

## 2. High-Frequency CDF Traps & How to Prevent Them

| Device Class | Common Trap | Symptom in Simulation / LVS | Required Prevention |
|---|---|---|---|
| **MOSFET width & fingering** | Confusing total width `w` with single-finger width `fw`/`wf`, or setting both inconsistently so CDF callback overwrites one | Wrong `Id`, `gm`, or LVS device-width mismatch (`W_layout != W_sch`) | Set the PDK's primary width parameter (`fw` or `w` per PDK profile) + integer `fingers` + `m`; read back effective `W_total = fw * fingers * m` from the `virtuoso_schematic_draw` receipt and `auCdl` netlist |
| **4-terminal bulk (`B`) connection** | Leaving bulk unconnected, wiring PMOS bulk to `VSS`/`GND`/`0`/`AGND`, or wiring NMOS bulk to `VDD`/`VCC`/`AVDD`/`DVDD` | Forward-biased drain-bulk junction, huge leakage, LVS bulk swap (now rejected immediately by `virtuoso_schematic_draw` reversed-bulk polarity lint) | Always tie NMOS `B` to `VSS`/source (`B == S`) or an isolated deep-Nwell net (`VBULK`), and PMOS `B` to `VDD`/source (`B == S`) or a dedicated local N-well tie (`NWELL`) explicitly in `nets` |
| **Units & SI suffixes** | Passing bare floats like `w="2"` (interpreted as `2 meters`!) or uppercase `"M"` (Mega vs milli) | Astronomical currents, Spectre convergence failure, zero gain | Always use explicit lowercase SI strings: `"2u"`, `"180n"`, `"1.5p"`, `"20k"`, `"100f"`; remember SPICE/Spectre uses `m` for milli (`1e-3`) and `meg` for Mega (`1e6`) |
| **Physical MIM / MOM capacitors** | Passing MIM-specific CDF keys (such as `capacitor` or `entryMode`) onto finger-MOM cells, or ignoring process-specific MOM/MIM capacitor CDF keys (`aryX`, `aryY`, metal-layer bounds) and bottom-plate parasitic polarity | `Missing CDF readback` / `No editable CDF field` rejection, or PEX capacitance disagrees with schematic | Check `analog-copilot://pdk/<pdk_id>` for the cell's native CDF schema: finger-MOM cells typically use geometric finger keys (`Wfinger`, `Sfinger`, `Lfinger`, `Nfinger`, `StartMn`, `StopMn`, `m`, or PDK aliases), while MIM capacitor cells use array/dimension keys (`c`, `aryX`, `aryY`, `lt`, `wt`). Never mix MIM and MOM CDF keys across cell families. |
| **3-terminal body-connected poly / diff resistors** | Omitting the 3rd body/substrate terminal (`BULK`/`SUB`), passing conflicting `r` AND `l` simultaneously, or exceeding the PDK's single-segment maximum length | Floating substrate warning, callback recomputing `l` from `r`, or PDK clamping `l` beyond grid-snap tolerance | Connect all three terminals (`PLUS`, `MINUS`, and `BULK`/`SUB`; `B` auto-maps to `BULK`/`SUB`). Pass `w` + `l` OR `w` + `r` (never conflicting `r` and `l` together). Small manufacturing grid snaps (`<= 2%` or `<= 20nm`) are tolerated automatically; for higher resistance above the single-segment length limit, reduce `w` or use `segments`/`m`. |
| **Ideal vs. Physical passives** | Putting `analogLib` ideal `cap`/`res` inside a DUT cell intended for LVS/PEX | Calibre LVS fails because `analogLib` primitives have no layout PCells | Keep `analogLib` (`vdc`, `vsin`, `idc`, `iprobe`, `cap`, `res` loads) strictly inside `<dut>_tb`; use foundry PDK masters inside `<dut>` |

## 3. Clean Authoring & Readback Sequence

1. **Plan placement & matching intent**: Group differential pairs, current mirrors, and compensation networks in `placement_groups` so schematic readability and downstream matching contracts stay aligned.
2. **Author via `virtuoso_schematic_draw`**: Pass explicit masters, CDF parameter maps, and complete pin/net bindings. Never drop bulk pins or rely on implicit global nets unless declared.
3. **Verify readback receipt & `auCdl`**:
   - Confirm `schCheck` reports **0 errors and 0 warnings**.
   - Inspect returned terminal net connections and generated `auCdl` device lines to verify actual `W`, `L`, `nf`, `m`, `C`, `R`, and bulk net names match design intent.
4. **Regenerate symbol on any pin change**: Whenever ports are added, renamed, or reordered, regenerate the symbol from the saved schematic revision so `<dut>_tb` sees an exact pin contract.
