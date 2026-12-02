"""Connectivity-driven analog placement. Distances are micrometres unless marked SI."""
from __future__ import annotations

from collections import Counter, defaultdict
import math

from .pdk_profile import load_pdk_profile, load_pdk_profiles
from .schematic_draw import si

GRID = 0.005
# The default compatibility view is derived from the checked-in profile with
# a native MIM role.  Callers that carry a different master library are
# resolved against the corresponding profile at the point of use.
_PROFILES = load_pdk_profiles()
_DEFAULT_PROFILE = next(
    (profile for profile in _PROFILES.values()
     if profile.get("device_targets", {}).get("roles", {}).get("mim")),
    next(iter(_PROFILES.values()), None),
)


def _master_key(master):
    """Return the canonical two-component PDK master key."""
    return "/".join(str(master).lower().split("/")[:2])


def _profile_for_master(master, pdk=None):
    if pdk:
        try:
            return load_pdk_profile(pdk)
        except (FileNotFoundError, TypeError, ValueError):
            pass
    key = _master_key(master)
    for profile in _PROFILES.values():
        catalog = profile.device_catalog
        if any(_master_key(name) == key for family in catalog.values() for name in family):
            return profile
        roles = profile.get("device_targets", {}).get("roles", {})
        if any(_master_key(item.get("master", "")) == key for item in roles.values() if isinstance(item, dict)):
            return profile
    return _DEFAULT_PROFILE


def _role_masters(profile, role):
    if profile is None:
        return set()
    roles = profile.get("device_targets", {}).get("roles", {})
    item = roles.get(role)
    if isinstance(item, dict) and item.get("master"):
        return {_master_key(item["master"])}
    return set()


def _mos_masters(profile=None):
    if profile is not None:
        return _role_masters(profile, "nmos") | _role_masters(profile, "pmos")
    return _role_masters(_DEFAULT_PROFILE, "nmos") | _role_masters(_DEFAULT_PROFILE, "pmos")


def _mim_masters(profile=None):
    profile = profile or _DEFAULT_PROFILE
    result = set()
    if profile is None:
        return result
    for role in ("mim",):
        result |= _role_masters(profile, role)
    for master, item in profile.device_catalog.get("capacitors", {}).items():
        if "mim" in str(master).casefold() and isinstance(item, dict):
            result.add(_master_key(master))
    return result


MOS = {_master_key(name) for name in _mos_masters()}
MIM_MASTERS = _mim_masters()
MIM = next(
    (
        str(master)
        for master in (_DEFAULT_PROFILE.device_catalog if _DEFAULT_PROFILE is not None else {}).get("capacitors", {})
        if str(master).casefold().endswith("/mimcap")
    ),
    "",
)
MIM = MIM or str((_DEFAULT_PROFILE or {}).get("device_targets", {}).get("roles", {}).get("mim", {}).get("master", ""))
if not MIM:
    MIM = next(iter(MIM_MASTERS), "")
# A native MIM unit has a profile-declared minimum geometry.  Legacy profiles
# do not carry that optional field, so retain the historical 2 um envelope.
MIN_CTM_WIDTH = 2.0


def _number(value):
    number = si(value)
    return number if number is not None and math.isfinite(number) and number > 0 else None


def _canonical_device(device):
    profile = _profile_for_master(device.get("master", ""))
    params = dict(device.get("params", {}))
    if profile is not None:
        try:
            params = {**params, **profile.cdf_to_netlist(params)}
        except (TypeError, ValueError, KeyError):
            pass
    return {**device, "params": params}


def _canonical_devices(devices):
    return [_canonical_device(device) for device in devices]


def _count(params, key):
    aliases = {
        "fingers": ("fingers", "nf", "Fingers"),
        "simM": ("simM", "m", "mr", "MR", "Multiplier", "multi"),
        "aryX": ("aryX", "ary_x"),
        "aryY": ("aryY", "ary_y"),
    }
    value = next((params[name] for name in aliases.get(key, (key,)) if name in params), "1")
    value = _number(value)
    if value is None or not value.is_integer() or value > 4096:
        raise ValueError(f"Unsupported device count {key}")
    return int(value)


def _terms(device):
    aliases = {"source": "s", "drain": "d", "gate": "g", "body": "b", "bulk": "b"}
    return {aliases.get(k.lower(), k.lower()): v for k, v in device["terminals"].items()}


