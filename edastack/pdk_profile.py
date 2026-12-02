"""Unified, offline PDK profile access.

The checked-in PDK declarations predate a common profile shape.  This module
projects both those v1 declarations and v2 declarations onto one small mapping
interface.  It deliberately performs no host probing and never rewrites vendor
files.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from .local_overrides import pdk_dirs as _override_pdk_dirs, resolve_pdk_file as _resolve_pdk_file


PROFILE_DIR = Path(__file__).resolve().parent.parent / "configs" / "pdk"
SCHEMA_PATH = PROFILE_DIR / "schema_v2.json"
_UNIT_SCALE = {"m": 1.0, "um": 1e-6, "nm": 1e-9}


def _number(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _unit(value: Any, default: str = "m") -> str:
    value = value or default
    if value not in _UNIT_SCALE:
        raise ValueError(f"unsupported unit {value!r}")
    return value


def _to_m(value: Any, unit: str) -> float:
    return _number(value, name="dimension") * _UNIT_SCALE[_unit(unit)]


def _from_m(value: float, unit: str) -> float:
    return _number(value, name="dimension") / _UNIT_SCALE[_unit(unit)]


def _path(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("/") or any(c in value for c in '\"\\\n\r\t'):
        raise ValueError(f"expected an absolute POSIX path, got {value!r}")
    return value


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy(item) for item in value]
    return value


def _legacy_catalog(raw: Mapping[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    catalog: dict[str, dict[str, dict[str, Any]]] = {
        "mos": {}, "capacitors": {}, "resistors": {}, "bjts": {}, "diodes": {}, "inductors": {}
    }
    devices = raw.get("cdf", {}).get("devices", {})
    families = {"mos": "mos", "capacitor": "capacitors", "resistor": "resistors",
                "pnp": "bjts", "bjt": "bjts", "diode": "diodes", "inductor": "inductors"}
    for master, item in devices.items():
        if not isinstance(item, Mapping):
            continue
        family = families.get(item.get("family"))
        if family:
            catalog[family][master] = {"master": master, **_copy(dict(item))}
    for role, item in raw.get("device_targets", {}).get("roles", {}).items():
        if not isinstance(item, Mapping) or not item.get("master"):
            continue
        family = {"nmos": "mos", "pmos": "mos", "resistor": "resistors", "mim": "capacitors",
                  "pnp": "bjts"}.get(role)
        if family:
            master = item["master"]
            catalog[family].setdefault(master, {"master": master, "family": role})
    return {key: value for key, value in catalog.items() if value}


def _legacy_supply(raw: Mapping[str, Any]) -> dict[str, dict[str, float]]:
    targets = raw.get("device_targets", {})
    if not targets:
        return {}
    nominal = targets.get("vdd_nominal_v")
    minimum = targets.get("vdd_min_v", nominal)
    maximum = targets.get("vdd_max_v", nominal)
    if nominal is None:
        return {}
    return {str(nominal): {"nominal_v": float(nominal), "min_v": float(minimum), "max_v": float(maximum)}}


def _legacy_cdf(raw: Mapping[str, Any]) -> dict[str, Any]:
    old = raw.get("cdf", {})
    mos = old.get("mos") or old.get("rf_mos") or {}
    width = mos.get("width", "w")
    length = mos.get("length", "l")
    fingers = mos.get("fingers", "fingers")
    multiplier = mos.get("multiplier", "m")
    grid = old.get("grid_unit", "um")
    return {
        **_copy(dict(old)),
        "width_mode": "per_finger",
        "length_unit": "m" if grid == "m" else "um",
        "width_unit": "m" if grid == "m" else "um",
        "fingers_param": fingers,
        "mos_multiplier_param": multiplier,
        "netlist_multiplier_attr": multiplier,
        "netlist_multiplier_name": str(multiplier).upper(),
        "finger_width_param": width,
        "total_width_param": "w_total_m",
    }


def _legacy_spectre(raw: Mapping[str, Any]) -> dict[str, Any]:
    old = raw.get("spectre", {})
    corners = old.get("corners", {})
    model_file = old.get("model_file")
    includes: dict[str, dict[str, Any]] = {}
    nominal = old.get("nominal_model_files")
    if nominal:
        includes["nominal"] = {"includes": _copy(nominal), "logical_corner": "nominal"}
        includes["tt"] = {"includes": _copy(nominal), "logical_corner": "tt"}
    elif model_file:
        for logical, section in corners.items():
            includes[logical] = {"includes": [{"model_file": model_file, "section": section}],
                                 "sections": [section], "logical_corner": logical}
        default = old.get("default_section")
        if default and "tt" not in includes:
            includes["tt"] = {"includes": [{"model_file": model_file, "section": default}],
                               "sections": [default], "logical_corner": "tt"}
    result = {**_copy(dict(old)), "corner_includes": includes}
    result.setdefault("include_style", "multi_file" if nominal else "single_file")
    return result


def _legacy_pin(raw: Mapping[str, Any]) -> dict[str, Any]:
    layers = _copy(raw.get("pin_layers", {}))
    return {"kind": "pin_purpose", "pin_purpose": next(iter(layers), "M1/pin"), "layers": layers}


def _legacy_calibre(raw: Mapping[str, Any]) -> dict[str, Any]:
    pv = raw.get("pv", {})
    drc, lvs, pex = pv.get("drc", {}), pv.get("lvs", {}), pv.get("pex", {})
    rules = None
    for corner in raw.get("spectre", {}).get("rc_corners", {}).values():
        for stack in corner.values():
            rules = stack.get("xrc_rules") or rules
            if rules:
                break
        if rules:
            break
    engine = "qrc" if rules is None and any("qrc_tech_file" in stack for corner in raw.get("spectre", {}).get("rc_corners", {}).values() for stack in corner.values()) else "calibre_xrc"
    return {"drc_deck": drc.get("deck", ""), "lvs_deck": lvs.get("deck", ""),
            "pex_engine": engine,
            "xrc_rule_layout": {"kind": "single_rules", "rules": rules} if rules else {"kind": "single_rules"},
            "drc_deck_format": "TVF" if drc.get("tvf") else "SVRF",
            "lvs_deck_format": "TVF" if lvs.get("tvf") else "SVRF"}


def normalize_profile(raw: Mapping[str, Any], *, source: str | Path | None = None) -> dict[str, Any]:
    """Return a detached v2-shaped mapping for a v1 or v2 declaration."""
    if not isinstance(raw, Mapping):
        raise TypeError("PDK profile must be a mapping")
    data = _copy(dict(raw))
    is_v2 = data.get("schema_version") == 2 or data.get("profile_version") == 2
    if not is_v2:
        data["schema_version"] = 2
        data["profile_version"] = 2
        data["oa_library"] = data.get("oa_library", data.get("oa_tech_lib"))
        data["oa_library_path"] = data.get("oa_library_path", data.get("oa", {}).get("library_path"))
        data["supply_rails"] = data.get("supply_rails") or _legacy_supply(data)
        data["device_catalog"] = data.get("device_catalog") or _legacy_catalog(data)
        data["cdf"] = _legacy_cdf(data)
        data["spectre"] = _legacy_spectre(data)
        data["pin_strategy"] = _legacy_pin(data)
        data["calibre"] = _legacy_calibre(data)
    else:
        data.setdefault("profile_version", 2)
        data.setdefault("oa_library", data.get("oa_tech_lib"))
        data.setdefault("oa_library_path", data.get("oa", {}).get("library_path"))
        data.setdefault("supply_rails", {})
        data.setdefault("device_catalog", {})
        cdf = data.setdefault("cdf", {})
        old = cdf.get("mos") or cdf.get("rf_mos") or {}
        cdf.setdefault("length_unit", "m" if cdf.get("grid_unit") == "m" else "um")
        cdf.setdefault("width_unit", cdf["length_unit"])
        cdf.setdefault("width_mode", "per_finger")
        cdf.setdefault("fingers_param", old.get("fingers", "fingers"))
        cdf.setdefault("mos_multiplier_param", old.get("multiplier", "m"))
        cdf.setdefault("netlist_multiplier_attr", cdf.get("mos_multiplier_param", "m"))
        cdf.setdefault("netlist_multiplier_name", str(cdf["netlist_multiplier_attr"]).upper())
        data.setdefault("spectre", {}).setdefault("corner_includes", {})
        data.setdefault("pin_strategy", _legacy_pin(data))
        data.setdefault("calibre", _legacy_calibre(data))
    return data


def _parameter_alias(params: Mapping[str, Any], names: tuple[str, ...], *, default: Any,
                     name: str) -> Any:
    """Read one parameter through case-insensitive netlist/CDF aliases."""
    found: list[tuple[str, Any]] = []
    for key, value in params.items():
        if any(str(key).casefold() == str(name).casefold() for name in names):
            found.append((str(key), value))
    if not found:
        return default
    first = found[0][1]
    if any(value != first for _, value in found[1:]):
        keys = ", ".join(key for key, _ in found)
        raise ValueError(f"conflicting {name} aliases: {keys}")
    return first


@dataclass(frozen=True)
class PdkProfileV2(Mapping[str, Any]):
    """Normalized PDK declaration with convenience conversions."""

    data: Mapping[str, Any]
    source: Path | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, source: str | Path | None = None) -> "PdkProfileV2":
        normalized = normalize_profile(raw, source=source)
        return cls(normalized, Path(source).resolve() if source else None)

    @classmethod
    def load(cls, pdk: str | Path, *, config_dir: str | Path | None = None,
             root: str | Path | None = None) -> "PdkProfileV2":
        return load_pdk_profile(pdk, config_dir=config_dir, root=root)

    @classmethod
    def from_file(cls, path: str | Path) -> "PdkProfileV2":
        return load_pdk_profile(path)

    @property
    def pdk_id(self) -> str:
        return str(self.data["pdk_id"])

    @property
    def schema_version(self) -> int:
        return int(self.data.get("schema_version", 2))

    @property
    def oa_library(self) -> str:
        return str(self.data.get("oa_library") or self.data.get("oa_tech_lib"))

    @property
    def oa_library_path(self) -> str:
        return str(self.data.get("oa_library_path") or self.data.get("oa", {}).get("library_path", ""))

    @property
    def cds_lib_requires_explicit_define(self) -> bool:
        return bool(self.data.get("cds_lib_requires_explicit_define", False))

    @property
    def cds_lib_extra_defines(self) -> tuple[str, ...]:
        return tuple(self.data.get("cds_lib_extra_defines", ()))

    @property
    def supply_rails(self) -> Mapping[str, Mapping[str, float]]:
        return self.data.get("supply_rails", {})

    @property
    def devices(self) -> Mapping[str, Mapping[str, Mapping[str, Any]]]:
        return self.data.get("device_catalog", {})

    @property
    def device_catalog(self) -> Mapping[str, Mapping[str, Mapping[str, Any]]]:
        return self.devices

    @property
    def cdf(self) -> Mapping[str, Any]:
        return self.data.get("cdf", {})

    @property
    def spectre(self) -> Mapping[str, Any]:
        return self.data.get("spectre", {})

    @property
    def pin_strategy(self) -> Mapping[str, Any]:
        return self.data.get("pin_strategy", {})

    @property
    def calibre(self) -> Mapping[str, Any]:
        return self.data.get("calibre", {})

    @property
    def corner_includes(self) -> Mapping[str, Any]:
        return self.spectre.get("corner_includes", {})

    @property
    def monte_carlo_sections(self) -> tuple[str, ...]:
        """Return the declared, validated Spectre MC model sections.

        Some PDKs split MOS, resistor, and MOM statistical models into separate
        sections, while others expose a single composite MC section.  The
        fallback is intentionally constrained to sections present in the
        profile, which prevents a typo from becoming a runnable-looking deck.
        """
        return monte_carlo_sections(self)

    @property
    def monte_carlo_includes(self) -> tuple[dict[str, str], ...]:
        """Return model-file/section pairs used by a Spectre MC deck."""
        return tuple({"model_file": str(item["model_file"]), "section": str(item["section"])}
                     for item in _monte_carlo_spec(self).get("includes", ()))

    @property
    def netlist_multiplier_attr(self) -> str:
        return str(self.cdf.get("netlist_multiplier_attr", "m"))

    @property
    def model_files(self) -> tuple[dict[str, str], ...]:
        """Return the declared default Spectre model closure.

        A profile may use one model file/section or a composite closure.  The
        latter is important for RF PDKs whose resistor, MOM, BJT, diode and
        varactor sections live beside the MOS section in one library file.
        Keeping this as profile data lets Maestro and offline callers consume
        the same declaration without a PDK-name branch.
        """
        spec = _corner_spec(self, "tt")
        return tuple({"model_file": str(item["model_file"]),
                      **({"section": str(item["section"])} if item.get("section") else {})}
                     for item in spec.get("includes", ()))

    @property
    def dspf_conventions(self) -> Mapping[str, Any]:
        """Return optional DSPF naming conventions declared by the profile."""
        return self.data.get("dspf_conventions", self.data.get("dspf", {})) or {}

    @property
    def dspf_instance_prefixes(self) -> tuple[str, ...]:
        values = self.dspf_conventions.get("instance_prefixes", ("*|I",))
        return tuple(str(value) for value in values) if isinstance(values, (list, tuple)) else (str(values),)

    @property
    def dspf_port_prefixes(self) -> tuple[str, ...]:
        values = self.dspf_conventions.get("port_prefixes", ("*|P", "*|S"))
        return tuple(str(value) for value in values) if isinstance(values, (list, tuple)) else (str(values),)

    def render_spectre_model_includes(self, logical_corner: str = "tt", *,
                                      include_ahdl: bool = True,
                                      as_lines: bool = False) -> str | tuple[str, ...]:
        """Render the profile's complete Spectre model include closure."""
        return render_spectre_includes(self, logical_corner,
                                       include_ahdl=include_ahdl, as_lines=as_lines)

    def render_spectre_monte_carlo_includes(self, *, include_ahdl: bool = True,
                                            as_lines: bool = False) -> str | tuple[str, ...]:
        """Render only the profile's valid Spectre Monte Carlo model closure."""
        return render_spectre_includes(self, "mc", include_ahdl=include_ahdl, as_lines=as_lines)

    def device_entry(self, master: str, *, family: str | None = None) -> Mapping[str, Any]:
        """Resolve one OA master against the profile catalog.

        Both a full ``lib/cell`` master and a cell-only name are accepted. A
        missing or ambiguous entry is deliberately reported to callers so a
        parameter cannot disappear during schematic compilation.
        """
        text = str(master).casefold()
        base = text.rsplit("/", 1)[-1]
        matches: list[Mapping[str, Any]] = []
        for entries in self.device_catalog.values():
            for key, entry in entries.items():
                if not isinstance(entry, Mapping):
                    continue
                entry_master = str(entry.get("master", key)).casefold()
                if entry_master == text or entry_master.rsplit("/", 1)[-1] == base:
                    if family is None or str(entry.get("family", "")).casefold() == family.casefold():
                        matches.append(entry)
        devices = self.cdf.get("devices", {})
        for key, entry in devices.items():
            if not isinstance(entry, Mapping):
                continue
            if str(key).casefold() == text or str(key).casefold().rsplit("/", 1)[-1] == base:
                if family is None or str(entry.get("family", "")).casefold() == family.casefold():
                    matches.append({"master": key, **dict(entry)})
        unique = []
        seen = set()
        for entry in matches:
            marker = (str(entry.get("master", "")).casefold(), str(entry.get("family", "")).casefold())
            if marker not in seen:
                unique.append(entry)
                seen.add(marker)
        if not unique:
            raise ValueError(f"No PDK device mapping for {master}")
        if len(unique) > 1 and "/" not in text:
            raise ValueError(f"Ambiguous PDK device mapping for {master}")
        return unique[0]

    def master_for(self, family: str, *, role: str | None = None) -> str:
        """Return the declared master for a logical device family."""
        role = role or family
        targets = self.data.get("device_targets", {}).get("roles", {})
        target = targets.get(role)
        if isinstance(target, Mapping) and target.get("master"):
            return str(target["master"])
        for entry in self.device_catalog.get(family, {}).values():
            if isinstance(entry, Mapping) and entry.get("master"):
                return str(entry["master"])
        raise ValueError(f"No master declared for PDK family {family}")

    def terminal_mapping(self, master: str, *, family: str | None = None) -> Mapping[str, str]:
        """Return terminal aliases for a master when the profile declares them."""
        entry = self.device_entry(master, family=family)
        mapping = entry.get("terminals", entry.get("terminal_mapping", {}))
        if mapping is None:
            return {}
        if not isinstance(mapping, Mapping):
            raise ValueError(f"Invalid terminal mapping for {master}")
        return {str(key): str(value) for key, value in mapping.items()}

    def parameter_mapping(self, master: str, *, family: str | None = None) -> Mapping[str, tuple[str, ...]]:
        """Return the exact CDF aliases accepted by one master."""
        entry = self.device_entry(master, family=family)
        parameters = entry.get("parameters", {})
        if parameters is None:
            return {}
        if not isinstance(parameters, Mapping):
            raise ValueError(f"Invalid CDF parameter mapping for {master}")
        result = {}
        for key, aliases in parameters.items():
            if isinstance(aliases, (list, tuple, set)):
                result[str(key)] = tuple(str(alias) for alias in aliases)
            else:
                result[str(key)] = (str(aliases),)
        return result

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def __iter__(self):
        return iter(self.data)

    def __len__(self) -> int:
        return len(self.data)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def cdf_mapping(self, family: str = "mos") -> dict[str, str]:
        cdf = self.cdf
        old = cdf.get(family) or cdf.get("mos") or {}
        return {"width": cdf.get("finger_width_param", old.get("width", "w")),
                "total_width": cdf.get("total_width_param", "w_total_m"),
                "length": old.get("length", "l"),
                "fingers": cdf.get("fingers_param", old.get("fingers", "fingers")),
                "multiplier": cdf.get("mos_multiplier_param", old.get("multiplier", "m")),
                "netlist_multiplier_attr": cdf.get("netlist_multiplier_attr", "m")}

    def cdf_to_netlist(self, params: Mapping[str, Any], *, family: str = "mos") -> dict[str, Any]:
        """Convert CDF-style dimensions to canonical Spectre/CDL fields."""
        if not isinstance(params, Mapping):
            raise TypeError("params must be a mapping")
        cdf = self.cdf_mapping(family)
        width_unit, length_unit = self.cdf.get("width_unit", "um"), self.cdf.get("length_unit", "um")
        mode = self.cdf.get("width_mode", "per_finger")
        fingers_value = params.get(cdf["fingers"], params.get("fingers", params.get("nf", 1)))
        fingers = int(fingers_value)
        if fingers < 1 or fingers != fingers_value:
            raise ValueError("fingers must be a positive integer")
        width_key = cdf["width"]
        total_key = cdf["total_width"]
        if mode == "total":
            total_value = params.get(total_key, params.get("w_total_m", params.get("w", params.get(width_key))))
            if total_value is None:
                raise ValueError("total width is missing")
            total_m = _to_m(total_value, width_unit)
            finger_m = total_m / fingers
        else:
            finger_value = params.get(width_key, params.get("finger_width", params.get("w", params.get("w_total_m"))))
            if finger_value is None:
                raise ValueError("finger width is missing")
            finger_m = _to_m(finger_value, width_unit)
            total_m = finger_m * fingers
        length_key = cdf["length"]
        length_value = params.get(length_key, params.get("length", params.get("l")))
        if length_value is None:
            raise ValueError("length is missing")
        length_m = _to_m(length_value, length_unit)
        mult_key = cdf["multiplier"]
        multiplier = _parameter_alias(params, (
            mult_key, "multiplier", "mult", cdf["netlist_multiplier_attr"],
            str(cdf["netlist_multiplier_attr"]).upper(), "mr", "MR", "multi", "m",
        ), default=1, name="multiplier")
        multiplier = _number(multiplier, name="multiplier")
        if multiplier < 1:
            raise ValueError("multiplier must be positive")
        attr = cdf["netlist_multiplier_attr"]
        result = {"w": total_m, "w_total_m": total_m, "wf": finger_m, "finger_width_m": finger_m,
                  "l": length_m, "length_m": length_m, "nf": fingers, "fingers": fingers,
                  "multi": multiplier, "m": multiplier, attr: multiplier}
        return result

    def netlist_to_cdf(self, params: Mapping[str, Any], *, family: str = "mos") -> dict[str, Any]:
        canonical = self.cdf_to_netlist(params, family=family) if "w" not in params and "wf" not in params else dict(params)
        cdf = self.cdf_mapping(family)
        width_unit, length_unit = self.cdf.get("width_unit", "um"), self.cdf.get("length_unit", "um")
        fingers = int(canonical.get("nf", canonical.get("fingers", 1)))
        total_m = _to_m(canonical.get("w_total_m", canonical.get("w")), "m")
        finger_m = _to_m(canonical.get("wf", canonical.get("finger_width_m", total_m / fingers)), "m")
        out = dict(params)
        if self.cdf.get("width_mode") == "total":
            out[cdf["total_width"]] = _from_m(total_m, width_unit)
        else:
            out[cdf["width"]] = _from_m(finger_m, width_unit)
        out[cdf["length"]] = _from_m(_to_m(canonical.get("l", canonical.get("length_m")), "m"), length_unit)
        out[cdf["fingers"]] = fingers
        out[cdf["multiplier"]] = _parameter_alias(canonical, (
            cdf["netlist_multiplier_attr"], str(cdf["netlist_multiplier_attr"]).upper(),
            "mr", "MR", "multi", "mult", "m", "multiplier",
        ), default=1, name="multiplier")
        return out


