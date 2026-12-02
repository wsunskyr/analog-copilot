---
name: ams-behavioral-binding
description: "Bind top-down behavioral views (Verilog-A, Verilog-AMS, digital Verilog) with transistor schematics and extracted views under one block contract using ams_bind."
preferred: true
required_tools:
  - ams_bind
  - virtuoso_maestro
  - eda_state_card
  - eda_kb_search
examples:
  - "Bind a Verilog-A behavioral model and transistor schematic to the same opamp block contract"
  - "使用 ams_bind 绑定 Verilog-A/Verilog-AMS 行为模型与晶体管原理图视图并做顶层联仿检查"
metadata:
  stage: schematic_testbench
  domain: analog
---

# AMS Behavioral Modeling & Multi-View Binding (`ams_bind`)

Use top-down behavioral views (`.va`, `.vams`, `.v`) to validate system architecture, mixed-signal interfaces, and testbench measurements early—then swap smoothly to transistor `schematic` and `extracted`/`dspf` views without changing port contracts.

## 1. Single Block Contract Across Views

Every view bound to a block (`veriloga`, `verilogams`, `verilog`, `schematic`, `extracted`) MUST share one immutable interface contract:
- Identical port names, directions, and electrical/logic disciplines (`electrical`, `logic`/`wreal`).
- Explicit supply/ground ports (`VDD`, `VSS`) even in behavioral models when rail clipping, PSRR, or power-down enable (`EN`) behavior is modeled.
- Explicit parameter contract (`gain_db`, `ugbw_hz`, `sr_v_us`, `voff`, `rout`) so behavioral sweeps mirror transistor-level targets.

## 2. Clean Verilog-A Modeling Rules (Convergence-Safe)

When authoring or reviewing `.va` models for mixed-signal simulation:
1. **Smooth continuous transitions**: Use `tanh(...)` or `transition(...)` for clipping, comparators, and digital edges—never bare discontinuous `if/else` jumps on analog currents/voltages, which cause Newton-Raphson convergence failures!
2. **Real finite impedance & poles**: Include finite output resistance (`Rout`) and at least a dominant pole (`laplace_nd` or internal RC state node) so feedback loops do not form algebraic loops (`0` delay infinite gain).
3. **Avoid unbounded derivatives**: Clamp exponentials (`limexp` instead of raw `exp`) and protect denominators against divide-by-zero (`max(abs(x), 1e-12)`).
4. **Match sign conventions**: Verify differential input polarity (`V(vinp, vinn)`) and current flow sign (`I(p, n) <+ ...`) against the transistor schematic before running system tests.

## 3. Binding & Evidence Discipline via `ams_bind`

1. **Declare and bind views**: Call `ams_bind` with the block contract and view map (`veriloga`, `verilogams`, `verilog`, `schematic`, `extracted`).
2. **Run behavioral smoke checks**: Use `ams_bind` smoke verification (e.g., Verilog-A syntax and SPICE behavioral testbenches) to verify port binding and functional polarity before launching heavy Virtuoso/Spectre mixed-signal jobs.
3. **Preserve evidence level strictly**:
   - Behavioral simulations (`veriloga` / SPICE behavioral decks) carry `evidence_level="behavioral"`.
   - Transistor-level Maestro/Spectre runs carry `evidence_level="native"`.
   - NEVER present behavioral pass results as transistor-level or tape-out sign-off!
4. **Model-vs-Schematic (MVS) Correlation**:
   - Once the transistor `schematic` passes `pre_sim`, compare key transfer metrics (`DC gain`, `UGBW`, `PM`, `slew rate`, `output swing`, `Iq`, switching thresholds) between the `veriloga` view and `schematic` view on the exact same testbench (`<dut>_tb`) via `virtuoso_maestro`.
   - Update behavioral parameters whenever transistor specs shift so top-level AMS regression remains faithful.

## 4. Common Binding Pitfalls

- **Port-order vs. named mapping mismatch**: Always verify port order in `.va` module headers matches `symbol` and `auCdl` subcircuit headers.
- **Missing connect modules / discipline conflict**: At digital-to-analog boundaries (`logic` <-> `electrical`), ensure supply-referenced connect rules match the active PDK `VDD` from `analog-copilot://pdk/<pdk>`.
- **Unavailable local simulator binary**: If `ams_bind` reports a local checker as `unavailable`, report it verbatim and run verification through `virtuoso_maestro` instead of assuming syntax passed.
