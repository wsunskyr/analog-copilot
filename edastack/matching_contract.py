"""Topology and matching intent shared by schematic placement and the layout handoff."""
from collections import defaultdict
from copy import deepcopy
from fractions import Fraction
from functools import reduce
from math import gcd, isfinite, lcm
import re

from jsonschema import Draft202012Validator

from .pdk_profile import load_pdk_profile, load_pdk_profiles

SUPPLY_TOP = re.compile(r"^(VDD|VCC|AVDD|DVDD|VDDA|VDDD|VPWR)\w*!?$", re.I)
SUPPLY_BOTTOM = re.compile(r"^(VSS|GND|AVSS|DVSS|VSSA|VSSD|VEE|VGND|0)\w*!?$", re.I)
MOS_TERMINAL = {"d": "d", "drain": "d", "g": "g", "gate": "g", "s": "s", "source": "s",
                "b": "b", "body": "b", "bulk": "b"}
_NUMBER = re.compile(r"\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*([fpnumkKMG]?)\s*")
_SCALE = {"": 0, "f": -15, "p": -12, "n": -9, "u": -6, "m": -3, "k": 3, "K": 3, "M": 6, "G": 9}
_WIDTH_FIELDS = {"w", "wf", "Wfg", "wr", "W", "width", "Total Width (M)", "Finger Width"}

_PROFILES = load_pdk_profiles()
_DEFAULT_PROFILE = next(iter(_PROFILES.values()), None)


def _master_key(master):
    return "/".join(str(master).lower().split("/")[:2])


def _profile_for_master(master, pdk=None):
    if pdk:
        try:
            return load_pdk_profile(pdk)
        except (FileNotFoundError, TypeError, ValueError):
            pass
    key = _master_key(master)
    for profile in _PROFILES.values():
        if any(_master_key(name) == key for family in profile.device_catalog.values() for name in family):
            return profile
        roles = profile.get("device_targets", {}).get("roles", {})
        if any(_master_key(item.get("master", "")) == key for item in roles.values() if isinstance(item, dict)):
            return profile
    return _DEFAULT_PROFILE


def _mim_masters(profile=None):
    profile = profile or _DEFAULT_PROFILE
    result = set()
    roles = profile.get("device_targets", {}).get("roles", {}) if profile else {}
    item = roles.get("mim")
    if isinstance(item, dict) and item.get("master"):
        result.add(_master_key(item["master"]))
    if profile:
        for master in profile.device_catalog.get("capacitors", {}):
            if "mim" in str(master).casefold():
                result.add(_master_key(master))
    return result


def si(value):
    """Parse a plain CDF quantity with an optional SI suffix."""
    m = _NUMBER.fullmatch(str(value))
    return float(m[1]) * 10.0 ** _SCALE[m[2]] if m else None


def _quantity(value):
    m = _NUMBER.fullmatch(str(value))
    if not m or not 0 < si(value) < float("inf"):
        return None
    return Fraction(m[1]) * Fraction(10) ** _SCALE[m[2]]


def _obj(props, required=None):
    return {"type": "object", "additionalProperties": False, "properties": props,
            "required": list(props) if required is None else required}


def _list(item, **bounds):
    return {"type": "array", "items": item, **bounds}


_NAME = {"type": "string", "minLength": 1, "maxLength": 200}
_NAMES = _list(_NAME, uniqueItems=True)
_PAIR = {**_NAMES, "minItems": 2, "maxItems": 2}
_MEMBERS = {**_NAMES, "minItems": 2, "maxItems": 120}
_RATIO = {"type": "integer", "minimum": 1}
_DIFF = {"id": _NAME, "kind": {"const": "differential_pair"}, "members": _PAIR,
         "pattern": {"const": "ABBA"}, "axis": {"const": "vertical"}, "shared_net": _NAME}
_MIRROR = {"id": _NAME, "kind": {"const": "current_mirror"}, "members": _MEMBERS,
           "ratios": _list(_RATIO, minItems=2), "reference": _NAME}
_COMP = {"id": _NAME, "kind": {"const": "compensation_network"}, "members": {**_NAMES, "minItems": 1}}
_MATCH = {"id": _NAME, "kind": {"enum": ["matching", "common_centroid", "interdigitated"]},
          "members": _MEMBERS, "axis": {"enum": ["vertical", "horizontal"]},
          "pattern": _NAME, "shared_net": _NAME}