# Short public spelling used by execution seams and external harness callers.
PdkProfile = PdkProfileV2


def load_pdk_profile(pdk: str | Path, *, config_dir: str | Path | None = None,
                     root: str | Path | None = None) -> PdkProfileV2:
    """Load one declaration by id or path, with no remote/EDA access."""
    path = Path(pdk)
    if not path.is_file():
        explicit = config_dir if config_dir is not None else os.environ.get("EDASTACK_PDK_CONFIG_DIR")
        if explicit:
            path = Path(explicit).expanduser() / f"{pdk}.json"
        else:
            resolved = _resolve_pdk_file(str(pdk), root=root)
            path = resolved if resolved is not None else (PROFILE_DIR / f"{pdk}.json")
    if not path.is_file():
        raise FileNotFoundError(f"PDK profile not found: {pdk}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if "$schema" in raw and "pdk_id" not in raw:
        raise ValueError("a schema document is not a PDK profile")
    return PdkProfileV2.from_dict(raw, source=path)


def load_pdk_profiles(*, config_dir: str | Path | None = None,
                      root: str | Path | None = None) -> dict[str, PdkProfileV2]:
    explicit = config_dir if config_dir is not None else os.environ.get("EDASTACK_PDK_CONFIG_DIR")
    if explicit:
        directories = [Path(explicit).expanduser()]
    else:
        directories = _override_pdk_dirs(root=root, existing_only=True)
    result: dict[str, PdkProfileV2] = {}
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            if path.name.startswith("schema_") or (path.is_symlink() and not path.exists()):
                continue
            raw = json.loads(path.read_text(encoding="utf-8"))
            if "$schema" in raw and "pdk_id" not in raw:
                continue
            profile = PdkProfileV2.from_dict(raw, source=path)
            if profile.pdk_id not in result:
                result[profile.pdk_id] = profile
    return result


load_profile = load_pdk_profile


def _profile_sections(profile: PdkProfileV2 | Mapping[str, Any]) -> tuple[str, ...]:
    profile = profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)
    return tuple(str(item) for item in profile.spectre.get("sections", ()) if str(item).strip())


