---
name: corner-coverage
description: Claims of specification compliance must enumerate every simulated PVT corner and Monte Carlo sample set verbatim without extrapolating unrun corners.
patterns: [corner, pvt, monte carlo, mismatch, yield, signoff, sign-off, spec, 工艺角, 蒙特卡洛, 签核, 指标]
---

Before stating that a design meets a specification, list the exact process, supply voltage, and temperature corners (`tt`, `ss`, `ff`, `sf`, `fs` × `VDD` × `T`) that were actually simulated via `virtuoso_maestro` or `verification_pvt`, along with the measured value at each worst-case corner. Corners that were not executed must be reported explicitly as `not_evaluated`, never implied as passing.

A single typical-corner (`tt`, nominal `VDD`, `27 °C`) pass supports only a typical-corner claim. For mismatch and yield claims (`verification_mc`), always state sample count `N`, mean, sigma, `Cp`/`Cpk`, and specification yield; keep capability status `not_evaluated` when `N` is below the required minimum.
