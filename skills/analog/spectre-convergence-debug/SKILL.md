---
name: spectre-convergence-debug
description: "Diagnose and resolve Spectre DC and transient convergence failures (singular matrix, DC homotopy stall, timestep too small) starting from circuit physics before tuning solver tolerances."
preferred: true
required_tools:
  - virtuoso_maestro
  - verification_dcop
  - virtuoso_schematic_draw
examples:
  - "Debug Spectre DC convergence failure and transient timestep too small error"
  - "排查 Spectre 直流不收敛、奇异矩阵与瞬态时间步长过小（timestep too small）问题"
metadata:
  stage: simulation_debug
  domain: analog
---

# Spectre DC & Transient Convergence Debug

**Golden Rule**: `90%` of Spectre convergence failures are **circuit or testbench modeling bugs** (floating nodes, shorted ideal voltage sources, zero-rise edges, discontinuous Verilog-A). Fix physical/topology defects FIRST; loosen solver options ONLY as a bounded last resort and never relax tolerances past sign-off accuracy.

## 1. DC Convergence Failure Ladder

When `dc` / `dcOp` fails (`No DC convergence`, `Singular matrix`, `Homotopy failed`):

1. **Check topology & ground first**:
   - Confirm a single connected `gnd!` (node `0`) path exists; every capacitor-only or current-source-only island has a DC path to ground (`R >= 1G` or real bias network).
   - Check for **ideal voltage-source loops** (two `vdc` in parallel, or `vdc` directly across an ideal inductor) -> causes singular matrix immediately.
   - Check for **floating gate / floating bulk** nodes left unconnected in schematic or DSPF.
2. **Check self-biased / bistable loops (BGR, oscillators, latches)**:
   - Use `.nodeset` (soft hint, released after DC solution) rather than `.ic` (hard clamp) on one startup node to guide DC away from metastability.
   - Do NOT permanently force an internal node with `.ic` in DC unless verifying transient startup!
3. **Inspect offending nodes in Spectre log**:
   - Look at the top KCL-residue nodes (`max residue`, `update too large`) printed before DC abort; they pinpoint the exact stage failing Newton-Raphson (e.g., high-gain open-loop opamp railing to `±1e6 V` because feedback `RFB` was missing!).
4. **Controlled Spectre DC homotopy sequence** (in `virtuoso_maestro` simulator options):
   - Try `homotopy=all` (default ramps `gmin -> source -> dptran -> ptran -> arclength`).
   - If high-impedance analog nodes oscillate in DC, try `homotopy=dptran` or `homotopy=source`, and verify `gmin` stays `<= 1e-12 S` (do not set `gmin=1e-6` on picoamp circuits!).

## 2. Transient `Timestep Too Small` Debug Ladder

When `tran` aborts with `Internal timestep too small` at time `t_fail`:

1. **Correlate `t_fail` with stimulus events**:
   - Does `t_fail` coincide with a `vpulse` or `vpwl` edge? Check `tr`/`tf`: replace `0` or sub-picosecond edges with physically realistic `tr >= 100 ps–1 ns`.
   - Does `t_fail` occur at `t = 0`? Check conflicting `.ic` vs source initial values (`v0` at `t=0`).
2. **Audit behavioral models (Verilog-A / ideal switches / controlled sources)**:
   - Discontinuous `if (V(in) > 0) I <+ 1m; else I <+ 0;` creates infinite derivative `dI/dV` -> replace with `tanh(...)` or `transition(...)` (see `ams-behavioral-binding`).
   - Ideal voltage-controlled switches (`vswitch`) with near-zero transition width or zero parasitic capacitance create instantaneous voltage steps -> add finite `Ron`/`Roff` smooth transition and small node capacitance (`1 fF–10 fF`).
3. **Check parasitic / high-frequency oscillation**:
   - Uncompensated feedback loops, negative-resistance bias loops, or huge inductance + tiny parasitic cap can ring at multi-GHz frequencies, forcing femtosecond timesteps.
   - Inspect waveforms right before `t_fail` (`t_fail - 50 ns` to `t_fail`) for numerical trapezoidal ringing (`+ / -` alternating every timestep) vs real physical oscillation.
4. **Controlled Spectre transient solver settings**:
   - Use `errpreset=moderate` (or `conservative` for high-precision settling/oscillators/low-noise; avoid `liberal` for sign-off!).
   - Switch integration method from `traponly` to `gear2only` (adds mild numerical damping to kill trapezoidal ringing) or `trap` (Spectre's default damped trap) — verify it does not artificially damp real instability!
   - Keep `reltol` at `1e-3` (moderate) or `1e-4` (conservative); never loosen `reltol > 1e-2` or `vabstol > 10 uV` for precision analog sign-off.
   - Bound `maxstep` for oscillators / switched-cap / startup ramps so the solver does not step right over switching events.

## 3. Post-Fix Verification

- After resolving convergence, re-run `verification_dcop` to confirm all voltages and currents are physically sane (no `gmin`-dominated leakage paths, no `1e9 V` runaway nodes).
- Document any non-default solver option in the run summary so `pre_sim` and `post_sim` use identical accuracy presets (`errpreset`, `reltol`, `method`).