def _monte_carlo_spec(profile: PdkProfileV2 | Mapping[str, Any]) -> Mapping[str, Any]:
    """Resolve a profile's valid MC include closure without host probing."""
    profile = profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)
    spectre = profile.spectre
    explicit = spectre.get("monte_carlo") or spectre.get("mc") or spectre.get("monte_carlo_includes")
    model_file = spectre.get("model_file")
    sections = _profile_sections(profile)

    if isinstance(explicit, Mapping):
        includes = explicit.get("includes")
        if isinstance(includes, Sequence) and not isinstance(includes, (str, bytes, bytearray)):
            rows = []
            for item in includes:
                if isinstance(item, Mapping):
                    path = item.get("model_file", model_file)
                    section = item.get("section")
                    if path and section:
                        rows.append({"model_file": str(path), "section": str(section)})
            if rows:
                selected = tuple(item["section"] for item in rows)
                available = set(sections)
                missing = [item for item in selected if available and item not in available]
                if missing:
                    raise ValueError(f"Monte Carlo sections not declared for {profile.pdk_id}: {', '.join(missing)}")
                return {"includes": rows, "sections": list(selected), "logical_corner": "mc"}
        raw_sections = explicit.get("sections", explicit.get("section"))
        if isinstance(raw_sections, str):
            raw_sections = (raw_sections,)
        if isinstance(raw_sections, Sequence):
            selected = tuple(str(item).strip() for item in raw_sections if str(item).strip())
            if selected:
                if sections:
                    missing = [item for item in selected if item not in set(sections)]
                    if missing:
                        raise ValueError(f"Monte Carlo sections not declared for {profile.pdk_id}: {', '.join(missing)}")
                if not model_file:
                    raise ValueError(f"Monte Carlo model file missing for {profile.pdk_id}")
                return {"includes": [{"model_file": str(model_file), "section": item} for item in selected],
                        "sections": list(selected), "logical_corner": "mc"}

    # A v2 profile may already carry a complete ``mc`` corner closure.
    corners = spectre.get("corner_includes", {})
    for key in ("mc", "monte_carlo", "montecarlo"):
        value = corners.get(key) if isinstance(corners, Mapping) else None
        if isinstance(value, Mapping) and value.get("includes"):
            return value

    selected = tuple(item for item in sections if item.casefold() in {"mc", "mc_lib", "mos_mc", "res_mc", "mom_mc"})
    if not selected:
        raise ValueError(f"No valid Monte Carlo section declared for {profile.pdk_id}")
    if not model_file:
        raise ValueError(f"Monte Carlo model file missing for {profile.pdk_id}")
    return {"includes": [{"model_file": str(model_file), "section": item} for item in selected],
            "sections": list(selected), "logical_corner": "mc"}