_MIM_MASTERS = _mim_masters()
_ARRAY = _obj({"device": _NAME, "master": {"type": "string", "minLength": 1},
               "ary_x": {"const": 2}, "ary_y": {"const": 2},
               "unit_lt_um": {"type": "number", "exclusiveMinimum": 0},
               "unit_wt_um": {"type": "number", "exclusiveMinimum": 0}})
DRAW_PROPERTIES = {
    "placement_groups": _list({"oneOf": [_obj(props, ["kind", "members"]) for props in (_DIFF, _MIRROR, _COMP, _MATCH)]},
                              maxItems=120, description="Matching and compensation groups by instance name."),
    "wire_policy": _obj({"mode": {"enum": ["trunks", "local"]}, "supply_nets": _NAMES, "ground_nets": _NAMES,
                         "symmetric_nets": _list(_PAIR), "sensitive_nets": _NAMES, "local_label_nets": _NAMES}, []),
}
MATCHING_SCHEMA = _obj({
    "schema_version": {"const": 1}, "lib": _NAME, "cell": _NAME, "pdk": _NAME,
    "schematic_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "rails": _obj({"supply": _NAMES, "ground": _NAMES}),
    "groups": _list({"oneOf": [_obj(_DIFF), _obj(_MIRROR)]}), "capacitor_arrays": _list(_ARRAY),
    "symmetric_nets": _list(_PAIR, uniqueItems=True), "sensitive_nets": _NAMES,
    "source": {"const": "declared_or_inferred"},
})


def _check(schema, data):
    error = next(Draft202012Validator(schema).iter_errors(data), None)
    if error:
        raise ValueError(f"{error.json_path}: {error.message}")


def validate_matching_contract(contract, design=None):
    """Check the frozen v1 payload and, if supplied, its saved OA identity."""
    _check(MATCHING_SCHEMA, contract)
    groups = contract["groups"]
    if len({g["id"] for g in groups}) != len(groups):
        raise ValueError("Matching group IDs must be unique")
    members_seen = set()
    for g in groups:
        overlap = members_seen & set(g["members"])
        if overlap:
            raise ValueError("Matching groups may not overlap device members: " + ", ".join(sorted(overlap)))
        members_seen.update(g["members"])
        if g["kind"] == "current_mirror" and (g["reference"] not in g["members"]
                                                or len(g["ratios"]) != len(g["members"])):
            raise ValueError("Each mirror member needs one ratio and the reference must be a member")
    caps = contract["capacitor_arrays"]
    if (len({c["device"] for c in caps}) != len(caps)
            or any(not isfinite(c[key]) for c in caps for key in ("unit_lt_um", "unit_wt_um"))):
        raise ValueError("Capacitor array devices must be unique and unit sizes finite")
    if set(contract["rails"]["supply"]) & set(contract["rails"]["ground"]):
        raise ValueError("A net cannot be both supply and ground")
    profile = _profile_for_master("", contract.get("pdk"))
    allowed_mim = _mim_masters(profile)
    for array in caps:
        if _master_key(array["master"]) not in allowed_mim:
            raise ValueError("Capacitor array master is not declared by the selected PDK profile")
    if design and (any(contract[k] != design[k] for k in ("lib", "cell", "pdk"))
                   or contract["schematic_sha256"] != design["revision_sha256"]):
        raise ValueError("Matching contract does not describe the frozen schematic revision")
    return contract


def mos_connections(device):
    terms = {MOS_TERMINAL[k.lower()]: v for k, v in device.get("nets", device.get("connections", {})).items()
             if k.lower() in MOS_TERMINAL}
    return terms if {"d", "g", "s"} <= terms.keys() else {}


def _effective_width(params, profile=None):
    if profile is not None:
        try:
            canonical = profile.cdf_to_netlist(params)
            width = canonical.get("w_total_m", canonical.get("w"))
            fingers = canonical.get("nf", canonical.get("fingers", 1))
            multiplier = canonical.get(profile.netlist_multiplier_attr,
                                       canonical.get("m", canonical.get("multi", 1)))
            values = [_quantity(value) for value in (width, fingers, multiplier)]
            if all(values):
                return values[0] * values[1] * values[2]
        except (TypeError, ValueError, KeyError):
            pass
    fingers = params.get("fingers", params.get("nf", 1))
    if "Wfg" in params:
        width = params["Wfg"]
    elif "wr" in params:
        width, fingers = params["wr"], params.get("nr", 1)
    elif "w" in params or "wf" not in params:
        width = params.get("w", 1)
    else:
        width, fingers = params["wf"], 1
    factors = [_quantity(v) for v in (width, fingers, params.get("simM", params.get("m", 1)))]
    return factors[0] * factors[1] * factors[2] if all(factors) else None