def cap_array(device, spec=None, grid=GRID):
    """Project a single plate or four already-netlisted parallel units onto one native array."""
    profile = _profile_for_master(device.get("master", ""))
    mim_masters = _mim_masters(profile)
    if _master_key(device.get("master", "")) not in mim_masters:
        if spec:
            raise ValueError("A MIM array must identify a profile-declared native capacitor")
        return None
    device = _canonical_device(device)
    params = device["params"]
    dims = [_number(params.get(key, params.get(alias))) for key, alias in (("lt", "l"), ("wt", "w"))]
    if None in dims:
        if spec:
            raise ValueError("An array requires literal MIM dimensions")
        return None
    length, width = [v * 1e6 for v in dims]
    nx, ny, count = [_count(params, k) for k in ("aryX", "aryY", "m")]
    # Existing native arrays already encode their unit dimensions.
    if (nx, ny) != (1, 1):
        if (nx, ny, count) != (2, 2, 1):
            if spec:
                raise ValueError("Conflicting existing MIM array")
            return None
        count = 4
    if count not in (1, 4) or not spec and min(length, width) * (2 if count == 4 else 1) < 12 - 1e-9:
        if spec:
            raise ValueError("MIM array multiplicity conflicts with the schematic")
        return None
    spec = spec or {}
    default_master = (
        profile.get("device_targets", {}).get("roles", {}).get("mim", {}).get("master", MIM)
        if profile is not None
        else MIM
    )
    if ((spec.get("ary_x", 2), spec.get("ary_y", 2)) != (2, 2)
            or _master_key(spec.get("master", default_master)) not in mim_masters):
        raise ValueError("Only balanced native 2 by 2 MIM arrays are supported")
    original = (length, width) if count == 1 else (length * 2, width * 2)
    units = []
    for key, total in zip(("unit_lt_um", "unit_wt_um"), original):
        value = float(spec.get(key, total / 2))
        unit = round(math.floor(value / grid + 0.5) * grid, 9)
        # A pre-netlisted array must retain the exact CDL unit dimensions.
        if unit < MIN_CTM_WIDTH:
            raise ValueError("MIM unit violates CTM.W.1 minimum width from the selected profile")
        if abs(unit * 2 - total) > grid + 1e-9 or count == 4 and abs(unit - total / 2) > 1e-8:
            raise ValueError("MIM array dimensions conflict with the source CDL geometry")
        units.append(unit)
    if abs(4 * math.prod(units) / math.prod(original) - 1) > 0.05:
        raise ValueError("Quantized MIM area differs from the target by over five percent")
    return {"device": device["name"], "unit_lt_um": units[0], "unit_wt_um": units[1],
            "ary_x": 2, "ary_y": 2, "source_m": count, "original_um": original}


def schematic_array_devices(devices):
    """Netlist the same four parallel units in the saved source before pre-sim and auCdl."""
    result = []
    for device in devices:
        array = cap_array(device)
        if array and array["source_m"] == 1:
            params = {key: value for key, value in device["params"].items() if key not in {"l", "w", "lt", "wt"}}
            device = {**device, "params": {**params, "lt": f'{array["unit_lt_um"]:.12g}u',
                                          "wt": f'{array["unit_wt_um"]:.12g}u', "m": "4"}}
        result.append(device)
    return result


def infer_groups(devices):
    devices = _canonical_devices(devices)
    mirrors, tails = defaultdict(list), defaultdict(list)
    for device in devices:
        profile = _profile_for_master(device.get("master", ""))
        if _master_key(device.get("master", "")) not in _mos_masters(profile):
            continue
        t = _terms(device)
        if not all(t.get(k) for k in "dgsb"):
            continue
        identity = (_master_key(device["master"]), t["s"], t["b"])
        tails[identity].append(device)
        mirrors[(*identity, t["g"])].append(device)
    groups, pairs = [], []
    # A tail is a shared internal source, not a supply/source-bulk tie.
    for (_, source, bulk), members in sorted(tails.items()):
        if source == bulk or len(members) != 2:
            continue
        a, b = sorted(members, key=lambda d: d["name"])
        ta, tb = _terms(a), _terms(b)
        if (ta["g"] == tb["g"] or ta["d"] == tb["d"] or ta["g"] == ta["d"] or tb["g"] == tb["d"]
                or any(_number(a["params"].get(k)) != _number(b["params"].get(k)) for k in ("w", "l"))
                or any(_count(a["params"], k) != _count(b["params"], k) for k in ("fingers", "simM"))):
            continue
        names = [a["name"], b["name"]]
        groups.append({"id": "diff_" + names[0], "kind": "differential_pair", "members": names,
                       "shared_net": source})
        pairs.append([ta["g"], tb["g"]])
    for (_, source, _, gate), members in sorted(mirrors.items()):
        refs = [d for d in members if _terms(d)["d"] == gate]
        if len(members) > 1 and len(refs) == 1:
            rest = sorted((d for d in members if d != refs[0]), key=lambda d: (
                (_number(d["params"].get("w")) or 0) * _count(d["params"], "fingers") * _count(d["params"], "simM"),
                d["name"]))
            names = [d["name"] for d in [*refs, *rest]]
            widths = [(_number(d["params"].get("w")) or 0) * _count(d["params"], "fingers") *
                      _count(d["params"], "simM") for d in [*refs, *rest]]
            ratios = [round(w/widths[0], 9) for w in widths] if all(widths) else []
            groups.append({"id": "mirror_" + names[0], "kind": "current_mirror", "members": names,
                           "ratios": ratios, "reference": names[0], "shared_net": source})
    return groups, pairs