def monte_carlo_sections(profile: PdkProfileV2 | Mapping[str, Any] | str | Path) -> tuple[str, ...]:
    """Return exact MC section names for a profile or profile id/path."""
    if isinstance(profile, (str, Path)):
        profile = load_pdk_profile(profile)
    return tuple(str(item) for item in _monte_carlo_spec(profile).get("sections", ()))


def spectre_corner_sections(profile: PdkProfileV2 | Mapping[str, Any] | str | Path,
                            logical_corner: str = "tt") -> tuple[str, ...]:
    """Return the exact section names rendered for one logical corner."""
    if isinstance(profile, (str, Path)):
        profile = load_pdk_profile(profile)
    profile = profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)
    spec = _corner_spec(profile, logical_corner)
    return tuple(str(item["section"]) for item in spec.get("includes", ()) if item.get("section"))


def _corner_spec(profile: PdkProfileV2 | Mapping[str, Any], logical_corner: str) -> Mapping[str, Any]:
    profile = profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)
    if str(logical_corner).strip().casefold() in {"mc", "monte_carlo", "montecarlo"}:
        return _monte_carlo_spec(profile)
    corners = profile.spectre.get("corner_includes", {})
    key = logical_corner if logical_corner in corners else logical_corner.lower()
    if key not in corners:
        aliases = profile.spectre.get("corners", {})
        section = aliases.get(logical_corner, aliases.get(logical_corner.lower(), logical_corner))
        model_file = profile.spectre.get("model_file")
        if model_file:
            return {"includes": [{"model_file": model_file, "section": section}]}
        raise ValueError(f"No Spectre corner {logical_corner!r} for {profile.pdk_id}")
    return corners[key]


def render_spectre_includes(profile: PdkProfileV2 | Mapping[str, Any], logical_corner: str = "tt", *,
                            include_ahdl: bool = True, as_lines: bool = False) -> str | tuple[str, ...]:
    """Render a deterministic Spectre include closure for a logical corner."""
    profile = profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)
    spec = _corner_spec(profile, logical_corner)
    lines: list[str] = []
    declared_sections = {str(item) for item in profile.spectre.get("sections", ())}
    for item in spec.get("includes", ()):
        path = _path(item["model_file"])
        section = item.get("section")
        if section and declared_sections and str(section) not in declared_sections:
            raise ValueError(f"Spectre section {section!r} is not declared for {profile.pdk_id}")
        lines.append(f'include "{path}"' + (f" section={section}" if section else ""))
    if include_ahdl:
        ahdl = [*profile.spectre.get("ahdl_includes", ()), *spec.get("ahdl_includes", ())]
        for path in dict.fromkeys(ahdl):
            lines.append(f'ahdl_include "{_path(path)}"')
        # Keep the legacy composite-profile marker readable for callers that
        # display include provenance.  This is a comment, so a missing vendor
        # AHDL file can never become an active Spectre include by implication.
        if profile.spectre.get("include_style") == "composite_parallel" and not ahdl:
            lines.append("// ahdl_include omitted: no available optional model")
    rendered = tuple(lines)
    return rendered if as_lines else "\n".join(rendered) + ("\n" if rendered else "")


