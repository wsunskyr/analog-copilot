"""Offline Route A proposals and constraint-first scoring on Spectre parameter ticks.

Pass ``freeze.request['axes']`` as ``space`` and ``freeze=freeze`` to consume
the raw candidate returned by sizing._candidate_a or the decision returned
by sizing.py's evaluate closure. The caller retains ownership of
simulation, cancellation, checkpointing and publication. An offline evaluator
can return a SizingEvaluation directly.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, localcontext
import hashlib
from importlib import import_module
import importlib.util
import inspect
import json
import math
from pathlib import Path
import random
import re
from statistics import median
import threading
from typing import TYPE_CHECKING, Protocol

from .local_overrides import optimizer_files as _override_optimizer_files

if TYPE_CHECKING:
    from .sizing import FrozenTB


Vector = dict[str, int]
_Ticks = tuple[int, ...]
_UnitPoint = tuple[float, ...]
_Neighbors = Callable[[Vector, Vector], Iterable[Vector]]


@dataclass(frozen=True)
class _Axis:
    name: str
    unit: str
    tick_size: Decimal
    low: int
    high: int
    start: int
    step: int

    @property
    def span(self) -> int:
        return self.high - self.low

    def physical_value(self, ticks: int) -> str:
        with localcontext() as context:
            context.prec = 40  # Fits a 24-character grid size times a 13-digit tick.
            return format(self.tick_size * ticks, "f")


class TickSpace:
    """The Axis fields in sizing.py, with additional units for offline passives/bias.

    Each integer tick is legal. ``step_ticks`` is the coordinate-search stride.
    The PDK supplies the grid through ``tick_size`` (e.g. ``"0.000000005"`` m).
    """

    def __init__(self, axes: Sequence[Mapping]):
        parsed = []
        for axis in axes:
            name, unit, size = (axis[k] for k in ("var", "unit", "tick_size"))
            low, high, start, step = (axis[k] for k in ("min_tick", "max_tick", "start_tick", "step_ticks"))
            if (not isinstance(size, str) or len(size) > 24
                    or not re.fullmatch(r"0\.[0-9]*[1-9]|[1-9][0-9]*(\.[0-9]*[1-9])?", size)):
                raise ValueError(f"Invalid tick size for sizing axis {name}")
            if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                    or not isinstance(unit, str) or not unit
                    or any(type(value) is not int for value in (low, high, start, step))
                    or not 1 <= low <= start <= high <= 10**12 or step < 1 or (unit == "1" and size != "1")):
                raise ValueError(f"Invalid sizing axis {name}")
            parsed.append(_Axis(name, unit, Decimal(size), low, high, start, step))
        if not parsed or len({axis.name for axis in parsed}) != len(parsed):
            raise ValueError("Sizing axes must be nonempty and unique")
        self.axes = tuple(sorted(parsed, key=lambda axis: axis.name))
        self.names = tuple(axis.name for axis in self.axes)
        self.start = tuple(axis.start for axis in self.axes)
        self.dimensions = sum(axis.span > 0 for axis in self.axes)
        self.size = math.prod(axis.span + 1 for axis in self.axes)

    def key(self, vector: Mapping[str, int]) -> _Ticks:
        if vector.keys() != set(self.names):
            raise ValueError("Sizing vector does not match its axes")
        ticks = tuple(vector[name] for name in self.names)
        if any(type(tick) is not int or not axis.low <= tick <= axis.high
               for axis, tick in zip(self.axes, ticks, strict=True)):
            raise ValueError("Sizing vector is outside the integer tick grid")
        return ticks

    def vector(self, ticks: _Ticks) -> Vector:
        return dict(zip(self.names, ticks, strict=True))

    def parameters(self, vector: Mapping[str, int]) -> dict[str, str]:
        """Return exact decimal parameter strings, like sizing._candidate_parameters."""
        return {axis.name: axis.physical_value(tick)
                for axis, tick in zip(self.axes, self.key(vector), strict=True)}

    def _unit(self, ticks: _Ticks) -> _UnitPoint:
        return tuple((tick - axis.low) / axis.span for axis, tick in zip(self.axes, ticks) if axis.span)

    def _snap(self, point: _UnitPoint) -> _Ticks:
        values = iter(point)
        snapped: list[int] = []
        for axis in self.axes:
            if not axis.span:
                snapped.append(axis.low)
                continue
            raw = next(values)
            coord = finite_number(raw)
            if coord is None:
                raise ValueError(f"Non-finite unit coordinate {raw!r} for sizing axis {axis.name}")
            snapped.append(axis.low + math.floor(min(1.0, max(0.0, coord)) * axis.span + 0.5))
        return tuple(snapped)

    def _at(self, index: int) -> _Ticks:
        values = []
        for axis in reversed(self.axes):
            index, offset = divmod(index, axis.span + 1)
            values.append(axis.low + offset)
        return tuple(reversed(values))


def finite_number(value) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class SizingEvaluation:
    """Maximize objective. Violations are nonnegative, with zero for a pass.

    Use None for both violation summaries when a required check is unmeasured.
    Specs use the sizing Tradeoff fields (metric_id, point, measured, unit,
    limit, margin), plus passed and normalized_violation.
    """

    objective: float | None = None
    total_violation: float | None = None
    max_violation: float | None = None
    specs: tuple[dict, ...] = ()

    def __post_init__(self):
        for value in (self.objective, self.total_violation, self.max_violation):
            if value is not None and finite_number(value) is None:
                raise ValueError("Evaluation numbers must be finite or None")
        total, maximum = self.total_violation, self.max_violation
        if ((total is None) != (maximum is None)
                or total is not None and (not 0 <= maximum <= total or (maximum == 0) != (total == 0))):
            raise ValueError("Invalid normalized violation summaries")


def evaluation_rank(row: Mapping) -> tuple[int, float]:
    """Deb ordering. Missing hard-check evidence sorts after measured violations."""
    total = finite_number(row.get("total_violation"))
    if row.get("feasible") is True and total == 0:
        objective = finite_number(row.get("objective"))
        return 0, -objective if objective is not None else math.inf
    if total is not None and total > 0:
        return 1, total
    return 2, 0.0


def _violation(passed, margin, scale):
    # An open bound fails at exact equality, even with a zero signed margin.
    return 0.0 if passed else max(math.ulp(1.0), -margin / scale)


def _spec_result(spec, point):
    from .native_contracts import measure_limit

    metric = point.get("measurements", {}).get(spec["id"], {})
    value = None
    if (point.get("completion") == "complete" and point.get("log")
            and metric.get("status") == "measured" and metric.get("unit") == spec["unit"]
            and metric.get("analysis_file")):
        value = finite_number(metric.get("value"))
    passed, margin = measure_limit(value, spec["limit"]) if value is not None else (None, None)
    return {"metric_id": spec["id"], "point": spec["point"], "measured": value, "unit": spec["unit"],
            "limit": spec["limit"], "margin": margin, "passed": passed,
            "normalized_violation": _violation(passed, margin, spec["epsilon"]) if passed is not None else None}


def _operating_violation(freeze, check, row):
    from .native_contracts import measure_limit
    from .sizing import _functional_check

    if _functional_check(freeze, row, check):
        return 0.0
    if check["kind"] == "region":
        return 1.0
    limit = check["limit"]
    if check["kind"] == "functional_metric":
        value = row["measurements"][check["id"]]["value"]
    else:
        values = row["oppoint"][check["selector"]]
        polarity = freeze.rules[check["profile_rule"]]["polarities"][values["direction"]]
        value = polarity * (values["vds"] - values["vdsat"])
    finite_val = finite_number(value)
    if finite_val is None:
        return 1.0
    scale = max(abs(limit[k] or 0) for k in ("lower", "upper")) or 1.0
    margin = measure_limit(finite_val, limit)[1]
    if finite_number(margin) is None:
        return 1.0
    violation = _violation(False, margin, scale)
    return violation if finite_number(violation) is not None else 1.0


def _objective(request, specs):
    if not request["objectives"]:
        if all(row["margin"] is not None for row in specs):
            return finite_number(min(row["margin"] / spec["epsilon"] for row, spec in zip(specs, request["specs"])))
        return None
    by_metric = {}
    for row in specs:
        by_metric.setdefault(row["metric_id"], []).append(row["measured"])
    scores = []
    for target in request["objectives"]:
        values = by_metric[target["metric_id"]]
        if None in values:
            return None
        if target["direction"] == "max":
            delta = min(values) - target["origin"]
        else:
            delta = target["origin"] - max(values)
        score = finite_number(target["weight"] * (delta / target["scale"]))
        if score is None:
            return None
        scores.append(score)
    return finite_number(sum(scores))


def _has_simulation_evidence(freeze, candidate):
    from .native_contracts import canonical_hash

    runs, points = candidate.get("simulations", ()), candidate.get("points", ())
    if not runs or len(runs) != len(points):
        return False
    closures = {canonical_hash(snapshot.manifest["point"]): snapshot.manifest["closure_sha256"]
                for snapshot in freeze.snapshots}
    operations, artifacts = set(), set()
    for run, point in zip(runs, points, strict=True):
        phase = run.get("phase") or {}
        log = phase.get("log")
        operation = (phase.get("ref") or {}).get("operation_id")
        closure = closures.get(canonical_hash(point["point"]))
        outputs = phase.get("outputs")
        if (run.get("point") != point["point"] or closure is None or run.get("closure_sha256") != closure
                or not log or log != point.get("log") or phase.get("build") != point.get("build")
                or phase.get("phase") != "spectre" or phase.get("state") != "completed"
                or phase.get("exit_code") != 0 or phase.get("termination_verified") is not True
                or not operation or operation in operations or not isinstance(outputs, list)):
            return False
        raw = {canonical_hash(output) for output in outputs if output["kind"] == "psfascii"}
        point_artifacts = raw | {canonical_hash(log)}
        if not raw or artifacts & point_artifacts:
            return False
        for metric in point["measurements"].values():
            reference = metric.get("analysis_file")
            if metric.get("status") == "measured" and reference is not None and canonical_hash(reference) not in raw:
                return False
        operations.add(operation)
        artifacts.update(point_artifacts)
    return True


def score_candidate(freeze: FrozenTB, candidate: dict) -> SizingEvaluation:
    """Score Gate 1 and per-PointKey spec evidence against the frozen request.

    Specs use epsilon units. Operating checks use their bound magnitude (one
    measurement unit for a zero bound) or one unit for a failed region check.
    Quantitative specs can guide the search even if an operating check fails.
    The raw simulation phases carry model-replay evidence. Archived
    CandidateResults alone lack those phases and yield an unknown score.
    """
    from .native_contracts import canonical_hash
    from .sizing import _point_map, evaluate_gate1

    request = freeze.request
    gate = evaluate_gate1(freeze, candidate) if _has_simulation_evidence(freeze, candidate) else None
    invalid = gate is None or {"point_identity_mismatch", "historical_model_unverified"}.intersection(gate["reason_codes"])
    points = {} if invalid else _point_map(candidate)
    specs = tuple(_spec_result(spec, points.get(canonical_hash(spec["point"]), {}))
                  for spec in request["specs"])
    objective = _objective(request, specs)
    violations = [row["normalized_violation"] for row in specs]
    if invalid or gate["evaluated"] != gate["required"] or None in violations:
        return SizingEvaluation(objective=objective, specs=specs)
    violations.extend(_operating_violation(freeze, check, points[canonical_hash(check["point"])])
                      for check in request["gate1_checks"])
    violations.extend(1.0 for point in points.values() if point["completion"] != "complete")
    total_v = finite_number(sum(violations))
    max_v = finite_number(max(violations)) if violations else 0.0
    if total_v is None or max_v is None:
        return SizingEvaluation(objective=objective, specs=specs)
    return SizingEvaluation(objective, total_v, max_v, specs)


class SizingOptimizer(Protocol):
    """Serial ask/tell on integer vectors. ``ask`` returns None on exhaustion.

    ``tell`` settles the current proposal and returns a JSON-compatible record.
    ``withdraw`` releases a proposal that has never been submitted for evaluation.
    A simulator exception leaves the proposal reserved for caller reconciliation.
    """

    @property
    def metadata(self) -> dict: ...

    @property
    def history(self) -> list[dict]: ...

    @property
    def best(self) -> dict | None: ...

    def ask(self) -> Vector | None: ...

    def tell(self, vector: Vector, result: SizingEvaluation | dict) -> dict: ...

    def withdraw(self, vector: Vector) -> None: ...


class _Optimizer:
    def __init__(self, space, seed, metadata, freeze, is_seen):
        self.space = space
        self._rng = random.Random(seed)
        self._metadata = metadata
        self._freeze = freeze
        self._tb_sha256 = freeze.sha256 if freeze is not None else None
        self._is_seen = is_seen
        self._history = []
        self._best = None
        self._used = set()
        self._pending = None
        self._unsubmitted = None
        self._grid_cursor = 0
        self._initial = iter((space.start,))

    @property
    def metadata(self) -> dict:
        return dict(self._metadata)

    @property
    def history(self) -> list[dict]:
        return deepcopy(self._history)

    @property
    def best(self) -> dict | None:
        return deepcopy(self._best)

    def _available(self, ticks):
        return ticks not in self._used and (self._is_seen is None or not self._is_seen(self.space.vector(ticks)))

    def _initial_point(self):
        return next((ticks for ticks in self._initial if self._available(ticks)), None)

    def _unused_point(self):
        for _ in range(16):
            ticks = self.space._at(self._rng.randrange(self.space.size))
            if self._available(ticks):
                return ticks
        while self._grid_cursor < self.space.size:
            ticks = self.space._at(self._grid_cursor)
            self._grid_cursor += 1
            if self._available(ticks):
                return ticks
        return None

    def _latin_hypercube(self, count):
        yield self.space.start
        columns = []
        for _ in range(self.space.dimensions):
            column = [(index + self._rng.random()) / count for index in range(count)]
            self._rng.shuffle(column)
            columns.append(column)
        for point in zip(*columns):
            yield self.space._snap(point)

    def ask(self):
        if self._pending is not None:
            raise RuntimeError("Settle the current sizing proposal before asking again")
        if len(self._used) == self.space.size:
            return None
        retry = self._unsubmitted
        self._unsubmitted = None
        ticks = self._fixed_proposal(retry) if retry is not None and self._available(retry) else self._propose()
        if ticks is None:
            return None
        if not isinstance(ticks, tuple) or len(ticks) != len(self.space.axes):
            raise ValueError("Optimizer proposed an invalid sizing vector shape")
        vector = self.space.vector(ticks)
        ticks = self.space.key(vector)
        self._used.add(ticks)
        self._pending = ticks
        return vector

    def _fixed_proposal(self, ticks):
        return ticks

    def _discard_trial(self):
        pass

    def withdraw(self, vector):
        ticks = self.space.key(vector)
        if ticks != self._pending:
            raise ValueError("Can only withdraw the pending sizing proposal")
        self._discard_trial()
        self._used.remove(ticks)
        self._unsubmitted = ticks
        self._pending = None

    def tell(self, vector, result):
        ticks = self.space.key(vector)
        if ticks != self._pending:
            raise ValueError("Result does not match the pending sizing proposal")
        candidate_id = None
        if isinstance(result, dict):
            if self._freeze is None:
                raise ValueError("Native sizing evidence requires a frozen testbench")
            candidate = result.get("candidate", result)
            if candidate["vector"] != vector:
                raise ValueError("Candidate evidence belongs to a different sizing vector")
            if candidate.get("tb_sha256") != self._tb_sha256:
                raise ValueError("Candidate evidence belongs to a different frozen testbench")
            candidate_id = candidate.get("candidate_id")
            result = score_candidate(self._freeze, candidate)
        elif self._freeze is not None:
            raise ValueError("Frozen testbench evaluation requires native candidate evidence")
        if not isinstance(result, SizingEvaluation):
            raise TypeError("Expected SizingEvaluation or native candidate evidence")
        iteration = self._history[-1]["iteration"] + 1 if self._history else 0
        row = {"iteration": iteration, "vector": dict(vector), "candidate_id": candidate_id,
               "tb_sha256": self._tb_sha256,
               "feasible": result.total_violation == 0, "objective": result.objective,
               "total_violation": result.total_violation, "max_violation": result.max_violation,
               "specs": deepcopy(list(result.specs))}
        self._accept(row)
        self._pending = None
        return deepcopy(row)

    def _accept(self, row):
        json.dumps(row, allow_nan=False)
        rank = evaluation_rank(row)
        improved = rank[0] < 2 and (self._best is None or rank < evaluation_rank(self._best))
        self._learn(row, improved)
        self._history.append(row)
        if improved:
            self._best = row

    def _learn(self, row, improved):
        pass

    def _restore(self, history):
        for row in history:
            fingerprint = row.get("tb_sha256")
            if (fingerprint != self._tb_sha256
                    or fingerprint is None and row.get("candidate_id") is not None):
                raise ValueError("Sizing history does not match the frozen testbench fingerprint")
            ticks = self.space.key(row["vector"])
            iteration = row["iteration"]
            if (type(iteration) is not int or iteration < 0 or ticks in self._used
                    or self._history and iteration <= self._history[-1]["iteration"]):
                raise ValueError("Sizing history must have unique vectors and increasing iteration indices")
            SizingEvaluation(row["objective"], row["total_violation"], row["max_violation"])
            if row["feasible"] is not (row["total_violation"] == 0):
                raise ValueError("Sizing history feasibility disagrees with its violations")
            self._accept(deepcopy(row))
            self._used.add(ticks)


class _Coordinate(_Optimizer):
    def __init__(self, *args, neighbors, center):
        super().__init__(*args)
        self._neighbors = neighbors or self._axis_neighbors
        self._center = center
        self._last_center = None
        self._steps = {axis.name: axis.step for axis in self.space.axes}
        self._queue = iter(())

    def _axis_neighbors(self, vector, steps):
        for axis in self.space.axes:
            for sign in (1, -1):
                old = vector[axis.name]
                tick = max(axis.low, min(old + sign * steps[axis.name], axis.high))
                if tick != old:
                    yield {**vector, axis.name: tick}

    def _selected_center(self):
        center = self._center() if self._center is not None else (self._best or {}).get("vector")
        return center if center is not None else self.space.vector(self.space.start)

    def tell(self, vector, result):
        row = super().tell(vector, result)
        recenter = not isinstance(result, dict) or result.get("improved", True) is True
        if recenter and self._last_center is not None and self._selected_center() != self._last_center:
            self._queue = iter(())
        return row

    def _propose(self):
        initial = self._initial_point()
        if initial is not None:
            return initial
        while True:
            for vector in self._queue:
                ticks = self.space.key(vector)
                if self._available(ticks):
                    return ticks
            center = self._selected_center()
            if center == self._last_center:
                if all(step == 1 for step in self._steps.values()):
                    return None
                self._steps = {name: max(1, step // 2) for name, step in self._steps.items()}
            self._queue = iter(self._neighbors(center, self._steps))
            self._last_center = dict(center)


def _distance2(left, right):
    return sum((a - b) ** 2 for a, b in zip(left, right))


class _RadialBasis:
    """Regularized Gaussian RBF interpolation with a constant mean."""

    def __init__(self, points, values, distances, length):
        magnitude = max(abs(value) for value in values) or 1.0
        scaled = [value / magnitude for value in values]
        self._points = points
        self._inverse_width = 0.5 / length**2
        self._mean = sum(scaled) / len(scaled)
        spread = max(scaled) - min(scaled) or 1.0
        target = [(value - self._mean) / spread for value in scaled]
        self._origin = self._mean / spread
        self._coefficients = self._solve(distances, target)

    def _solve(self, distances, target):
        # Factor the regularized kernel matrix by Cholesky decomposition.
        lower = []
        for i, row in enumerate(distances):
            factors = []
            for j in range(i):
                kernel = math.exp(-row[j] * self._inverse_width)
                cross = sum(a * b for a, b in zip(factors, lower[j]))
                factors.append((kernel - cross) / lower[j][j])
            factors.append(math.sqrt(1.00001 - sum(value * value for value in factors)))
            lower.append(factors)
        intermediate = []
        for i, factors in enumerate(lower):
            residual = target[i] - sum(a * b for a, b in zip(factors, intermediate))
            intermediate.append(residual / factors[i])
        result = [0.0] * len(target)
        for i in reversed(range(len(target))):
            residual = intermediate[i] - sum(lower[j][i] * result[j] for j in range(i + 1, len(target)))
            result[i] = residual / lower[i][i]
        return result

    def predict(self, point):
        return self._origin + sum(weight * math.exp(-_distance2(point, known) * self._inverse_width)
                                  for weight, known in zip(self._coefficients, self._points))


def _fit(samples):
    if len(samples) < 2:
        return None
    points, values = zip(*samples)
    distances = [[_distance2(point, known) for known in points] for point in points]
    spacing = median(min(value for j, value in enumerate(row) if j != i) for i, row in enumerate(distances))
    length = max(0.18, min(0.85, math.sqrt(spacing) * 1.4))
    return _RadialBasis(points, values, distances, length)


class _Adaptive(_Optimizer):
    def __init__(self, *args, initial_points):
        super().__init__(*args)
        self._initial = self._latin_hypercube(initial_points)
        self._radius = 0.30
        self._successes = self._misses = 0

    def _learn(self, row, improved):
        if improved:
            self._misses = 0
            self._successes += 1
            if self._successes == 2:
                self._radius = min(0.5, self._radius * 1.5)
                self._successes = 0
        else:
            self._successes = 0
            self._misses += 1
            if self._misses == 3:
                self._radius = max(0.025, self._radius * 0.55)
                self._misses = 0

    def _pool(self):
        dims = self.space.dimensions
        for _ in range(64):
            yield self.space._snap(tuple(self._rng.random() for _ in range(dims)))
        if self._best is None:
            return
        ticks = self.space.key(self._best["vector"])
        center = self.space._unit(ticks)
        for radius in (self._radius, self._radius / 3, max(0.15, self._radius)):
            for _ in range(48):
                yield self.space._snap(tuple(v + self._rng.uniform(-radius, radius) for v in center))
        for dim, axis in enumerate(self.space.axes):
            for sign in (-1, 1):
                step = ticks[dim] + sign
                if axis.low <= step <= axis.high:
                    yield ticks[:dim] + (step,) + ticks[dim + 1:]

    def _propose(self):
        initial = self._initial_point()
        if initial is not None:
            return initial
        pool = {ticks for ticks in self._pool() if self._available(ticks)}
        if not pool:
            return self._unused_point()
        # Keep the fit bounded for standalone callers with longer histories.
        rows = sorted(self._history, key=evaluation_rank)[:32]
        indexed = [(self.space._unit(self.space.key(row["vector"])), row) for row in rows]
        violations = _fit([(point, math.log1p(row["total_violation"])) for point, row in indexed
                           if row["total_violation"] is not None])
        objective = None
        if self._best is not None and self._best["feasible"]:
            objective = _fit([(point, row["objective"]) for point, row in indexed if row["objective"] is not None])

        def acquisition(ticks):
            point = self.space._unit(ticks)
            novelty = math.sqrt(min((_distance2(point, known) for known, _ in indexed), default=1.0))
            raw_violation = violations.predict(point) if violations is not None else 0.0
            finite_viol = finite_number(raw_violation)
            violation = max(0.0, finite_viol) if finite_viol is not None else 1e6
            if objective is None:
                return violation - 0.25 * novelty, ticks
            raw_obj = objective.predict(point)
            finite_obj = finite_number(raw_obj)
            obj_val = finite_obj if finite_obj is not None else -1e6
            return 2.0 * violation - obj_val - 0.10 * novelty, ticks

        return min(pool, key=acquisition)


class _Optuna(_Optimizer):
    def __init__(self, *args, optuna, seed, initial_points):
        super().__init__(*args)
        self._initial = self._latin_hypercube(initial_points)
        self._trial = None
        self._fail = optuna.trial.TrialState.FAIL
        sampler = optuna.samplers.TPESampler(seed=seed, multivariate=True, n_startup_trials=4,
                                            constraints_func=lambda trial: (trial.user_attrs["violation"],))
        self._study = optuna.create_study(sampler=sampler, direction="maximize")

    def _ask_trial(self, fixed=None):
        if fixed is not None:
            self._study.enqueue_trial(self.space.vector(fixed))
        trial = self._study.ask()
        ticks = tuple(trial.suggest_int(axis.name, axis.low, axis.high) for axis in self.space.axes)
        return trial, ticks

    def _fixed_proposal(self, ticks):
        self._trial, fixed = self._ask_trial(ticks)
        return fixed

    def _discard_trial(self):
        self._study.tell(self._trial, state=self._fail)
        self._trial = None

    def _propose(self):
        initial = self._initial_point()
        if initial is not None:
            return self._fixed_proposal(initial)
        for _ in range(12):
            trial, ticks = self._ask_trial()
            if self._available(ticks):
                self._trial = trial
                return ticks
            self._study.tell(trial, state=self._fail)
        # A discrete TPE distribution can concentrate on already tested ticks.
        free = self._unused_point()
        return self._fixed_proposal(free) if free is not None else None

    def _learn(self, row, improved):
        trial = self._trial
        if trial is None:
            trial, _ = self._ask_trial(self.space.key(row["vector"]))
        total = row["total_violation"]
        if total is None:
            self._study.tell(trial, state=self._fail)
        else:
            trial.set_user_attr("violation", total)
            value = row["objective"]
            self._study.tell(trial, value if value is not None else -math.inf)
        self._trial = None


def _builtin_coord_search(*, strategy: str, space: TickSpace, seed: int = 0,
                          freeze: FrozenTB | None = None, history: Iterable[dict] = (),
                          is_seen: Callable[[Vector], bool] | None = None,
                          neighbors: _Neighbors | None = None,
                          coordinate_center: Callable[[], Vector | None] | None = None,
                          initial_points: int | None = None) -> SizingOptimizer:
    del initial_points
    metadata = {"strategy_requested": strategy, "backend_used": strategy, "fallback_reason": None}
    args = (space, seed, metadata, freeze, is_seen)
    if neighbors is None and freeze is not None:
        from functools import partial
        from .sizing import _neighbors

        neighbors = partial(_neighbors, freeze)
    optimizer = _Coordinate(*args, neighbors=neighbors, center=coordinate_center)
    optimizer._restore(history)
    return optimizer


def _builtin_adaptive_or_optuna(*, strategy: str, space: TickSpace, seed: int = 0,
                                freeze: FrozenTB | None = None, history: Iterable[dict] = (),
                                is_seen: Callable[[Vector], bool] | None = None,
                                neighbors: _Neighbors | None = None,
                                coordinate_center: Callable[[], Vector | None] | None = None,
                                initial_points: int | None = None) -> SizingOptimizer:
    del neighbors, coordinate_center
    metadata = {"strategy_requested": strategy, "backend_used": strategy, "fallback_reason": None}
    args = (space, seed, metadata, freeze, is_seen)
    count = max(6, 2 * space.dimensions) if initial_points is None else initial_points
    if type(count) is not int or count < 0:
        raise ValueError("Initial design size must be a nonnegative integer")
    count = min(count, space.size - 1)
    optuna = None
    if strategy == "optuna_tpe":
        try:
            optuna = import_module("optuna")
        except ModuleNotFoundError as exc:
            if exc.name != "optuna":
                raise
            metadata.update(backend_used="adaptive_surrogate", fallback_reason="optuna_not_installed")
    optimizer = (_Optuna(*args, optuna=optuna, seed=seed, initial_points=count) if optuna is not None
                 else _Adaptive(*args, initial_points=count))
    optimizer._restore(history)
    return optimizer


BUILTIN_OPTIMIZERS: dict[str, Callable[..., SizingOptimizer]] = {
    "coord_search": _builtin_coord_search,
    "adaptive_surrogate": _builtin_adaptive_or_optuna,
    "optuna_tpe": _builtin_adaptive_or_optuna,
}


def _collect_module_optimizers(mapping: Mapping, source: Path) -> dict[str, Callable[..., SizingOptimizer]]:
    if not isinstance(mapping, Mapping):
        raise ValueError(f"Custom optimizer plugin {source} must expose a mapping of name -> callable")
    collected: dict[str, Callable[..., SizingOptimizer]] = {}
    for name, factory in mapping.items():
        if not isinstance(name, str) or not name.strip() or not callable(factory):
            raise ValueError(f"Invalid optimizer entry {name!r} in {source}")
        collected[name.strip()] = factory
    return collected


_OPTIMIZER_WARNINGS_LOCK = threading.Lock()
OPTIMIZER_LOAD_WARNINGS: list[dict[str, str]] = []


def get_optimizer_load_warnings() -> list[dict[str, str]]:
    """Return a copy of warnings recorded during the most recent custom optimizer scan."""
    with _OPTIMIZER_WARNINGS_LOCK:
        return list(OPTIMIZER_LOAD_WARNINGS)


def load_custom_optimizers(*, root: str | Path | None = None) -> dict[str, Callable[..., SizingOptimizer]]:
    """Load user/project optimizer plugins from ``.analog-copilot/optimizers/*.py``.

    Plugins may export ``OPTIMIZERS: dict[str, Callable]`` and/or a zero-arg
    ``build_optimizers()`` factory returning a mapping.  Project-level plugins
    override user-level plugins of the same optimizer name.
    """
    loaded: dict[str, Callable[..., SizingOptimizer]] = {}
    warnings: list[dict[str, str]] = []
    # optimizer_files() is ordered highest-priority first; iterate in reverse so
    # higher-priority scripts override lower-priority registrations.
    for path in reversed(_override_optimizer_files(root=root)):
        try:
            digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]
            module_name = f"_edastack_local_optimizer_{digest}_{path.stem}"
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if hasattr(module, "OPTIMIZERS"):
                loaded.update(_collect_module_optimizers(getattr(module, "OPTIMIZERS"), path))
            builder = getattr(module, "build_optimizers", None)
            if callable(builder):
                loaded.update(_collect_module_optimizers(builder(), path))
        except Exception as exc:
            warnings.append({
                "path": str(path),
                "error_type": type(exc).__name__,
                "error": str(exc),
            })
    with _OPTIMIZER_WARNINGS_LOCK:
        OPTIMIZER_LOAD_WARNINGS.clear()
        OPTIMIZER_LOAD_WARNINGS.extend(warnings)
    return loaded


def optimizer_registry(*, root: str | Path | None = None) -> dict[str, Callable[..., SizingOptimizer]]:
    """Return built-in sizing optimizers merged with local custom plugins."""
    registry = dict(BUILTIN_OPTIMIZERS)
    registry.update(load_custom_optimizers(root=root))
    return registry


def list_optimizers(*, root: str | Path | None = None) -> list[str]:
    """Return sorted available sizing optimizer strategy names."""
    return sorted(optimizer_registry(root=root))


def _invoke_custom_optimizer(factory: Callable[..., SizingOptimizer], payload: dict) -> SizingOptimizer:
    sig = inspect.signature(factory)
    accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if accepts_var_kw:
        optimizer = factory(**payload)
    else:
        accepted = {
            key: value for key, value in payload.items()
            if key in sig.parameters and sig.parameters[key].kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY
            )
        }
        optimizer = factory(**accepted)
    history = payload.get("history")
    if (history and not accepts_var_kw and "history" not in sig.parameters
            and hasattr(optimizer, "_restore") and not getattr(optimizer, "history", None)):
        optimizer._restore(history)
    return optimizer


def get_optimizer(strategy: str, *, root: str | Path | None = None, **kwargs):
    """Look up an optimizer factory by name, or instantiate it when ``space`` is provided."""
    if kwargs:
        if "space" not in kwargs:
            raise TypeError("get_optimizer() instantiation requires a 'space' keyword argument")
        return create_optimizer(strategy=strategy, root=root, **kwargs)
    registry = optimizer_registry(root=root)
    if strategy not in registry:
        raise ValueError(f"Unknown sizing strategy {strategy}")
    return registry[strategy]


def create_optimizer(*, strategy: str, space: TickSpace | Sequence[Mapping], seed: int = 0,
                     freeze: FrozenTB | None = None, history: Iterable[dict] = (),
                     is_seen: Callable[[Vector], bool] | None = None,
                     neighbors: _Neighbors | None = None, coordinate_center: Callable[[], Vector | None] | None = None,
                     initial_points: int | None = None,
                     root: str | Path | None = None) -> SizingOptimizer:
    """Create a proposer. A ledger predicate can exclude already charged points.

    For the existing coordinate search, ``freeze`` delegates neighbor generation
    to sizing._neighbors. ``coordinate_center`` can supply the breaker's selected
    vector. Its decision's improved flag controls early recentering. Pass earlier
    tell records from the same frozen testbench to restore scores and dedup.
    Initial points count Latin-hypercube proposals after the starting vector.
    Custom optimizers registered under ``.analog-copilot/optimizers/*.py`` or
    ``~/.analog-copilot/optimizers/*.py`` may extend or override built-ins.
    """
    registry = optimizer_registry(root=root)
    factory = registry.get(strategy)
    if factory is None:
        raise ValueError(f"Unknown sizing strategy {strategy}")
    ticks = space if isinstance(space, TickSpace) else TickSpace(space)
    if freeze is not None and ticks.axes != TickSpace(freeze.request["axes"]).axes:
        raise ValueError("Sizing space does not match the frozen testbench axes")
    payload = {
        "strategy": strategy,
        "space": ticks,
        "seed": seed,
        "freeze": freeze,
        "history": history,
        "is_seen": is_seen,
        "neighbors": neighbors,
        "coordinate_center": coordinate_center,
        "initial_points": initial_points,
    }
    if factory in (BUILTIN_OPTIMIZERS.get("coord_search"), BUILTIN_OPTIMIZERS.get("adaptive_surrogate")):
        return factory(**payload)
    return _invoke_custom_optimizer(factory, payload)


@dataclass(frozen=True)
class OptimizationRun:
    history: list[dict]
    best: dict | None
    metadata: dict
    stop_reason: str


def run_optimization(optimizer: SizingOptimizer, evaluate: Callable[[Vector], SizingEvaluation | dict], *,
                     max_evaluations: int, should_stop: Callable[[], str | None] | None = None) -> OptimizationRun:
    """Run sequentially against an evaluation budget, preserving native exceptions.

    The count is additional to restored history. A pre-evaluation stop callback
    can enforce wall time/cancellation. A native decision can stop the search.
    A feasible stop requires a verified score. Returning raw evidence lets
    the caller control stopping.
    """
    if type(max_evaluations) is not int or max_evaluations < 0:
        raise ValueError("Evaluation budget must be a nonnegative integer")
    reason = "points_exhausted"
    for _ in range(max_evaluations):
        if should_stop is not None and (stop := should_stop()):
            reason = stop
            break
        vector = optimizer.ask()
        if vector is None:
            reason = "grid_exhausted"
            break
        if not isinstance(vector, Mapping):
            raise ValueError("Optimizer proposed a non-mapping sizing vector")
        for key, value in vector.items():
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"Optimizer proposed non-finite parameter {key!r}: {value!r}")
        space = getattr(optimizer, "space", None)
        if isinstance(space, TickSpace):
            space.key(vector)
        try:
            stop = should_stop() if should_stop is not None else None
        except BaseException:
            optimizer.withdraw(vector)
            raise
        if stop:
            optimizer.withdraw(vector)
            reason = stop
            break
        result = evaluate(vector)
        row = optimizer.tell(vector, result)
        stop = result.get("stop_reason") if isinstance(result, dict) else None
        if stop and (stop != "feasible" or row["feasible"]):
            reason = stop
            break
    best = optimizer.best
    if reason == "feasible" and (best is None or not best["feasible"]):
        reason = "no_valid_points"
    return OptimizationRun(optimizer.history, best, optimizer.metadata, reason)
