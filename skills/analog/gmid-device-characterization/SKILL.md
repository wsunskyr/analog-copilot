---
name: gmid-device-characterization
description: "Characterize MOS devices via gm/Id lookup curves (gm/Id, Id/W, gm*ro, fT) across channel lengths and corners to size analog stages analytically."
preferred: true
required_tools:
  - virtuoso_maestro
  - verification_dcop
  - analog_optimize
  - eda_kb_search
examples:
  - "Characterize NMOS and PMOS gm/Id, Id/W, intrinsic gain, and fT curves for sizing"
  - "用 gm/Id 方法表征器件跨导效率、本征增益和特征频率并反推宽长比"
metadata:
  stage: architecture_sizing
  domain: analog
---

# gm/Id Device Characterization & Analytical Sizing

Use the `gm/Id` methodology to replace square-law hand estimates with PDK-accurate BSIM operating-point data before locking transistor dimensions.

## 1. Core Figures of Merit (Public Physics)

| Metric | Definition | Physical Role | Typical Analog Target |
|---|---|---|---|
| Transconductance efficiency | `gm / Id` (`S/A` or `V^-1`) | Speed-vs-power trade-off (`~2/Vov` in strong inversion, up to `1/(n*Vt)` in weak inversion) | Input diff-pair: `12–18 V^-1`; current mirrors / loads: `6–10 V^-1`; switches/output: `8–12 V^-1` |
| Current density | `Jd = Id / W` (`A/m`) | Determines width directly: `W = Id / Jd(gm/Id, L)` | Derived from chosen `gm/Id` and `L` |
| Intrinsic gain | `A0 = gm * ro = (gm/Id) / (gds/Id)` | Upper bound on single-stage DC gain | Longer `L` raises `ro` at the expense of `fT` |
| Transit frequency | `fT = gm / (2 * pi * Cgg)` | High-frequency pole speed budget | Choose `fT >= 10 * GBW` for non-dominant nodes |
| Self-loading ratio | `Cdd / W`, `Cgg / W`, `Cgd / W` | Estimates parasitic pole shift before layout | Check `Cdb + Cgd` on high-impedance gain nodes |

## 2. Characterization Sweep Workflow

1. **Read PDK constraints first**: Query `eda_kb_search(query="<pdk>", scope="pdk")` or `analog-copilot://pdk/<pdk>` for nominal `VDD`, legal `Lmin`, device flavors (SVT/LVT/HVT/IO), and model sections.
2. **Build characterization testbench**: Use a minimal unit-width diode or fixed-`Vds` test fixture (`W_ref`, e.g., `1–2 um`, fingered cleanly) via `virtuoso_schematic_draw` if not already cached.
3. **Run DC sweep in `virtuoso_maestro`**:
   - Sweep `Vgs` from `0.15*VDD` to `0.95*VDD` across candidate channel lengths `L` (e.g., `Lmin`, `2*Lmin`, `4*Lmin`, `8*Lmin`).
   - Hold `Vds` at realistic stage bias (`0.3*VDD` to `0.5*VDD`), plus a low-`Vds` check (`0.2*VDD`) for headroom-constrained cascodes.
   - Extract device OP terms (`gm`, `id`, `gds`, `vdsat`, `vth`, `cgg`, `cdd`, `cgd`) via `verification_dcop`.
4. **Verify corner sensitivity**: Check `ss` cold (highest `|Vth|`, worst headroom) and `ff` hot (lowest `gm*ro`, highest leakage) before freezing `L`.

## 3. Inversion-Region Selection Rules

- **Input differential pairs**: Pick moderate inversion (`gm/Id ≈ 12–16 V^-1`) to maximize `gm` per unit bias current while keeping thermal noise and input-referred offset low. Keep `L >= 2*Lmin`–`4*Lmin` to reduce `1/f` noise and Pelgrom mismatch (`sigma_Vth ∝ 1/sqrt(W*L)`).
- **Active loads & current mirrors**: Pick stronger inversion (`gm/Id ≈ 6–10 V^-1`) so `Vov` is larger (`~150–250 mV`), suppressing current-mirror mismatch (`sigma_Id/Id ≈ (gm/Id)*sigma_Vth`) and load thermal noise (`gm_load / gm_in < 0.5`).
- **Cascode transistors**: Choose shorter `L` (`1.5*Lmin`–`2*Lmin`) and moderate `gm/Id` (`10–14 V^-1`) to keep cascode node pole `gm_casc / (2*pi*C_casc)` well above `GBW` while preserving `Vds - Vdsat >= 80 mV`.
- **Output / class-AB drivers**: Size for slewing, output swing headroom, and load current at worst-case `ss` corner.

## 4. Analytical Sizing Translation

1. From target `GBW` and load/compensation capacitance `C_eff`, compute required transconductance: `gm1 = 2 * pi * GBW * C_eff`.
2. Choose target `gm/Id` from the noise/headroom/area trade-off, then compute `Id1 = gm1 / (gm/Id)`.
3. Pick minimum `L` whose intrinsic gain `(gm * ro)` meets the stage gain budget with at least `6–10 dB` margin across corners.
4. Read `Jd = Id/W` at `(gm/Id, L)` and compute total width `W = Id1 / Jd`; quantize into integer `fingers` and `m` within PDK grid rules.
5. Hand the analytical seed to `analog_optimize` for fine multi-objective centering rather than blind random search.

## 5. Exit Checklist

- All device flavors match `analog-copilot://pdk/<pdk>` legal `W`/`L` bounds.
- Every transistor has `Vds - Vdsat` verified by `verification_dcop` at nominal and corner extremes.
- Stage `gm`, `ro`, and `C_node` estimates reconcile with simulated small-signal gain and poles within ~20%.