def render_spectre_model_includes(profile: PdkProfileV2 | Mapping[str, Any], logical_corner: str = "tt", *,
                                  include_ahdl: bool = True, as_lines: bool = False) -> str | tuple[str, ...]:
    """Compatibility spelling used by Maestro and profile consumers."""
    return render_spectre_includes(profile, logical_corner,
                                   include_ahdl=include_ahdl, as_lines=as_lines)


def render_spectre_monte_carlo_includes(profile: PdkProfileV2 | Mapping[str, Any] | str | Path, *,
                                        include_ahdl: bool = True,
                                        as_lines: bool = False) -> str | tuple[str, ...]:
    """Render a valid Spectre MC include closure for a profile."""
    if isinstance(profile, (str, Path)):
        profile = load_pdk_profile(profile)
    return render_spectre_includes(profile, "mc", include_ahdl=include_ahdl, as_lines=as_lines)


def render_cds_lib_bootstrap(profile: PdkProfileV2 | Mapping[str, Any], *,
                             include_path: str | Path | None = None) -> str:
    """Render the minimal read-only ``cds.lib`` additions for a profile."""
    profile = profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)
    lines: list[str] = []
    if include_path is not None:
        lines.append(f'INCLUDE "{_path(str(include_path))}"')
    definitions = profile.cds_lib_extra_defines
    if profile.cds_lib_requires_explicit_define and not definitions:
        definitions = (profile.oa_library,)
    for definition in definitions:
        text = str(definition).strip()
        if text.startswith("DEFINE "):
            lines.append(text)
        else:
            lines.append(f'DEFINE {text} "{profile.oa_library_path}"')
    return "\n".join(lines) + ("\n" if lines else "")


def cdf_to_netlist(profile: PdkProfileV2 | Mapping[str, Any], params: Mapping[str, Any], *, family: str = "mos") -> dict[str, Any]:
    return (profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)).cdf_to_netlist(params, family=family)


def netlist_to_cdf(profile: PdkProfileV2 | Mapping[str, Any], params: Mapping[str, Any], *, family: str = "mos") -> dict[str, Any]:
    return (profile if isinstance(profile, PdkProfileV2) else PdkProfileV2.from_dict(profile)).netlist_to_cdf(params, family=family)


def convert_cdf_parameters(profile: PdkProfileV2 | Mapping[str, Any], params: Mapping[str, Any], *, direction: str = "to_netlist", family: str = "mos") -> dict[str, Any]:
    if direction in {"to_netlist", "netlist"}:
        return cdf_to_netlist(profile, params, family=family)
    if direction in {"to_cdf", "cdf"}:
        return netlist_to_cdf(profile, params, family=family)
    raise ValueError("direction must be to_netlist or to_cdf")


_TRAP_META_KEYS = {
    "name", "id", "device", "master", "family", "type", "device_type", "model", "kind",
    "row", "col", "orient",
    "nodes", "connections", "nets", "pins", "bulk", "body", "source", "drain", "gate", "b", "s", "d", "g",
    "parameters", "params", "allow_body_bias",
}


def _trap_rows(devices: Any) -> list[tuple[str, dict[str, Any]]]:
    if isinstance(devices, Mapping):
        if "devices" in devices:
            return _trap_rows(devices["devices"])
        if any(key in devices for key in ("master", "family", "type", "params", "parameters", "nodes")):
            return [(str(devices.get("name", devices.get("id", "device"))), dict(devices))]
        return [(str(name), dict(values)) for name, values in devices.items() if isinstance(values, Mapping)]
    if isinstance(devices, (list, tuple)):
        rows = []
        for index, values in enumerate(devices):
            if not isinstance(values, Mapping):
                raise TypeError("devices must contain mappings")
            rows.append((str(values.get("name", values.get("id", f"M{index + 1}"))), dict(values)))
        return rows
    raise TypeError("devices must be a mapping or sequence of mappings")


def _trap_value(values: Mapping[str, Any], *names: str) -> tuple[str | None, Any]:
    for key, value in values.items():
        if str(key).casefold() in {name.casefold() for name in names}:
            return str(key), value
    return None, None


