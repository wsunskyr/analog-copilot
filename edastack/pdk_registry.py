"""Validated, read-only declarations of PDK inputs on the Virtuoso host."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import threading
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from .local_overrides import pdk_dirs as _override_pdk_dirs, resolve_pdk_file as _resolve_pdk_file

_LOG = logging.getLogger(__name__)
_PDK_WARNINGS_LOCK = threading.Lock()
PDK_LOAD_WARNINGS: list[dict[str, str]] = []


def get_pdk_load_warnings() -> list[dict[str, str]]:
    """Return a copy of warnings recorded during the most recent layered PDK scan."""
    with _PDK_WARNINGS_LOCK:
        return list(PDK_LOAD_WARNINGS)


DEFAULT_PDK_DIR = Path(__file__).resolve().parent.parent / "configs" / "pdk"
PV_MODES = ("drc", "lvs", "pex")
_FORMATS = FormatChecker()
_SCRATCH = re.compile(r"(?:\.runtime|scratch|tmp|temp|work|workdir|workspace|outputs?|runs?|jobs?)(?:[._-].*)?", re.I)


@_FORMATS.checks("pdk-input", raises=ValueError)
def _absolute_input(value: str) -> bool:
    if not isinstance(value, str):
        return True  # The schema's type check reports non-string values.
    path = PurePosixPath(value)
    if not path.is_absolute() or len(path.parts) < 2 or any(ord(char) < 32 or char in '"\\' for char in value):
        raise ValueError("expected an absolute POSIX input path without control characters or quotes")
    if ".." in path.parts:
        raise ValueError("'..' path traversal is forbidden")
    from .settings import configured_readonly_prefixes

    for prefix in configured_readonly_prefixes():
        if path.is_relative_to(prefix):
            rel_parts = path.relative_to(prefix).parts
            if any(_SCRATCH.fullmatch(part) for part in rel_parts):
                raise ValueError(f"writable scratch paths under read-only prefix {prefix} are forbidden")
    if str(path) != value or value.startswith("//"):
        raise ValueError("expected a normalized absolute POSIX input path")
    return True


@_FORMATS.checks("aux-name", raises=ValueError)
def _aux_name(value: str) -> bool:
    if not isinstance(value, str):
        return True
    if value in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.+-]+", value):
        raise ValueError("expected a single staging filename without path traversal")
    return True


def _record(fields: dict, *, optional: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": fields, "required": [key for key in fields if key not in optional],
            "additionalProperties": False}


def _list(items: dict, *, minimum: int = 0) -> dict:
    return {"type": "array", "items": items, "uniqueItems": True, "minItems": minimum}


_TEXT = {"type": "string", "minLength": 1}
_IDENT = {"type": "string", "pattern": r"^[A-Za-z][A-Za-z0-9_]{0,63}\Z"}
_PATH = {"type": "string", "format": "pdk-input"}
_NAME = {"type": "string", "format": "aux-name"}
_ID = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z"}
_SHA = {"type": "string", "pattern": r"^[0-9a-f]{64}\Z"}
_POSITIVE = {"type": "number", "exclusiveMinimum": 0}
_MASTER = {"type": "string", "pattern": r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z"}
_MOS_TARGET = _record({"master": _MASTER,
                       **dict.fromkeys(("min_l_m", "min_w_m", "l_grid_m", "w_grid_m", "max_l_m", "max_w_m"), _POSITIVE),
                       "max_fingers": {"type": "integer", "minimum": 1}})

# Profile v2 keeps the v1 registry contract intact and adds process metadata
# consumed by the offline profile/characterization helpers.  These declarations
# intentionally validate the shape and units while leaving vendor-specific
# device names and section names open.
_V2_PATH = {"type": "string", "format": "pdk-input"}
_V2_NONEMPTY = {"type": "string", "minLength": 1}
_V2_RAIL = _record({
    "nominal_v": _POSITIVE, "min_v": _POSITIVE, "max_v": _POSITIVE,
    "net": _V2_NONEMPTY, "domains": _list(_V2_NONEMPTY),
}, optional=("net", "domains"))
_V2_DEVICE = {
    "type": "object", "required": ["master"], "additionalProperties": True,
    "properties": {"master": _V2_NONEMPTY, "family": _V2_NONEMPTY,
                   "voltage_domain": _V2_NONEMPTY, "model_name": _V2_NONEMPTY,
                   "aliases": _list(_V2_NONEMPTY)},
}
_V2_CORNER_REF = _record({"model_file": _V2_PATH, "section": _V2_NONEMPTY},
                         optional=("section",))
_V2_CORNER = {
    "type": "object", "required": ["includes"], "additionalProperties": True,
    "properties": {"includes": _list(_V2_CORNER_REF, minimum=1),
                   "sections": _list(_V2_NONEMPTY), "logical_corner": _V2_NONEMPTY,
                   "ahdl_includes": _list(_V2_PATH)},
}
_V2_RULESET = {"type": "object", "minProperties": 1, "additionalProperties": _V2_PATH}
_V2_XRC = {
    "type": "object", "required": ["kind"], "additionalProperties": True,
    "properties": {"kind": {"enum": ["single_rules", "per_corner"]},
                   "rules": _V2_PATH, "root": _V2_PATH,
                   "corners": {"type": "object", "additionalProperties": _V2_RULESET}},
}
_V2_PIN = {
    "type": "object", "required": ["kind", "layers"], "additionalProperties": True,
    "properties": {"kind": {"enum": ["pin_purpose", "text_layer"]},
                   "pin_purpose": _V2_NONEMPTY, "text_layer_prefix": _V2_NONEMPTY,
                   "layers": {"type": "object", "minProperties": 1,
                              "additionalProperties": {"type": "array", "minItems": 2,
                                                         "maxItems": 2,
                                                         "items": {"type": "integer", "minimum": 0}}},
                   "topmetal": {"type": "object", "additionalProperties": {"type": "array",
                                                                                   "minItems": 2, "maxItems": 2,
                                                                                   "items": {"type": "integer", "minimum": 0}}}},
}


def _passive_target(*ranges):
    return {"anyOf": [{"type": "null"}, _record({"master": _MASTER, **dict.fromkeys(ranges, _POSITIVE)}, optional=ranges)]}


_DEVICE_TARGETS = _record({
    **dict.fromkeys(("vdd_nominal_v", "vdd_min_v", "vdd_max_v"), _POSITIVE),
    "source": _TEXT,
    "roles": _record({
        "nmos": _MOS_TARGET, "pmos": _MOS_TARGET,
        "resistor": _passive_target("min_r_ohm", "max_r_ohm"),
        "mim": _passive_target("min_c_f", "max_c_f"),
        "pnp": _passive_target("min_area_m2", "max_area_m2"),
    }, optional=("resistor", "mim", "pnp")),
}, optional=("source",))
_SITE_ADMISSION = _record({
    "schema_version": {"const": 1}, "site_id": _ID, "host_profile": _ID,
    "bridge_profile": {"anyOf": [_ID, {"type": "null"}]}, "stack": _TEXT,
    "scope": {"enum": ["spectre_baseline", "analog_pv"]}, "declaration_sha256": _SHA,
    "inputs": _list(_record({"role": _TEXT, "resolved_path": _PATH,
                             "bytes": {"type": "integer", "minimum": 0}, "sha256": _SHA}), minimum=1),
    "admission_sha256": _SHA,
})
_SECTION = {"anyOf": [_IDENT, {"type": "null"}]}
_LAYERS = {"type": "object", "minProperties": 1, "propertyNames": {"pattern": r"^[\w]+/[\w]+\Z"},
           "additionalProperties": {"type": "array", "minItems": 2, "maxItems": 2,
                                    "items": {"type": "integer", "minimum": 0}}}
_AVAILABILITY = {"enum": ["available", "staged", "retained_only", "unavailable"]}
_RULE_GLOB = {"type": "string", "maxLength": 100, "pattern": r"^(?=[A-Za-z0-9_.:+*?-]*[A-Za-z0-9])[A-Za-z0-9_.:+*?-]+\Z"}
_DRC_WAIVERS = _record({
    "block_waivable_patterns": _list(_record({
        "pattern": _RULE_GLOB,
        "rationale": {"type": "string", "maxLength": 400, "pattern": r"\S"},
        "rule_scope_patterns": _list(_RULE_GLOB, minimum=1),
    }, optional=("rule_scope_patterns",))),
    "input_fingerprints": _record({
        "deck": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "aux": {"type": "object", "propertyNames": _NAME,
                "additionalProperties": {"type": ["string", "null"], "pattern": "^[0-9a-f]{64}$"}},
    }),
}, optional=("input_fingerprints",))
_STAGE = _record({
    "deck": _PATH,
    "aux_dir": _PATH,
    "aux_files": _list(_NAME),
    "extra_aux": _list({"anyOf": [_PATH, _record({"src": _PATH, "dst": _NAME})]}),
    "required_aux": _list(_NAME),
    "tvf": {"type": "boolean"},
    "deck_version": _TEXT,
    "block_mode_undefines": _list(_IDENT),
    "block_mode_defines": _list(_IDENT),
    "virtual_connect_colon": {"enum": ["YES", "NO", None]},
}, optional=("required_aux", "deck_version"))
_RC_TECH = _record({"xrc_rules": _PATH, "xrc_tech_file": _PATH, "qrc_tech_file": _PATH, "ircx": _PATH},
                   optional=("xrc_rules", "xrc_tech_file", "qrc_tech_file", "ircx"))
_RC_TECH["minProperties"] = 1
_MOS = {"anyOf": [
    _record({"width": _V2_NONEMPTY, "length": _V2_NONEMPTY, "fingers": _V2_NONEMPTY, "multiplier": _V2_NONEMPTY,
             "masters": _list(_TEXT, minimum=1),
             "readback": _list(_V2_NONEMPTY, minimum=1),
             "netlist_fields": _list(_IDENT, minimum=1)},
            optional=("masters", "readback", "netlist_fields")),
    {"type": "null"},
]}
_SCHEMA = _record({
    "pdk_id": {"type": "string", "pattern": r"^[a-z][a-z0-9_-]*\Z"},
    "oa_tech_lib": _TEXT,
    "oa": _record({"library_path": _PATH, "techfile_path": _PATH}),
    "device_targets": _DEVICE_TARGETS,
    "site_admission": _SITE_ADMISSION,
    "default_metal_stack": _TEXT,
    "supported_stacks": _list(_TEXT, minimum=1),
    "layermap": _PATH,
    "pin_layers": _LAYERS,
    "routing_layers": _LAYERS,
    "spectre": _record({
        "model_file": _PATH,
        "extended_model_file": _PATH,
        "model_dirs": _list(_PATH),
        "default_section": _SECTION,
        "legacy_section": _IDENT,
        "sections": _list(_IDENT),
        "corners": {"type": "object", "additionalProperties": _IDENT},
        "nominal_model_files": _list(_record({"model_file": _PATH, "section": _IDENT}), minimum=1),
        "corner_includes": {"type": "object", "minProperties": 1,
                            "additionalProperties": _V2_CORNER},
        "include_style": {"enum": ["single_file", "composite_parallel", "multi_file"]},
        "ahdl_includes": _list(_PATH),
        "simulation_defaults": {"type": "object", "additionalProperties": True},
        "rc_corners": {"type": "object", "additionalProperties": {
            "type": "object", "minProperties": 1, "additionalProperties": _RC_TECH,
        }},
    }, optional=("extended_model_file", "model_dirs", "legacy_section", "corners", "nominal_model_files",
                 "corner_includes", "include_style", "ahdl_includes", "simulation_defaults")),
    "pv": _record({
        **dict.fromkeys(PV_MODES, _STAGE),
        "availability": {"type": "object", "additionalProperties": _record(dict.fromkeys(PV_MODES, _AVAILABILITY))},
        "legacy_layermap": _PATH,
    }, optional=("legacy_layermap",)),
    "drc_waivers": _DRC_WAIVERS,
    "dspf": {"anyOf": [{"type": "null"}, _record({
        "stack": _TEXT,
        "layermap": _PATH,
        "rc_corners": _list(_IDENT, minimum=1),
        "modes": _list({"enum": ["rc", "rcc"]}, minimum=1),
        "calibre": _PATH,
        "spfchecker": _PATH,
    })]},
    "cdf": _record({
        "grid_unit": {"enum": ["um", "nm", "m"]},
        "mos": _MOS,
        "rf_mos": _MOS,
        "width_mode": {"enum": ["per_finger", "total"]},
        "length_unit": {"enum": ["m", "um"]},
        "width_unit": {"enum": ["m", "um"]},
        "fingers_param": _IDENT,
        "mos_multiplier_param": _IDENT,
        "netlist_multiplier_attr": _IDENT,
        "netlist_multiplier_name": _IDENT,
        "lvs_multiplier_name": _IDENT,
        "total_width_param": _TEXT,
        "finger_width_param": _TEXT,
        "layout_access": _record({
            "masters": _list(_IDENT, minimum=1),
            "parameters": {"type": "object", "minProperties": 1, "propertyNames": _IDENT,
                           "additionalProperties": _TEXT},
        }),
        "devices": {
            "type": "object",
            "propertyNames": {"pattern": r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z"},
            "additionalProperties": {"oneOf": [
                _record({"family": {"const": "mos"}}),
                _record({
                    "family": {"enum": ["capacitor", "resistor", "source", "probe"]},
                    "parameters": {"type": "object", "propertyNames": _IDENT,
                                   "additionalProperties": _list(_IDENT, minimum=1)},
                }),
            ]},
        },
    }, optional=("devices", "layout_access", "width_mode", "length_unit", "width_unit",
                 "fingers_param", "mos_multiplier_param", "netlist_multiplier_attr",
                 "netlist_multiplier_name", "lvs_multiplier_name", "total_width_param", "finger_width_param")),
    "schema_version": {"type": "integer", "minimum": 1},
    "profile_version": {"type": "integer", "minimum": 1},
    "oa_library": _TEXT,
    "oa_library_path": _PATH,
    "cds_lib_path": _PATH,
    "cds_lib_requires_explicit_define": {"type": "boolean"},
    "cds_lib_extra_defines": _list(_TEXT),
    "supply_rails": {"type": "object", "minProperties": 1, "additionalProperties": _V2_RAIL},
    "device_catalog": {"type": "object", "additionalProperties": {
        "type": "object", "additionalProperties": _V2_DEVICE,
    }},
    "pin_strategy": _V2_PIN,
    "pdk_root": _PATH,
    "simulation_defaults": {"type": "object", "additionalProperties": True},
    "calibre": _record({
        "drc_deck": _PATH, "lvs_deck": _PATH,
        "pex_engine": {"enum": ["calibre_xrc", "starrc", "qrc"]},
        "xrc_rule_layout": _V2_XRC,
        "drc_deck_format": {"enum": ["TVF", "SVRF", "text"]},
        "lvs_deck_format": {"enum": ["TVF", "SVRF", "text"]},
    }, optional=("drc_deck_format", "lvs_deck_format")),
}, optional=("dspf", "drc_waivers", "oa", "device_targets", "site_admission", "schema_version",
             "profile_version", "oa_library", "oa_library_path", "cds_lib_path",
             "cds_lib_requires_explicit_define", "cds_lib_extra_defines", "supply_rails",
             "device_catalog", "pin_strategy", "pdk_root", "simulation_defaults", "calibre"))
_VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=_FORMATS)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _is_pdk_meta_file(path: str | Path, config: Mapping[str, Any] | None = None) -> bool:
    """Return whether a JSON file is a schema/metadata document, not a profile."""
    name = Path(path).name
    return name.startswith("schema_") or (config is not None and "$schema" in config and "pdk_id" not in config)


def _validate_config(config: dict) -> None:
    config_digest(config)
    error = next(_VALIDATOR.iter_errors(config), None)
    if error is not None:
        # For paths inside alternatives (extra_aux), report the precise format error.
        cause = next((child for child in error.context if child.cause), error)
        raise ValueError(f"{cause.json_path}: {cause.cause or cause.message}")

    stacks = set(config["supported_stacks"])
    if config["default_metal_stack"] not in stacks:
        raise ValueError("default_metal_stack must be in supported_stacks")
    if targets := config.get("device_targets"):
        if not targets["vdd_min_v"] <= targets["vdd_nominal_v"] <= targets["vdd_max_v"]:
            raise ValueError("device_targets requires min <= nominal <= max VDD")
        for role, rules in targets["roles"].items():
            for minimum, value in (rules or {}).items():
                if minimum.startswith("min_"):
                    maximum = "max_" + minimum[4:]
                    if maximum not in rules or value > rules[maximum]:
                        raise ValueError(f"device_targets.roles.{role} requires {minimum} <= {maximum}")
                if minimum.startswith("max_") and minimum != "max_fingers" and "min_" + minimum[4:] not in rules:
                    raise ValueError(f"device_targets.roles.{role} requires both ends of the {minimum[4:]} range")
    for domain, rail in config.get("supply_rails", {}).items():
        if not rail["min_v"] <= rail["nominal_v"] <= rail["max_v"]:
            raise ValueError(f"supply_rails.{domain} requires min_v <= nominal_v <= max_v")
    if admission := config.get("site_admission"):
        if admission["stack"] != config["default_metal_stack"] or "oa" not in config:
            raise ValueError("site_admission must cover the declared default stack and OA binding")
        if admission["scope"] == "spectre_baseline" and (config.get("dspf") or any(
                "available" in row.values() for row in config["pv"]["availability"].values())):
            raise ValueError("spectre_baseline site_admission cannot activate physical verification")
        keys = [(row["role"], row["resolved_path"]) for row in admission["inputs"]]
        if keys != sorted(set(keys)):
            raise ValueError("site_admission.inputs must be unique and sorted by role and resolved path")
        if admission["declaration_sha256"] != config_digest({k: v for k, v in config.items() if k != "site_admission"}):
            raise ValueError("site_admission declaration fingerprint differs")
        if admission["admission_sha256"] != config_digest({k: v for k, v in admission.items() if k != "admission_sha256"}):
            raise ValueError("site_admission fingerprint differs")
    pv = config["pv"]
    if pv["availability"].keys() != stacks:
        raise ValueError("pv.availability must cover exactly the supported_stacks")
    cdf = config["cdf"]
    if cdf["mos"] is None and any(device["family"] == "mos" for device in cdf.get("devices", {}).values()):
        raise ValueError("CDF device catalog requires a MOS mapping for its MOS entries")

    waiver_patterns = config.get("drc_waivers", {}).get("block_waivable_patterns", [])
    patterns = [row["pattern"].casefold() for row in waiver_patterns]
    if len(patterns) != len(set(patterns)):
        raise ValueError("drc_waivers.block_waivable_patterns has duplicate patterns")
    spectre = config["spectre"]
    section = spectre["default_section"]
    if section is None:
        if "nominal_model_files" not in spectre or "legacy_section" in spectre:
            raise ValueError("a null default_section requires nominal_model_files and no legacy_section")
    elif section not in spectre["sections"]:
        raise ValueError("spectre.default_section must be in spectre.sections")
    elif "nominal_model_files" in spectre:
        raise ValueError("nominal_model_files requires a null default_section")
    if set(spectre.get("corners", {}).values()) - set(spectre["sections"]):
        raise ValueError("spectre.corners must reference declared sections")
    if any(stack_tech.keys() - stacks for stack_tech in spectre["rc_corners"].values()):
        raise ValueError("spectre.rc_corners must reference supported_stacks")

    dspf = config.get("dspf")
    if dspf is not None:
        stack = dspf["stack"]
        if stack not in stacks or not pv["pex"]["tvf"] or pv["availability"][stack]["pex"] != "available":
            raise ValueError("dspf.stack requires an available xRC TVF profile")
        if any(not spectre["rc_corners"].get(corner, {}).get(stack, {}).get("xrc_rules")
               for corner in dspf["rc_corners"]):
            raise ValueError("dspf.rc_corners must select declared xRC rules for the same stack")
        if not {"DFM", "rules"} <= set(pv["pex"].get("required_aux", [])):
            raise ValueError("dspf requires DFM and rules in pv.pex.required_aux")

    for mode in PV_MODES:
        stage = pv[mode]
        for name in stage["aux_files"]:
            try:
                _absolute_input(f"{stage['aux_dir']}/{name}")
            except ValueError as exc:
                raise ValueError(f"pv.{mode}.aux_files {name!r}: {exc}") from exc
        targets = stage["aux_files"] + [item["dst"] if isinstance(item, dict) else PurePosixPath(item).name
                                        for item in stage["extra_aux"]]
        if len(targets) != len(set(targets)):
            raise ValueError(f"pv.{mode} has duplicate auxiliary targets")
        if set(stage.get("required_aux", ())) - set(targets):
            raise ValueError(f"pv.{mode}.required_aux must name declared auxiliary targets")
        if set(stage["block_mode_undefines"]) & set(stage["block_mode_defines"]):
            raise ValueError(f"pv.{mode} cannot define and undefine the same block macro")
        if mode == "drc" and (fingerprint := config.get("drc_waivers", {}).get("input_fingerprints")):
            if fingerprint["aux"].keys() != set(targets):
                raise ValueError("drc_waivers.input_fingerprints must cover all staged DRC auxiliary inputs")


def _explicit_pdk_dir(pdk_dir: str | Path | None = None) -> Path | None:
    if pdk_dir is not None:
        return Path(pdk_dir).expanduser().resolve()
    env_dir = os.environ.get("EDASTACK_PDK_CONFIG_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return None


def pdk_config_dir(pdk_dir: str | Path | None = None) -> Path:
    explicit = _explicit_pdk_dir(pdk_dir)
    return explicit if explicit is not None else DEFAULT_PDK_DIR.resolve()


def config_digest(config: dict) -> str:
    data = json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _load_validated_pdk_file(path: Path) -> dict | None:
    try:
        config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        # JSON Schema documents live beside profiles for discoverability but
        # are metadata, not registry entries.  Keep this filter structural
        # so a future schema document can use any filename convention.
        if _is_pdk_meta_file(path, config):
            return None
        _validate_config(config)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Invalid PDK config {path}: {exc}") from exc
    config["config_sha256"] = config_digest(config)
    return config


def load_pdk_registry(
    pdk_dir: str | Path | None = None,
    *,
    root: str | Path | None = None,
    allow_empty: bool = False,
) -> dict[str, dict]:
    """Load PDK declarations.

    An explicit ``pdk_dir`` or ``EDASTACK_PDK_CONFIG_DIR`` isolates loading to
    that single directory.  Otherwise layered local overrides apply in order:
    ``<root>/.analog-copilot/pdk/`` -> ``~/.analog-copilot/pdk/`` -> ``configs/pdk/``.
    """
    explicit = _explicit_pdk_dir(pdk_dir)
    if explicit is not None:
        directories = [explicit]
    else:
        directories = _override_pdk_dirs(root=root, existing_only=True)
    isolate_overrides = explicit is None and len(directories) > 1
    base_dir = directories[-1] if directories else None
    registry: dict[str, dict] = {}
    warnings: list[dict[str, str]] = []
    for directory in directories:
        is_override_dir = isolate_overrides and directory != base_dir
        seen_in_dir: set[str] = set()
        for path in sorted(directory.glob("*.json")):
            if path.is_symlink() and not path.exists():
                continue
            if not path.is_file():
                continue
            try:
                config = _load_validated_pdk_file(path)
                if config is None:
                    continue
                pdk_id = config["pdk_id"]
                if pdk_id in seen_in_dir:
                    raise ValueError(f"Invalid PDK config {path}: duplicate pdk_id {pdk_id!r}")
                seen_in_dir.add(pdk_id)
                if pdk_id not in registry:
                    registry[pdk_id] = config
            except ValueError as exc:
                if is_override_dir:
                    _LOG.warning("Skipping invalid PDK override %s: %s", path, exc)
                    warnings.append({"path": str(path), "directory": str(directory), "error": str(exc)})
                    continue
                raise
    if explicit is None:
        with _PDK_WARNINGS_LOCK:
            PDK_LOAD_WARNINGS.clear()
            PDK_LOAD_WARNINGS.extend(warnings)
    if not registry:
        if allow_empty:
            return {}
        target = explicit if explicit is not None else DEFAULT_PDK_DIR
        raise ValueError(f"No PDK configs found in {target}")
    return registry


def list_pdks(pdk_dir: str | Path | None = None, *, root: str | Path | None = None) -> list[str]:
    return sorted(load_pdk_registry(pdk_dir, root=root, allow_empty=True))


def get_pdk_config(pdk_id: str, pdk_dir: str | Path | None = None, *, root: str | Path | None = None) -> dict:
    explicit = _explicit_pdk_dir(pdk_dir)
    override_error: ValueError | None = None
    if isinstance(pdk_id, str) and explicit is None:
        resolved = _resolve_pdk_file(pdk_id, root=root)
        if resolved is not None:
            directories = _override_pdk_dirs(root=root, existing_only=True)
            is_override = len(directories) > 1 and resolved.parent.resolve() != directories[-1]
            try:
                config = _load_validated_pdk_file(resolved)
                if config is not None and config["pdk_id"] == pdk_id:
                    return config
            except ValueError as exc:
                if not is_override:
                    raise
                override_error = exc
    registry = load_pdk_registry(pdk_dir, root=root, allow_empty=True)
    if not registry:
        if override_error is not None:
            raise override_error
        raise ValueError(
            "No PDK profiles are configured. Copy configs/pdk/foundry_example.json.example "
            "to ~/.analog-copilot/pdk/<your_pdk>.json or run 'analog-copilot bootstrap'."
        )
    if not isinstance(pdk_id, str) or pdk_id not in registry:
        if override_error is not None:
            raise override_error
        raise ValueError("pdk must be one of " + ", ".join(sorted(registry)))
    return registry[pdk_id]


def get_pv_config(pdk_id: str, mode: str | None = None, *, pdk_dir: str | Path | None = None) -> dict:
    """Return the declared PV inputs, or the inputs for one named stage."""
    config = get_pdk_config(pdk_id, pdk_dir)
    if mode is None:
        return {"layermap": config["layermap"], **config["pv"]}
    if mode not in PV_MODES:
        raise ValueError(f"Unsupported Calibre mode: {mode}")
    return config["pv"][mode]


def maestro_preset(config: dict) -> dict:
    spectre = config["spectre"]
    preset = {"model_file": spectre["model_file"], "section": spectre.get("legacy_section", spectre["default_section"])}
    if "nominal_model_files" in spectre:
        preset["model_files"] = spectre["nominal_model_files"]
    return preset


def get_maestro_preset(pdk_id: str, pdk_dir: str | Path | None = None) -> dict:
    """Return the Maestro preset, including historical section aliases where declared."""
    return maestro_preset(get_pdk_config(pdk_id, pdk_dir))


class PdkConfigView(Mapping[str, dict]):
    """Project registry entries onto the shape used by an existing adapter."""

    def __init__(self, project: Callable[[dict], dict]):
        self._project = project

    def __getitem__(self, key: str) -> dict:
        return self._project(load_pdk_registry(allow_empty=True)[key])

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(load_pdk_registry(allow_empty=True)))

    def __len__(self) -> int:
        return len(load_pdk_registry(allow_empty=True))
