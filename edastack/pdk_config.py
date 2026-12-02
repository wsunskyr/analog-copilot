"""Resolve M2 inputs from the M1 PDK registry without probing the host."""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import PurePosixPath

from .native_contracts import canonical_hash
from .pdk_registry import config_digest, get_pdk_config


# StageComposer's frozen test plan accepts at most this many model paths.
SPECTRE_MODEL_PATH_LIMIT = 128


@dataclass(frozen=True)
class PexProfile:
    pdk: str
    stack: str
    rc_corner: str
    mode: str
    deck: str
    deck_version: str
    aux_by_relative_name: dict[str, str]
    required_aux: tuple[str, ...]
    layermap: str
    calibre: str
    spfchecker: str
    lvs_deck: str
    profile_sha256: str


def resolve_pex_profile(pdk: str, stack: str, rc_corner: str, mode: str, *, pdk_dir=None) -> PexProfile:
    return pex_profile(get_pdk_config(pdk, pdk_dir), stack, rc_corner, mode)


def pex_profile(config: dict, stack: str, rc_corner: str, mode: str) -> PexProfile:
    pdk = config["pdk_id"]
    dspf = config.get("dspf")
    if not dspf or stack != dspf["stack"] or mode not in dspf["modes"] or rc_corner not in dspf["rc_corners"]:
        raise ValueError(f"No DSPF template for {pdk}/{stack}/{rc_corner}/{mode}")
    pv = config["pv"]["pex"]
    aux = {name: f"{pv['aux_dir']}/{name}" for name in pv["aux_files"]}
    for item in pv["extra_aux"]:
        if isinstance(item, str):
            aux[PurePosixPath(item).name] = item
        else:
            aux[item["dst"]] = item["src"]
    aux["rules"] = config["spectre"]["rc_corners"][rc_corner][stack]["xrc_rules"]
    # Preserve the admission identity for the same xRC inputs.
    # OA paths and target envelopes are registry metadata. They do not alter
    # the admitted xRC deck, auxiliary files, or CDF inputs.
    metadata = {"config_sha256", "drc_waivers", "oa", "device_targets", "site_admission"}
    profile_config = {key: value for key, value in config.items() if key not in metadata}
    profile_config["cdf"] = {key: value for key, value in config["cdf"].items() if key != "devices"}
    return PexProfile(pdk, stack, rc_corner, mode, pv["deck"], pv["deck_version"], aux,
                      tuple(pv["required_aux"]), dspf["layermap"], dspf["calibre"],
                      dspf["spfchecker"], config["pv"]["lvs"]["deck"],
                      canonical_hash([config_digest(profile_config), stack, rc_corner, mode]))


def block_drc_waivers(config: dict, deck_path: str, proof: dict | None = None) -> tuple[dict, ...]:
    """Resolve declared waivers only for the admitted effective DRC inputs."""
    policy = config.get("drc_waivers", {})
    expected = policy.get("input_fingerprints")
    if (deck_path != config["pv"]["drc"]["deck"] or not expected
            or proof != {"before": expected, "after": expected}):
        return ()
    return tuple(policy["block_waivable_patterns"])


def spectre_models(pdk: str, corner: str, *, pdk_dir=None) -> tuple[dict, ...]:
    models = get_pdk_config(pdk, pdk_dir)["spectre"]
    # Profile-v2 corner declarations may contain a composite closure.  Keep
    # the legacy single-file result for old registries while exposing every
    # parallel section when the profile declares them.
    declared = models.get("corner_includes", {})
    key = corner if corner in declared else corner.lower()
    if key in declared:
        includes = declared[key].get("includes", ())
        if includes:
            return tuple({"model_file": item["model_file"], **({"section": item["section"]}
                         if item.get("section") else {})} for item in includes)
    section = models.get("corners", {}).get(corner, corner)
    if models["default_section"] is None and corner in ("nominal", "tt"):
        return tuple(models["nominal_model_files"])
    if corner == "nominal":
        section = models["default_section"]
    if section not in models["sections"]:
        raise ValueError(f"No model section for {pdk}/{corner}")
    return ({"model_file": models["model_file"], "section": section},)


def target_profile(pdk_id: str, stack: str | None = None, vdd_v: float | None = None) -> dict:
    """Return declared process rules and the admission for this exact stack, if present."""
    config = get_pdk_config(pdk_id)
    stack = config["default_metal_stack"] if stack is None else stack
    if stack not in config["supported_stacks"]:
        raise ValueError(f"No target stack {stack!r} for {pdk_id}")
    targets = config.get("device_targets", {})
    if vdd_v is None:
        vdd_v = targets.get("vdd_nominal_v")
    if vdd_v is not None and (type(vdd_v) not in (int, float) or not math.isfinite(vdd_v)
                              or not targets.get("vdd_min_v", 0) <= vdd_v <= targets.get("vdd_max_v", 0)):
        raise ValueError(f"Supply voltage is outside the declared range for {pdk_id}")
    admission = config.get("site_admission", {})
    return {"pdk_id": pdk_id, "stack": stack, "vdd_v": vdd_v, "config_sha256": config["config_sha256"],
            "admission_sha256": admission.get("admission_sha256") if admission.get("stack") == stack else None,
            "device_rules": targets.get("roles", {})}


def cdf_parameter_map(pdk: str, master_lib: str, master_cell: str, *, pdk_dir=None) -> dict:
    config = get_pdk_config(pdk, pdk_dir)
    table = config["cdf"]
    master = f"{master_lib}/{master_cell}"
    device = table.get("devices", {}).get(master, {})
    if device and device["family"] != "mos":
        params = device.get("parameters", {})
        fields = {}
        if "w" in params:
            fields["finger_width"] = params["w"][0]
        if "l" in params:
            fields["length"] = params["l"][0]
        if "m" in params:
            fields["multiplicity"] = params["m"][0]
        elif "mf" in params:
            fields["multiplicity"] = params["mf"][0]
        return {**device, "fields": fields, "grid_unit": table["grid_unit"],
                "profile_sha256": config["config_sha256"]}
    for family in ("mos", "rf_mos"):
        values = table[family]
        if values and (master in values.get("masters", []) or family == device.get("family")):
            return {
                "fields": {"finger_width": values["width"], "length": values["length"],
                           "fingers": values["fingers"], "multiplicity": values["multiplier"]},
                "readback": tuple(values.get("readback", ())),
                "netlist_fields": tuple(values.get("netlist_fields", ())),
                "grid_unit": table["grid_unit"],
                "family": family,
                "profile_sha256": config["config_sha256"],
            }
    raise ValueError(f"No CDF mapping for {pdk}/{master}")