def _trap_dimension(params: Mapping[str, Any], names: tuple[str, ...], unit: str) -> tuple[str | None, float | None]:
    key, value = _trap_value(params, *names)
    if key is None:
        return None, None
    if isinstance(value, Mapping):
        unit = str(value.get("unit", unit))
        value = value.get("value")
    elif key in {"L", "W"} or key.casefold().endswith("_m"):
        unit = "m"
    try:
        if isinstance(value, str):
            match = re.fullmatch(r"\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*([fpnumkKMG]?)\s*", value)
            if not match:
                raise ValueError("invalid dimension literal")
            scale = {"": 1.0, "f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6,
                     "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}[match[2]]
            value = float(match[1]) * scale
            unit = "m"
        return key, _to_m(value, _unit(unit))
    except (TypeError, ValueError):
        return key, None


_ANALOGLIB_SOURCE_GUIDANCE = (
    'For AC/STB small-signal stimulus use analogLib/vdc (params: vdc, acm="1", acp) '
    'or analogLib/vsin (params: vdc, acm="1", va/ampl, freq); '
    'for transient pulses use analogLib/vpulse (params: v1, v2, td, tr, tf, pw, per); '
    'for stb loop stability break use analogLib/iprobe in series in the feedback loop (no CDF params).'
)

ANALOGLIB_CDF_SPECS: dict[str, dict[str, Any]] = {
    "vdc": {
        "params": ("vdc", "dc", "voltage", "acm", "acp", "acmag", "acphase", "mag",
                   "pacm", "pacp", "pacmag", "pacphase", "m"),
        "recommended": 'analogLib/vdc (params: vdc, acm="1", acp)',
    },
    "vsin": {
        "params": ("vdc", "dc", "acm", "acp", "acmag", "acphase", "va", "ampl", "amp", "amplitude",
                   "freq", "frequency", "vo", "offset", "sinedc", "phase", "td", "delay", "damp",
                   "pacm", "pacp", "pacmag", "pacphase", "m"),
        "recommended": 'analogLib/vsin (params: vdc, acm="1", va/ampl, freq, vo)',
    },
    "vpulse": {
        "params": ("v1", "v2", "val0", "val1", "vlow", "vhigh", "td", "delay", "tr", "rise", "trise",
                   "tf", "fall", "tfall", "pw", "width", "pulse_width", "per", "period",
                   "vdc", "dc", "acm", "acp", "acmag", "acphase", "m"),
        "recommended": "analogLib/vpulse (params: v1, v2, td, tr, tf, pw, per)",
    },
    "idc": {
        "params": ("idc", "dc", "current", "acm", "acp", "acmag", "acphase",
                   "pacm", "pacp", "pacmag", "pacphase", "m"),
        "recommended": "analogLib/idc (params: idc, acm)",
    },
    "isin": {
        "params": ("idc", "dc", "acm", "acp", "acmag", "acphase", "ia", "ampl", "amp", "amplitude",
                   "freq", "frequency", "io", "offset", "sinedc", "phase", "td", "delay", "damp", "m"),
        "recommended": "analogLib/isin (params: idc, acm, ia/ampl, freq, io)",
    },
    "ipulse": {
        "params": ("i1", "i2", "v1", "v2", "val0", "val1", "vlow", "vhigh", "td", "delay",
                   "tr", "rise", "trise", "tf", "fall", "tfall", "pw", "width", "pulse_width",
                   "per", "period", "idc", "dc", "acm", "acp", "m"),
        "recommended": "analogLib/ipulse (params: i1, i2, td, tr, tf, pw, per)",
    },
    "iprobe": {
        "params": (),
        "recommended": "analogLib/iprobe (no CDF params; place in series in feedback loop and pass probe=\"<inst>\" to stb)",
    },
    "vsource": {
        "params": ("type", "srcType", "dc", "vdc", "mag", "acm", "acmag", "phase", "acp", "acphase",
                   "ampl", "va", "freq", "vo", "offset", "sinedc", "val0", "val1", "v1", "v2",
                   "delay", "td", "rise", "tr", "fall", "tf", "width", "pw", "period", "per",
                   "pacmag", "pacphase", "m"),
        "recommended": "analogLib/vsource (params: type, dc, mag, ampl, freq, ...)",
    },
    "isource": {
        "params": ("type", "srcType", "dc", "idc", "mag", "acm", "acmag", "phase", "acp", "acphase",
                   "ampl", "ia", "freq", "io", "offset", "sinedc", "val0", "val1", "i1", "i2",
                   "delay", "td", "rise", "tr", "fall", "tf", "width", "pw", "period", "per",
                   "pacmag", "pacphase", "m"),
        "recommended": "analogLib/isource (params: type, dc, mag, ampl, freq, ...)",
    },
    "cap": {"params": ("c", "ic", "m"), "recommended": "analogLib/cap (params: c, ic, m)"},
    "res": {"params": ("r", "m"), "recommended": "analogLib/res (params: r, m)"},
    "ind": {"params": ("l", "ic", "m"), "recommended": "analogLib/ind (params: l, ic, m)"},
    "vcvs": {"params": ("egain", "gain", "min", "max", "m"), "recommended": "analogLib/vcvs (params: egain/gain, min, max, m)"},
    "vccs": {"params": ("ggain", "gm", "gain", "min", "max", "m"), "recommended": "analogLib/vccs (params: ggain/gm/gain, min, max, m)"},
    "cccs": {"params": ("fgain", "gain", "vref", "probe", "min", "max", "m"), "recommended": "analogLib/cccs (params: fgain/gain, vref, probe, min, max, m)"},
    "ccvs": {"params": ("hgain", "rm", "gain", "vref", "probe", "min", "max", "m"), "recommended": "analogLib/ccvs (params: hgain/rm/gain, vref, probe, min, max, m)"},
    "ideal_balun": {"params": (), "recommended": "analogLib/ideal_balun (no CDF params)"},
    "gnd": {"params": (), "recommended": "analogLib/gnd (no CDF params)"},
    "vdd": {"params": (), "recommended": "analogLib/vdd (no CDF params)"},
    "vss": {"params": (), "recommended": "analogLib/vss (no CDF params)"},
    "vac": {
        "unsupported": True,
        "params": ("dc", "vdc", "mag", "acmag", "acm", "phase", "acphase", "acp"),
        "recommended": 'analogLib/vdc (params: vdc, acm="1") or analogLib/vsin (params: vdc, acm="1", va/ampl, freq)',
        "hint": (
            "analogLib/vac has no symbol view in Cadence analogLib. "
            + _ANALOGLIB_SOURCE_GUIDANCE
        ),
    },
}

_ANALOGLIB_PARAM_MISTAKES: dict[tuple[str, str], str] = {
    ("vsin", "voltage"): "Use 'vdc' (or 'dc') for DC offset, 'va'/'ampl' for sine amplitude, and 'acm' for AC magnitude.",
    ("vpulse", "voltage"): "Use 'v1'/'v2' for pulse levels and 'vdc' (or 'dc') for DC voltage.",
    ("vsource", "voltage"): "Use 'dc' (or 'vdc') for DC voltage and 'mag'/'acm' for AC magnitude.",
    ("isin", "current"): "Use 'idc' (or 'dc') for DC offset and 'ia'/'ampl' for sine amplitude.",
    ("ipulse", "current"): "Use 'i1'/'i2' for pulse levels and 'idc' (or 'dc') for DC current.",
    ("isource", "current"): "Use 'dc' (or 'idc') for DC current and 'mag'/'acm' for AC magnitude.",
    ("cap", "capacitance"): "Use 'c' for capacitance (e.g., c=\"1p\").",
    ("res", "resistance"): "Use 'r' for resistance (e.g., r=\"10k\").",
    ("ind", "inductance"): "Use 'l' for inductance (e.g., l=\"1n\").",
}


def analoglib_master_hint(master: str) -> str | None:
    """Return actionable replacement/usage guidance for missing or problematic analogLib masters."""
    parts = [part.strip() for part in str(master or "").split("/") if part.strip()]
    if len(parts) < 2 or parts[0].casefold() != "analoglib":
        return None
    cell = parts[1].casefold()
    spec = ANALOGLIB_CDF_SPECS.get(cell)
    if spec and spec.get("hint"):
        return str(spec["hint"])
    if cell in {"vac", "iac", "ac", "v_ac", "stb", "stb_probe", "probe", "loop_probe"}:
        return (
            f"analogLib/{parts[1]} is not a standard Cadence analogLib symbol. "
            + _ANALOGLIB_SOURCE_GUIDANCE
        )
    if spec:
        return f"Recommended {spec['recommended']}. {_ANALOGLIB_SOURCE_GUIDANCE}"
    return (
        f"analogLib/{parts[1]} symbol was not found. "
        + _ANALOGLIB_SOURCE_GUIDANCE
    )


def valid_cdf_parameters_for_master(master: str, profile: PdkProfileV2 | None = None) -> list[str]:
    """Return sorted known CDF parameter names for an analogLib or PDK master."""
    parts = [part.strip() for part in str(master or "").split("/") if part.strip()]
    if len(parts) >= 2 and parts[0].casefold() == "analoglib":
        spec = ANALOGLIB_CDF_SPECS.get(parts[1].casefold())
        if spec is not None:
            return list(spec.get("params", ()))
        return []
    profiles = [profile] if profile is not None else list(load_pdk_profiles().values())
    for candidate in profiles:
        if candidate is None:
            continue
        try:
            entry = candidate.device_entry(master)
        except ValueError:
            continue
        names: list[str] = []
        family = str(entry.get("family", "")).casefold()
        if family in {"mos", "nmos", "pmos"}:
            cdf = candidate.cdf_mapping("mos")
            names.extend([cdf["width"], cdf["length"], cdf["fingers"], cdf["multiplier"],
                          cdf["netlist_multiplier_attr"], "w", "wf", "l", "fingers", "nf", "m"])
        elif family == "capacitor":
            names.extend(["entryMode", "capacitor"])
        for canonical, aliases in candidate.parameter_mapping(master).items():
            names.append(canonical)
            names.extend(aliases)
        return sorted(dict.fromkeys(str(item) for item in names if item))
    return []


def cdf_parameter_hint(master: str, parameter: str, profile: PdkProfileV2 | None = None) -> str:
    """Build an actionable hint when a CDF parameter is unrecognized or non-editable."""
    parts = [part.strip() for part in str(master or "").split("/") if part.strip()]
    valid = valid_cdf_parameters_for_master(master, profile=profile)
    if len(parts) >= 2 and parts[0].casefold() == "analoglib":
        cell = parts[1].casefold()
        spec = ANALOGLIB_CDF_SPECS.get(cell)
        if spec and spec.get("unsupported"):
            return str(spec["hint"])
        valid_text = ", ".join(valid) if valid else "none (this symbol takes no CDF parameters)"
        specific = _ANALOGLIB_PARAM_MISTAKES.get((cell, str(parameter).casefold()), "")
        specific_part = f" {specific}" if specific else ""
        rec = f" Use {spec['recommended']}." if spec else ""
        return (
            f"Unrecognized CDF parameter {parameter!r} on {master}.{specific_part} "
            f"Valid CDF parameters for {master}: {valid_text}.{rec} {_ANALOGLIB_SOURCE_GUIDANCE}"
        )
    if valid:
        return (
            f"Unrecognized or non-editable CDF parameter {parameter!r} on {master}. "
            f"Valid PDK CDF parameters for {master}: {', '.join(valid)}."
        )
    return (
        f"Unrecognized or non-editable CDF parameter {parameter!r} on {master}. "
        "Verify the cell's native CDF parameter names with virtuoso_query(query='inspect_cell')."
    )


def _check_silent_traps_impl(devices: Any, pdk_profile: PdkProfileV2 | Mapping[str, Any] | str | Path) -> dict[str, Any]:
    """Check the three small, deterministic traps a simulator may accept silently."""
    profile = pdk_profile if isinstance(pdk_profile, PdkProfileV2) else (
        load_pdk_profile(pdk_profile) if isinstance(pdk_profile, (str, Path)) else PdkProfileV2.from_dict(pdk_profile)
    )
    raw = profile.data
    roles = raw.get("device_targets", {}).get("roles", {})
    catalog = profile.device_catalog
    catalog_entries = [item for family in catalog.values() for item in family.values() if isinstance(item, Mapping)]
    catalog_entries.extend(
        {"master": master, **dict(item)} for master, item in raw.get("cdf", {}).get("devices", {}).items()
        if isinstance(item, Mapping)
    )
    warnings: list[dict[str, Any]] = []
    cdf = profile.cdf_mapping()
    accepted = {str(value).casefold() for value in cdf.values()} | {
        "w", "wf", "w_total_m", "l", "length", "length_m", "nf", "fingers", "m", "mr", "multi", "multiplier",
    }
    for name, row in _trap_rows(devices):
        nested = row.get("params", row.get("parameters"))
        params = dict(nested) if isinstance(nested, Mapping) else {
            key: value for key, value in row.items() if str(key).casefold() not in _TRAP_META_KEYS
        }
        identity = " ".join(str(row.get(key, "")) for key in ("master", "family", "type", "device_type", "model")).casefold()
        master_raw = str(row.get("master", ""))
        master_text = master_raw.casefold()
        master_parts = [part for part in master_text.split("/") if part]
        master_lib = master_parts[0] if len(master_parts) >= 2 else ""
        master_base = master_parts[1] if len(master_parts) >= 2 else (master_parts[0] if master_parts else "")
        model_text = str(row.get("model", "")).casefold()
        matches = [item for item in catalog_entries
                   if (str(item.get("master", "")).casefold() == master_text and master_text)
                   or (str(item.get("master", "")).casefold().rsplit("/", 1)[-1] == master_base and master_text)
                   or (model_text and str(item.get("name", "")).casefold() == model_text)]
        entry = next((item for item in matches if item.get("parameters")), matches[0] if matches else {})
        is_analoglib = master_lib == "analoglib"
        analoglib_spec = ANALOGLIB_CDF_SPECS.get(master_base) if is_analoglib else None
        if analoglib_spec is not None:
            device_accepted = {str(key).casefold() for key in analoglib_spec.get("params", ())}
            if analoglib_spec.get("unsupported"):
                warnings.append({
                    "code": "unsupported_analoglib_master",
                    "device": name,
                    "master": master_raw,
                    "severity": "warning",
                    "hint": analoglib_spec["hint"],
                })
        else:
            device_accepted = set(accepted)
        parameter_map = entry.get("parameters", {}) if isinstance(entry, Mapping) else {}
        if isinstance(parameter_map, Mapping):
            for canonical, aliases in parameter_map.items():
                device_accepted.add(str(canonical).casefold())
                if isinstance(aliases, (list, tuple, set)):
                    device_accepted.update(str(alias).casefold() for alias in aliases)
                else:
                    device_accepted.add(str(aliases).casefold())
        family = str(row.get("family", row.get("type", entry.get("family", "")))).casefold()
        if family == "capacitor":
            device_accepted.update({"entrymode", "capacitor"})
        if is_analoglib and analoglib_spec is None and (family == "source" or master_base in {
            "vdc", "vac", "vsin", "vpulse", "idc", "isin", "ipulse", "vsource", "isource",
        }):
            device_accepted.update({
                "dc", "vdc", "idc", "acm", "acp", "acmag", "acphase",
                "pacmag", "pacphase", "va", "ampl", "freq",
            })
        if "pmos" in identity or family == "pmos":
            family = "pmos"
        elif "nmos" in identity or family == "nmos":
            family = "nmos"
        else:
            family = infer_mos_role(master_raw, profile, family=family)
        body_key, body = _trap_value(row.get("nodes", row.get("connections", row.get("nets", row))),
                                     "bulk", "body", "b")
        body_bias = bool(row.get("allow_body_bias", raw.get("allow_body_bias", False)))
        body_text = str(body).strip().lstrip("/").casefold() if body is not None else ""
        inverted = (family == "pmos" and body_text in {"vss", "gnd", "0", "0v"}) or (
            family == "nmos" and body_text in {"vdd", "vcc"})
        if inverted and not body_bias:
            warnings.append({"code": "inverted_bulk_rail", "device": name, "parameter": body_key,
                             "value": body, "severity": "warning"})
        role = roles.get(family, {}) if isinstance(roles, Mapping) else {}
        cdf_unit_l, cdf_unit_w = profile.cdf.get("length_unit", "m"), profile.cdf.get("width_unit", "m")
        l_names = ("l", "L", "length", "length_m", str(cdf.get("length", "")))
        w_names = ("w", "W", "width", "w_total_m", "width_m", str(cdf.get("width", "")),
                   str(cdf.get("total_width", "")))
        l_key, length = _trap_dimension(params, tuple(name for name in l_names if name), cdf_unit_l)
        w_key, width = _trap_dimension(params, tuple(name for name in w_names if name), cdf_unit_w)
        if width is None:
            wf_key, finger = _trap_dimension(params, ("wf", "finger_width_m", "Wfg", "Finger Width",
                                                       str(cdf.get("width", ""))), cdf_unit_w)
            fingers = _trap_value(params, "nf", "fingers", str(cdf.get("fingers", "")))[1] or 1
            if finger is not None:
                try:
                    width = finger * _number(fingers, name="fingers")
                    w_key = wf_key
                except ValueError:
                    width = None
        for key, value, axis in ((l_key, length, "l"), (w_key, width, "w")):
            minimum, maximum = role.get(f"min_{axis}_m"), role.get(f"max_{axis}_m")
            raw_val = params.get(key) if key is not None else None
            if key is not None and value is None:
                if isinstance(raw_val, str) and _DESIGN_VAR_IDENT.fullmatch(raw_val.strip()):
                    continue
                warnings.append({"code": "invalid_dimension", "device": name, "parameter": key, "severity": "error"})
            elif value is not None:
                lo, hi = mos_dimension_bounds(role, axis)
                if value <= 0 or (lo is not None and value < lo) or (hi is not None and value > hi):
                    warnings.append({
                        "code": "dimension_out_of_bounds", "device": name, "parameter": key,
                        "value_m": value, "legal_min_m": minimum, "legal_max_m": hi if hi is not None else maximum,
                        "hint": f"{profile.pdk_id} valid {axis} range is [{minimum:g}, {hi:g}] m"
                        if minimum is not None and hi is not None else f"{profile.pdk_id} {axis} must be positive",
                        "severity": "error",
                    })
        if family in {"nmos", "pmos", "mos"}:
            f_key, f_raw = _trap_value(params, "nf", "fingers", "Fingers", str(cdf.get("fingers", "")))
            if f_key is not None and not (isinstance(f_raw, str) and _DESIGN_VAR_IDENT.fullmatch(f_raw.strip())):
                try:
                    f_num = _number(float(f_raw) if isinstance(f_raw, str) else f_raw, name="fingers")
                except (TypeError, ValueError):
                    warnings.append({"code": "invalid_dimension", "device": name, "parameter": f_key, "severity": "error"})
                else:
                    role_max_f = role.get("max_fingers") if isinstance(role, Mapping) else None
                    max_f = int(role_max_f) if isinstance(role_max_f, (int, float)) and role_max_f > 1 else 128
                    if f_num < 1 or not f_num.is_integer() or f_num > max_f:
                        warnings.append({
                            "code": "dimension_out_of_bounds", "device": name, "parameter": f_key,
                            "value": f_num, "legal_min": 1, "legal_max": max_f,
                            "hint": f"{profile.pdk_id} valid fingers range is [1, {max_f}]",
                            "severity": "error",
                        })
            m_key, m_raw = _trap_value(params, "m", "mr", "simM", "multi", "multiplier", "Multiplier",
                                       str(cdf.get("multiplier", "")), str(cdf.get("netlist_multiplier_attr", "")))
            if m_key is not None and not (isinstance(m_raw, str) and _DESIGN_VAR_IDENT.fullmatch(m_raw.strip())):
                try:
                    m_num = _number(float(m_raw) if isinstance(m_raw, str) else m_raw, name="multiplier")
                except (TypeError, ValueError):
                    warnings.append({"code": "invalid_dimension", "device": name, "parameter": m_key, "severity": "error"})
                else:
                    if m_num <= 0 or m_num > 10000:
                        warnings.append({
                            "code": "dimension_out_of_bounds", "device": name, "parameter": m_key,
                            "value": m_num, "legal_min": 1, "legal_max": 10000,
                            "hint": f"{profile.pdk_id} valid multiplier range is [1, 10000]",
                            "severity": "error",
                        })
        valid_keys = valid_cdf_parameters_for_master(master_raw, profile=profile) if master_raw else sorted(device_accepted)
        for key in params:
            if str(key).casefold() not in device_accepted:
                hint = (cdf_parameter_hint(master_raw, str(key), profile=profile) if master_raw
                        else f"Unrecognized CDF parameter {str(key)!r} on {name}. Valid CDF parameters: {', '.join(valid_keys)}.")
                warnings.append({
                    "code": "unmapped_parameter",
                    "device": name,
                    "parameter": str(key),
                    "valid_parameters": valid_keys,
                    "hint": hint,
                    "severity": "error",
                })
            if not is_analoglib and profile.netlist_multiplier_attr.casefold() == "mr" and str(key).casefold() == "m":
                warnings.append({
                    "code": "multiplier_alias",
                    "device": name,
                    "parameter": str(key),
                    "expected": "mr",
                    "hint": f"{profile.pdk_id} uses 'mr' (or '{profile.cdf_mapping().get('multiplier', 'Multiplier')}') instead of 'm' for multiplicity.",
                    "severity": "error",
                })
    failed = any(item["severity"] == "error" for item in warnings)
    return {"status": "failed" if failed else "warning" if warnings else "passed", "ok": not failed,
            "warnings": warnings, "traps": warnings, "device_count": len(_trap_rows(devices))}


_DESIGN_VAR_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")


def mos_dimension_bounds(role: Mapping[str, Any], axis: str) -> tuple[float | None, float | None]:
    """Return practical OA PCell (lower_m, upper_m) bounds with IEEE-754 float tolerance.

    PDK profile ``max_l_m``/``max_w_m`` often reflect the gm/Id lookup-table sweep window
    (e.g. 500 nm for a 65 nm-class lookup table), whereas real foundry OA PCells support much longer/wider devices.
    """
    minimum = role.get(f"min_{axis}_m") if isinstance(role, Mapping) else None
    maximum = role.get(f"max_{axis}_m") if isinstance(role, Mapping) else None
    lo = float(minimum) * (1.0 - 1e-6) if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) else None
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        floor = 100e-6 if axis == "l" else 1e-3
        hi = max(float(maximum) * 50.0, floor) * (1.0 + 1e-6)
    else:
        hi = None
    return lo, hi


