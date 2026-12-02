"""Offline PDK characterization decks and gm/Id lookup tables.

The generator emits ordinary text netlists and the parser consumes bounded JSON
or CSV result exports.  It does not invoke Spectre, ngspice, SSH, or a PDK
installation.  Native runs can be attached later by feeding their measured rows
to :func:`parse_characterization_results`.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
import platform
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .pdk_profile import PdkProfileV2, load_pdk_profile, render_spectre_includes


PDK_FACTS_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "PDK characterization facts",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "pdk_id", "axes", "rows"],
    "properties": {
        "schema_version": {"const": 2}, "pdk_id": {"type": "string", "minLength": 1},
        "profile_sha256": {"type": "string"}, "tool_version": {"type": "string"},
        "host_id": {"type": "string"}, "verified_at": {"type": "string"},
        "axes": {"type": "array", "items": {"type": "string"}, "minItems": 4, "uniqueItems": True},
        "rows": {"type": "array", "items": {"$ref": "#/$defs/row"}, "minItems": 1},
    },
    "$defs": {
        "row": {
            "type": "object", "additionalProperties": {"type": "number"},
            "required": ["device", "l_m", "vgs", "vds", "vsb", "id_a", "gm_s"],
            "properties": {
                "device": {"type": "string", "minLength": 1}, "l_m": {"type": "number", "exclusiveMinimum": 0},
                "vgs": {"type": "number"}, "vds": {"type": "number"}, "vsb": {"type": "number"},
                "id_a": {"type": "number"}, "gm_s": {"type": "number"}, "gds_s": {"type": "number"},
                "cgg_f": {"type": "number"}, "vdsat": {"type": "number"}, "ft_hz": {"type": "number"},
                "w_total_m": {"type": "number", "exclusiveMinimum": 0}, "fingers": {"type": "number", "minimum": 1},
            },
        }
    },
}

GM_ID_LUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "gm/Id lookup table",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "pdk_id", "axes", "rows"],
    "properties": {
        "schema_version": {"const": 2}, "pdk_id": {"type": "string", "minLength": 1},
        "profile_sha256": {"type": "string"}, "tool_version": {"type": "string"},
        "host_id": {"type": "string"}, "verified_at": {"type": "string"},
        "axes": {"type": "array", "items": {"enum": ["device", "l_m", "vgs", "vds", "vsb", "gm_id"]}, "minItems": 1, "uniqueItems": True},
        "rows": {"type": "array", "items": {"type": "object", "minProperties": 1}},
    },
}


def _profile(profile: PdkProfileV2 | Mapping[str, Any] | str | Path) -> PdkProfileV2:
    if isinstance(profile, (str, Path)):
        return load_pdk_profile(profile)
    return profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)


def _float(value: Any, default: float | None = None) -> float | None:
    if value is None or value == "":
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return None


def _device_names(profile: PdkProfileV2, devices: Sequence[str] | None) -> list[str]:
    if devices:
        return list(dict.fromkeys(devices))
    names = list(profile.devices.get("mos", {}))
    if not names:
        mos = profile.cdf.get("mos") or {}
        names = [str(master).split("/", 1)[-1] for master in mos.get("masters", ())]
    if not names:
        names = ["nmos"]
    return names


def _values(values: Sequence[float] | None, default: tuple[float, ...]) -> tuple[float, ...]:
    values = default if values is None else tuple(float(v) for v in values)
    if not values or any(not math.isfinite(v) for v in values):
        raise ValueError("sweep values must be finite and non-empty")
    return tuple(dict.fromkeys(values))


def generate_characterization_decks(profile: PdkProfileV2 | Mapping[str, Any] | str | Path, *,
                                   devices: Sequence[str] | None = None,
                                   lengths_m: Sequence[float] | None = None,
                                   vgs_v: Sequence[float] | None = None,
                                   vds_v: Sequence[float] | None = None,
                                   vsb_v: Sequence[float] | None = None,
                                   logical_corner: str = "tt",
                                   output_dir: str | Path | None = None,
                                   L: Sequence[float] | None = None,
                                   Vgs: Sequence[float] | None = None,
                                   Vds: Sequence[float] | None = None,
                                   Vsb: Sequence[float] | None = None) -> dict[str, Any]:
    """Create Spectre and ngspice-compatible DC/AC sweep netlists."""
    profile = _profile(profile)
    names = _device_names(profile, devices)
    lengths = _values(lengths_m if lengths_m is not None else L, (60e-9, 120e-9, 240e-9))
    vgs = _values(vgs_v if vgs_v is not None else Vgs, (0.35, 0.55, 0.75, 0.95))
    vds = _values(vds_v if vds_v is not None else Vds, (0.3, 0.6, 0.9))
    vsb = _values(vsb_v if vsb_v is not None else Vsb, (0.0,))
    includes = render_spectre_includes(profile, logical_corner)
    model_sections = profile.spectre.get("corner_includes", {}).get(logical_corner, {}).get("includes", ())
    model_names = {name: (profile.devices.get("mos", {}).get(name, {}).get("model_name") or
                           profile.devices.get("mos", {}).get(name, {}).get("master", name).split("/")[-1])
                   for name in names}
    spectre_lines = ["simulator lang=spectre", f"// PDK {profile.pdk_id} corner {logical_corner}", includes.rstrip()]
    spectre_lines.extend(["parameters vgs=0.6 vds=0.6 vsb=0", "VDS (d 0) vsource dc=vds", "VGS (g 0) vsource dc=vgs",
                          "VSB (b 0) vsource dc=vsb"])
    for index, name in enumerate(names, 1):
        model = model_names[name]
        spectre_lines.extend([
            f"// device {name} ({model})", f"M{index} (d g 0 b) {model} w=1u l=120n nf=1",
            f"save M{index}:gm M{index}:gds M{index}:cgg M{index}:id",
        ])
    spectre_lines.extend([
        "dc dc param=vgs start=0 stop=1.2 step=0.01", "dc_vds dc param=vds start=0.05 stop=1.2 step=0.05",
        "ac ac start=1 stop=100G dec=20", "saveOptions options save=all", "end",
        "// Sweep axes are recorded in the manifest for result binding.",
    ])
    ng_lines = [f"* PDK {profile.pdk_id} corner {logical_corner}", "* Generic BSIM4 fallback deck. Replace model includes with licensed models.",
                ".option savecurrents", ".param vgs=0.6 vds=0.6 vsb=0", "VDS d 0 {vds}", "VGS g 0 {vgs}", "VSB b 0 {vsb}"]
    for index, name in enumerate(names, 1):
        model = model_names[name]
        ng_lines.extend([f"* device {name} ({model})", f"M{index} d g 0 b {model} w=1u l=120n nf=1"])
    ng_lines.extend([".dc VGS 0 1.2 0.01 VDS 0.05 1.2 0.05", ".ac dec 20 1 100G", ".end"])
    manifest = {"schema_version": 2, "pdk_id": profile.pdk_id, "logical_corner": logical_corner,
                "devices": names, "axes": {"l_m": list(lengths), "vgs": list(vgs), "vds": list(vds), "vsb": list(vsb)},
                "spectre_sections": list(model_sections)}
    result = {"spectre": "\n".join(spectre_lines) + "\n", "ngspice": "\n".join(ng_lines) + "\n",
              "spectre_netlist": "\n".join(spectre_lines) + "\n", "ngspice_netlist": "\n".join(ng_lines) + "\n",
              "manifest": manifest}
    if output_dir is not None:
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "characterize.scs").write_text(result["spectre"], encoding="utf-8")
        (directory / "characterize.sp").write_text(result["ngspice"], encoding="utf-8")
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result["paths"] = {"spectre": str(directory / "characterize.scs"), "ngspice": str(directory / "characterize.sp"),
                            "manifest": str(directory / "manifest.json")}
    return result


def _load_rows(results: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    metadata: dict[str, Any] = {}
    if isinstance(results, (str, Path)):
        path = Path(results)
        text = path.read_text(encoding="utf-8") if path.is_file() else str(results)
        try:
            results = json.loads(text)
        except json.JSONDecodeError:
            lines = text.splitlines()
            rows = list(csv.DictReader(lines))
            return rows, metadata
    if isinstance(results, Mapping):
        metadata = {key: value for key, value in results.items() if key not in {"rows", "points", "data"}}
        results = results.get("rows", results.get("points", results.get("data", results)))
    if isinstance(results, Mapping):
        results = [results]
    if not isinstance(results, Iterable) or isinstance(results, (str, bytes)):
        raise TypeError("results must be rows, JSON, CSV, or a path")
    return [dict(row) for row in results], metadata


def parse_characterization_results(results: Any, *, profile: PdkProfileV2 | Mapping[str, Any] | str | Path | None = None,
                                   device: str | None = None, tool_version: str | None = None,
                                   verified_at: str | None = None, host_id: str | None = None) -> dict[str, Any]:
    """Normalize native or fallback result exports into compact fact rows."""
    profile_obj = _profile(profile) if profile is not None else None
    raw_rows, metadata = _load_rows(results)
    rows: list[dict[str, Any]] = []
    aliases = {"L": "l_m", "length": "l_m", "Vgs": "vgs", "VGS": "vgs", "Vds": "vds", "VDS": "vds",
               "Vsb": "vsb", "VSB": "vsb", "Id": "id_a", "I_D": "id_a", "gm": "gm_s", "g_m": "gm_s",
               "gds": "gds_s", "g_ds": "gds_s", "cgg": "cgg_f", "Cgg": "cgg_f", "vdsat": "vdsat_v",
               "ft": "ft_hz", "w": "w_total_m", "W": "w_total_m", "nf": "fingers", "m": "multiplier"}
    required = ("l_m", "vgs", "vds", "vsb", "id_a", "gm_s")
    known = set(required) | {"device", "master", "gm_id", "gm_ro", "gds_s", "cgg_f", "vdsat_v", "ft_hz",
                             "w_total_m", "finger_width_m", "id_per_width_a_m", "fingers", "multiplier"}
    for raw in raw_rows:
        row: dict[str, Any] = {}
        for key, value in raw.items():
            canonical = aliases.get(key, key)
            number = _float(value)
            if number is not None or canonical in known:
                row[canonical] = number if number is not None else value
        row["device"] = str(_first(row, "device", "master") or device or "nmos")
        if device is not None and row["device"] == "nmos":
            row["device"] = device
        for key in required:
            if key not in row or _float(row[key]) is None:
                raise ValueError(f"characterization row is missing numeric {key}")
            row[key] = float(row[key])
        row["l_m"] = float(row["l_m"])
        if row["l_m"] <= 0:
            raise ValueError("l_m must be positive")
        for key in ("vgs", "vds", "vsb", "id_a", "gm_s", "gds_s", "cgg_f", "vdsat_v", "ft_hz", "w_total_m", "multiplier"):
            if key in row and _float(row[key]) is not None:
                row[key] = float(row[key])
        if "gm_id" not in row:
            current = abs(row["id_a"])
            row["gm_id"] = row["gm_s"] / current if current > 0 else 0.0
        if "gm_ro" not in row and _float(row.get("gds_s")) not in (None, 0):
            row["gm_ro"] = row["gm_s"] / abs(float(row["gds_s"]))
        if "fingers" in row:
            row["fingers"] = int(round(row["fingers"]))
        rows.append(row)
    if not rows:
        raise ValueError("no characterization rows")
    facts = {"schema_version": 2, "pdk_id": profile_obj.pdk_id if profile_obj else metadata.get("pdk_id", "unknown"),
             "axes": ["l_m", "vgs", "vds", "vsb"], "rows": rows}
    if metadata.get("profile_sha256"):
        facts["profile_sha256"] = metadata["profile_sha256"]
    version = tool_version or metadata.get("tool_version") or metadata.get("eda_version")
    host = host_id or metadata.get("host_id")
    stamp = verified_at or metadata.get("verified_at")
    if version:
        facts["tool_version"] = str(version)
    if host:
        facts["host_id"] = str(host)
    if stamp:
        facts["verified_at"] = str(stamp)
    return facts


def _distance(row: Mapping[str, Any], target: Mapping[str, float], scales: Mapping[str, float]) -> float:
    total = 0.0
    count = 0
    for key, value in target.items():
        observed = _float(row.get(key))
        if observed is None:
            continue
        scale = scales.get(key) or max(abs(float(value)), 1.0)
        total += ((observed - value) / scale) ** 2
        count += 1
    return math.sqrt(total / count) if count else float("inf")


@dataclass
class GmIdLookupTable:
    """Fast, bounded inverse-distance interpolation over characterization rows."""

    data: Mapping[str, Any]
    profile: PdkProfileV2 | None = None

    def __post_init__(self) -> None:
        if "rows" not in self.data:
            raise ValueError("LUT data requires rows")
        self.rows = [dict(row) for row in self.data["rows"]]
        self.pdk_id = str(self.data.get("pdk_id", self.profile.pdk_id if self.profile else "unknown"))
        self._devices = sorted({str(row.get("device", "nmos")) for row in self.rows})
        self._scales: dict[str, float] = {}
        for axis in ("l_m", "vgs", "vds", "vsb", "gm_id"):
            values = [float(row[axis]) for row in self.rows if _float(row.get(axis)) is not None]
            self._scales[axis] = max(max(values) - min(values), 1e-30) if values else 1.0

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping[str, Any]], *, pdk_id: str = "unknown",
                  profile: PdkProfileV2 | Mapping[str, Any] | None = None) -> "GmIdLookupTable":
        profile_obj = None if profile is None else (profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile))
        facts = parse_characterization_results({"pdk_id": pdk_id, "rows": list(rows)}, profile=profile_obj)
        return cls(facts, profile_obj)

    @classmethod
    def from_json(cls, path: str | Path, *, profile: PdkProfileV2 | Mapping[str, Any] | None = None) -> "GmIdLookupTable":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data, None if profile is None else (profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)))

    def to_dict(self) -> dict[str, Any]:
        result = {"schema_version": 2, "pdk_id": self.pdk_id, "axes": ["device", "l_m", "vgs", "vds", "vsb", "gm_id"],
                  "rows": [dict(row) for row in self.rows]}
        for key in ("profile_sha256", "tool_version", "host_id", "verified_at"):
            if key in self.data:
                result[key] = self.data[key]
        return result

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def _candidates(self, device: str | None) -> list[dict[str, Any]]:
        rows = self.rows if device is None else [row for row in self.rows if row.get("device") == device]
        if not rows:
            raise KeyError(f"No characterization rows for device {device!r}")
        return rows

    @staticmethod
    def _bracket(values: Sequence[float], target: float) -> tuple[float, float]:
        ordered = sorted(set(values))
        if target <= ordered[0]:
            return ordered[0], ordered[0]
        if target >= ordered[-1]:
            return ordered[-1], ordered[-1]
        for lower, upper in zip(ordered, ordered[1:]):
            if lower <= target <= upper:
                return lower, upper
        return ordered[-1], ordered[-1]

    def _grid_interpolate(self, candidates: list[dict[str, Any]], target: Mapping[str, float]) -> dict[str, Any] | None:
        axes = [axis for axis in ("l_m", "vgs", "vds", "vsb", "gm_id") if axis in target]
        if not axes:
            return None
        brackets = {axis: self._bracket([float(row[axis]) for row in candidates if _float(row.get(axis)) is not None], target[axis])
                     for axis in axes}
        corners: list[tuple[dict[str, Any], float]] = [({}, 1.0)]
        for axis in axes:
            lower, upper = brackets[axis]
            span = upper - lower
            fraction = 0.0 if span == 0 else (target[axis] - lower) / span
            expanded: list[tuple[dict[str, Any], float]] = []
            for selected, weight in corners:
                expanded.append(({**selected, axis: lower}, weight * (1.0 - fraction)))
                if upper != lower:
                    expanded.append(({**selected, axis: upper}, weight * fraction))
            corners = expanded
        selected_rows: list[tuple[dict[str, Any], float]] = []
        for corner, weight in corners:
            matches = [row for row in candidates if all(abs(float(row.get(axis, float("nan"))) - value) <= max(abs(value), 1.0) * 1e-12
                                                        for axis, value in corner.items())]
            if not matches:
                return None
            selected_rows.append((matches[0], weight))
        total = sum(weight for _, weight in selected_rows)
        if total <= 0:
            return None
        result: dict[str, Any] = {"device": selected_rows[0][0].get("device", "nmos")}
        keys = set().union(*(row for row, _ in selected_rows))
        for key in keys:
            numeric = [(_float(row.get(key)), weight) for row, weight in selected_rows if _float(row.get(key)) is not None]
            if numeric:
                result[key] = sum(value * weight for value, weight in numeric) / sum(weight for _, weight in numeric)
            else:
                result[key] = next((row.get(key) for row, _ in selected_rows if key in row), None)
        return result

    def lookup(self, *, device: str | None = None, l_m: float | None = None, vgs: float | None = None,
               vds: float | None = None, vsb: float = 0.0, gm_id: float | None = None,
               k: int = 16) -> dict[str, Any]:
        """Interpolate all numeric fields at the requested operating point."""
        candidates = self._candidates(device)
        target: dict[str, float] = {}
        for key, value in (("l_m", l_m), ("vgs", vgs), ("vds", vds), ("vsb", vsb), ("gm_id", gm_id)):
            if value is not None:
                target[key] = float(value)
        if not target:
            return dict(candidates[0])
        if interpolated := self._grid_interpolate(candidates, target):
            result = interpolated
            if gm_id is not None:
                result["gm_id"] = float(gm_id)
            if "gm_s" in result and "id_a" in result and abs(float(result["id_a"])) > 0:
                result["gm_id"] = float(result["gm_s"]) / abs(float(result["id_a"]))
            if "gm_s" in result and _float(result.get("gds_s")) not in (None, 0):
                result["gm_ro"] = float(result["gm_s"]) / abs(float(result["gds_s"]))
            return result
        scored = sorted(((_distance(row, target, self._scales), row) for row in candidates), key=lambda item: item[0])[:max(1, int(k))]
        if scored[0][0] == 0:
            return dict(scored[0][1])
        weights = [1.0 / max(distance, 1e-15) ** 2 for distance, _ in scored]
        total = sum(weights)
        result: dict[str, Any] = {"device": device or scored[0][1].get("device", "nmos")}
        keys = set().union(*(row for _, row in scored))
        for key in keys:
            values = [(_float(row.get(key)), weight) for (_, row), weight in zip(scored, weights)]
            numeric = [(value, weight) for value, weight in values if value is not None]
            if numeric:
                result[key] = sum(value * weight for value, weight in numeric) / sum(weight for _, weight in numeric)
            else:
                result[key] = next((row.get(key) for _, row in scored if key in row), None)
        if gm_id is not None:
            result["gm_id"] = float(gm_id)
        if "gm_s" in result and "id_a" in result and abs(float(result["id_a"])) > 0:
            result["gm_id"] = float(result["gm_s"]) / abs(float(result["id_a"]))
        if "gm_s" in result and _float(result.get("gds_s")) not in (None, 0):
            result["gm_ro"] = float(result["gm_s"]) / abs(float(result["gds_s"]))
        return result

    def lookup_sizing(self, *, device: str, gm_id: float, id_a: float, l_m: float,
                      vds: float, vsb: float = 0.0, finger_width_m: float | None = None) -> dict[str, Any]:
        if id_a <= 0 or gm_id <= 0 or l_m <= 0:
            raise ValueError("gm_id, id_a, and l_m must be positive")
        point = self.lookup(device=device, l_m=l_m, vds=vds, vsb=vsb, gm_id=gm_id)
        reference_current = abs(float(point.get("id_a", 0.0)))
        reference_width = _float(point.get("w_total_m"), 1e-6) or 1e-6
        density = _float(point.get("id_per_width_a_m"))
        if density is not None and density > 0:
            width = id_a / density
        elif reference_current > 0:
            width = reference_width * id_a / reference_current
        else:
            width = reference_width
        if finger_width_m is None:
            cdf = self.profile.cdf if self.profile else {}
            finger_width_m = _float(cdf.get("default_finger_width_m"), None)
        finger_width_m = finger_width_m or _float(point.get("finger_width_m"), 1e-6) or 1e-6
        fingers = max(1, int(math.ceil(width / finger_width_m - 1e-15)))
        result = dict(point)
        result.update({"device": device, "gm_id": float(gm_id), "id_a": float(id_a), "w_total_m": width,
                       "finger_width_m": finger_width_m, "fingers": fingers})
        result.setdefault("vgs", point.get("vgs"))
        result.setdefault("vdsat", point.get("vdsat_v"))
        result.setdefault("gm_ro", point.get("gm_ro"))
        result.setdefault("ft_hz", point.get("ft_hz"))
        result.setdefault("cgg_f", point.get("cgg_f"))
        return result

    def inverse_design(self, **kwargs: Any) -> dict[str, Any]:
        return self.lookup_sizing(**kwargs)


def build_gm_id_lut(results: Any, *, profile: PdkProfileV2 | Mapping[str, Any] | str | Path | None = None,
                    device: str | None = None) -> GmIdLookupTable:
    facts = parse_characterization_results(results, profile=profile, device=device)
    profile_obj = _profile(profile) if profile is not None and not isinstance(profile, (str, Path)) else None
    return GmIdLookupTable(facts, profile_obj)


def write_pdk_facts(results: Any, path: str | Path, *, profile: PdkProfileV2 | Mapping[str, Any] | str | Path | None = None,
                    tool_version: str | None = None, verified_at: str | None = None,
                    host_id: str | None = None) -> dict[str, Any]:
    facts = parse_characterization_results(
        results, profile=profile,
        tool_version=tool_version or os.environ.get("EDASTACK_EDA_VERSION"),
        verified_at=verified_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        host_id=host_id or os.environ.get("EDASTACK_HOST_ID") or platform.node(),
    )
    Path(path).write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return facts


__all__ = ["PDK_FACTS_SCHEMA", "GM_ID_LUT_SCHEMA", "PDK_FACTS_JSON_SCHEMA", "GM_ID_LUT_JSON_SCHEMA",
           "generate_characterization_decks", "parse_characterization_results",
           "GmIdLookupTable", "build_gm_id_lut", "write_pdk_facts"]

# Descriptive aliases make the JSON documents easy to discover from callers
# that use the filename terminology directly.
PDK_FACTS_JSON_SCHEMA = PDK_FACTS_SCHEMA
GM_ID_LUT_JSON_SCHEMA = GM_ID_LUT_SCHEMA