def matching_plan(devices, contract=None, *, grid=GRID):
    devices = _canonical_devices(devices)
    by_name = {d["name"]: d for d in devices}
    if len(by_name) != len(devices) or not 0 < grid <= 1:
        raise ValueError("Invalid OA placement inventory or manufacturing grid")
    if contract is None:
        groups, pairs = infer_groups(devices)
        capacitor_specs = []
    else:
        if not isinstance(contract, dict):
            raise ValueError("Matching contract must be an object")
        groups = contract.get("groups", [])
        pairs = contract.get("symmetric_nets", [])
        capacitor_specs = contract.get("capacitor_arrays", [])
        if not isinstance(groups, list) or not isinstance(pairs, list) or not isinstance(capacitor_specs, list):
            raise ValueError("Matching contract groups, nets and capacitor arrays must be lists")
    declared = {}
    for spec in capacitor_specs:
        if not isinstance(spec, dict) or not isinstance(spec.get("device"), str):
            raise ValueError("MIM array entries require a device name")
        if spec["device"] in declared:
            raise ValueError("Duplicate MIM array device")
        declared[spec["device"]] = spec
    if not declared.keys() <= by_name.keys():
        raise ValueError("MIM array refers to a missing schematic instance")
    used, rows, splits, neighbors, checked_groups = set(), [], {}, [], []
    gates = []
    def add_row(names, indexes, orientations, shared=None):
        rows.append(list(zip(names, indexes, orientations)))
        for i in range(0, len(names) - 1, 2):
            if shared:
                neighbors.append([names[i], indexes[i], names[i+1], indexes[i+1], shared])
    # Input devices and their drain-connected active load share the placement axis.
    diff_drains = {_terms(by_name[n]).get("d") for g in groups if g["kind"] == "differential_pair"
                   for n in g["members"] if n in by_name}
    def priority(group):
        if group["kind"] == "differential_pair":
            return 0
        return 1 if any(_terms(by_name[n]).get("d") in diff_drains for n in group["members"] if n in by_name) else 2
    for group in sorted(groups, key=priority):
        kind, names = group["kind"], group["members"]
        if kind not in {"differential_pair", "current_mirror"}:
            continue
        if (not isinstance(names, list) or len(names) < 2 or len(names) != len(set(names)) or used.intersection(names)
                or not set(names) <= by_name.keys()):
            raise ValueError("Invalid or overlapping analog matching group")
        members = [by_name[n] for n in names]
        terms = [_terms(d) for d in members]
        shared = terms[0].get("s")
        canonical_master = _master_key(members[0].get("master", ""))
        if (not shared or any(_master_key(d.get("master", "")) != canonical_master
                              or canonical_master not in _mos_masters(_profile_for_master(members[0].get("master", "")))
                              for d in members)
                or any(t.get("s") != shared or t.get("b") != terms[0].get("b") for t in terms)
                or group.get("shared_net", shared) != shared):
            raise ValueError("Analog group disagrees with OA master or common source/body")
        used.update(names)
        checked_groups.append({**group, "shared_net": shared})
        if kind == "differential_pair":
            params = [dev["params"] for dev in members]
            if (len(names) != 2 or terms[0].get("g") == terms[1].get("g") or terms[0].get("d") == terms[1].get("d")
                    or any(_number(params[0].get(k)) != _number(params[1].get(k)) for k in ("w", "l"))
                    or any(_count(params[0], k) != _count(params[1], k) for k in ("fingers", "simM"))):
                raise ValueError("A differential pair requires equal native units and distinct gates and drains")
            specs = []
            for dev in members:
                p = dev["params"]
                nf, mult = _count(p, "fingers"), _count(p, "simM")
                w = (_number(p.get("w")) or 0) * 1e6
                if mult % 2 == 0:
                    spec = ("simM", str(mult // 2))
                elif nf % 2 == 0:
                    spec = ("fingers", str(nf // 2))
                elif w and abs(w / (2 * grid) - round(w / (2 * grid))) < 1e-6:
                    spec = ("w", f"{w/2:.12g}u")
                else:
                    spec = None
                specs.append(spec)
            if specs[0] and specs[0] == specs[1]:
                splits.update(zip(names, specs))
                add_row(names, [0, 0], ["R0", "MY"], shared)
                add_row(names[::-1], [1, 1], ["R0", "MY"], shared)
            else:
                add_row(names, [0, 0], ["R0", "MY"], shared)
            gates.extend([[name, t["g"]] for name, t in zip(names, terms)])
        else:
            if len({t.get("g") for t in terms}) != 1:
                raise ValueError("Mirror members must share their gate")
            if ratios := group.get("ratios"):
                widths = [(_number(d["params"].get("w")) or 0) * _count(d["params"], "fingers") *
                          _count(d["params"], "simM") for d in members]
                if (len(ratios) != len(widths) or not all(widths) or not all(_number(r) for r in ratios)
                        or not all(math.isclose(w/widths[0], float(r)/float(ratios[0]), rel_tol=1e-6)
                                   for w,r in zip(widths, ratios))):
                    raise ValueError("Mirror ratios disagree with the saved effective widths")
            add_row(names, [0]*len(names), ["R0" if i%2 == 0 else "MY" for i in range(len(names))], shared)
    remaining = sorted(by_name.keys() - used)
    mos_keys = set().union(*(_mos_masters(_profile_for_master(d.get("master", ""))) for d in devices))
    for group in ([n for n in remaining if _master_key(by_name[n].get("master", "")) in mos_keys],
                  [n for n in remaining if _master_key(by_name[n].get("master", "")) not in mos_keys]):
        if group:
            add_row(group, [0]*len(group), ["R0"]*len(group))
    diffusion = {}
    for row in rows:
        for (a, _, _), (b, _, _) in zip(row, row[1:]):
            da, db = by_name[a], by_name[b]
            ta, tb = _terms(da), _terms(db)
            if (_master_key(da.get("master", "")) == _master_key(db.get("master", ""))
                    and _master_key(da.get("master", "")) in mos_keys
                    and ta.get("b") and ta["b"] == tb.get("b")):
                nets = sorted(({ta.get("s"), ta.get("d")} & {tb.get("s"), tb.get("d")}) - {None})
                if nets:
                    diffusion[tuple(sorted((a,b)))] = nets
    net_names = {net for d in devices for net in d["terminals"].values()}
    if any(not isinstance(p, (tuple, list)) or len(p) != 2 or p[0] == p[1] or not set(p) <= net_names for p in pairs):
        raise ValueError("Invalid symmetric net pair in matching contract")
    arrays = [a for n, d in by_name.items() if (a := cap_array(d, declared.get(n), grid))]
    return {"rows": rows, "splits": splits, "neighbors": neighbors, "gate_pins": gates,
            "groups": checked_groups, "symmetric_nets": pairs, "capacitor_arrays": arrays,
            "diffusion_neighbors": [[a,b,nets] for (a,b),nets in diffusion.items()]}


def placement_coordinates(rows, sizes, grid, gap):
    """Center rows on x=0. Sizes are the post-callback oriented OA bounds of each unit."""
    y = 0
    result = []
    gap_ticks = math.ceil(gap / grid - 1e-9)
    for row in rows:
        widths = [math.ceil(sizes[name][0] / grid - 1e-9) for name in row]
        height = max(math.ceil(sizes[name][1] / grid - 1e-9) for name in row)
        x = -(sum(widths) + gap_ticks*(len(row)-1)) // 2
        for name, width in zip(row, widths):
            result.append((name, round(x*grid, 9), round(y*grid, 9)))
            x += width + gap_ticks
        y += height + gap_ticks
    return result


def _centerline_length(rects):
    # A square landing adds no centerline. Union overlapping collinear segments after
    # removing the half-width end caps from each saved rectangular conductor.
    lines = defaultdict(list)
    for layer, (low, high) in rects:
        dx, dy = high[0] - low[0], high[1] - low[1]
        axis = int(dy > dx)
        half_width = min(dx, dy)/2
        start, end = low[axis]+half_width, high[axis]-half_width
        if end > start+1e-9:
            center = round((low[1-axis]+high[1-axis])/2, 9)
            lines[(layer, axis, center)].append((start, end))
    total = 0.0
    for intervals in lines.values():
        last = -math.inf
        for start, end in sorted(intervals):
            total += max(0.0, end-max(start, last))
            last = max(last, end)
    return round(total, 9)


def matching_metrics(groups, pairs, boxes, mapping, figures, vias, arrays, bounds=None):
    """Measure saved OA boxes and conductor rectangles; missing unit or route data stays unknown."""
    by_name = dict(boxes)
    centroids = {}
    for group in groups:
        if group["kind"] != "differential_pair":
            continue
        unit_sets = [[by_name[name] for name in mapping.get(n, ()) if name in by_name] for n in group["members"]]
        if len(unit_sets) != 2 or not all(unit_sets):
            continue
        def center(units):
            return [sum((box[0][a] + box[1][a])/2 for box in units) / len(units) for a in (0, 1)]
        centroids[group["id"]] = round(math.dist(*map(center, unit_sets)), 9)
    deltas = {}
    for a, b in pairs:
        lengths, proxy, layers, counts = [], [], [], []
        for n in (a, b):
            rects = [(layer, box) for net, layer, box, solid in figures if net == n and solid]
            # Same bbox-long-edge convention as iter_22, including pin metal and via enclosures.
            proxy.append(round(sum(max(hi-lo for lo, hi in zip(*box)) for _, box in rects), 9))
            lengths.append(_centerline_length(rects))
            layers.append(sorted(set(layer for layer, _ in rects)))
            counts.append(Counter("/".join(names) for net, names, _ in vias if net == n))
        delta = round(abs(lengths[0] - lengths[1]), 9)
        relative = delta/min(lengths) if min(lengths) > 0 else None
        deltas["/".join((a,b))] = {"nets": [a, b], "lengths_um": lengths, "bbox_long_edges_um": proxy,
                                 "absolute_um": delta, "relative": relative,
                                 "layers": layers, "via_counts": list(map(dict, counts)),
                                 "matched": relative is not None and relative <= .1 and
                                            layers[0] == layers[1] and counts[0] == counts[1]}
    return {"centroid_deltas_um": centroids, "symmetric_net_deltas": deltas, "mim_array_summary": arrays,
            "bbox_area_um2": None if not bounds else round(math.prod(hi-lo for lo, hi in zip(*bounds)), 9)}


def place_units(plan, inventory, grid, gap):
    """Resolve source names to actual draft PCells after the callbacks changed their bounds."""
    units = defaultdict(list)
    sizes, source_right, owner = {}, {}, {}
    for source, name, bbox, left, right in inventory:
        units[source].append(name)
        owner[name] = source
        sizes[name] = tuple(float(hi)-float(lo) for lo, hi in zip(*bbox))
        source_right[name] = (left, right)
    for members in units.values():
        members.sort()
    rows, orientations, neighbors = [], {}, []
    legal = {frozenset((a,b)): set(nets) for a,b,nets in plan["diffusion_neighbors"]}
    for a, _, b, _, net in plan["neighbors"]:
        legal[frozenset((a,b))] = {net}
    for row in plan["rows"]:
        if len(row) == 2 and all(source in plan["splits"] for source, _, _ in row):
            members = [units[source] for source, _, _ in row]
            count = len(members[0])
            if len(members[1]) != count or count < 2 or count % 2:
                raise ValueError("Differential pair needs an even matched inventory")
            physical_rows = [[group[ix] for group in members] for ix in range(row[0][1], count, 2)]
        else:
            physical_rows = [[n for source, _, _ in row for n in units[source]]]
        for physical in physical_rows:
            if not physical:
                raise ValueError("Missing native placement unit")
            rows.append(physical)
            row_orientation = {source: orient for source, _, orient in row}
            for name in physical:
                orientations[name] = row_orientation[owner[name]]
            def facing_edges(first_mirrored):
                edges = []
                for i, (left, right) in enumerate(zip(physical, physical[1:])):
                    side = (i + first_mirrored) % 2
                    net = source_right[left][1-side]
                    allowed = legal.get(frozenset((owner[left], owner[right])), set())
                    if net in allowed and source_right[right][1-side] == net:
                        edges.append((left, right, net))
                return edges

            first_mirrored, edges = max(enumerate((facing_edges(0), facing_edges(1))),
                                        key=lambda item: len(item[1]))
            if edges:
                for i, name in enumerate(physical):
                    orientations[name] = "MY" if (i+first_mirrored) % 2 else "R0"
                # An instance can participate in only one concurrent lxChain trial.
                previous = None
                for left, right, net in edges:
                    if previous != left:
                        neighbors.append((left, right, net))
                        previous = right
    coordinates = placement_coordinates(rows, sizes, grid, gap)
    return {"positions": [(n, x, y, orientations[n]) for n,x,y in coordinates], "neighbors": neighbors}
