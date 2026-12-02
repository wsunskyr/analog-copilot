"""Render convergence and candidate comparisons from Route A tell records."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
import csv
import math
from pathlib import Path

from .sizing_optimizers import TickSpace, evaluation_rank, finite_number


_INK = "#142234"
_MUTED = "#43546b"
_GRID = "#d5dfe9"
_BACKGROUND = "#eaf0f6"
_CURVE = "#0058aa"
_FEASIBLE = "#147652"
_INFEASIBLE = "#b84a1f"
_VIOLATION = "#854686"
_FEASIBLE_ZONE = "#e2f4eb"
_STAR = "#f4bc32"


def _axis(values, *, violation=False):
    values = [value for value in values if value is not None]
    if violation:
        values.append(0.0)
    scale = max(map(abs, values), default=0.0) or 1.0
    low = min(values, default=0.0) / scale
    high = max(values, default=0.0) / scale
    extent = high - low or 1.0
    return scale, low - extent * (0.21 if violation else 0.09), high + extent * 0.09


def _mark(draw, x, y, status):
    if status == 0:
        draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill=_FEASIBLE, outline="white", width=1)
    elif status == 1:
        draw.polygon(((x, y - 8), (x - 7, y + 6), (x + 7, y + 6)), fill=_INFEASIBLE)
    else:
        draw.line((x - 5, y - 5, x + 5, y + 5), fill=_MUTED, width=2)
        draw.line((x - 5, y + 5, x + 5, y - 5), fill=_MUTED, width=2)


def _star(draw, x, y):
    points = []
    for index in range(10):
        angle = index * math.pi / 5 - math.pi / 2
        radius = 15 if index % 2 == 0 else 7
        points.append((x + radius * math.cos(angle), y + radius * math.sin(angle)))
    draw.polygon(points, fill=_STAR, outline=_INK, width=2)


def render_progress_plot(history: Iterable[Mapping], path: str | Path = "progress_plot.png") -> Path:
    """Write a high-resolution PNG from tell records, leaving gaps for missing data."""
    from PIL import Image, ImageDraw, ImageFont

    rows = sorted(history, key=lambda row: row["iteration"])
    iterations = [row["iteration"] for row in rows]
    objectives = [finite_number(row.get("objective")) for row in rows]
    totals = [finite_number(row.get("total_violation")) for row in rows]
    maxima = [finite_number(row.get("max_violation")) for row in rows]
    statuses = [evaluation_rank(row)[0] for row in rows]

    width, height = 1480, 940
    image = Image.new("RGB", (width, height), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    try:
        title = ImageFont.truetype("DejaVuSans-Bold.ttf", 32)
        heading = ImageFont.truetype("DejaVuSans-Bold.ttf", 23)
        font = ImageFont.truetype("DejaVuSans.ttf", 19)
    except OSError:
        title = heading = font = ImageFont.load_default()

    draw.text((36, 22), "Sizing convergence", fill=_INK, font=title)
    draw.text((36, 67), f"{len(rows)} evaluations   |   {statuses.count(0)} feasible", fill=_MUTED, font=font)
    left, right = 132, width - 58
    first, last = (iterations[0], iterations[-1]) if iterations else (0, 0)
    if last - first < 6:
        ticks = list(range(first, last + 1)) if rows else []
    else:
        ticks = [first + (last - first) * i // 5 for i in range(6)]

    def x(index):
        fraction = 0.5 if first == last else (index - first) / (last - first)
        return left + round(fraction * (right - left))

    def panel(top, bottom, name, values, *, violation=False):
        draw.rectangle((24, top, width - 25, bottom), fill="white", outline=_GRID)
        draw.text((47, top + 15), name, fill=_INK, font=heading)
        upper, lower = top + 80, bottom - 60
        scale, low, high = _axis(values, violation=violation)

        def y(value):
            return lower - round((value / scale - low) / (high - low) * (lower - upper))

        if violation:
            draw.rectangle((left, y(0.0), right, lower), fill=_FEASIBLE_ZONE)
        for index in ticks:
            draw.line((x(index), upper, x(index), lower), fill=_GRID)
            if violation:
                draw.text((x(index), lower + 8), str(index), fill=_MUTED, font=font, anchor="mt")
        for i in range(5):
            fraction = i / 4
            pos = lower - round(fraction * (lower - upper))
            draw.line((left, pos, right, pos), fill=_GRID)
            value = (low + fraction * (high - low)) * scale
            draw.text((left - 11, pos), f"{value:.4g}", anchor="rm", fill=_MUTED, font=font)
        draw.rectangle((left, upper, right, lower), outline=_GRID)
        if violation:
            draw.line((left, y(0.0), right, y(0.0)), fill=_FEASIBLE, width=2)
            draw.text((left + 12, lower - 5), "Feasible zone (<= 0)", fill=_FEASIBLE, font=font, anchor="lb")
        return y, (upper + lower) // 2

    y_obj, objective_mid = panel(111, 490, "Objective (higher is better)", objectives)
    for pos, label, status in ((51, "Feasible", 0), (194, "Infeasible", 1), (359, "Unknown feasibility", 2)):
        _mark(draw, pos, 162, status)
        draw.text((pos + 13, 162), label, fill=_MUTED, font=font, anchor="lm")
    draw.line((608, 162, 643, 162), fill=_CURVE, width=4)
    draw.text((655, 162), "Best feasible so far", fill=_MUTED, font=font, anchor="lm")

    best = None
    previous = None
    envelope = []
    for index, value, status in zip(iterations, objectives, statuses, strict=True):
        if status == 0 and value is not None and (best is None or value > best[1]):
            best = index, value
        if best is not None:
            current = x(index), y_obj(best[1])
            if previous is not None:
                envelope.append((current[0], previous[1]))
            envelope.append(current)
            previous = current
    if len(envelope) > 1:
        draw.line(envelope, fill=_CURVE, width=4)
    for index, value, status in zip(iterations, objectives, statuses, strict=True):
        if value is not None:
            _mark(draw, x(index), y_obj(value), status)
    if best is not None:
        index, value = best
        _star(draw, x(index), y_obj(value))
        note = f"Best feasible   |   iter {index}   |   {value:.5g}"
    else:
        note = "No feasible objective"
    draw.text((right, 139), note, fill=_FEASIBLE if best else _MUTED, font=font, anchor="rm")
    if all(value is None for value in objectives):
        draw.text(((left + right) // 2, objective_mid), "No measured objectives", fill=_MUTED, font=font, anchor="mm")

    y_violation, violation_mid = panel(508, 915, "Normalized hard-constraint violation", totals + maxima, violation=True)

    def series(values, color, offset, square=False):
        previous = None
        for index, value in zip(iterations, values, strict=True):
            if value is None:
                previous = None
                continue
            pos = x(index) + offset, y_violation(value)
            if previous is not None:
                draw.line((*previous, *pos), fill=color, width=3)
            px, py = pos
            marker = draw.rectangle if square else draw.ellipse
            marker((px - 4, py - 4, px + 4, py + 4), fill=color)
            previous = pos

    series(totals, _VIOLATION, -3)
    series(maxima, _CURVE, 3, square=True)
    draw.ellipse((46, 554, 56, 564), fill=_VIOLATION)
    draw.text((64, 559), "Total violation", fill=_MUTED, font=font, anchor="lm")
    draw.rectangle((240, 554, 250, 564), fill=_CURVE)
    draw.text((258, 559), "Maximum violation", fill=_MUTED, font=font, anchor="lm")
    draw.text(((left + right) // 2, 891), "Evaluation index", fill=_INK, font=font, anchor="mm")
    if all(value is None for value in totals + maxima):
        draw.text(((left + right) // 2, violation_mid), "No measured violations", fill=_MUTED, font=font, anchor="mm")

    path = Path(path)
    image.save(path, format="PNG", dpi=(192, 192))
    return path


def _difference(value, baseline):
    current, start = finite_number(value), finite_number(baseline)
    return finite_number(current - start) if current is not None and start is not None else None


def _spec_key(spec):
    from .native_contracts import canonical_hash

    return spec["metric_id"], canonical_hash(spec.get("point"))


def _comparison_row(record, baseline, space, rank):
    base_vector = baseline.get("vector", {})
    vector = record["vector"]
    values = space.parameters(vector)
    params = {}
    for axis in space.axes:
        tick = vector[axis.name]
        delta = tick - base_vector[axis.name] if axis.name in base_vector else None
        params[axis.name] = {"tick": tick, "value": values[axis.name], "unit": axis.unit, "delta_ticks": delta,
                             "delta": axis.physical_value(delta) if delta is not None else None}
    base_specs = {_spec_key(spec): spec for spec in baseline.get("specs", ())}
    specs = []
    for spec in record.get("specs", ()):
        reference = base_specs.get(_spec_key(spec), {})
        if reference.get("unit") != spec["unit"]:
            reference = {}
        measured, margin = finite_number(spec.get("measured")), finite_number(spec.get("margin"))
        specs.append({**spec, "measured": measured, "margin": margin,
                      "normalized_violation": finite_number(spec.get("normalized_violation")),
                      "delta": _difference(measured, reference.get("measured")),
                      "delta_margin": _difference(margin, reference.get("margin"))})
    status = evaluation_rank(record)[0]
    row = {"rank": rank, "iteration": record["iteration"], "candidate_id": record.get("candidate_id"),
           "status": ("feasible", "infeasible", "unknown")[status],
           "feasible": status == 0, "parameters": params, "specs": specs}
    for name in ("objective", "total_violation", "max_violation"):
        row[name] = finite_number(record.get(name))
        row[f"delta_{name}"] = _difference(row[name], baseline.get(name))
    return row


def _comparison_table(columns, space):
    from .post_sim import metric_limit, metric_value, point_label

    headers = ["Field", "Target"]
    for row in columns:
        rank, iteration = row["rank"], row["iteration"]
        prefix = f"#{rank} " if rank else ""
        label = " (baseline)" if iteration == 0 else ""
        headers.append(f"{prefix}iter {iteration}{label}")

    fields = [["Feasibility", None, *(row["status"] for row in columns)]]
    for name, label, target in (("objective", "Objective", None), ("total_violation", "Total violation", "≤ 0"),
                                ("max_violation", "Maximum violation", "≤ 0")):
        fields.append([label, target, *(metric_value(row[name]) for row in columns)])
        fields.append([f"Δ {label}", None, *(metric_value(row[f"delta_{name}"]) for row in columns)])
    for axis in space.axes:
        label = f"{axis.name} ({axis.unit})" if axis.unit != "1" else axis.name
        fields.append([label, None, *(row["parameters"][axis.name]["value"] for row in columns)])
        fields.append([f"Δ {label}", None, *(row["parameters"][axis.name]["delta"] for row in columns)])

    specs = [{_spec_key(spec): spec for spec in row["specs"]} for row in columns]
    definitions = {key: spec for indexed in reversed(specs) for key, spec in indexed.items()}
    labels = {key: f"{key[0]} [{point_label(spec['point'])}]" if spec.get("point") else key[0]
              for key, spec in definitions.items()}
    label_counts = Counter(labels.values())
    for key, definition in definitions.items():
        label, unit = labels[key], definition["unit"]
        if label_counts[label] > 1:
            label += f" ({key[1][:8]})"
        if unit != "1":
            label += f" ({unit})"
        entries = [indexed.get(key, {}) for indexed in specs]
        fields.append([label, metric_limit(definition.get("limit"), unit),
                       *(metric_value(entry.get("measured")) for entry in entries)])
        fields.append([f"{label} margin", None, *(metric_value(entry.get("margin")) for entry in entries)])
        fields.append([f"{label} status", None,
                       *("—" if entry.get("passed") is None else "pass" if entry["passed"] else "fail"
                         for entry in entries)])
        fields.append([f"Δ {label}", None, *(metric_value(entry.get("delta")) for entry in entries)])
        fields.append([f"Δ {label} margin", None, *(metric_value(entry.get("delta_margin")) for entry in entries)])
    return headers, fields


def render_topk_table(history: Iterable[Mapping], *, space: TickSpace | Sequence[Mapping], k: int = 5,
                      csv_path: str | Path | None = None) -> dict:
    """Return JSON rows and a Markdown comparison against evaluation zero.

    The optional CSV uses the same fields and candidate columns as Markdown.
    Parameter values and deltas are exact decimal strings in the declared unit.
    """
    from .post_sim import markdown_table

    if type(k) is not int or k < 1:
        raise ValueError("Top-K count must be a positive integer")
    ticks = space if isinstance(space, TickSpace) else TickSpace(space)
    records = list(history)
    baseline = next((row for row in records if row["iteration"] == 0), {})
    selected = sorted(records, key=lambda row: (evaluation_rank(row), row["iteration"]))[:k]
    rows = [_comparison_row(row, baseline, ticks, index) for index, row in enumerate(selected, 1)]
    base_row = next((row for row in rows if row["iteration"] == 0), None)
    columns = rows
    if baseline and base_row is None:
        base_row = _comparison_row(baseline, baseline, ticks, None)
        columns = [base_row, *rows]
    headers, fields = _comparison_table(columns, ticks)
    if csv_path is not None:
        with Path(csv_path).open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(headers)
            writer.writerows(fields)
    return {"rows": rows, "baseline": base_row, "markdown": markdown_table(headers, fields),
            "csv_path": str(csv_path) if csv_path is not None else None}