def infer_mos_role(master: str, profile: PdkProfileV2 | None = None, *, family: str = "") -> str:
    """Resolve 'nmos' or 'pmos' role from PDK role metadata or standard cell prefix."""
    fam = str(family or "").casefold()
    if fam in {"nmos", "pmos"}:
        return fam
    text = str(master or "").casefold()
    parts = [part for part in text.split("/") if part]
    base = parts[1] if len(parts) >= 2 else (parts[0] if parts else "")
    if profile is not None:
        roles = profile.data.get("device_targets", {}).get("roles", {})
        if isinstance(roles, Mapping):
            for role_name in ("nmos", "pmos"):
                role_entry = roles.get(role_name)
                if not isinstance(role_entry, Mapping):
                    continue
                role_master = str(role_entry.get("master", "")).casefold()
                if role_master and (role_master == text or role_master.rsplit("/", 1)[-1] == base):
                    return role_name
    if fam == "mos" or re.match(r"^(?:nch|pch|nfet|pfet|nmos|pmos|n\d+ll|p\d+ll|n_18|p_18|n_33|p_33)", base):
        if base.startswith("p"):
            return "pmos"
        if base.startswith("n"):
            return "nmos"
    return fam


def infer_pdk_profile_for_master(master: str, profiles: Mapping[str, PdkProfileV2] | None = None) -> tuple[PdkProfileV2 | None, Mapping[str, Any]]:
    """Infer the owning PDK profile and device entry from a lib/cell master without host probing."""
    text = str(master or "").strip()
    if not text or "/" not in text:
        return None, {}
    lib = text.split("/", 1)[0].casefold()
    if lib in {"analoglib", "basic", "us_8ths", "ahdllib", "rflib"}:
        return None, {}
    pool = profiles if profiles is not None else load_pdk_profiles()
    for candidate in pool.values():
        try:
            entry = candidate.device_entry(text)
            return candidate, entry
        except ValueError:
            continue
    for candidate in pool.values():
        oa_lib = str(candidate.oa_library or "").casefold()
        if oa_lib and oa_lib == lib:
            return candidate, {}
    return None, {}


def check_silent_traps(devices: Any, pdk_profile: PdkProfileV2 | Mapping[str, Any] | str | Path) -> dict[str, Any]:
    """Run the bounded body-rail, geometry, and parameter-map checks."""
    return _check_silent_traps_impl(devices, pdk_profile)


__all__ = [
    "PdkProfileV2", "PdkProfile", "PROFILE_DIR", "SCHEMA_PATH", "ANALOGLIB_CDF_SPECS",
    "analoglib_master_hint", "valid_cdf_parameters_for_master", "cdf_parameter_hint",
    "infer_mos_role", "infer_pdk_profile_for_master", "mos_dimension_bounds",
    "normalize_profile", "load_pdk_profile", "load_profile",
    "load_pdk_profiles", "render_spectre_includes", "render_spectre_model_includes", "render_spectre_monte_carlo_includes",
    "monte_carlo_sections", "spectre_corner_sections", "render_cds_lib_bootstrap", "cdf_to_netlist", "netlist_to_cdf",
    "convert_cdf_parameters", "check_silent_traps",
]