def _integer_ratios(widths):
    denom = lcm(*(w.denominator for w in widths))
    units = [int(w * denom) for w in widths]
    divisor = reduce(gcd, units)
    return [u // divisor for u in units]


def analog_topology(request):
    """Extract matching groups from terminal connectivity, then overlay explicit groups."""
    devices = {d["name"]: d for d in request["devices"]}
    pdk = request.get("pdk")
    nets = {n for d in devices.values() for n in d.get("nets", d.get("connections", {})).values()} - {"NC"}
    policy = request.get("wire_policy", {})
    declared = request.get("placement_groups", [])
    for key, value in (("placement_groups", declared), ("wire_policy", policy)):
        _check(DRAW_PROPERTIES[key], value)
    supply = {n for n in nets if SUPPLY_TOP.match(n)} | set(policy.get("supply_nets", []))
    ground = {n for n in nets if SUPPLY_BOTTOM.match(n)} | set(policy.get("ground_nets", []))
    symmetric = [list(pair) for pair in policy.get("symmetric_nets", [])]
    sensitive = set(policy.get("sensitive_nets", []))
    local_label = set(policy.get("local_label_nets", []))
    if supply & ground or (supply | ground | sensitive | local_label | {n for pair in symmetric for n in pair}) - nets:
        raise ValueError("wire_policy must reference distinct supply/ground domains and existing connected nets")
    mos = {n: t for n, d in sorted(devices.items()) if (t := mos_connections(d))}
    sources, gates = defaultdict(list), defaultdict(list)
    for n, t in mos.items():
        key = (devices[n]["master"], t["s"], t.get("b"))
        sources[key].append(n)
        gates[(*key, t["g"])].append(n)

    groups = []
    for (_, tail, _), names in sources.items():
        if len(names) == 2 and tail not in supply | ground | {"NC"}:
            a, b = (mos[n] for n in names)
            if a["g"] != b["g"] and a["d"] != b["d"] and "NC" not in (a["g"], b["g"], a["d"], b["d"]):
                groups.append({"kind": "differential_pair", "members": names})
    for (_, _, _, gate), names in gates.items():
        diodes = [n for n in names if mos[n]["d"] == gate]
        if len(names) >= 2 and len(diodes) == 1 and gate not in supply | ground | {"NC"}:
            ref = diodes[0]
            groups.append({"kind": "current_mirror", "members": [ref, *(n for n in names if n != ref)]})

    profile_by_master = {name: _profile_for_master(device.get("master", ""), pdk)
                         for name, device in devices.items()}
    caps, resistors = [], []
    for n, d in sorted(devices.items()):
        key = _master_key(d["master"])
        profile = profile_by_master[n]
        catalog = profile.device_catalog if profile else {}
        family = next((str(item.get("family", "")).casefold()
                       for members in catalog.values() for master, item in members.items()
                       if _master_key(master) == key and isinstance(item, dict)), "")
        cell = d["master"].split("/")[-1].lower()
        if family == "capacitor" or cell.startswith("mimcap") or cell.startswith("mom_") or cell == "cap":
            caps.append(n)
        elif family == "resistor" or cell.startswith("rppoly") or cell == "res" or cell.startswith("rpoly"):
            resistors.append(n)

    def signals(name):
        d = devices[name]
        return set(d.get("nets", d.get("connections", {})).values()) - supply - ground - {"NC"}

    for c in caps:
        cap_nets = signals(c)
        for r in [None, *resistors]:
            branch = cap_nets if r is None else cap_nets ^ signals(r)
            if r and len(cap_nets & signals(r)) != 1:
                continue
            if len(branch) == 2 and any({t["g"], t["d"]} == branch for t in mos.values()):
                groups.append({"kind": "compensation_network", "members": [c, r] if r else [c]})
                break

    for g in declared:
        kind, members = g["kind"], g["members"]
        if kind == "current_mirror" and ("ratios" not in g or len(g["ratios"]) != len(members)):
            raise ValueError("A declared current mirror needs one ratio per member")
        if set(members) - devices.keys() or kind != "compensation_network" and set(members) - mos.keys():
            raise ValueError("placement_groups contains an unknown or incompatible device")
        groups = [item for item in groups if item["kind"] != kind or set(item["members"]).isdisjoint(members)]
        groups.append(dict(g))

    for index, left in enumerate(groups):
        for right in groups[index + 1:]:
            if set(left["members"]) & set(right["members"]):
                raise ValueError("Matching groups may not overlap device members")

    ids = set()
    declared_ids = [g["id"] for g in declared if "id" in g]
    if len(set(declared_ids)) != len(declared_ids):
        raise ValueError("placement_groups repeats a group ID")
    pairs = [g["members"] for g in groups if g["kind"] == "differential_pair"]
    pair_drains = {mos[n]["d"] for pair in pairs for n in pair}
    pair_tails = {mos[pair[0]]["s"] for pair in pairs}
    mirror_gates = set()
    for g in groups:
        members, kind = g["members"], g["kind"]
        first = members[0]
        if kind != "compensation_network" and len({(devices[n]["master"], mos[n]["s"], mos[n].get("b"))
                                                   for n in members}) != 1:
            raise ValueError("Matching devices must have a common master, source and bulk")
        if kind == "differential_pair":
            a, b = (mos[n] for n in members)
            if (a["s"] != b["s"] or a["s"] in supply | ground | {"NC"} or a["g"] == b["g"]
                    or a["d"] == b["d"] or "NC" in (a["g"], b["g"], a["d"], b["d"])
                    or g.get("shared_net", a["s"]) != a["s"]):
                raise ValueError("Differential pair must share the declared tail and have distinct gates and drains")
            g.update(pattern="ABBA", axis="vertical", shared_net=a["s"])
            pair = sorted([a["g"], b["g"]], key=lambda n: not n.upper().endswith(("P", "+")))
            if not any(set(p) == set(pair) for p in symmetric):
                symmetric.append(pair)
            sensitive.update(pair)
            stem = "diff_in"
        elif kind == "current_mirror":
            gate = mos[first]["g"]
            ref = g.get("reference", next((n for n in members if mos[n]["d"] == gate), None))
            if (gate == "NC" or ref not in members or mos[ref]["d"] != gate
                    or any(mos[n]["g"] != gate or mos[n]["s"] != mos[first]["s"] for n in members)):
                raise ValueError("Current mirror needs a shared gate/source and a diode-connected reference")
            g["reference"] = ref
            mirror_gates.add(gate)
            params = [devices[n].get("params", {}) for n in members]
            # Identical defaults on a common master cancel. A missing width on
            # only some members cannot establish a ratio to a physical width.
            known = [bool(_WIDTH_FIELDS & p.keys()) for p in params]
            widths = [_effective_width(p, profile_by_master[n]) for n, p in zip(members, params)]
            ratios = _integer_ratios(widths) if all(widths) and len(set(known)) == 1 else None
            if "ratios" in g and len(g["ratios"]) != len(members):
                raise ValueError("A current mirror needs one ratio per member")
            if ratios is not None:
                g.setdefault("ratios", ratios)
            stem = ("pmos_load" if mos[ref]["s"] in supply and {mos[n]["d"] for n in members} <= pair_drains
                    else "nmos_bias" if mos[ref]["s"] in ground and any(mos[n]["d"] in pair_tails for n in members)
                    else f"mirror_{ref}")
        else:
            sensitive.update(n for m in members for n in signals(m)
                             if n not in {p["name"] for p in request.get("pins", []) if p.get("direction") == "output"})
            stem = f"comp_{first}"
        if "id" not in g:
            candidate = stem
            while candidate in ids or candidate in declared_ids:
                candidate += "_" + first
            g["id"] = candidate
        ids.add(g["id"])
    sensitive.update(pair_drains & {t["g"] for t in mos.values()} - mirror_gates)
    pair_order = {net: (min(pair), i) for pair in symmetric for i, net in enumerate(pair)}
    return {"mos": mos, "groups": groups, "rails": {"supply": sorted(supply), "ground": sorted(ground)},
            "symmetric_nets": symmetric, "sensitive_nets": sorted(sensitive, key=lambda n: pair_order.get(n, (n, 0)))}


def _unit_array(name, params, master=None, profile=None):
    def require_one(key):
        value = params.get(key)
        if value is not None and _quantity(value) != 1:
            raise ValueError(f"{name}: MIM array does not support {key}={value!r}; use one 2x2 unit array")

    require_one("m")
    for key in ("aryX", "aryY"):
        value = params.get(key)
        if value is not None and _quantity(value) != 2:
            raise ValueError(f"{name}: {key} must be 2 for the supported MIM array")
    profile = profile or _profile_for_master(master or "")
    mim_masters = _mim_masters(profile)
    if master is not None and _master_key(master) not in mim_masters:
        return None
    lt, wt = (_quantity(params.get(field, params.get(alias))) for field, alias in (("lt", "l"), ("wt", "w")))
    if lt and wt and min(lt, wt) >= Fraction(12, 10**6):
        canonical_master = master if master and str(master).casefold().endswith("/mimcap") else None
        canonical_master = canonical_master or profile.get("device_targets", {}).get("roles", {}).get("mim", {}).get("master")
        return {"device": name, "master": canonical_master, "ary_x": 2, "ary_y": 2,
                "unit_lt_um": float(lt * 500000), "unit_wt_um": float(wt * 500000)}
    return None


def refresh_matching_contract(prior, before, after, patch, writer, bindings):
    """Scale frozen mirror ratios by the measured CDF change of each patched device."""
    validate_matching_contract(prior, before)
    if (patch.get("state") != "saved" or patch.get("before_sha256") != writer["target"]["revision_sha256"]
            or patch.get("after_sha256") != after["revision_sha256"]):
        raise ValueError("Matching refresh requires the committed CDF patch receipt")
    tag, rows = patch["readback"]
    masters = {b["instance_path"]: f"{b['master_lib']}/{b['master_cell']}" for b in bindings}
    changed = {name: dict(fields) for name, fields in rows}
    if tag != "readback" or not changed or set(changed) != masters.keys() or len(rows) != len(changed):
        raise ValueError("Matching refresh needs CDF readback for every bound instance")
    contract = deepcopy(prior)
    profile = _profile_for_master("", prior.get("pdk"))
    for g in contract["groups"]:
        if g["kind"] == "current_mirror" and set(g["members"]) & changed.keys():
            ratios = []
            for name, ratio in zip(g["members"], g["ratios"]):
                factor = Fraction(1)
                if name in changed:
                    old, new = writer["original_fields"][name], changed[name]
                    if not _WIDTH_FIELDS & old.keys() or old.keys() - new.keys():
                        raise ValueError(f"Missing coupled CDF fields for {name}")
                    w0, w1 = _effective_width(old, profile), _effective_width(new, profile)
                    if not w0 or not w1:
                        raise ValueError(f"Unresolved effective width for {name}")
                    factor = w1 / w0
                ratios.append(ratio * factor)
            g["ratios"] = _integer_ratios(ratios)
    arrays = {a["device"]: a for a in prior["capacitor_arrays"]}
    for name, params in changed.items():
        if _master_key(masters[name]) in _mim_masters(profile):
            if not ({"lt", "l"} & params.keys() and {"wt", "w"} & params.keys()):
                raise ValueError(f"Missing measured MIM dimensions for {name}")
            arrays.pop(name, None)
            if array := _unit_array(name, params, masters[name], profile):
                arrays[name] = array
    contract.update({k: after[k] for k in ("lib", "cell", "pdk")}, schematic_sha256=after["revision_sha256"],
                    capacitor_arrays=[arrays[n] for n in sorted(arrays)])
    return validate_matching_contract(contract, after)


def build_matching_contract(request, design):
    topology = analog_topology(request)
    pdk = design.get("pdk", request.get("pdk"))
    profile = _profile_for_master("", pdk)
    arrays = []
    for d in sorted(request["devices"], key=lambda d: d["name"]):
        if _master_key(d["master"]) not in _mim_masters(profile):
            continue
        if array := _unit_array(d["name"], d.get("params", {}), d.get("master"), profile):
            arrays.append(array)
    groups = [g for g in topology["groups"] if g["kind"] == "differential_pair" or "ratios" in g]
    return validate_matching_contract({
        "schema_version": 1, **{k: design[k] for k in ("lib", "cell", "pdk")},
        "schematic_sha256": design["revision_sha256"], "groups": groups, "capacitor_arrays": arrays,
        **{k: topology[k] for k in ("rails", "symmetric_nets", "sensitive_nets")}, "source": "declared_or_inferred",
    }, design)
