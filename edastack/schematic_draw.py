"""Draw a compact, readable transistor-level schematic and a functional symbol.

Devices specify their masters, parameters and terminal nets. With automatic placement,
source-coupled pairs, mirrors and compensation networks determine the signal flow.
Their rail and signal trees route around symbol geometry. Manually positioned drawings
retain the short-wire and label policy unless the caller selects continuous trunks.

Coordinates are schematic user units on the 0.0625 grid. Master geometry (terminal points,
device body and parameter-text boxes) is read from the symbols in Virtuoso (masters_skill).
"""
from __future__ import annotations

from collections import defaultdict
from heapq import heappop, heappush
import math
from pathlib import PurePosixPath
import re
from dataclasses import dataclass, field
from uuid import uuid4

from .matching_contract import (
    DRAW_PROPERTIES,
    MOS_TERMINAL,
    SUPPLY_BOTTOM,
    SUPPLY_TOP,
    analog_topology,
    mos_connections,
    si,
)
from .pdk_profile import (
    ANALOGLIB_CDF_SPECS,
    PdkProfileV2,
    analoglib_master_hint,
    cdf_parameter_hint,
    check_silent_traps,
    infer_mos_role,
    infer_pdk_profile_for_master,
    load_pdk_profile,
    load_pdk_profiles,
    mos_dimension_bounds,
    valid_cdf_parameters_for_master,
)

GRID = 0.0625
PITCH_X, PITCH_Y = 1.5, 1.0   # one device with its parameter text, plus a wiring corridor
MARGIN = 0.75                 # ports and rails sit this far outside the devices
STUB = 0.25
MAX_WIRE = 3.0                # a longer connection gets net labels instead: local wires only, no page-wide runs
EPS = 1e-6
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}(?:<[0-9]+(?::[0-9]+)?>)?\Z")
NET = re.compile(r"^(?:0|[A-Za-z][A-Za-z0-9_<>:]{0,62}!?)\Z")   # gnd! and vdd! are global nets
MASTER = re.compile(r"^[A-Za-z0-9_.-]{1,80}/[A-Za-z0-9_.-]{1,80}\Z")
DRAW_MASTER = re.compile(r"^[A-Za-z0-9_.-]{1,80}(?:/[A-Za-z0-9_.-]{1,80}){1,2}\Z")
CELLVIEW_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,200}\Z")
_TERMINAL_UNQUOTED = re.compile(r"^[A-Za-z0-9_+-][A-Za-z0-9_<>:\[\]+-]{0,127}!?\Z")
_TERMINAL_DQUOTED = re.compile(r'^"[A-Za-z0-9_<>:+-]{1,127}!?"\Z')
_TERMINAL_SQUOTED = re.compile(r"^'[A-Za-z0-9_<>:+-]{1,127}!?'\Z")
_DESIGN_VAR_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
VALUE = re.compile(r"^[-+0-9A-Za-z_.*/()& ]{1,40}\Z")
ORIENTS = ("R0", "R90", "R180", "R270", "MX", "MY", "MXR90", "MYR90")
SHAPES = ("comparator", "amplifier", "box")
# The adapter expands this map into the native draw tool's input schema.
GROUND_REFERENCE_PROPERTIES = {
    **DRAW_PROPERTIES,
    "purpose": {"type": "string", "minLength": 1, "description": "Use testbench to declare a simulation testbench."},
    "allow_floating_ground": {"type": "boolean", "default": False},
}

_STIMULUS_MASTERS = {"analoglib/" + cell for cell in (
    "vdc", "vac", "vpulse", "vsin", "vsource", "idc", "ipulse", "isource",
)}
_VOLTAGE_SOURCE_MASTERS = {"analoglib/" + cell for cell in ("vdc", "vac", "vpulse", "vsin", "vsource")}
_SHORT_ELEMENT_MASTERS = {"analoglib/short", "basic/cds_thru", "analoglib/iprobe"}
_GROUND_MASTERS = {"analoglib/gnd", "basic/gnd"}
_VDD_TIE_MASTERS = {"analoglib/vdd", "basic/vdd"}
_GROUND_TIE_MASTERS = {"analoglib/gnd", "basic/gnd", "analoglib/vss", "basic/vss"}
_GLOBAL_TIE_MASTERS = _GROUND_TIE_MASTERS | _VDD_TIE_MASTERS
_POSITIVE_GEOM_KEYS = frozenset({
    "w", "wf", "fw", "l", "lt", "wt", "fingers", "nf", "m", "mr", "simm", "multi", "multiplier",
    "c", "r", "total width (m)", "length (m)", "finger width", "wfg",
    "wfinger", "sfinger", "lfinger", "nfinger", "wr", "lr", "nr", "sp",
})
_INTEGER_COUNT_KEYS = frozenset({"fingers", "nf", "nfinger", "nr"})
_MOS_NMOS_RE = re.compile(r"^(?:nch|nmos|nfet|n12|n18|n25|n33|n_18|n_33)", re.I)
_MOS_PMOS_RE = re.compile(r"^(?:pch|pmos|pfet|p12|p18|p25|p33|p_18|p_33)", re.I)
_EXTRA_GROUND_RE = re.compile(r"^[ADPS]GND\w*!?$", re.I)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _validate_cellview_name(value, label: str) -> str:
    if (not isinstance(value, str) or not value or _has_control_chars(value)
            or ".." in value or value in {".", ".."} or not CELLVIEW_NAME.fullmatch(value)):
        raise ValueError(f"{label} {value!r} must be a valid cellview identifier without path traversal or control characters")
    return value


def _validate_master_name(value, owner: str) -> str:
    if (not isinstance(value, str) or _has_control_chars(value)
            or not DRAW_MASTER.fullmatch(value)
            or any(seg in {".", ".."} or ".." in seg for seg in value.split("/"))):
        raise ValueError(f"{owner}: master must be lib/cell or lib/cell/symbol_view without path traversal")
    return value


def _is_top_rail(net: str) -> bool:
    return isinstance(net, str) and bool(SUPPLY_TOP.match(net))


def _is_bottom_rail(net: str) -> bool:
    return isinstance(net, str) and (net == "0" or bool(SUPPLY_BOTTOM.match(net)))


def _two_terminal_nets(nets: dict) -> tuple[str | None, str | None]:
    plus_net = minus_net = None
    unlabeled: list[str] = []
    for term, net in nets.items():
        if net == "NC":
            continue
        cleaned = str(term).strip().strip('"\'').casefold()
        pol = _POLARITY.get(cleaned)
        if pol == "+" and plus_net is None:
            plus_net = net
        elif pol == "-" and minus_net is None:
            minus_net = net
        else:
            unlabeled.append(net)
    if plus_net is None and unlabeled:
        plus_net = unlabeled.pop(0)
    if minus_net is None and unlabeled:
        minus_net = unlabeled.pop(0)
    return plus_net, minus_net


def _check_supply_shorts(devices: list[dict]) -> None:
    """Detect direct voltage-source shorts, 0-ohm supply-ground shorts, and rail-pin aliases."""
    dc_sources: dict[tuple[str, str], tuple[str, float]] = {}
    shorted_pairs: dict[frozenset[str], str] = {}
    dc_edges: list[tuple[str, str, str, float]] = []

    for dev in devices:
        name = dev["name"]
        master_key = "/".join(dev["master"].casefold().split("/")[:2])
        nets = dev["nets"]
        params = dev.get("params") or {}

        # 1. Global tie symbols must not be tied to the opposite supply rail.
        if master_key in _VDD_TIE_MASTERS:
            for net in nets.values():
                if net != "NC" and _is_bottom_rail(net):
                    raise ValueError(f"{name}: direct supply-ground short — VDD tie connected to ground rail {net!r}")
        elif master_key in _GROUND_TIE_MASTERS:
            for net in nets.values():
                if net != "NC" and _is_top_rail(net):
                    raise ValueError(f"{name}: direct supply-ground short — ground/VSS tie connected to supply rail {net!r}")

        # 2. Ideal voltage sources: self-short, node-0 alias short, 0V rail short, or parallel KVL conflict.
        if master_key in _VOLTAGE_SOURCE_MASTERS:
            a, b = _two_terminal_nets(nets)
            if a is not None and b is not None:
                if a == b:
                    raise ValueError(f"{name}: direct voltage-source short — both terminals connected to net {a!r}")
                if {a.casefold(), b.casefold()} == {"gnd!", "0"}:
                    raise ValueError(f"{name}: direct voltage-source short across equivalent ground nodes ({a!r}, {b!r})")
                vdc_raw = params.get("vdc", params.get("dc", params.get("voltage")))
                vdc = si(vdc_raw) if vdc_raw is not None else None
                has_nonzero_ac_or_tran = any(
                    (val := si(params.get(k))) is not None and abs(val) > 0
                    for k in ("acm", "acmag", "mag", "va", "ampl", "amp", "amplitude", "v1", "v2", "val0", "val1")
                )
                is_zero_vdc = (
                    master_key in {"analoglib/vdc", "analoglib/vsource"}
                    and not has_nonzero_ac_or_tran
                    and (vdc == 0.0)
                )
                if is_zero_vdc and ((_is_top_rail(a) and _is_bottom_rail(b)) or (_is_bottom_rail(a) and _is_top_rail(b))):
                    raise ValueError(f"{name}: direct supply-ground short — 0V source shorts {a!r} to {b!r}")
                if master_key in {"analoglib/vdc", "analoglib/vsource"} and vdc is not None and math.isfinite(vdc):
                    pair_key = (a, b) if a <= b else (b, a)
                    signed_v = vdc if a <= b else -vdc
                    prev = dc_sources.get(pair_key)
                    if prev is not None and not math.isclose(prev[1], signed_v, rel_tol=1e-6, abs_tol=1e-9):
                        raise ValueError(
                            f"{name}: conflicting ideal voltage source short across ({a!r}, {b!r}) with {prev[0]}"
                        )
                    dc_sources[pair_key] = (name, signed_v)
                    dc_edges.append((name, a, b, vdc))
                if is_zero_vdc:
                    shorted_pairs[frozenset((a, b))] = name

        # 3. Zero-ohm resistor or explicit short element between supply and ground rails.
        is_zero_res = master_key == "analoglib/res" and (si(params.get("r")) == 0.0)
        if is_zero_res or master_key in _SHORT_ELEMENT_MASTERS:
            a, b = _two_terminal_nets(nets)
            if a is not None and b is not None:
                if (_is_top_rail(a) and _is_bottom_rail(b)) or (_is_bottom_rail(a) and _is_top_rail(b)):
                    raise ValueError(f"{name}: direct supply-ground short — 0-ohm path between {a!r} and {b!r}")
                if a != b:
                    shorted_pairs[frozenset((a, b))] = name

        # 4. Device / subcircuit with explicit supply and ground pins shorted to the same net or swapped across rails.
        top_terms = [(t, n) for t, n in nets.items() if n != "NC" and _is_top_rail(str(t).strip().strip('"\''))]
        bot_terms = [(t, n) for t, n in nets.items() if n != "NC" and _is_bottom_rail(str(t).strip().strip('"\''))]
        for top_t, top_n in top_terms:
            if _is_bottom_rail(top_n):
                raise ValueError(
                    f"{name}: direct supply-ground short — supply terminal {top_t!r} connected to ground rail {top_n!r}"
                )
            for bot_t, bot_n in bot_terms:
                if top_n == bot_n:
                    raise ValueError(
                        f"{name}: direct supply-ground short — supply terminal {top_t!r} and ground terminal {bot_t!r} "
                        f"share identical net {top_n!r}"
                    )
        for bot_t, bot_n in bot_terms:
            if _is_top_rail(bot_n):
                raise ValueError(
                    f"{name}: direct supply-ground short — ground terminal {bot_t!r} connected to supply rail {bot_n!r}"
                )

    # 5. Any nonzero DC voltage source directly paralleled with a 0-ohm short element.
    for name, a, b, vdc in dc_edges:
        if abs(vdc) > 0 and (short_dev := shorted_pairs.get(frozenset((a, b)))):
            raise ValueError(
                f"{name}: direct voltage-source short — nonzero source ({vdc:g} V) across ({a!r}, {b!r}) "
                f"is shorted by {short_dev}"
            )


def _is_ground_rail_for_bulk(net: str) -> bool:
    return _is_bottom_rail(net) or (isinstance(net, str) and bool(_EXTRA_GROUND_RE.match(net)))


def _infer_mos_polarity(master: str, profile: PdkProfileV2 | None = None, *, family: str = "") -> str | None:
    role = infer_mos_role(master, profile, family=family)
    if role in {"nmos", "pmos"}:
        return role
    cell = str(master or "").split("/")[-1]
    if len(str(master or "").split("/")) >= 2:
        cell = str(master or "").split("/")[1]
    if _MOS_NMOS_RE.match(cell):
        return "nmos"
    if _MOS_PMOS_RE.match(cell):
        return "pmos"
    return None


def _check_reversed_mos_bulk(devices: list[dict], pdk_profile: PdkProfileV2 | None = None) -> None:
    """Reject reversed MOS bulk-to-supply ties (NMOS bulk -> VDD*, PMOS bulk -> VSS*/GND*/0)."""
    profiles = None
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        name = dev.get("name", "?")
        master = str(dev.get("master", ""))
        nets = dev.get("nets") or dev.get("connections") or {}
        if not isinstance(nets, dict) or not nets:
            continue
        profile = pdk_profile
        entry: dict = {}
        if profile is not None:
            try:
                entry = dict(profile.device_entry(master))
            except ValueError:
                entry = {}
        else:
            if profiles is None:
                profiles = load_pdk_profiles()
            profile, raw_entry = infer_pdk_profile_for_master(master, profiles)
            entry = dict(raw_entry) if raw_entry else {}
        family = str(dev.get("family", entry.get("family", ""))).casefold()
        pol = _infer_mos_polarity(master, profile, family=family)
        if pol not in {"nmos", "pmos"}:
            continue
        bulk_entries: list[tuple[str, str]] = []
        source_net = None
        for term, net in nets.items():
            cleaned = str(term).strip().strip('"\'').casefold()
            if cleaned in {"b", "bulk", "body"} and net != "NC":
                bulk_entries.append((str(term), str(net)))
            elif cleaned in {"s", "source"} and net != "NC":
                source_net = str(net)
        # Defer duplicate bulk aliases (e.g. both "bulk" and "B") to _terminal_nets duplicate check.
        if len(bulk_entries) != 1:
            continue
        bulk_term, bulk_net = bulk_entries[0]
        # Connecting bulk directly to source (B == S) or to an isolated bias net is allowed.
        if source_net is not None and bulk_net == source_net:
            continue
        if pol == "nmos" and _is_top_rail(bulk_net):
            raise ValueError(
                f"Reversed MOS bulk polarity on {name}: NMOS bulk terminal {bulk_term!r} connected to "
                f"positive supply net {bulk_net!r} (forward-biases source/drain junctions; tie NMOS bulk "
                f"to ground or source per PDK CDF bulk rules)"
            )
        if pol == "pmos" and _is_ground_rail_for_bulk(bulk_net):
            raise ValueError(
                f"Reversed MOS bulk polarity on {name}: PMOS bulk terminal {bulk_term!r} connected to "
                f"ground net {bulk_net!r} (forward-biases source/drain junctions; tie PMOS bulk "
                f"to positive supply or source per PDK CDF bulk rules)"
            )


def _format_si_bound(val: float | None) -> str:
    if val is None:
        return "unbounded"
    if abs(val) < 1e-6:
        return f"{val * 1e9:g}n ({val:g} m)"
    if abs(val) < 1e-3:
        return f"{val * 1e6:g}u ({val:g} m)"
    return f"{val:g} m"


def validate_device_pdk_bounds(devices: list[dict], pdk_profile: PdkProfileV2 | None = None) -> None:
    """Reject non-positive and extreme out-of-range numeric dimensions for known PDK masters."""
    profiles = None
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        name = dev["name"]
        master = str(dev.get("master", ""))
        params = dev.get("params")
        if not isinstance(params, dict) or not params:
            continue

        # 1. Universal non-positive numeric geometry / passive sizing guard (skips design variable identifiers).
        for key, raw in params.items():
            key_cf = str(key).casefold()
            if key_cf not in _POSITIVE_GEOM_KEYS:
                continue
            text = str(raw).strip()
            if _DESIGN_VAR_IDENT.fullmatch(text):
                continue
            num = si(text)
            if num is not None:
                if not math.isfinite(num) or num <= 0:
                    raise ValueError(f"{name}.{key}: dimension/value {raw!r} must be a positive finite number")
                if key_cf in _INTEGER_COUNT_KEYS and (num < 1 or not num.is_integer()):
                    raise ValueError(f"{name}.{key}: finger count {raw!r} must be a positive integer")

        # 2. PDK-aware MOS bounds (explicit profile or inferred from master lib/cell).
        profile = pdk_profile
        entry: dict = {}
        if profile is not None:
            try:
                entry = dict(profile.device_entry(master))
            except ValueError:
                entry = {}
        else:
            if profiles is None:
                profiles = load_pdk_profiles()
            profile, raw_entry = infer_pdk_profile_for_master(master, profiles)
            entry = dict(raw_entry) if raw_entry else {}
        if profile is None:
            continue

        family = str(dev.get("family", entry.get("family", ""))).casefold()
        role_name = infer_mos_role(master, profile, family=family)
        if role_name not in {"nmos", "pmos"} and family not in {"nmos", "pmos", "mos"}:
            continue
        roles = profile.data.get("device_targets", {}).get("roles", {})
        role = roles.get(role_name, {}) if isinstance(roles, dict) else {}
        if not isinstance(role, dict):
            role = {}

        cdf = profile.cdf_mapping("mos")
        pdk_id = profile.pdk_id

        # Check fingers
        f_val = None
        for fk in ("fingers", "nf", "Fingers", cdf.get("fingers")):
            if fk and fk in params:
                text = str(params[fk]).strip()
                if not _DESIGN_VAR_IDENT.fullmatch(text):
                    f_val = si(text)
                    if f_val is not None:
                        role_max_f = role.get("max_fingers")
                        limit_f = int(role_max_f) if isinstance(role_max_f, (int, float)) and role_max_f > 1 else 128
                        if f_val < 1 or not f_val.is_integer() or f_val > limit_f:
                            raise ValueError(
                                f"{name}.{fk}: {raw_str(params[fk])} exceeds {pdk_id} valid fingers range [1, {limit_f}]"
                            )
                break

        # Check multiplier
        for mk in ("m", "mr", "simM", "multi", "multiplier", "Multiplier",
                   cdf.get("multiplier"), cdf.get("netlist_multiplier_attr")):
            if mk and mk in params:
                text = str(params[mk]).strip()
                if not _DESIGN_VAR_IDENT.fullmatch(text):
                    m_val = si(text)
                    if m_val is not None and (m_val < 1 or m_val > 10000):
                        raise ValueError(
                            f"{name}.{mk}: {raw_str(params[mk])} outside {pdk_id} valid multiplier range [1, 10000]"
                        )
                break

        # Check length l
        min_l, max_l = role.get("min_l_m"), role.get("max_l_m")
        lo_l, hi_l = mos_dimension_bounds(role, "l")
        for lk in ("l", "L", "Length (M)", cdf.get("length")):
            if lk and lk in params:
                text = str(params[lk]).strip()
                if not _DESIGN_VAR_IDENT.fullmatch(text):
                    l_val = si(text)
                    if l_val is not None:
                        if lo_l is not None and l_val < lo_l:
                            raise ValueError(
                                f"{name}.{lk}: {text} is below {pdk_id} valid range "
                                f"[{_format_si_bound(min_l)}, {_format_si_bound(hi_l)}]"
                            )
                        if hi_l is not None and l_val > hi_l:
                            raise ValueError(
                                f"{name}.{lk}: {text} exceeds {pdk_id} upper bound for valid range "
                                f"[{_format_si_bound(min_l)}, {_format_si_bound(hi_l)}]"
                            )
                break

        # Check width w / wf / fw
        min_w, max_w = role.get("min_w_m"), role.get("max_w_m")
        lo_w, hi_w = mos_dimension_bounds(role, "w")
        fingers_mult = int(f_val) if f_val is not None and f_val >= 1 else 1
        is_total_mode = (profile.cdf.get("width_mode") == "total")
        total_w_keys = {"w", "W", "Total Width (M)", cdf.get("total_width")}
        for wk in dict.fromkeys(("w", "W", "wf", "fw", "Wfg", "Total Width (M)", "Finger Width",
                                 cdf.get("width"), cdf.get("total_width"))):
            if wk and wk in params:
                text = str(params[wk]).strip()
                if not _DESIGN_VAR_IDENT.fullmatch(text):
                    w_val = si(text)
                    if w_val is not None:
                        eff_lo_val = (w_val / fingers_mult) if (is_total_mode and wk in total_w_keys) else w_val
                        if lo_w is not None and eff_lo_val < lo_w:
                            raise ValueError(
                                f"{name}.{wk}: {text} is below {pdk_id} valid range "
                                f"[{_format_si_bound(min_w)}, {_format_si_bound(hi_w)}]"
                            )
                        is_total_key = (wk in total_w_keys) if is_total_mode else (wk == "wf")
                        upper_w = (hi_w * fingers_mult) if (hi_w is not None and is_total_key) else hi_w
                        if upper_w is not None and w_val > upper_w:
                            raise ValueError(
                                f"{name}.{wk}: {text} exceeds {pdk_id} upper bound for valid range "
                                f"[{_format_si_bound(min_w)}, {_format_si_bound(upper_w)}]"
                            )


def raw_str(val) -> str:
    return repr(str(val))
_POLARIZED_MASTERS = _STIMULUS_MASTERS | {"analoglib/cap", "analoglib/res", "analoglib/iprobe"}
_POLARITY = {"+": "+", "p": "+", "pos": "+", "plus": "+",
             "-": "-", "n": "-", "neg": "-", "minus": "-"}
_PULSE_CDF_ALIASES = {"delay": "td", "rise": "tr", "trise": "tr", "fall": "tf", "tfall": "tf",
                      "width": "pw", "pulse_width": "pw", "period": "per", "val0": "v1", "vlow": "v1",
                      "val1": "v2", "vhigh": "v2"}
_SIN_CDF_ALIASES = {"frequency": "freq", "amp": "ampl", "amplitude": "ampl", "offset": "vo"}
_ANALOG_LIB_CDF_ALIASES = {"vpulse": _PULSE_CDF_ALIASES, "ipulse": _PULSE_CDF_ALIASES,
                           "vsin": _SIN_CDF_ALIASES, "isin": _SIN_CDF_ALIASES,
                           "vdc": {"voltage": "vdc", "mag": "acm"},
                           "idc": {"current": "idc"}}
_IPULSE_LEVELS = {"v1": "i1", "v2": "i2"}
_IPULSE_CDF_FIELDS = {**{key: (native, key) for key, native in _IPULSE_LEVELS.items()},
                     "td": ("td", "delay"), "tr": ("tr", "rise"), "tf": ("tf", "fall"),
                     "pw": ("pw", "width"), "per": ("per", "period")}


def snap(value: float) -> float:
    return round(round(value / GRID) * GRID, 6)


def _xf(orient: str, x: float, y: float) -> tuple[float, float]:
    return {
        "R0": (x, y),
        "R90": (-y, x),
        "R180": (-x, -y),
        "R270": (y, -x),
        "MX": (x, -y),
        "MY": (-x, y),
        "MXR90": (y, x),
        "MYR90": (-y, -x),
    }[orient]


def _box(orient: str, box, dx: float, dy: float):
    (x0, y0), (x1, y1) = _xf(orient, *box[0]), _xf(orient, *box[1])
    return (min(x0, x1) + dx, min(y0, y1) + dy, max(x0, x1) + dx, max(y0, y1) + dy)


def validate_device_finger_widths(devices: list[dict], pdk_profile: PdkProfileV2 | None = None) -> None:
    """Validate declared finger grids without assuming a process family."""
    profile = pdk_profile
    if profile is None:
        profiles = load_pdk_profiles()
        for candidate in profiles.values():
            if any(str(row.get("master", "")).casefold() in {
                    str(item.get("master", "")).casefold()
                    for family in candidate.device_catalog.values() for item in family.values()
                    if isinstance(item, dict)} for row in devices if isinstance(row, dict)):
                profile = candidate
                break
    if profile is None:
        return
    grid_unit = profile.cdf.get("grid_unit")
    for device in devices:
        if not isinstance(device, dict):
            continue
        master = str(device.get("master", ""))
        params = device.get("params")
        if not isinstance(params, dict):
            continue
        try:
            entry = profile.device_entry(master)
        except ValueError:
            continue
        family = str(entry.get("family", "")).casefold()
        if family not in {"nmos", "pmos", "mos"}:
            continue
        role_name = infer_mos_role(master, profile, family=family)
        role = profile.data.get("device_targets", {}).get("roles", {}).get(role_name, {})
        grid = role.get("w_grid_m")
        mos_decl = profile.cdf.get("mos") or {}
        if (grid_unit != "m" and mos_decl.get("masters")
                and any(str(item).casefold().endswith(('/nch', '/pch'))
                        for item in mos_decl.get("masters", ()) if isinstance(item, str))):
            # The legacy native CDF callback exposes a five-nanometre
            # per-finger grid.  It is retained as profile metadata-derived
            # compatibility behavior for those master families.
            grid = 5e-9
        is_total_mode = (profile.cdf.get("width_mode") == "total")
        fingers = si(params.get("fingers", params.get("nf", params.get("Fingers", 1)))) or 1
        if is_total_mode:
            finger_raw = params.get("wf", params.get("fw", params.get("Finger Width")))
            total_raw = params.get("w", params.get("W", params.get("Total Width (M)")))
            if finger_raw is not None:
                per_finger = si(finger_raw)
            elif total_raw is not None:
                total_w = si(total_raw)
                per_finger = (total_w / fingers) if total_w is not None else None
            else:
                per_finger = None
        else:
            per_finger = si(params.get("w", params.get("W", params.get("wf", params.get("fw", params.get("Finger Width"))))))
        if per_finger is None:
            continue
        min_w = role.get("min_w_m")
        if is_total_mode and isinstance(min_w, (int, float)) and not isinstance(min_w, bool):
            if per_finger < float(min_w) * (1.0 - 1e-6):
                raise ValueError(
                    f"{device['name']}: per-finger width ({_format_si_bound(per_finger)}) is below "
                    f"{profile.pdk_id} minimum finger width ({_format_si_bound(float(min_w))})"
                )
        if not grid:
            continue
        steps = per_finger / grid
        if not math.isfinite(steps) or not math.isclose(steps, round(steps), rel_tol=0, abs_tol=1e-6):
            grid_nm = grid * 1e9
            raise ValueError(f"{device['name']}: MOS width must be on the declared PDK grid ({grid_nm:g} nm)")


def _normalize_device_params(master, name, params, profile: PdkProfileV2 | None = None):
    lib, cell, *_ = master.lower().split("/")
    aliases = _ANALOG_LIB_CDF_ALIASES.get(cell, {}) if lib == "analoglib" else {}
    native_levels = _IPULSE_LEVELS if (lib, cell) == ("analoglib", "ipulse") else {}
    profile_param_map: dict[str, tuple[str, ...]] = {}
    if profile is not None:
        try:
            profile_param_map = dict(profile.parameter_mapping(master))
        except ValueError:
            profile_param_map = {}
    profile_key_cf = {k.casefold(): k for k in profile_param_map}
    # Map any alias whose target list starts with a canonical editable CDF parameter (e.g. nr -> Nfinger).
    profile_alias_target: dict[str, str] = {}
    for k, targets in profile_param_map.items():
        if targets:
            profile_alias_target[k.casefold()] = targets[0]
    normalized = {}
    seen_targets: dict[str, tuple[str, str]] = {}
    for key, raw in params.items():
        canonical = aliases.get(key, key)
        if canonical == key and key.casefold() in profile_key_cf:
            canonical = profile_key_cf[key.casefold()]
        if (key != canonical and canonical in params) or native_levels.get(canonical) in params:
            continue
        value = str(raw)
        if canonical in normalized and normalized[canonical] != value:
            raise ValueError(f"{name}: conflicting aliases for CDF parameter {canonical}")
        target = profile_alias_target.get(canonical.casefold())
        if target is not None:
            prev = seen_targets.get(target)
            if prev is not None and prev[0] != canonical:
                if prev[1] != value:
                    raise ValueError(
                        f"{name}: conflicting aliases ({prev[0]}={prev[1]!r}, {canonical}={value!r}) "
                        f"for CDF parameter {target}"
                    )
                continue
            seen_targets[target] = (canonical, value)
        normalized[canonical] = value
    return normalized


def _is_profile_polarized(master: str) -> bool:
    """Infer two-terminal passive polarity from the profile catalog."""
    for profile in load_pdk_profiles().values():
        try:
            family = str(profile.device_entry(master).get("family", "")).casefold()
        except ValueError:
            continue
        if family in {"capacitor", "resistor", "probe", "source"}:
            return True
    return False


def _profile_parameter_names(profile: PdkProfileV2 | None, master: str) -> set[str]:
    if profile is None:
        return set()
    names = {str(value) for value in profile.cdf_mapping().values()}
    names.update({"w", "wf", "fw", "l", "nf", "fingers", "m", "mr", "multi", "multiplier"})
    try:
        for canonical, aliases in profile.parameter_mapping(master).items():
            names.add(canonical)
            names.update(aliases)
    except ValueError:
        pass
    return {name.casefold() for name in names}


def _check_passive_cdf_rules(
    master: str,
    name: str,
    params: dict,
    dev_profile: PdkProfileV2 | None,
) -> None:
    """Validate finger-MOM capacitor allowlists and conflicting resistor r+l parameters."""
    if not params:
        return
    master_parts = master.split("/")
    master_cell_cf = master_parts[1].casefold() if len(master_parts) >= 2 else master.casefold()
    entry: dict = {}
    param_map: dict[str, tuple[str, ...]] = {}
    if dev_profile is not None:
        try:
            entry = dict(dev_profile.device_entry(master))
            param_map = dict(dev_profile.parameter_mapping(master))
        except ValueError:
            entry = {}
            param_map = {}
    family = str(entry.get("family", "")).casefold()

    # 1. Finger-MOM capacitors declare explicit geometry cdf_params
    #    (Wfinger/Sfinger/Lfinger/Nfinger/...) and do NOT have MIM-style 'capacitor' or 'entryMode' CDF fields.
    explicit_cdf_params = entry.get("cdf_params")
    is_finger_mom = bool(
        family == "capacitor"
        and (
            (isinstance(explicit_cdf_params, (list, tuple)) and len(explicit_cdf_params) > 0)
            or (param_map and any(k.casefold() in {"nfinger", "lfinger", "wfinger", "sfinger"} for k in param_map))
        )
    )
    if is_finger_mom and param_map:
        declared_cf = {k.casefold() for k in param_map}
        for targets in param_map.values():
            declared_cf.update(t.casefold() for t in targets)
        for bad_key in ("capacitor", "entrymode"):
            if bad_key not in declared_cf:
                for raw_key in params:
                    if str(raw_key).casefold() == bad_key:
                        preferred = list(explicit_cdf_params or sorted(dict.fromkeys(param_map)))
                        alias_list = [k for k in param_map if k not in preferred]
                        alias_hint = f" (aliases: {', '.join(alias_list)})" if alias_list else ""
                        raise ValueError(
                            f"{name}: Unrecognized or non-editable CDF parameter {raw_key!r} on {master}. "
                            f"Valid editable CDF parameters for {master}: {', '.join(preferred)}{alias_hint}."
                        )

    # 2. Poly/diff resistors: passing conflicting 'r' and 'l' simultaneously causes the PDK
    #    callback to override 'l' from 'r' and 'w' (silent mismatch or readback error).
    is_resistor = family == "resistor" or master_cell_cf.startswith(("rupoly", "rppoly", "rpoly", "res_"))
    if is_resistor:
        keys_cf = {str(k).casefold() for k in params}
        if (keys_cf & {"r", "res"}) and (keys_cf & {"l", "lr"}):
            raise ValueError(
                f"{name}: Do not pass conflicting 'r' and 'l' simultaneously on {master}; "
                f"the PDK resistor callback recomputes 'l' from 'r' and 'w' "
                f"(pass either 'w' + 'l' or 'w' + 'r')."
            )


_RELAXED_MATCHING_KINDS = frozenset({"matching", "common_centroid", "interdigitated"})


def _resolve_draw_topology(request: dict) -> dict:
    """Resolve matching topology with relaxed dynamic-pair, degenerated/cascode mirror, and matching-array support."""
    declared = request.get("placement_groups")
    if not isinstance(declared, list) or not declared:
        return analog_topology(request)

    normalized_declared = []
    for item in declared:
        if isinstance(item, dict) and item.get("kind") == "current_mirror":
            copy = dict(item)
            members = copy.get("members")
            if "ratios" not in copy and isinstance(members, list) and len(members) >= 2:
                copy["ratios"] = [1] * len(members)
            normalized_declared.append(copy)
        else:
            normalized_declared.append(dict(item) if isinstance(item, dict) else item)

    if "placement_groups" in request:
        request["placement_groups"] = normalized_declared

    devices = {d["name"]: d for d in request["devices"]}
    profile = request.get("pdk_profile")
    mos = {n: t for n, d in sorted(devices.items()) if (t := mos_connections(d))}
    policy = request.get("wire_policy", {}) if isinstance(request.get("wire_policy"), dict) else {}
    nets = {n for d in devices.values() for n in d.get("nets", d.get("connections", {})).values()} - {"NC"}
    supply = {n for n in nets if SUPPLY_TOP.match(n)} | set(policy.get("supply_nets", []))
    ground = {n for n in nets if SUPPLY_BOTTOM.match(n)} | set(policy.get("ground_nets", []))
    rails = supply | ground | {"NC"}

    def _same_master_or_polarity(member_names: list[str]) -> bool:
        masters = {devices[n]["master"] for n in member_names}
        if len(masters) == 1:
            return True
        if all(n in mos for n in member_names):
            polarities = {_infer_mos_polarity(devices[n]["master"], profile) for n in member_names}
            if len(polarities) == 1 and None not in polarities:
                return True
        return False

    relaxed_groups: list[dict] = []
    regular_declared: list = []
    placement_notes: list[str] = []

    for g in normalized_declared:
        if not isinstance(g, dict):
            regular_declared.append(g)
            continue
        kind = g.get("kind")
        members = g.get("members")

        # 1. Symmetric/array matching groups (matching / common_centroid / interdigitated):
        #    allow same master or MOS polarity without requiring identical S/B/G nets.
        if kind in _RELAXED_MATCHING_KINDS:
            if not isinstance(members, list) or len(members) < 2 or len(set(members)) != len(members):
                raise ValueError(f"{kind} placement_group requires at least 2 distinct device members")
            if set(members) - devices.keys():
                raise ValueError("placement_groups contains an unknown or incompatible device")
            if not _same_master_or_polarity(members):
                raise ValueError(f"{kind} placement_group members must share the same master or MOS polarity")
            entry = {**g, "kind": kind, "members": list(members)}
            if "axis" in entry and not isinstance(entry["axis"], str):
                raise ValueError(f"{kind} placement_group axis must be a string")
            if "pattern" in entry and not isinstance(entry["pattern"], str):
                raise ValueError(f"{kind} placement_group pattern must be a string")
            relaxed_groups.append(entry)
            continue

        # 2. Differential pairs (including StrongARM / dynamic comparator input pairs
        #    and cross-coupled regenerative latch pairs with rail or distinct sources).
        if kind == "differential_pair":
            if (not isinstance(members, list) or len(members) != 2
                    or len(set(members)) != 2 or set(members) - mos.keys()):
                regular_declared.append(g)
                continue
            a_name, b_name = members
            a, b = mos[a_name], mos[b_name]
            same_master = devices[a_name]["master"] == devices[b_name]["master"]
            same_s = a["s"] == b["s"]
            same_b = a.get("b") == b.get("b")
            distinct_gd = (
                a["g"] != b["g"] and a["d"] != b["d"]
                and "NC" not in (a["g"], b["g"], a["d"], b["d"])
            )
            strict_ok = (
                same_master and same_s and same_b and a["s"] not in rails
                and distinct_gd and g.get("shared_net", a["s"]) == a["s"]
            )
            if strict_ok:
                regular_declared.append(g)
                continue
            if not _same_master_or_polarity(members):
                raise ValueError("Differential pair members must share a common master or MOS polarity")
            if not distinct_gd:
                raise ValueError("Differential pair must share the declared tail and have distinct gates and drains")
            declared_shared = g.get("shared_net")
            if declared_shared is not None:
                valid_shared = {a["s"], b["s"], a.get("b"), b.get("b")} - {None, "NC"}
                if declared_shared not in valid_shared:
                    raise ValueError("Differential pair must share the declared tail and have distinct gates and drains")
                shared_net = declared_shared
            else:
                shared_net = a["s"] if same_s else None
            entry = {
                **g,
                "kind": "differential_pair",
                "members": list(members),
                "pattern": g.get("pattern", "ABBA"),
                "axis": g.get("axis", "vertical"),
            }
            if shared_net is not None:
                entry["shared_net"] = shared_net
            relaxed_groups.append(entry)
            if not same_s or (shared_net in rails):
                gid = g.get("id") or f"diff_{a_name}_{b_name}"
                placement_notes.append(
                    f"differential_pair '{gid}': accepted dynamic/latch matching with source nets "
                    f"({a['s']!r}, {b['s']!r})"
                )
            continue

        # 3. Current mirrors (including externally-biased, source-degenerated PTAT,
        #    and cascode-stacked mirrors where members share master + gate net).
        if kind == "current_mirror":
            if (not isinstance(members, list) or len(members) < 2
                    or len(set(members)) != len(members)
                    or set(members) - mos.keys()):
                regular_declared.append(g)
                continue
            ratios = g.get("ratios")
            if (not isinstance(ratios, list) or len(ratios) != len(members)
                    or any(isinstance(r, bool) or not isinstance(r, int) or r < 1 for r in ratios)):
                raise ValueError("A declared current mirror needs one ratio per member")
            first = members[0]
            gate = mos[first]["g"]
            same_master = len({devices[n]["master"] for n in members}) == 1
            if not same_master:
                raise ValueError("Current mirror members must share a common master")
            shared_gate = gate != "NC" and all(mos[n]["g"] == gate for n in members)
            if not shared_gate:
                raise ValueError("Current mirror members must share a common gate net")
            default_ref = next((n for n in members if mos[n]["d"] == gate), first)
            ref = g.get("reference", default_ref)
            if ref not in members:
                raise ValueError("Current mirror reference must be one of its members")
            same_s = len({mos[n]["s"] for n in members}) == 1
            same_b = len({mos[n].get("b") for n in members}) == 1
            diode_ok = mos[ref]["d"] == gate
            if same_s and same_b and diode_ok:
                regular_declared.append(g)
                continue
            relaxed_groups.append({**g, "reference": ref, "ratios": list(ratios)})
            if not same_s:
                gid = g.get("id") or f"mirror_{ref}"
                src_nets = sorted({mos[n]["s"] for n in members})
                placement_notes.append(
                    f"current_mirror '{gid}': members have differing source nets {src_nets}; "
                    f"accepted as source-degenerated or cascode mirror"
                )
            continue

        regular_declared.append(g)

    if not relaxed_groups:
        return analog_topology({**request, "placement_groups": regular_declared})

    declared_ids = [g["id"] for g in normalized_declared if isinstance(g, dict) and "id" in g]
    if len(set(declared_ids)) != len(declared_ids):
        raise ValueError("placement_groups repeats a group ID")

    # Verify explicitly declared groups do not overlap each other before dropping
    # any conflicting auto-inferred groups.
    seen_declared_members: set[str] = set()
    for g in normalized_declared:
        if isinstance(g, dict) and isinstance(g.get("members"), list):
            overlap = seen_declared_members & set(g["members"])
            if overlap:
                raise ValueError("Matching groups may not overlap device members")
            seen_declared_members.update(g["members"])

    topology = analog_topology({**request, "placement_groups": regular_declared})
    groups = list(topology["groups"])
    regular_member_sets = [set(g["members"]) for g in regular_declared if isinstance(g, dict) and isinstance(g.get("members"), list)]
    existing_ids = {g["id"] for g in groups if "id" in g}
    symmetric = list(topology.get("symmetric_nets", []))
    sensitive = list(topology.get("sensitive_nets", []))

    for rg in relaxed_groups:
        members = rg["members"]
        # Drop any auto-inferred group that overlaps an explicit relaxed group;
        # regular declared overlaps were already rejected above.
        groups = [
            item for item in groups
            if set(item["members"]).isdisjoint(members) or set(item["members"]) in regular_member_sets
        ]
        for other in groups:
            if set(other["members"]) & set(members):
                raise ValueError("Matching groups may not overlap device members")
        if "id" not in rg:
            stem = (
                f"mirror_{rg['reference']}" if rg["kind"] == "current_mirror"
                else f"diff_{members[0]}" if rg["kind"] == "differential_pair"
                else f"{rg['kind']}_{members[0]}"
            )
            candidate = stem
            while candidate in existing_ids or candidate in declared_ids:
                candidate += "_" + members[0]
            rg["id"] = candidate
        existing_ids.add(rg["id"])
        groups.append(rg)
        if rg["kind"] == "differential_pair":
            a_name, b_name = members
            pair = sorted([mos[a_name]["g"], mos[b_name]["g"]], key=lambda n: not n.upper().endswith(("P", "+")))
            if not any(set(p) == set(pair) for p in symmetric):
                symmetric.append(pair)
            for net_name in pair:
                if net_name not in sensitive:
                    sensitive.append(net_name)

    topology["groups"] = groups
    topology["symmetric_nets"] = symmetric
    topology["sensitive_nets"] = sensitive
    if placement_notes:
        topology["placement_notes"] = placement_notes
        existing_warnings = list(request.get("warnings") or [])
        for note in placement_notes:
            existing_warnings.append({"severity": "info", "code": "relaxed_placement_group", "message": note})
        request["warnings"] = existing_warnings
    return topology


def uses_trunk_routing(args, topology=None):
    policy = args.get("wire_policy", {})
    if "mode" in policy:
        return policy["mode"] == "trunks"
    if "wire_policy" in args:
        return True
    if "placement_groups" in args or all("row" not in d for d in args["devices"]):
        return bool((topology if topology is not None else _resolve_draw_topology(dict(args)))["groups"])
    return False


def validate(args: dict) -> dict:
    """Normalize and check a draw request; raises ValueError naming the first problem."""
    if not isinstance(args, dict):
        raise ValueError("draw request must be a mapping")
    if "lib" in args and args["lib"] is not None:
        _validate_cellview_name(args["lib"], "lib")
    if "cell" in args and args["cell"] is not None:
        _validate_cellview_name(args["cell"], "cell")
    profile = args.get("pdk_profile")
    if profile is not None and not isinstance(profile, PdkProfileV2):
        profile = PdkProfileV2.from_dict(profile)
    if profile is None and args.get("pdk"):
        profile = load_pdk_profile(args["pdk"])
    devices, names = [], set()
    supplied = args.get("devices")
    if not isinstance(supplied, list) or not 1 <= len(supplied) <= 120:
        raise ValueError("devices must list 1 to 120 devices")
    occupied = {(item["row"], item["col"]) for item in supplied if isinstance(item, dict)
                and type(item.get("row")) is int and type(item.get("col")) in (int, float)}
    places = ((row, col) for row in range(41) for col in range(4) if (row, col) not in occupied)
    for item in supplied:
        if not isinstance(item, dict) or set(item) - {
                "name", "master", "row", "col", "orient", "rotation", "params", "nets", "connections", "family"}:
            raise ValueError("each device has name, master, optional row, col, orient, params and nets or connections")
        name = item.get("name")
        if not isinstance(name, str) or _has_control_chars(name) or not NAME.fullmatch(name) or name in names:
            raise ValueError(f"device name {name!r} must be a unique identifier")
        names.add(name)
        _validate_master_name(item.get("master"), name)
        row, col = (next(places) if {"row", "col"}.isdisjoint(item)
                    else (item.get("row"), item.get("col")))
        if type(row) is not int or not 0 <= row <= 40:
            raise ValueError(f"{name}: row must be an integer 0 (top) to 40")
        if isinstance(col, bool) or not isinstance(col, (int, float)) or not 0 <= col <= 60 or (col * 2) % 1:
            raise ValueError(f"{name}: col must be 0 to 60 in steps of 0.5")
        if "orient" in item and "rotation" in item and item["orient"] != item["rotation"]:
            raise ValueError(f"{name}: conflicting orient ({item['orient']!r}) and rotation ({item['rotation']!r})")
        orient = item.get("orient", item.get("rotation", "R0"))
        if orient not in ORIENTS:
            raise ValueError(f"{name}: orient must be one of {', '.join(ORIENTS)}")
        params = item.get("params", {})
        dev_profile = profile if profile is not None else infer_pdk_profile_for_master(item["master"])[0]
        allowed_profile_names = _profile_parameter_names(dev_profile, item["master"])
        if not isinstance(params, dict) or len(params) > 20 or any(
                not isinstance(k, str) or _has_control_chars(k)
                or (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}\Z", k)
                    and k.casefold() not in allowed_profile_names)
                or v is None or isinstance(v, bool)
                or _has_control_chars(str(v))
                or not VALUE.fullmatch(str(v)) for k, v in params.items()):
            raise ValueError(f"{name}: params must map CDF parameter names to short values such as \"4u\"")
        master_parts = item["master"].split("/")
        master_lib_cf = master_parts[0].casefold()
        master_cell_cf = master_parts[1].casefold()
        if master_lib_cf == "analoglib":
            spec = ANALOGLIB_CDF_SPECS.get(master_cell_cf)
            if spec and spec.get("unsupported"):
                raise ValueError(f"{name}: {spec['hint']}")
            if spec is not None:
                allowed_analoglib = {key.casefold() for key in spec.get("params", ())}
                for raw_key in params:
                    if str(raw_key).casefold() not in allowed_analoglib:
                        raise ValueError(f"{name}: {cdf_parameter_hint(item['master'], str(raw_key))}")
        else:
            _check_passive_cdf_rules(item["master"], name, params, dev_profile)
            if profile is None and params:
                known_pdk_keys = valid_cdf_parameters_for_master(item["master"])
                if known_pdk_keys:
                    allowed_pdk = {key.casefold() for key in known_pdk_keys}
                    allowed_pdk.update({"fw", "multi", "mr", "routepolydir", "polycontacts", "routesd", "bodytie_type"})
                    for raw_key in params:
                        if str(raw_key).casefold() not in allowed_pdk:
                            if dev_profile is not None:
                                try:
                                    pm = dev_profile.parameter_mapping(item["master"])
                                    entry_d = dev_profile.device_entry(item["master"])
                                except ValueError:
                                    pm, entry_d = {}, {}
                                if pm and str(entry_d.get("family", "")).casefold() == "capacitor":
                                    preferred = list(entry_d.get("cdf_params") or sorted(dict.fromkeys(pm)))
                                    alias_list = [k for k in pm if k not in preferred]
                                    alias_hint = f" (aliases: {', '.join(alias_list)})" if alias_list else ""
                                    raise ValueError(
                                        f"{name}: Unrecognized or non-editable CDF parameter {raw_key!r} on {item['master']}. "
                                        f"Valid editable CDF parameters for {item['master']}: {', '.join(preferred)}{alias_hint}."
                                    )
                            raise ValueError(f"{name}: {cdf_parameter_hint(item['master'], str(raw_key))}")
        if "nets" in item and "connections" in item and item["nets"] != item["connections"]:
            raise ValueError(f"{name}: connections conflicts with nets")
        nets = item.get("nets", item.get("connections"))
        if not isinstance(nets, dict) or not nets or any(
                not valid_terminal_name(k) or not isinstance(v, str) or _has_control_chars(v) or not NET.fullmatch(v)
                for k, v in nets.items()):
            raise ValueError(f"{name}: nets must map each terminal (D, G, S, B, ...) to a net name")
        params = _normalize_device_params(item["master"], name, params, profile=dev_profile)
        is_total_width_mode = (dev_profile is not None and dev_profile.cdf.get("width_mode") == "total")
        if "wf" in params and "fw" in params:
            wf_v, fw_v = si(params["wf"]), si(params["fw"])
            if wf_v is not None and fw_v is not None and not math.isclose(wf_v, fw_v, rel_tol=1e-3):
                raise ValueError(f"{name}: conflicting wf ({params['wf']}) and fw ({params['fw']}) values")
        w = si(params.get("w"))
        fingers = si(params.get("fingers" if "fingers" in params else "nf"))
        wf = si(params.get("wf", params.get("fw")))
        if None not in (w, fingers, wf):
            if is_total_width_mode:
                if not math.isclose(wf * fingers, w, rel_tol=1e-3):
                    raise ValueError(f"{name}: total width w must equal finger width (wf/fw) x fingers")
            elif not math.isclose(w * fingers, wf, rel_tol=1e-3):
                raise ValueError(f"{name}: wf must equal w x fingers")
        devices.append({"name": name, "master": item["master"], "row": row, "col": float(col), "orient": orient,
                        "params": params, "nets": dict(nets), **({"family": item["family"]} if "family" in item else {})})
    _check_supply_shorts(devices)
    _check_reversed_mos_bulk(devices, profile)
    if profile is not None:
        if profile.cdf.get("width_mode") == "total":
            trap_devices = []
            for row in supplied:
                if isinstance(row, dict) and isinstance(row.get("params"), dict) and "fw" in row["params"]:
                    p_copy = dict(row["params"])
                    fw_raw = p_copy.pop("fw")
                    p_copy.setdefault("wf", fw_raw)
                    trap_devices.append({**row, "params": p_copy})
                else:
                    trap_devices.append(row)
        else:
            trap_devices = supplied
        trap_result = check_silent_traps(trap_devices, profile)
        if not trap_result["ok"]:
            details = "; ".join(
                f"{row['device']}.{row['parameter']} ({row['code']}"
                + (f": {row['hint']}" if row.get("hint") else "")
                + ")"
                for row in trap_result["warnings"] if row["severity"] == "error"
            )
            raise ValueError(f"PDK silent-trap validation failed: {details}")
        validate_device_finger_widths(devices, profile)
        trap_warnings = trap_result["warnings"]
    else:
        validate_device_pdk_bounds(devices)
        validate_device_finger_widths(devices)
        trap_warnings = []
    used = {net for d in devices for net in d["nets"].values() if net != "NC"}
    pins = []
    for pin in args.get("pins", []):
        if (not isinstance(pin, dict) or not isinstance(pin.get("name"), str)
                or _has_control_chars(pin["name"]) or not NET.fullmatch(pin["name"])
                or pin.get("name") not in used or pin.get("direction", "inputOutput") not in (
                    "input", "output", "inputOutput")):
            raise ValueError(f"pin {pin!r}: name must be a net of the devices and direction input, output or inputOutput")
        pins.append({"name": pin["name"], "direction": pin.get("direction", "inputOutput")})
    if len({p["name"] for p in pins}) != len(pins):
        raise ValueError("pin names must be unique")
    request = {"devices": devices, "pins": pins}
    if args.get("pdk"):
        request["pdk"] = args["pdk"]
    if profile is not None:
        request["pdk_profile"] = profile
    if trap_warnings:
        request["warnings"] = trap_warnings
    for key in DRAW_PROPERTIES:
        if key in args:
            request[key] = args[key]
    automatic = all("row" not in d for d in supplied)
    if automatic or any(key in args for key in DRAW_PROPERTIES):
        topology = _resolve_draw_topology(request)
        if automatic and topology["groups"]:
            _place_analog(devices, supplied, topology, pins)
        if uses_trunk_routing(args, topology):
            request["wire_policy"] = {**request.get("wire_policy", {}), "mode": "trunks", **{
                key + "_nets": values for key, values in topology["rails"].items()}}
    if "purpose" in args:
        if not isinstance(args["purpose"], str) or not args["purpose"]:
            raise ValueError("purpose must be a nonempty string")
        request["purpose"] = args["purpose"]
    if "allow_floating_ground" in args:
        if type(args["allow_floating_ground"]) is not bool:
            raise ValueError("allow_floating_ground must be true or false")
        request["allow_floating_ground"] = args["allow_floating_ground"]
    symbol = args.get("symbol")
    if symbol is not None:
        if (not isinstance(symbol, dict)
                or ("enabled" in symbol and type(symbol["enabled"]) is not bool)
                or symbol.get("shape", "box") not in SHAPES
                or set(symbol) - {"enabled", "shape", "left", "right", "top", "bottom"}):
            raise ValueError(f"symbol needs optional enabled (boolean), shape ({', '.join(SHAPES)}) and optional left/right/top/bottom pin lists")
        if symbol.get("enabled", True):
            sides = default_sides(pins)
            for side in ("left", "right", "top", "bottom"):
                if side in symbol:
                    sides[side] = list(symbol[side])
            listed = [n for side in sides.values() for n in side]
            if sorted(listed) != sorted(p["name"] for p in pins):
                raise ValueError("symbol sides must list every pin exactly once")
            request["symbol"] = {"shape": symbol.get("shape", "box"), **sides}
    return request


def _place_analog(devices, supplied, topology, pins):
    """Map source-coupled branches, their loads, tail and second stage to drawing lanes."""
    by_name = {d["name"]: d for d in devices}
    explicit = {d["name"] for d in supplied if "orient" in d}
    mos, groups = topology["mos"], topology["groups"]
    supply, ground = (set(topology["rails"][k]) for k in ("supply", "ground"))
    outputs = {p["name"] for p in pins if p["direction"] == "output"}
    placed, used = set(), set()

    def place(name, row, col, orient="R0"):
        if name in placed:
            return
        while (row, col) in used:
            col += 1
        d = by_name[name]
        d.update(row=row, col=col)
        if name not in explicit:
            d["orient"] = orient
        used.add((row, col))
        placed.add(name)

    pairs = [g for g in groups if g["kind"] == "differential_pair"]
    for index, pair in enumerate(pairs):
        base = index * 10
        a, b = pair["members"]
        shared_net = pair.get("shared_net")
        tails = [
            n for n, t in mos.items()
            if shared_net and shared_net not in (supply | ground) and t["d"] == shared_net
        ]
        tail_supplies = {mos[n]["s"] for n in tails} & (supply | ground)
        high_tail = bool((tail_supplies or {mos[a].get("b")}) & supply)
        load_row, tail_row = (4, 0) if high_tail else (0, 4)
        for m, col, orient in ((a, base + 2, "R0"), (b, base + 4, "MY")):
            place(m, 2, col, orient)
        for n in tails:
            place(n, tail_row, base + 3)
        extra_loads = []
        for m, col, orient in ((a, base + 2, "R0"), (b, base + 4, "MY")):
            drain = mos[m]["d"]
            # Stacked regenerative devices (StrongARM) precede their rail-connected loads.
            stacked = [(n, t) for n, t in mos.items() if t["s"] == drain and n not in placed]
            for n, t in stacked:
                place(n, (2 + load_row) // 2, col, orient)
            branch = {drain, *(t["d"] for _, t in stacked)}
            loads = [n for n, t in mos.items() if t["d"] in branch and t["s"] in supply | ground and n not in placed]
            loads.sort(key=lambda n: (mos[n]["g"] not in outputs, n))
            if loads:
                place(loads[0], load_row, col, orient)
            for i, n in enumerate(loads[1:], 1):
                extra_loads.append((n, load_row, col + (-i if m == a else i), orient))
        for args in extra_loads:
            place(*args)
        for n, t in mos.items():
            if t["g"] in {mos[a]["d"], mos[b]["d"]} and t["d"] in outputs:
                place(n, load_row, base + 8)
                for other, ot in mos.items():
                    if ot["d"] == t["d"] and ot["s"] != t["s"]:
                        place(other, tail_row, base + 8)

    for g in groups:
        if g["kind"] == "current_mirror":
            ref = g["reference"]
            row = 0 if mos[ref]["s"] in supply else 4
            place(ref, row, 0)
            for i, n in enumerate(g["members"]):
                place(n, row, 2 + i * 2)
        elif g["kind"] in _RELAXED_MATCHING_KINDS:
            first = g["members"][0]
            row = 0 if mos.get(first, {}).get("s") in supply else 4
            for i, n in enumerate(g["members"]):
                place(n, row, 2 + i * 2, "MY" if i % 2 == 1 else "R0")
        elif g["kind"] == "compensation_network":
            for i, n in enumerate(g["members"]):
                place(n, 1 + i % 2 * 2, 6 + i // 2)
    for n in sorted(by_name.keys() - placed):
        place(n, 0 if mos.get(n, {}).get("s") in supply else 4, 0)


def valid_terminal_name(name) -> bool:
    if not isinstance(name, str) or not (0 < len(name) <= 128) or _has_control_chars(name):
        return False
    if ".." in name or "/" in name or "\\" in name:
        return False
    return bool(
        _TERMINAL_UNQUOTED.fullmatch(name)
        or _TERMINAL_DQUOTED.fullmatch(name)
        or _TERMINAL_SQUOTED.fullmatch(name)
    )


def ground_reference_diagnostic(request: dict) -> dict:
    """Observation fields for testbench intent and ground visible in the draw request."""
    devices = request["devices"]
    master_key = lambda d: "/".join(d["master"].lower().split("/")[:2])
    stimulus_nets = {net for d in devices if master_key(d) in _STIMULUS_MASTERS
                     for net in d["nets"].values() if net != "NC" and not SUPPLY_BOTTOM.match(net)}
    drives_subcircuit = any(d["master"].split("/")[0].lower() not in {"analoglib", "basic"}
                            and not stimulus_nets.isdisjoint(d["nets"].values()) for d in devices)
    testbench = request.get("purpose") == "testbench" or request.get("cell", "").lower().endswith("_tb") or drives_subcircuit
    has_ground = any(master_key(d) in _GROUND_MASTERS or
                     any(net.lower() in {"gnd!", "0"} for net in d["nets"].values()) for d in devices)
    missing = testbench and not has_ground and not request.get("allow_floating_ground", False)
    warnings = []
    if missing:
        warnings.append('Testbench ground reference is missing. A local "VSS" without gnd! (Spectre node 0) '
                        'leaves the return path floating. Connect the return nets to a ground symbol or use gnd! or 0. '
                        'Set allow_floating_ground=true for an intentionally floating testbench.')
    result = {"ground_reference_warning": missing, "warnings": warnings}
    if mapped := request.get("_mapped_terminal_aliases"):
        result["mapped_terminal_aliases"] = {inst: dict(terms) for inst, terms in mapped.items()}
    return result


def default_sides(pins: list[dict]) -> dict:
    sides = {"left": [], "right": [], "top": [], "bottom": []}
    for pin in pins:
        name = pin["name"]
        side = ("top" if SUPPLY_TOP.match(name) else "bottom" if SUPPLY_BOTTOM.match(name) else
                "right" if pin["direction"] == "output" else
                "bottom" if re.search(r"CLK|CK|EN|BIAS|IB", name, re.I) else "left")
        sides[side].append(name)
    return sides


def masters_skill(masters: list[str]) -> str:
    """Read master placement bBox, body and text boxes, and terminal contact geometry."""
    for m in masters:
        _validate_master_name(m, "masters_skill")
    items = " ".join("list(" + " ".join(_q(value) for value in m.split("/")) + ")" for m in masters)
    return f'''let((out m geometry)
      geometry={symbol_geometry_reader_skill()}
      foreach(master list({items})
        m=dbOpenCellViewByType(car(master) cadr(master) if(caddr(master) then caddr(master) else "symbol") nil "r")
        when(m
          unwindProtect(
            out=cons(append(list(car(master) cadr(master)) append(funcall(geometry m) cddr(master))) out)
            dbClose(m))))
      out)'''


def symbol_geometry_reader_skill() -> str:
    """SKILL function returning placement, term contacts, body, text and body source."""
    return '''lambda((m)
      let((unionBox terms pinFigs figs fig contact access device outline selection text source shapeBox)
        unionBox=lambda((a b)
          if(a then
            list(list(min(xCoord(car(a)) xCoord(car(b))) min(yCoord(car(a)) yCoord(car(b))))
                 list(max(xCoord(cadr(a)) xCoord(cadr(b))) max(yCoord(cadr(a)) yCoord(cadr(b)))))
          else b))
        foreach(tt m~>terminals
          contact=nil access=nil
          foreach(pin tt~>pins
            fig=car(errset(pin~>fig nil))
            figs=car(errset(pin~>figs nil))
            when(fig figs=cons(fig remove(fig figs)))
            foreach(fig figs
              pinFigs=cons(fig pinFigs)
              when(!contact && fig~>objType != "label"
                contact=fig~>bBox
                access=car(errset(pin~>accessDir nil)))))
          unless(access access=car(errset(tt~>accessDir nil)))
          terms=cons(list(tt~>name when(contact centerBox(contact))
                          tt~>direction access contact tt~>numBits) terms))
        foreach(s m~>shapes
          shapeBox=s~>bBox
          when(shapeBox
            cond(
              ((s~>objType == "label" && s~>layerName == "annotate" && rexMatchp("^cds[NP]a" s~>theLabel))
                text=funcall(unionBox text shapeBox))
              ((s~>objType != "label" && s~>purpose == "drawing" && !member(s pinFigs))
                cond(
                  ((s~>layerName == "device") device=funcall(unionBox device shapeBox))
                  ((s~>layerName == "annotate" && member(s~>objType list("rect" "polygon")))
                    outline=funcall(unionBox outline shapeBox))
                  ((s~>layerName == "instance" && member(s~>objType list("rect" "polygon")))
                    selection=funcall(unionBox selection shapeBox)))))))
        source=cond((device "device") (outline "annotate") (selection "instance"))
        list(m~>bBox sort(terms lambda((a b) alphalessp(car(a) car(b))))
             cond((device device) (outline outline) (selection selection)) text source)))'''


def parse_masters(record: list) -> dict:
    """Decode both full terminal geometry and the legacy center-only records."""
    found = {}
    for lib, cell, bbox, rows, body, text, *metadata in record or []:
        bbox, body = _read_box(bbox), _read_box(body)
        terms, sides, contacts = {}, {}, {}
        source, view = (metadata + [None, None])[:2]
        infer_body = body is None or source == "instance"
        envelope = body if body is not None else bbox
        for name, xy, *details in rows or []:
            terms[name] = _read_point(xy) if xy else None
            if xy:
                direction, access, contact = (details + [None] * 3)[:3]
                sides[name] = _exit(terms[name], envelope, _access_sides(access) or _access_sides(direction),
                                    name, direction)
                if contact:
                    contacts[name] = _read_box(contact)
        identity = f"{lib}/{cell}/{view}" if view else f"{lib}/{cell}"
        found[identity] = {
            "terms": terms, "sides": sides, "contacts": contacts, "text": _read_box(text), "bbox": bbox,
            "body": _inner_core(envelope, terms, sides) if infer_body else body,
            "escape_envelope": envelope if infer_body else None,
        }
    return found


def _read_point(point):
    x, y = point.split(":", 1) if isinstance(point, str) else point
    return float(x), float(y)


def _read_box(box):
    return tuple(_read_point(point) for point in box) if box else None


def _inner_core(envelope, terms, sides):
    """Inset the estimated body past the terminal centers on each occupied side."""
    if envelope is None:
        return None
    (x0, y0), (x1, y1) = envelope
    edges = {"left": x0, "right": x1, "down": y0, "up": y1}
    for name, side in sides.items():
        axis = _AXIS[side]
        step = _STEP[side][axis]
        inset = terms[name][axis] - step * GRID
        edges[side] = min(edges[side], inset) if step > 0 else max(edges[side], inset)
    center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
    return ((min(edges["left"], center_x), min(edges["down"], center_y)),
            (max(edges["right"], center_x), max(edges["up"], center_y)))


@dataclass
class Point:
    net: str
    xy: tuple[float, float]
    exit: str                 # left, right, up, down: the side the wire leaves the pin from
    owner: str                # instance name, or "pin:NAME"
    term: str = ""
    escape: tuple[float, float] | None = None
    contact: tuple[float, float, float, float] | None = None


@dataclass
class Plan:
    instances: list = field(default_factory=list)    # (name, lib, cell, (x, y), orient, params)
    wires: list = field(default_factory=list)        # (net, (x, y), (x, y))
    labels: list = field(default_factory=list)       # (net, wire index, (x, y), justify)
    pins: list = field(default_factory=list)         # (name, direction, origin, orient)
    no_conns: list = field(default_factory=list)     # (name, (x, y), orient)
    expected: dict = field(default_factory=dict)     # (inst, term) -> net
    text_boxes: dict = field(default_factory=dict)   # inst -> (x0, y0, x1, y1)
    pin_boxes: list = field(default_factory=list)    # (x0, y0, x1, y1)
    notes: list = field(default_factory=list)
    master_views: dict = field(default_factory=dict)  # non-default symbol views, keyed by instance name
    strict_wires: bool = False
    pdk_profile: PdkProfileV2 | None = None
    warnings: list[dict] = field(default_factory=list)
    mapped_terminal_aliases: dict[str, dict[str, str]] = field(default_factory=dict)


def _exit(term, body, access=(), name="", direction=None) -> str:
    if len(access) == 1:
        return access[0]
    preferred = ("up" if SUPPLY_TOP.match(name) else "down" if SUPPLY_BOTTOM.match(name) else
                 "left" if direction == "input" else "right" if direction == "output" else None)
    if body is None:
        return preferred or "left"
    (x, y), ((x0, y0), (x1, y1)) = term, body
    distances = {"up": y1 - y, "down": y - y0, "left": x - x0, "right": x1 - x}
    closest = min(distances.values())
    candidates = [side for side, distance in distances.items() if distance <= closest + EPS]
    return next((side for side in (preferred, *access) if side in candidates), candidates[0])


_STEP = {"left": (-1, 0), "right": (1, 0), "up": (0, 1), "down": (0, -1)}
_AXIS = {"left": 0, "right": 0, "up": 1, "down": 1}
_ORIENT_EXIT = {
    "R0": {"left": "left", "right": "right", "up": "up", "down": "down"},
    "R90": {"left": "down", "right": "up", "up": "left", "down": "right"},
    "R180": {"left": "right", "right": "left", "up": "down", "down": "up"},
    "R270": {"left": "up", "right": "down", "up": "right", "down": "left"},
    "MX": {"left": "left", "right": "right", "up": "down", "down": "up"},
    "MY": {"left": "right", "right": "left", "up": "up", "down": "down"},
    "MXR90": {"left": "down", "right": "up", "up": "right", "down": "left"},
    "MYR90": {"left": "up", "right": "down", "up": "left", "down": "right"},
}
_JUSTIFY = {"left": "centerRight", "right": "centerLeft", "up": "lowerCenter", "down": "upperCenter"}


def _access_sides(access) -> tuple[str, ...]:
    aliases = {"top": "up", "bottom": "down", **{side: side for side in _STEP}}
    values = access if isinstance(access, list) else [access]
    return tuple(dict.fromkeys(aliases[str(value).lower()] for value in values if str(value).lower() in aliases))


def _escape_at(xy, side, *boxes):
    """First outward grid line beyond body/contact, keeping the pin's true transverse coordinate."""
    axis = _AXIS[side]
    sign = _STEP[side][axis]
    edge_index = axis + (2 if sign > 0 else 0)
    farthest = max((sign * box[edge_index] for box in boxes if box is not None), default=-math.inf)
    if farthest < sign * xy[axis] - EPS:
        return None
    outside = sign * (math.floor((farthest + EPS) / GRID) + 1) * GRID
    return (outside, xy[1]) if axis == 0 else (xy[0], outside)


def _crosses_box(a, b, box) -> bool:
    x0, y0, x1, y1 = box
    return (min(a[0], b[0]) < x1 - EPS and max(a[0], b[0]) > x0 + EPS
            and min(a[1], b[1]) < y1 - EPS and max(a[1], b[1]) > y0 + EPS)


def _touches_box(a, b, box) -> bool:
    """True when segment a-b intersects or grazes the closed box (e.g. a Virtuoso pin contact figure)."""
    x0, y0, x1, y1 = box
    return (min(a[0], b[0]) <= x1 + EPS and max(a[0], b[0]) >= x0 - EPS
            and min(a[1], b[1]) <= y1 + EPS and max(a[1], b[1]) >= y0 - EPS)


class Router:
    def __init__(self, obstacles):
        self.obstacles = obstacles            # ((x0, y0, x1, y1), "body" | "text", instance)
        self.points: list[Point] = []
        self.segments: list[tuple[str, tuple, tuple]] = []

    # A wire may cross another net's wire at right angles, but may not touch it anywhere else:
    # an end on it, a shared stretch or one of its points would join the two nets.
    def free(self, net: str, a, b, *, escape_owners=(), escape_text_owners=()) -> bool:
        if a == b or (abs(a[0] - b[0]) > EPS and abs(a[1] - b[1]) > EPS):
            return False
        for box, kind, owner in self.obstacles:
            if kind == "body" and owner in escape_owners:
                continue
            if kind == "text" and owner in escape_text_owners:
                continue
            if kind == "pin" and owner == f"pin:{net}":
                continue
            if _crosses_box(a, b, box):
                return False
        for p in self.points:
            if p.net != net and (_on(p.xy, a, b) or (p.contact and _touches_box(a, b, p.contact))):
                return False
        for other, c, d in self.segments:
            if other == net:
                continue
            if _on(a, c, d) or _on(b, c, d) or _on(c, a, b) or _on(d, a, b):
                return False
            if _collinear_overlap(a, b, c, d):
                return False
        return True

    def path_free(self, net, path, *, start=None, end=None) -> bool:
        # The only body exemption is on the first or last straight segment,
        # with a known pin at its end and the escape point on the segment.
        start_owner = end_owner = None
        if start and start.escape is not None:
            if path[0] != start.xy or not _on(start.escape, path[0], path[1]):
                return False
            start_owner = start.owner
        if end and end.escape is not None:
            if path[-1] != end.xy or not _on(end.escape, path[-1], path[-2]):
                return False
            end_owner = end.owner
        last = len(path) - 2
        return all(self.free(net, a, b, escape_owners=(start_owner if i == 0 else None,
                                                     end_owner if i == last else None))
                   for i, (a, b) in enumerate(zip(path, path[1:])))

    def add(self, net, path, plan: Plan):
        first = len(plan.wires)
        for a, b in zip(path, path[1:]):
            self.segments.append((net, a, b))
            plan.wires.append((net, a, b))
        return first


def _on(p, a, b) -> bool:
    """p lies on the closed axis-parallel segment a-b."""
    if abs(a[0] - b[0]) < EPS:
        return abs(p[0] - a[0]) < EPS and min(a[1], b[1]) - EPS <= p[1] <= max(a[1], b[1]) + EPS
    if abs(a[1] - b[1]) < EPS:
        return abs(p[1] - a[1]) < EPS and min(a[0], b[0]) - EPS <= p[0] <= max(a[0], b[0]) + EPS
    return False


def _collinear_overlap(a, b, c, d) -> bool:
    if abs(a[0] - b[0]) < EPS and abs(c[0] - d[0]) < EPS and abs(a[0] - c[0]) < EPS:
        return min(max(a[1], b[1]), max(c[1], d[1])) - max(min(a[1], b[1]), min(c[1], d[1])) > EPS
    if abs(a[1] - b[1]) < EPS and abs(c[1] - d[1]) < EPS and abs(a[1] - c[1]) < EPS:
        return min(max(a[0], b[0]), max(c[0], d[0])) - max(min(a[0], b[0]), min(c[0], d[0])) > EPS
    return False


def _direction(a, b) -> str:
    if abs(a[0] - b[0]) < EPS:
        return "up" if b[1] > a[1] else "down"
    return "right" if b[0] > a[0] else "left"


def _paths(p: Point, q: Point):
    """Straight, one-corner and two-corner (Z or U) paths that leave p and enter q along their exit sides."""
    a, b = p.xy, q.xy
    options = [[a, b]] if abs(a[0] - b[0]) < EPS or abs(a[1] - b[1]) < EPS else [[a, (b[0], a[1]), b], [a, (a[0], b[1]), b]]
    vertical = p.exit in ("up", "down") and q.exit in ("up", "down")
    horizontal = p.exit in ("left", "right") and q.exit in ("left", "right")
    if vertical and abs(a[0] - b[0]) > EPS:
        if p.exit != q.exit:
            middles = [snap((a[1] + b[1]) / 2)]                   # Z: facing pins, cross over half way
        else:
            far = max(a[1], b[1]) if p.exit == "up" else min(a[1], b[1])
            middles = [snap(far + (0.25 if p.exit == "up" else -0.25))]  # U: both pins face the same way
        options += [[a, (a[0], m), (b[0], m), b] for m in middles]
    if horizontal and abs(a[1] - b[1]) > EPS:
        if p.exit != q.exit:
            middles = [snap((a[0] + b[0]) / 2)]
        else:
            far = max(a[0], b[0]) if p.exit == "right" else min(a[0], b[0])
            middles = [snap(far + (0.25 if p.exit == "right" else -0.25))]
        options += [[a, (m, a[1]), (m, b[1]), b] for m in middles]
    for path in options:
        if all(abs(u[0] - v[0]) + abs(u[1] - v[1]) > EPS for u, v in zip(path, path[1:])) and \
                _direction(path[0], path[1]) == p.exit and _direction(path[-1], path[-2]) == q.exit:
            yield path


def _tee_paths(p: Point, a, b):
    """Paths from p, leaving along its exit side, that end inside the wire a-b (not at its ends)."""
    dx, dy = _STEP[p.exit]
    x, y = p.xy
    vertical = abs(a[0] - b[0]) < EPS
    lo, hi = (min(a[1], b[1]), max(a[1], b[1])) if vertical else (min(a[0], b[0]), max(a[0], b[0]))
    inside = lambda v: lo + EPS < v < hi - EPS
    if vertical and dx and (a[0] - x) * dx > EPS and inside(y):
        yield [p.xy, (a[0], y)]
    if not vertical and dy and (a[1] - y) * dy > EPS and inside(x):
        yield [p.xy, (x, a[1])]
    # One corner: go out along the exit side, then turn onto the wire.
    if vertical and dy:
        for t in sorted((v for v in (lo + GRID * k for k in range(1, int((hi - lo) / GRID))) if (v - y) * dy > EPS),
                        key=lambda v: abs(v - y))[:1]:
            yield [p.xy, (x, snap(t)), (a[0], snap(t))]
    if not vertical and dx:
        for t in sorted((v for v in (lo + GRID * k for k in range(1, int((hi - lo) / GRID))) if (v - x) * dx > EPS),
                        key=lambda v: abs(v - x))[:1]:
            yield [p.xy, (snap(t), y), (snap(t), a[1])]


def _footprint(d: dict, masters: dict) -> tuple[float, float, float, float]:
    """Placement bounds, including the symbol's pin graphics and parameter text."""
    geo = masters[d["master"]]
    boxes = [_box(d["orient"], box, 0.0, 0.0) for box in (geo["body"], geo["text"], geo.get("bbox")) if box]
    if not boxes:
        raise ValueError(f"{d['name']}: {d['master']} has no symbol bounds")
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _subcircuit_clearance(d: dict, masters: dict) -> float:
    """Multi-pin custom box subcircuits need extra pin-stub & routing-corridor clearance."""
    geo = masters[d["master"]]
    terms = geo.get("terms") or {}
    body = geo.get("body") or geo.get("bbox")
    if len(terms) >= 3 and body:
        (x0, y0), (x1, y1) = body
        if abs(x1 - x0) >= 0.75 or abs(y1 - y0) >= 0.75:
            return 8 * GRID
    return 3 * GRID


def _column_positions(devices: list[dict], bounds: dict, clearances: dict[str, float] | None = None) -> dict[float, float]:
    """x of each column: col x PITCH_X, with a gap widened where two devices of one row would touch.

    Widening moves every later column by the same amount, so stacked columns stay aligned and a
    circuit placed symmetrically stays symmetric.
    """
    cols = sorted({d["col"] for d in devices})
    xs = {cols[0]: snap(cols[0] * PITCH_X)} if cols else {}
    for d in sorted(devices, key=lambda d: (d["col"], d["row"])):
        if d["col"] not in xs:
            prev = next(reversed(xs))
            xs[d["col"]] = snap(xs[prev] + (d["col"] - prev) * PITCH_X)
        d_gap = clearances.get(d["name"], 3 * GRID) if clearances else 3 * GRID
        for other in devices:
            if other["row"] != d["row"] or other["col"] >= d["col"]:
                continue
            gap = max(d_gap, clearances.get(other["name"], 3 * GRID) if clearances else 3 * GRID)
            need = xs[other["col"]] + bounds[other["name"]][2] - bounds[d["name"]][0] + gap
            xs[d["col"]] = max(xs[d["col"]], math.ceil(need / GRID) * GRID)
    return xs


def _row_positions(devices: list[dict], bounds: dict, column_x: dict, clearances: dict[str, float] | None = None) -> dict:
    """Keep the default row pitch unless tall symbols share the same horizontal space."""
    rows = sorted({d["row"] for d in devices})
    ys = {rows[0]: snap(-rows[0] * PITCH_Y)}
    for prev, row in zip(rows, rows[1:]):
        y = ys[prev] - (row - prev) * PITCH_Y
        for lower in (d for d in devices if d["row"] == row):
            lx0, _, lx1, ly1 = bounds[lower["name"]]
            lx = column_x[lower["col"]]
            l_gap = clearances.get(lower["name"], 3 * GRID) if clearances else 3 * GRID
            for upper in (d for d in devices if d["row"] < row):
                ux0, uy0, ux1, _ = bounds[upper["name"]]
                ux = column_x[upper["col"]]
                gap = max(l_gap, clearances.get(upper["name"], 3 * GRID) if clearances else 3 * GRID)
                if lx + lx0 < ux + ux1 + gap and ux + ux0 < lx + lx1 + gap:
                    need = ys[upper["row"]] + uy0 - ly1 - gap
                    y = min(y, math.floor(need / GRID) * GRID)
        ys[row] = snap(y)
    return ys


def _terminal_nets(device, terminals, pdk_profile: PdkProfileV2 | None = None,
                   mapped_aliases: dict[str, str] | None = None):
    master = "/".join(device["master"].lower().split("/")[:2])
    aliases = {}
    if (master in _POLARIZED_MASTERS or _is_profile_polarized(device["master"])) and len(terminals) == 2:
        aliases = _POLARITY
    elif pdk_profile is not None:
        try:
            entry = pdk_profile.device_entry(device["master"])
        except ValueError:
            entry = {}
        family = str(entry.get("family", "")).casefold()
        if family in {"nmos", "pmos", "mos"}:
            aliases = {str(key).casefold(): str(value) for key, value in
                       {"d": "d", "g": "g", "s": "s", "b": "b", "bulk": "b", "body": "b"}.items()}
            aliases.update({str(key).casefold(): str(value).casefold() for key, value in
                            pdk_profile.terminal_mapping(device["master"], family=family).items()})
        elif family in {"capacitor", "resistor"} and len(terminals) == 2:
            aliases = _POLARITY
        elif family in {"capacitor", "resistor"} and len(terminals) == 3:
            aliases = {**_POLARITY, "b": "b", "bulk": "b", "body": "b", "sub": "b", "substrate": "b"}
    elif master.rsplit("/", 1)[-1].casefold() in {"nch", "pch"}:
        aliases = MOS_TERMINAL
    if not aliases and len(terminals) == 3:
        # Generic 3-terminal devices (e.g. 3-terminal resistors without explicit pdk_profile)
        term_cf = {t.casefold() for t in terminals}
        if term_cf & {"bulk", "sub", "substrate"}:
            aliases = {**_POLARITY, "b": "b", "bulk": "b", "body": "b", "sub": "b", "substrate": "b"}
    by_role = {}
    for terminal in terminals:
        role = aliases.get(terminal.lower())
        if role:
            by_role.setdefault(role, []).append(terminal)
    resolved = {}
    is_single_global = len(terminals) == 1 and (
        master in _GLOBAL_TIE_MASTERS or next(iter(terminals)).endswith("!")
    )
    single_terminal = next(iter(terminals)) if is_single_global else None
    for selector, net in device["nets"].items():
        terminal = selector
        if terminal not in terminals:
            cleaned = selector.strip().strip('"\'')
            if cleaned in terminals:
                terminal = cleaned
            elif is_single_global and single_terminal is not None and cleaned and (
                cleaned.casefold() == single_terminal.casefold()
                or cleaned.rstrip("!").casefold() == single_terminal.rstrip("!").casefold()
            ):
                terminal = single_terminal
            else:
                ci_matches = [t for t in terminals if t.casefold() == cleaned.casefold()]
                if len(ci_matches) == 1:
                    terminal = ci_matches[0]
                else:
                    matches = by_role.get(aliases.get(cleaned.lower()), [])
                    if len(matches) != 1 and cleaned.casefold() in {"b", "bulk", "body", "sub", "substrate"}:
                        bulk_matches = [t for t in terminals if t.casefold() in {"bulk", "sub", "substrate", "body"}]
                        if len(bulk_matches) == 1 and "B" not in terminals:
                            matches = bulk_matches
                    if len(matches) != 1:
                        available = ", ".join(repr(t) for t in sorted(terminals))
                        raise ValueError(
                            f"{device['name']}: {device['master']} has no terminal {selector!r} "
                            f"with an unambiguous match (available terminals: {available})"
                        )
                    terminal = matches[0]
        if terminal in resolved:
            raise ValueError(f"{device['name']}: multiple connections resolve to terminal {terminal}")
        if mapped_aliases is not None and terminal != selector:
            mapped_aliases[selector] = terminal
        resolved[terminal] = net
    missing = terminals.keys() - resolved.keys()
    if missing:
        raise ValueError(f"{device['name']}: connect every terminal; missing {', '.join(sorted(missing))}")
    return resolved


def plan_schematic(request: dict, masters: dict) -> Plan:
    devices = request.get("devices")
    if not isinstance(devices, list) or not devices:
        raise ValueError("devices must list 1 to 120 devices")
    _check_supply_shorts(devices)
    supplied_profile = request.get("pdk_profile")
    if supplied_profile is None and request.get("pdk"):
        supplied_profile = load_pdk_profile(request["pdk"])
    if supplied_profile is not None and not isinstance(supplied_profile, PdkProfileV2):
        supplied_profile = PdkProfileV2.from_dict(supplied_profile)
    _check_reversed_mos_bulk(devices, supplied_profile)
    plan = Plan(pdk_profile=supplied_profile,
                warnings=list(request.get("warnings", ())))
    plan.strict_wires = request.get("wire_policy", {}).get("mode") == "trunks"
    points: list[Point] = []
    obstacles, footprints = [], []
    bounds = {d["name"]: _footprint(d, masters) for d in devices}
    clearances = {d["name"]: _subcircuit_clearance(d, masters) for d in devices}
    column_x = _column_positions(devices, bounds, clearances)
    row_y = _row_positions(devices, bounds, column_x, clearances)
    for d in devices:
        geo = masters[d["master"]]
        x, y = column_x[d["col"]], row_y[d["row"]]
        lib, cell, *view = d["master"].split("/")
        orient, owner = d["orient"], d["name"]
        plan.instances.append((owner, lib, cell, (x, y), orient, d["params"]))
        if view:
            plan.master_views[owner] = view[0]
        bx0, by0, bx1, by1 = bounds[owner]
        footprints.append((x + bx0, y + by0, x + bx1, y + by1))
        body = _box(orient, geo["body"], x, y) if geo["body"] else None
        envelope = _box(orient, geo["escape_envelope"], x, y) if geo.get("escape_envelope") else body
        if body:
            obstacles.append((body, "body", owner))
        if geo["text"]:
            tbox = _box(orient, geo["text"], x, y)
            obstacles.append((tbox, "text", owner))
            plan.text_boxes[owner] = tbox
        dev_aliases: dict[str, str] = {}
        for term, net in _terminal_nets(d, geo["terms"], plan.pdk_profile, mapped_aliases=dev_aliases).items():
            local = geo["terms"][term]
            if local is None:
                raise ValueError(f"{owner}.{term}: {d['master']} has no contact figure for this terminal")
            side = geo.get("sides", {}).get(term) or _exit(local, geo["body"], name=term)
            side = _ORIENT_EXIT.get(orient, {}).get(side, side)
            tx, ty = _xf(orient, *local)
            xy = (snap(x + tx), snap(y + ty)) if plan.strict_wires else (round(x + tx, 9), round(y + ty, 9))
            contact = geo.get("contacts", {}).get(term)
            contact = _box(orient, contact, x, y) if contact else None
            points.append(Point(net, xy, side, owner, term, _escape_at(xy, side, envelope, contact), contact))
            if net != "NC":
                plan.expected[(owner, term)] = net
        if dev_aliases:
            plan.mapped_terminal_aliases[owner] = dev_aliases
    if plan.mapped_terminal_aliases:
        request["_mapped_terminal_aliases"] = {inst: dict(terms) for inst, terms in plan.mapped_terminal_aliases.items()}
    if plan.strict_wires:
        # When an annotation text box overhangs slightly (< 1 GRID) into a pin's
        # first outward grid corridor (e.g. MOS symbol text overhanging beside
        # bulk pin), trim only that facing text edge onto the first outward
        # grid line so strict trunk routing keeps 100% on-grid wire endpoints
        # without ever touching foreign pin contacts or device bodies.
        for idx, (box, kind, owner) in enumerate(obstacles):
            if kind != "text":
                continue
            x0, y0, x1, y1 = box
            for p in points:
                if p.owner != owner:
                    continue
                if MOS_TERMINAL.get(p.term.lower()) == "b" and any(
                    q.owner == owner and q.net == p.net and MOS_TERMINAL.get(q.term.lower()) in ("s", "d")
                    for q in points
                ):
                    continue
                axis = _AXIS[p.exit]
                sign = _STEP[p.exit][axis]
                edge_idx = axis + (2 if sign < 0 else 0)
                edge = (x0, y0, x1, y1)[edge_idx]
                first_grid = snap(p.xy[axis] + sign * GRID)
                contact_edge = p.contact[axis + (2 if sign > 0 else 0)] if p.contact else p.xy[axis]
                if (0 < sign * (edge - p.xy[axis]) < GRID - EPS
                        and sign * (first_grid - contact_edge) > EPS):
                    if edge_idx == 0 and first_grid < x1 - EPS:
                        x0 = first_grid
                    elif edge_idx == 2 and first_grid > x0 + EPS:
                        x1 = first_grid
                    elif edge_idx == 1 and first_grid < y1 - EPS:
                        y0 = first_grid
                    elif edge_idx == 3 and first_grid > y0 + EPS:
                        y1 = first_grid
            obstacles[idx] = ((x0, y0, x1, y1), kind, owner)
    router = Router(obstacles)
    router.points = list(points)
    xs = [b[0] for b in footprints] + [b[2] for b in footprints]
    ys = [b[1] for b in footprints] + [b[3] for b in footprints]
    left, right = snap(min(xs) - MARGIN), snap(max(xs) + MARGIN)
    top, bottom = snap(max(ys) + MARGIN / 2), snap(min(ys) - MARGIN / 2)
    ports = {p["name"]: p for p in request["pins"]}
    by_net: dict[str, list[Point]] = {}
    nc_points: list[Point] = []
    for p in points:
        if p.net == "NC":
            nc_points.append(p)
        else:
            by_net.setdefault(p.net, []).append(p)
    if plan.strict_wires:
        for i, box in enumerate(footprints):
            for j, other in enumerate(footprints[:i]):
                if _crosses_box(box[:2], box[2:], other):
                    raise ValueError(f"Overlapping symbols or parameter text: {devices[i]['name']} and {devices[j]['name']}")
        _route_trunks(by_net, router, plan, ports, request["wire_policy"], (left, right, top, bottom), footprints)
        for idx, p in enumerate(nc_points):
            _place_noconn(idx, p, router, plan)
        return plan
    rail = lambda net: top if SUPPLY_TOP.match(net) else bottom if SUPPLY_BOTTOM.match(net) else None
    # Signal nets with few points first: they get the straight wires; supplies take rails last.
    order = sorted(by_net, key=lambda n: (rail(n) is not None, len(by_net[n]), n))
    for net in order:
        _route_net(net, by_net[net], router, plan, ports.get(net), rail(net), (left, right, top, bottom))
    for idx, p in enumerate(nc_points):
        _place_noconn(idx, p, router, plan)
    return plan


def _manhattan(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _projection(p, segment):
    a, b = segment
    return tuple(max(min(a[i], b[i]), min(p[i], max(a[i], b[i]))) for i in (0, 1))


def _corners(path):
    result = []
    for xy in path:
        if result and result[-1] == xy:
            continue
        if len(result) >= 2 and _on(result[-1], result[-2], xy):
            result.pop()
        result.append(xy)
    return result


def _tracks(router, frame):
    """Visibility grid through actual contacts, free corridors and obstacle edges, snapped to GRID."""
    left, right, top, bottom = frame
    axes = [{snap(left - MARGIN), snap(right + MARGIN)}, {snap(bottom - MARGIN), snap(top + MARGIN)}]
    for axis in (0, 1):
        for box, _, _ in router.obstacles:
            lo = round(math.floor(box[axis] / GRID) * GRID, 6)
            hi = round(math.ceil(box[axis + 2] / GRID) * GRID, 6)
            axes[axis].update((round(lo - GRID, 6), round(hi + GRID, 6)))
        for p in router.points:
            if p.contact:
                lo = round(math.floor((p.contact[axis] - EPS) / GRID) * GRID, 6)
                hi = round(math.ceil((p.contact[axis + 2] + EPS) / GRID) * GRID, 6)
                axes[axis].update((lo, round(lo - GRID, 6), hi, round(hi + GRID, 6)))
        for _, a, b in router.segments:
            for v in (a[axis], b[axis]):
                sv = snap(v)
                axes[axis].update((sv, snap(sv - GRID), snap(sv + GRID)))
    return [sorted(axis) for axis in axes]


def _to_tree(net, start, tree, router, tracks, *, y_limits=(-math.inf, math.inf)):
    occupied = [(a, b) for other, a, b in router.segments if other == net]
    vertices = {q for edge in tree for q in edge} | {q for edge in occupied for q in edge}
    full_tees = {p for p in vertices if len({_direction(p, q) for a, b in occupied
                                             if _on(p, a, b) for q in (a, b) if q != p}) >= 3}

    def clear(a, b):
        if not (y_limits[0] <= min(a[1], b[1]) <= max(a[1], b[1]) <= y_limits[1]
                and router.free(net, a, b) and not any(_on(q, a, b) for q in full_tees)):
            return False
        # Never sail straight through a perpendicular segment of the same net (avoids 4-way crosses).
        for c, d in occupied:
            if (q := _intersection(a, b, c, d)) is not None and q not in (a, b):
                return False
        return True

    goals = sorted({q for edge in tree for q in (*edge, _projection(start, edge))},
                   key=lambda q: (_manhattan(start, q), q))
    if goals[0] == start:
        return [start]
    for end in goals:
        for bend in ((start[0], end[1]), (end[0], start[1])):
            path = _corners([start, bend, end])
            if all(clear(a, b) for a, b in zip(path, path[1:])):
                return path

    # A* on the compressed rectilinear grid. A proper perpendicular crossing is a
    # straight-through step. It cannot become a bend, endpoint or solder dot.
    axes = [sorted(set(track) | {p[i] for p in goals} | {start[i]}) for i, track in enumerate(tracks)]
    indices = [{v: j for j, v in enumerate(axis)} for axis in axes]
    predecessor, costs = {}, {(start, -1): 0.0}
    queue = [(0.0, 0.0, start, -1)]
    while queue:
        _, cost, p, incoming = heappop(queue)
        state = (p, incoming)
        if cost != costs[state]:
            continue
        if any(_on(p, a, b) for a, b in tree):
            path = [p]
            while state in predecessor:
                state = predecessor[state]
                path.append(state[0])
            return _corners(reversed(path))
        for axis, values in enumerate(axes):
            for step in (-1, 1):
                j = indices[axis][p[axis]] + step
                while 0 <= j < len(values):
                    q = (values[j], p[1]) if axis == 0 else (p[0], values[j])
                    if clear(p, q):
                        new = cost + _manhattan(p, q) + (2 * GRID if incoming not in (-1, axis) else 0)
                        key = (q, axis)
                        if new < costs.get(key, math.inf):
                            costs[key], predecessor[key] = new, state
                            distance = min(_manhattan(q, _projection(q, edge)) for edge in tree)
                            heappush(queue, (new + distance, new, q, axis))
                        break
                    if not any(other != net and a[axis] == b[axis] and q not in (a, b) and _on(q, a, b)
                               for other, a, b in router.segments):
                        break
                    j += step
    raise ValueError(f"{net}: no continuous Manhattan path from {start} to its trunk")


def _intersection(a, b, c, d):
    if (a[0] == b[0]) == (c[0] == d[0]):
        return None
    q = (a[0], c[1]) if a[0] == b[0] else (c[0], a[1])
    return q if _on(q, a, b) and _on(q, c, d) else None


def _trim_tree(edges, terminals):
    """Split actual tees, remove unused rail ends and coalesce degree-two straight runs."""
    graph = defaultdict(set)
    vertices = terminals | {p for edge in edges for p in edge}
    for j, (a, b) in enumerate(edges):
        for c, d in edges[:j]:
            if (q := _intersection(a, b, c, d)) is not None:
                vertices.add(q)
    for a, b in edges:
        nodes = sorted(q for q in vertices if _on(q, a, b))
        for p, q in zip(nodes, nodes[1:]):
            graph[p].add(q)
            graph[q].add(p)
    for p in list(graph):
        while p not in terminals and len(graph[p]) == 1:
            q = graph.pop(p).pop()
            graph[q].remove(p)
            p = q
    for p in list(graph):
        if len(graph[p]) == 2 and p not in terminals:
            a, b = graph[p]
            if _on(p, a, b):
                graph[a].remove(p)
                graph[b].remove(p)
                graph[a].add(b)
                graph[b].add(a)
                del graph[p]
    connected, visit = set(), [next(iter(terminals))]
    while visit:
        p = visit.pop()
        if p not in connected:
            connected.add(p)
            visit.extend(graph[p] - connected)
    if terminals - connected or any(len(neighbors) > 3 or p not in connected for p, neighbors in graph.items() if neighbors):
        raise ValueError("Disconnected terminals or ambiguous four-way junction in wire tree")
    return [(p, q) for p in sorted(graph) for q in sorted(graph[p]) if p < q]


def _point_inside_box(xy, box) -> bool:
    x0, y0, x1, y1 = box
    return x0 - EPS <= xy[0] <= x1 + EPS and y0 - EPS <= xy[1] <= y1 + EPS


def _pin_escapes(net, points, router, edges):
    """Reserve the outward contact access before another net can block it."""
    tips = []
    for p in points:
        if MOS_TERMINAL.get(p.term.lower()) == "b":
            tied = next((q for q in points if q.owner == p.owner and MOS_TERMINAL.get(q.term.lower()) in ("s", "d")
                         and router.free(net, p.xy, q.xy)), None)
            if tied:
                edges.append((p.xy, tied.xy))
                router.segments.append((net, p.xy, tied.xy))
                continue
        end = next(_stub_ends(p, (GRID,)))
        if not router.path_free(net, [p.xy, end], start=p):
            # Stay on the schematic GRID when escaping past an adjacent obstacle.
            clean_candidates = []
            text_escape_candidates = []
            axis = _AXIS[p.exit]
            sign = _STEP[p.exit][axis]
            for box, kind, owner in router.obstacles:
                if kind != "text" or owner != p.owner:
                    continue
                edge = box[axis + (2 if sign < 0 else 0)]
                contact = p.contact[axis + (2 if sign > 0 else 0)] if p.contact else p.xy[axis]
                snapped_edge = round((math.floor(edge / GRID) if sign > 0 else math.ceil(edge / GRID)) * GRID, 6)
                if sign * (snapped_edge - contact) > EPS and sign * (snapped_edge - p.xy[axis]) > EPS:
                    clean_candidates.append((snapped_edge, p.xy[1]) if axis == 0 else (p.xy[0], snapped_edge))
                far_edge = box[axis + (2 if sign > 0 else 0)]
                for step in (1, 2, 3):
                    past_text = round(
                        (math.ceil(far_edge / GRID) + step if sign > 0 else math.floor(far_edge / GRID) - step) * GRID,
                        6,
                    )
                    if sign * (past_text - contact) > EPS:
                        cand = (past_text, p.xy[1]) if axis == 0 else (p.xy[0], past_text)
                        clean_candidates.append(cand)
                        if _point_inside_box(p.xy, box) or sign * (edge - p.xy[axis]) <= GRID + EPS:
                            text_escape_candidates.append(cand)
            end = next((q for q in clean_candidates if router.free(net, p.xy, q)), None)
            if end is None:
                # Some PDK symbols (e.g. 3-terminal poly resistors) place a pin such as
                # BULK inside the symbol's own CDF parameter text box. Allow only this
                # pin's outward escape leg to cross its own text box to a clear GRID exit.
                end = next(
                    (
                        q
                        for q in text_escape_candidates
                        if not any(_point_inside_box(q, box) for box, _, _ in router.obstacles)
                        and router.free(net, p.xy, q, escape_text_owners=(p.owner,))
                    ),
                    None,
                )
            if end is None:
                raise ValueError(f"{net}: blocked contact escape at {p.owner}.{p.term}")
        edges.append((p.xy, end))
        router.segments.append((net, p.xy, end))
        tips.append(end)
    return tips


def _label_alignment(net, at, plan, footprints, *, include_corners: bool = False):
    order = ("lowerCenter", "upperCenter", "centerLeft", "centerRight")
    if include_corners:
        order = (*order, "lowerLeft", "upperLeft", "lowerRight", "upperRight")
    for align in order:
        box = _label_box(net, at, align)
        if (not any(_crosses_box(box[:2], box[2:], obstacle) for obstacle in footprints)
                and not any(_crosses_box(c, d, box) for other, c, d in plan.wires if other != net)
                and _label_room(plan, net, at, align)):
            return align
    return None


def _segment_grid_points(a, b):
    """Yield on-grid points along orthogonal segment a-b ordered from midpoint outward."""
    axis = 0 if abs(a[1] - b[1]) < EPS else 1
    lo, hi = min(a[axis], b[axis]), max(a[axis], b[axis])
    mid = (lo + hi) / 2
    first = math.ceil((lo - EPS) / GRID)
    last = math.floor((hi + EPS) / GRID)
    coords = sorted((round(k * GRID, 6) for k in range(first, last + 1)), key=lambda v: abs(v - mid))
    for v in coords:
        yield (v, a[1]) if axis == 0 else (a[0], v)


def _name_tree(net, plan, footprints):
    indices = sorted((i for i, (n, _, _) in enumerate(plan.wires) if n == net),
                     key=lambda i: -_length(plan.wires[i]))
    for i in indices:
        _, a, b = plan.wires[i]
        for fraction in (0.5, 0.25, 0.75, 0, 1):
            raw_at = tuple(u + (v - u) * fraction for u, v in zip(a, b))
            at = tuple(
                u if abs(u - v) < EPS else min(max(u, v), max(min(u, v), snap(c)))
                for u, v, c in zip(a, b, raw_at)
            )
            if align := _label_alignment(net, at, plan, footprints):
                plan.labels.append((net, i, at, align))
                return
    for include_corners in (False, True):
        for i in indices:
            _, a, b = plan.wires[i]
            for at in _segment_grid_points(a, b):
                if align := _label_alignment(net, at, plan, footprints, include_corners=include_corners):
                    plan.labels.append((net, i, at, align))
                    return
    raise ValueError(f"{net}: no unobstructed label position on its connected tree")


def _name_stub(net, point, tip, box, router, plan, footprints):
    """Extend a singleton or local-label stub only after contacts and wires are reserved."""
    left, bottom = (math.floor(c / GRID) * GRID - GRID for c in box[:2])
    right, top = (math.ceil(c / GRID) * GRID + GRID for c in box[2:])
    x, y = tip
    base_candidates = {tip, (left, y), (right, y), (x, bottom), (x, top),
                       *_stub_ends(point, (STUB, 6 * GRID, 8 * GRID, MARGIN))}
    extra_candidates = set()
    for step in (2, 3, 4, 6):
        delta = step * GRID
        extra_candidates.update({(snap(x + delta), y), (snap(x - delta), y),
                                 (x, snap(y + delta)), (x, snap(y - delta))})
    extra_candidates -= base_candidates
    for pool, include_corners in (
        (base_candidates, False),
        (base_candidates, True),
        (extra_candidates, False),
        (extra_candidates, True),
    ):
        for at in sorted(pool, key=lambda p: (_manhattan(p, tip), p)):
            if at != tip and (not router.free(net, tip, at) or _collinear_overlap(point.xy, tip, tip, at)
                              or any(_crosses_box(tip, at, _label_box(n, xy, align)) for n, _, xy, align in plan.labels)):
                continue
            if align := _label_alignment(net, at, plan, footprints, include_corners=include_corners):
                if at == tip:
                    index = next(i for i, (n, a, b) in enumerate(plan.wires) if n == net and _on(tip, a, b))
                else:
                    index = router.add(net, [tip, at], plan)
                plan.labels.append((net, index, at, align))
                return
    raise ValueError(f"{net}: no unobstructed label position on its connected tree")


def _route_trunks(by_net, router, plan, ports, policy, frame, footprints):
    left, right, top, bottom = frame
    local_nets = set(policy.get("local_label_nets", ()))
    rails = {n: top + i * MARGIN for i, n in enumerate(policy["supply_nets"]) if n not in local_nets}
    rails.update({n: bottom - i * MARGIN for i, n in enumerate(policy["ground_nets"]) if n not in local_nets})
    trees, escapes, tips = defaultdict(list), defaultdict(list), {}
    tip_owners: dict[tuple[str, tuple[float, float]], Point] = {}
    port_stubs: dict[str, tuple[tuple[float, float], tuple[float, float], str]] = {}
    terminals = {net: {p.xy for p in points} for net, points in by_net.items()}
    active = [p.xy[0] for p in router.points if p.term.lower() in MOS_TERMINAL]
    rail_ends = {n: (right if len(policy[key]) > 1 else max(active, default=right)) + i * 4 * GRID
                 for key in ("supply_nets", "ground_nets") for i, n in enumerate(policy[key]) if n not in local_nets}
    for net, y in rails.items():
        rail_end = rail_ends[net]
        a, b = (left, y), (rail_end, y)
        trees[net].append((a, b))
        router.segments.append((net, a, b))
        if port := ports.get(net):
            _add_pin(plan, router, port, a, "rail")
            terminals[net].add(a)
    pin_rows = defaultdict(list)
    for net, group in sorted(by_net.items()):
        group = sorted(group, key=lambda p: (p.owner, p.term))
        tips[net] = _pin_escapes(net, group, router, escapes[net])
        by_xy = {p.xy: p for p in group}
        tip_set = set(tips[net])
        for a, b in escapes[net]:
            if b in tip_set and a in by_xy:
                tip_owners[(net, b)] = by_xy[a]
        if net in rails or net not in ports:
            continue
        port = ports[net]
        gates = [p for p in group if MOS_TERMINAL.get(p.term.lower()) == "g"]
        side = ("right" if port["direction"] == "output" else
                gates[0].exit if len(gates) == 1 and gates[0].exit in ("right", "left") else "left")
        x = right if side == "right" else left
        target = min(gates or group, key=lambda p: abs(p.xy[0] - x))
        y = snap(target.xy[1])
        def _candidate_pin_conflicts(cx: float, cy: float) -> bool:
            inw = (cx + (GRID if side == "left" else -GRID), cy)
            off = _xf({("input", "right"): "MY", ("output", "left"): "MY"}.get((port["direction"], side), "R0"),
                      *PIN_TERM[port["direction"]])
            p_orig = (snap(cx - off[0]), snap(cy - off[1]))
            px0, py0, px1, py1 = _pin_obstacle_box(port, (cx, cy), p_orig, side)
            px0, px1 = min(px0, inw[0]), max(px1, inw[0])
            for bx0, by0, bx1, by1 in plan.pin_boxes:
                if px0 < bx1 + GRID - EPS and bx0 < px1 + GRID - EPS and py0 < by1 + GRID - EPS and by0 < py1 + GRID - EPS:
                    return True
            for other_net, sa, sb in router.segments:
                if other_net != net and _touches_box(sa, sb, (px0, py0, px1, py1)):
                    return True
            return False

        # Single-gate inputs stay beside the pair, even when the amplifier's
        # second stage extends far past the outward-facing gate.
        if len(group) == len(gates) == 1 and port["direction"] == "input":
            sign = 1 if side == "right" else -1
            local = snap(target.xy[0] + sign * MARGIN)
            text_end = (local + sign * (len(net) + 2) * GRID, y)
            if (not any(_crosses_box((local, y), text_end, b) for b in footprints)
                    and not _candidate_pin_conflicts(local, y)):
                x = local
        while (any(abs(y - other) < 4 * GRID for other in pin_rows[x])
               or y in rails.values()
               or _candidate_pin_conflicts(x, y)):
            y -= 4 * GRID
        pin_rows[x].append(y)
        at, inward = (x, y), (x + (GRID if side == "left" else -GRID), y)
        _add_pin(plan, router, port, at, side)
        terminals[net].add(at)
        trees[net].append((at, inward))
        router.segments.append((net, at, inward))
        port_stubs[net] = (at, inward, side)

    tracks = _tracks(router, frame)
    order = sorted(by_net, key=lambda n: (n not in rails, len(tips[n]), n))
    label_anchors = {}
    local_stub_anchors: list[tuple[str, Point, tuple[float, float]]] = []
    local_port_stubs: list[tuple[str, tuple[float, float], tuple[float, float], str]] = []
    for net in order:
        if net in local_nets:
            # Explicit named-continuation net: keep clean short labeled stubs at each
            # terminal (preserving same-device bulk ties) instead of long cross-sheet trunks.
            seen_edges = set()
            for a, b in (*escapes[net], *(trees[net] if net in ports else ())):
                key = (a, b) if a <= b else (b, a)
                if key not in seen_edges:
                    seen_edges.add(key)
                    plan.wires.append((net, a, b))
            for tip in dict.fromkeys(tips[net]):
                point = tip_owners.get((net, tip), by_net[net][0])
                local_stub_anchors.append((net, point, tip))
            if net in ports and net in port_stubs:
                local_port_stubs.append((net, *port_stubs[net]))
            continue
        tree = trees[net]
        pending = sorted(set(tips[net]))
        rail_end = rail_ends.get(net)
        if rail_end is not None and net in ports and rail_end - max(p[0] for p in pending) > GRID:
            # Carry even an asymmetric domain across the active bank. End its
            # far side at a real drop so schCheck sees no dangling rail tip.
            y = rails[net]
            y_limits = min(b[1] for b in footprints), max(b[3] for b in footprints)
            entry_y = (math.floor(y_limits[1] / GRID) if net in policy["supply_nets"]
                       else math.ceil(y_limits[0] / GRID)) * GRID
            turn, end = (rail_end, entry_y), (rail_end, y)
            approach = None
            chosen_tip = None
            if router.free(net, turn, end):
                for tip in sorted(pending, key=lambda p: _manhattan(p, turn)):
                    tip_limits = (min(y_limits[0], tip[1]), max(y_limits[1], tip[1]))
                    try:
                        approach = _to_tree(net, tip, [(turn, turn)], router, tracks, y_limits=tip_limits) + [end]
                        chosen_tip = tip
                        break
                    except ValueError:
                        continue
            if approach is not None and chosen_tip is not None:
                for a, b in zip(approach, approach[1:]):
                    tree.append((a, b))
                    router.segments.append((net, a, b))
                pending.remove(chosen_tip)
        if not tree:
            root = pending.pop(0)
            tree.append((root, root))
        while pending:
            start = min(pending, key=lambda p: min(_manhattan(p, _projection(p, e)) for e in tree))
            pending.remove(start)
            path = _to_tree(net, start, tree, router, tracks)
            # Stop on the first physical contact with the tree, including a tee
            # crossed on the way to a farther candidate. Never create a loop.
            branch = []
            for a, b in zip(path, path[1:]):
                contacts = [q for c, d in tree for q in (c, d, _intersection(a, b, c, d))
                            if q is not None and _on(q, a, b)]
                if contacts:
                    b = min(contacts, key=lambda q: _manhattan(a, q))
                if a != b:
                    branch.append((a, b))
                    router.segments.append((net, a, b))
                if contacts:
                    break
            tree.extend(branch)
        if len(terminals[net]) == 1:
            label_anchors[net] = tips[net][0]
            terminals[net].add(label_anchors[net])  # keep the named end of a one-terminal stub
        edges = _trim_tree(tree + escapes[net], terminals[net])
        plan.wires.extend((net, a, b) for a, b in edges)
    router.segments = list(plan.wires)
    for net in order:
        if net not in ports and net not in label_anchors and net not in local_nets:
            _name_tree(net, plan, footprints)
    instance_footprints = {inst[0]: box for inst, box in zip(plan.instances, footprints)}
    for net, tip in label_anchors.items():
        if net not in ports:
            point = by_net[net][0]
            _name_stub(net, point, tip, instance_footprints[point.owner], router, plan, footprints)
    for net, point, tip in local_stub_anchors:
        _name_stub(net, point, tip, instance_footprints[point.owner], router, plan, footprints)
    for net, at, inward, side in local_port_stubs:
        step = 1 if side == "left" else -1
        for k in (0, 1, 2, 3, 4):
            cand = (snap(inward[0] + step * k * GRID), inward[1])
            if k > 0 and not router.free(net, inward, cand):
                break
            align = _label_alignment(net, cand, plan, footprints, include_corners=True)
            if align:
                if k == 0:
                    index = next(i for i, (n, a, b) in enumerate(plan.wires) if n == net and _on(inward, a, b))
                else:
                    index = router.add(net, [inward, cand], plan)
                plan.labels.append((net, index, cand, align))
                break


def _route_net(net, group, router, plan, port, rail_y, frame):
    left, right, top, bottom = frame
    parent = list(range(len(group)))

    def find(i):
        while parent[i] != i:
            i = parent[i]
        return i

    # A MOS bulk beside its source or drain on the same net: tie them along the pin axis.
    for i, p in enumerate(group):
        for j, q in enumerate(group):
            if i < j and p.owner == q.owner and "B" in (p.term, q.term) and (
                abs(p.xy[0] - q.xy[0]) < EPS or abs(p.xy[1] - q.xy[1]) < EPS
            ) and find(i) != find(j) and router.path_free(net, [p.xy, q.xy]):
                router.add(net, [p.xy, q.xy], plan)
                parent[find(i)] = find(j)
    edges = []
    for i, p in enumerate(group):
        for j, q in enumerate(group):
            # Supplies go straight to their rail; pairwise runs would draw a second rail beside it.
            if i < j and p.owner != q.owner and rail_y is None:
                for path in _paths(p, q):
                    length = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(path, path[1:]))
                    edges.append((length, len(path), i, j, path))
    owner_of = {}   # wire index -> point index of its cluster
    for length, _, i, j, path in sorted(edges, key=lambda e: e[:2]):
        if length <= MAX_WIRE and find(i) != find(j) and router.path_free(net, path, start=group[i], end=group[j]):
            first = router.add(net, path, plan)
            for k in range(first, len(plan.wires)):
                owner_of[k] = i
            parent[find(i)] = find(j)
    for k, wire in enumerate(plan.wires):
        if wire[0] == net and k not in owner_of:
            owner_of[k] = next((i for i, p in enumerate(group) if _on(p.xy, wire[1], wire[2])), 0)
    # Join what is still apart with a T: a pin wired straight, or round one corner, onto the middle of a wire
    # of the same net elsewhere (Virtuoso joins a wire end that lands on a wire).
    while rail_y is None:
        best = None
        for i, p in enumerate(group):
            for k, owner in owner_of.items():
                if find(owner) == find(i):
                    continue
                _, a, b = plan.wires[k]
                for path in _tee_paths(p, a, b):
                    length = sum(abs(u[0] - v[0]) + abs(u[1] - v[1]) for u, v in zip(path, path[1:]))
                    if length <= MAX_WIRE and (best is None or length < best[0]) and router.path_free(net, path, start=p):
                        best = (length, i, owner, path)
        if best is None:
            break
        _, i, owner, path = best
        first = router.add(net, path, plan)
        for k in range(first, len(plan.wires)):
            owner_of[k] = i
        parent[find(i)] = find(owner)
    clusters: dict[int, list[Point]] = {}
    for i, p in enumerate(group):
        clusters.setdefault(find(i), []).append(p)
    named = False
    if rail_y is not None:
        want, drops = ("up" if rail_y == top else "down"), {}
        for root, members in clusters.items():
            for p in members:
                end = (p.xy[0], rail_y)
                if p.exit == want and router.path_free(net, [p.xy, end], start=p):
                    drops[root] = [p.xy, end]
                    break
        if drops:
            stops = sorted({end[0] for _, end in drops.values()})
            start = snap(left + 0.25) if port else stops[0]
            rail = [(x, rail_y) for x in sorted(set([start, *stops]))]
            if len(rail) == 1 or router.path_free(net, rail):
                for path in drops.values():
                    router.add(net, path, plan)
                router.add(net, rail, plan)
                if port:
                    _add_pin(plan, router, port, (start, rail_y), "rail")
                    named = True
                elif not any(_on_label(plan, net)):
                    plan.labels.append((net, len(plan.wires) - 1, rail[-1], "lowerLeft"))
                clusters = {root: members for root, members in clusters.items() if root not in drops}
    for members in clusters.values():
        if port and not named and _port_straight(plan, router, port, members, left, right):
            named = True
            continue
        if len(members) > 1:
            # Name the wired group on its longest wire, so the netlist carries the intended name.
            index = max((k for k, w in enumerate(plan.wires) if w[0] == net and any(_on(p.xy, w[1], w[2]) for p in members)),
                        key=lambda k: _length(plan.wires[k]))
            a, b = plan.wires[index][1], plan.wires[index][2]
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            plan.labels.append((net, index, mid, "lowerCenter" if abs(a[1] - b[1]) < EPS else "centerLeft"))
            continue
        _label_stub(net, members[0], router, plan)
    if port and not named:
        _add_pin_with_label(plan, router, port, left, right, top, bottom)


def _on_label(plan, net):
    return (True for label in plan.labels if label[0] == net)


def _stub_ends(p: Point, lengths):
    """Try progressively shorter or longer stubs while preserving a true pin center."""
    axis, tried = _AXIS[p.exit], set()
    sign = _STEP[p.exit][axis]
    for length in lengths:
        along = snap(p.xy[axis] + sign * length)
        if p.escape is not None and sign * (along - p.escape[axis]) < 0:
            along = p.escape[axis]
        end = (along, p.xy[1]) if axis == 0 else (p.xy[0], along)
        if end not in tried:
            tried.add(end)
            yield end


def _label_box(net, at, justify):
    # Stick-font size plus a small gap between adjacent names.
    x, y = at
    w, h = max(GRID, 0.045 * len(net)), 1.5 * GRID
    if justify.endswith("Right"):
        x -= w
    elif justify.endswith("Center"):
        x -= w / 2
    if justify.startswith("upper"):
        y -= h
    elif justify.startswith("center"):
        y -= h / 2
    return x, y, x + w, y + h


def _label_room(plan, net, at, justify):
    x0, y0, x1, y1 = _label_box(net, at, justify)
    return (not any(_crosses_box((x0, y0), (x1, y1), _label_box(other, xy, align))
                    for other, _, xy, align in plan.labels)
            and not any(_crosses_box((x0, y0), (x1, y1), box)
                        for box in plan.pin_boxes))


def _label_stub(net, p, router, plan):
    """A short wire in the pin's own direction that carries the net name."""
    dx, dy = _STEP[p.exit]
    justify = _JUSTIFY[p.exit]
    tbox = plan.text_boxes.get(p.owner)
    # A MOS bulk faces the parameter text; route its stub perpendicularly clear of the text box
    # so the net label does not overlap the device parameters (supports horizontal and R90/R270 vertical exits).
    if MOS_TERMINAL.get(p.term.lower()) == "b" and tbox is not None and p.exit in ("left", "right"):
        if tbox[1] - EPS <= p.xy[1] <= tbox[3] + EPS:
            cx = snap(p.xy[0] + dx * GRID)
            start = p
            edge = tbox[0] if dx > 0 else tbox[2]
            contact_edge = p.contact[2 if dx > 0 else 0] if p.contact else p.xy[0]
            if (dx * (cx - edge) > EPS and dx * (edge - p.xy[0]) >= GRID / 2
                    and dx * (edge - contact_edge) > EPS):
                # The text starts before the first grid line. Allow the earlier turn only
                # with normal collision checks, including the pin owner's actual body.
                cx, start = edge, None
            candidates = sorted(
                (snap(tbox[3] + 2 * GRID), snap(tbox[1] - 2 * GRID),
                 snap(tbox[3] + GRID), snap(tbox[1] - GRID)),
                key=lambda ey: (
                    0 if (ey > tbox[3] + 1.5 * GRID or ey < tbox[1] - 1.5 * GRID) else 1,
                    abs(ey - p.xy[1]),
                ),
            )
            for ey in candidates:
                if tbox[1] - EPS <= ey <= tbox[3] + EPS:
                    continue
                for path in (
                    [p.xy, (cx, p.xy[1]), (cx, ey), (snap(cx + dx * GRID), ey)],
                    [p.xy, (cx, p.xy[1]), (cx, ey)],
                ):
                    if router.path_free(net, path, start=start) and _label_room(plan, net, path[-1], justify):
                        router.add(net, path, plan)
                        index = len(plan.wires) - 1
                        plan.labels.append((net, index, path[-1], justify))
                        return
    elif MOS_TERMINAL.get(p.term.lower()) == "b" and tbox is not None and p.exit in ("up", "down"):
        if tbox[0] - EPS <= p.xy[0] <= tbox[2] + EPS:
            cy = snap(p.xy[1] + dy * GRID)
            start = p
            edge = tbox[1] if dy > 0 else tbox[3]
            contact_edge = p.contact[3 if dy > 0 else 1] if p.contact else p.xy[1]
            if (dy * (cy - edge) > EPS and dy * (edge - p.xy[1]) >= GRID / 2
                    and dy * (edge - contact_edge) > EPS):
                cy, start = edge, None
            candidates = sorted(
                (snap(tbox[2] + 2 * GRID), snap(tbox[0] - 2 * GRID),
                 snap(tbox[2] + GRID), snap(tbox[0] - GRID)),
                key=lambda ex: (
                    0 if (ex > tbox[2] + 1.5 * GRID or ex < tbox[0] - 1.5 * GRID) else 1,
                    abs(ex - p.xy[0]),
                ),
            )
            for ex in candidates:
                if tbox[0] - EPS <= ex <= tbox[2] + EPS:
                    continue
                for path in (
                    [p.xy, (p.xy[0], cy), (ex, cy), (ex, snap(cy + dy * GRID))],
                    [p.xy, (p.xy[0], cy), (ex, cy)],
                ):
                    if router.path_free(net, path, start=start) and _label_room(plan, net, path[-1], justify):
                        router.add(net, path, plan)
                        index = len(plan.wires) - 1
                        plan.labels.append((net, index, path[-1], justify))
                        return
    for end in _stub_ends(p, (STUB, STUB / 2, GRID, 6 * GRID, 8 * GRID)):
        if router.path_free(net, [p.xy, end], start=p) and _label_room(plan, net, end, justify):
            router.add(net, [p.xy, end], plan)
            index = len(plan.wires) - 1
            plan.labels.append((net, index, end, justify))
            return
    if tbox is not None and (
        _point_inside_box(p.xy, tbox)
        or _crosses_box(p.xy, next(_stub_ends(p, (STUB,))), tbox)
    ):
        axis = _AXIS[p.exit]
        sign = _STEP[p.exit][axis]
        far_edge = tbox[axis + (2 if sign > 0 else 0)]
        for step in (1, 2, 3, 4):
            past = round(
                (math.ceil(far_edge / GRID) + step if sign > 0 else math.floor(far_edge / GRID) - step) * GRID,
                6,
            )
            end = (past, p.xy[1]) if axis == 0 else (p.xy[0], past)
            if (router.free(net, p.xy, end, escape_text_owners=(p.owner,))
                    and _label_room(plan, net, end, justify)):
                router.add(net, [p.xy, end], plan)
                index = len(plan.wires) - 1
                plan.labels.append((net, index, end, justify))
                return
    plan.notes.append(f"{net}: no room for a label stub at {p.owner}.{p.term}")


def _place_noconn(idx: int, p: Point, router: Router, plan: Plan):
    """Attach basic/noConn on a short free stub from an NC terminal, or directly at p.xy."""
    nc_net = f"__NC_{idx}"
    for end in _stub_ends(p, (STUB / 2, GRID)):
        if router.path_free(nc_net, [p.xy, end], start=p):
            router.add(nc_net, [p.xy, end], plan)
            plan.no_conns.append((f"nc{idx}", end, "R0"))
            return
    plan.no_conns.append((f"nc{idx}", p.xy, "R0"))


def _length(wire) -> float:
    _, a, b = wire
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


PIN_TERM = {"input": (-0.0625, 0.0), "output": (0.0625, 0.0), "inputOutput": (0.0, 0.0)}


def _pin_obstacle_box(port: dict, at, pin_origin, where: str) -> tuple[float, float, float, float]:
    """Physical bounding box of the basic pin glyph and its outward-extending name label."""
    span = (len(port["name"]) + 3) * GRID
    x_lo, x_hi = min(at[0], pin_origin[0]), max(at[0], pin_origin[0])
    y_lo, y_hi = min(at[1], pin_origin[1]), max(at[1], pin_origin[1])
    if where == "left":
        return (snap(at[0] - span), snap(y_lo - 2 * GRID), snap(x_hi), snap(y_hi + 2 * GRID))
    if where == "right":
        return (snap(x_lo), snap(y_lo - 2 * GRID), snap(at[0] + span), snap(y_hi + 2 * GRID))
    return (snap(x_lo - span), snap(y_lo - 2 * GRID), snap(x_hi + GRID), snap(y_hi + 2 * GRID))


def _add_pin(plan: Plan, router: Router, port: dict, at, where: str):
    """Pin whose connection point is at; the pin glyph points away from the circuit."""
    direction = port["direction"]
    orient = {("input", "right"): "MY", ("output", "left"): "MY"}.get((direction, where), "R0")
    if direction == "inputOutput" and where == "rail" and SUPPLY_BOTTOM.match(port["name"]):
        orient = "MX"
    off = _xf(orient, *PIN_TERM[direction])
    pin_origin = (snap(at[0] - off[0]), snap(at[1] - off[1]))
    plan.pins.append((port["name"], direction, pin_origin, orient))
    pin_owner = "pin:" + port["name"]
    router.points.append(Point(port["name"], at, "left", pin_owner))
    pin_box = _pin_obstacle_box(port, at, pin_origin, where)
    router.obstacles.append((pin_box, "pin", pin_owner))
    plan.pin_boxes.append(pin_box)


def _port_straight(plan, router, port, members, left, right) -> bool:
    """A port pin on the margin its device pin faces (inputs prefer the left, outputs the right), wired straight."""
    sides = ("right", "left") if port["direction"] == "output" else ("left", "right")
    for side in sides:
        edge = right if side == "right" else left
        for p in sorted(members, key=lambda p: abs(p.xy[0] - edge)):
            end = (edge, p.xy[1])
            if p.exit == side and snap(p.xy[1]) == p.xy[1] and router.path_free(port["name"], [p.xy, end], start=p):
                router.add(port["name"], [p.xy, end], plan)
                _add_pin(plan, router, port, end, side)
                return True
    return False


def _add_pin_with_label(plan, router, port, left, right, top, bottom):
    """A pin at the margin with a short labelled wire; the label joins it to the net by name."""
    side = "right" if port["direction"] == "output" else "left"
    x = right if side == "right" else left
    step = -0.25
    y = snap(top - 0.25)
    while y > bottom - 5:
        stub = (snap(x + (0.375 if side == "right" else -0.375)), y)
        if router.path_free(port["name"], [(x, y), stub]):
            index = router.add(port["name"], [(x, y), stub], plan)
            plan.labels.append((port["name"], index, (snap((x + stub[0]) / 2), y), "lowerCenter"))
            _add_pin(plan, router, port, stub, side)
            return
        y = snap(y + step)
    plan.notes.append(f"{port['name']}: no free place for the pin")


def _pt(p) -> str:
    return f"list({p[0]:.12g} {p[1]:.12g})"


def _q(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError(f"SKILL string literal requires str, got {type(text).__name__}")
    if "\x00" in text:
        raise ValueError("SKILL string literal cannot contain NUL bytes")
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    if _has_control_chars(escaped):
        raise ValueError("SKILL string literal cannot contain illegal control characters")
    return '"' + escaped + '"'


_quote = _q


def _cdf_param_sort_key(key: str) -> int:
    """Deterministic CDF application order: l -> fingers/nf -> wf/fw -> w -> other -> multipliers."""
    cf = str(key).casefold()
    if cf in {"l", "length", "length (m)"}:
        return 0
    if cf in {"fingers", "nf"}:
        return 1
    if cf in {"wf", "fw", "finger width", "wfg"}:
        return 2
    if cf in {"w", "width", "total width (m)", "w_total_m"}:
        return 3
    if cf in {"m", "mr", "simm", "multi", "multiplier"}:
        return 5
    return 4


def _ordered_cdf_items(params: dict) -> list[tuple[str, str]]:
    return [pair for _, pair in sorted(enumerate(params.items()), key=lambda row: (_cdf_param_sort_key(row[1][0]), row[0]))]


def _device_cdf_skill(plan: Plan) -> dict[str, str]:
    if not any(params for _, _, _, _, _, params in plan.instances):
        return {}
    profiles = [plan.pdk_profile] if plan.pdk_profile is not None else list(load_pdk_profiles().values())
    bindings = {}
    for name, lib, cell, _, _, params in plan.instances:
        if not params:
            continue
        master = f"{lib}/{cell}"
        profile = None
        device = {}
        for candidate in profiles:
            try:
                device = dict(candidate.device_entry(master))
            except ValueError:
                continue
            profile = candidate
            break
        aliases: dict[str, tuple[str, ...] | list[str]] = {}
        if master.casefold() == "analoglib/ipulse":
            aliases = _IPULSE_CDF_FIELDS
        checks, inputs = {}, []
        skip_keys: set[str] = set()
        if profile is not None:
            aliases.update({key: tuple(values) for key, values in profile.parameter_mapping(master).items()})
        aliases_cf = {str(key).casefold(): tuple(values) for key, values in aliases.items()}
        # A profile can select a passive option through an explicit CDF field (only for MIM-style capacitors,
        # not finger-MOM capacitors whose explicit cdf_params omit 'capacitor').
        explicit_cdf = device.get("cdf_params")
        is_finger_mom = bool(
            (isinstance(explicit_cdf, (list, tuple)) and len(explicit_cdf) > 0)
            or any(k.casefold() in {"nfinger", "lfinger", "wfinger", "sfinger"} for k in aliases)
        )
        if device.get("family") == "capacitor" and "capacitor" in params and not is_finger_mom:
            checks["capacitor"] = params["capacitor"]
        is_mos = str(device.get("family", "")).casefold() in {"mos", "nmos", "pmos"}
        if profile is not None and is_mos:
            cdf = profile.cdf_mapping("mos")
            is_total_mode = (profile.cdf.get("width_mode") == "total")
            finger_width_field = profile.cdf.get("finger_width_param") or "Finger Width"
            if is_total_mode:
                aliases.update({
                    "w": (cdf["total_width"], "w"),
                    "wf": (finger_width_field, "fw", "wf"),
                    "fw": (finger_width_field, "fw", "wf"),
                    "l": (cdf["length"], "l"),
                    "nf": (cdf["fingers"], "nf", "fingers"),
                    "fingers": (cdf["fingers"], "nf", "fingers"),
                    "m": (cdf["multiplier"], cdf["netlist_multiplier_attr"], "m"),
                    "mr": (cdf["netlist_multiplier_attr"], "mr"),
                    "simM": (cdf["netlist_multiplier_attr"], "simM"),
                })
            else:
                aliases.update({
                    "w": (cdf["width"], "w"),
                    "wf": (cdf["width"], "wf"),
                    "fw": (finger_width_field, "fw", "wf"),
                    "l": (cdf["length"], "l"),
                    "nf": (cdf["fingers"], "nf", "fingers"),
                    "fingers": (cdf["fingers"], "nf", "fingers"),
                    "m": (cdf["multiplier"], cdf["netlist_multiplier_attr"], "m"),
                    "mr": (cdf["netlist_multiplier_attr"], "mr"),
                    "simM": (cdf["netlist_multiplier_attr"], "simM"),
                })
            mos_readback = set((profile.cdf.get("mos") or {}).get("readback") or ())
            if is_total_mode:
                total_w = si(params.get(cdf["total_width"], params.get("w")))
                finger_w = si(params.get("wf", params.get("fw", params.get(finger_width_field))))
                count = si(params.get(cdf["fingers"], params.get("fingers", params.get("nf"))))
                if total_w is not None and count is not None:
                    if not math.isfinite(total_w) or total_w <= 0 or not math.isfinite(count) or count < 1 or not count.is_integer():
                        raise ValueError(f"{name}: multi-finger MOS requires positive width and integer fingers")
                    if finger_w is not None and not math.isclose(finger_w * count, total_w, rel_tol=1e-3):
                        raise ValueError(f"{name}: total width w must equal finger width (wf/fw) x fingers")
                elif total_w is not None and finger_w is not None and not math.isclose(finger_w, total_w, rel_tol=1e-3):
                    raise ValueError(f"{name}: total width w must equal finger width (wf/fw) x fingers")
                if "w" in params or cdf["total_width"] in params:
                    # Total width + fingers already determines finger width via the PDK callback;
                    # avoid duplicate or conflicting CDF writes to both w and wf/fw.
                    skip_keys.update({"wf", "fw"})
                elif "wf" in params and "fw" in params:
                    # Both aliases supplied without w: emit only one editable finger-width write.
                    skip_keys.add("fw")
                if "wf" in mos_readback and "wf" in params and "wf" not in skip_keys:
                    checks["wf"] = params["wf"]
            else:
                if "wf" in params:
                    checks["wf"] = params["wf"]
                width = si(params.get(cdf["width"], params.get(cdf["total_width"], params.get("w"))))
                count = si(params.get(cdf["fingers"], params.get("fingers", params.get("nf"))))
                if width is not None and count is not None:
                    if not math.isfinite(width) or width <= 0 or not math.isfinite(count) or count < 1 or not count.is_integer():
                        raise ValueError(f"{name}: multi-finger MOS requires positive finger width and integer fingers")
                    total = width * count
                    if not math.isfinite(total):
                        raise ValueError(f"{name}: total MOS width is out of range")
                    if "wf" in checks and (expected := si(checks["wf"])) is not None and not math.isclose(total, expected, rel_tol=1e-9):
                        raise ValueError(f"{name}: wf must equal w x fingers")
                    if "wf" not in checks and "wf" in mos_readback:
                        checks["wf"] = f"{total:.12g}"
        for key, value in _ordered_cdf_items(params):
            if key in checks or key in skip_keys:
                continue
            resolved_candidates = aliases.get(key, aliases_cf.get(str(key).casefold(), (key,)))
            candidates = " ".join(_q(candidate) for candidate in dict.fromkeys(resolved_candidates))
            inputs.append(f"list({_q(key)} list({candidates}) {_q(value)})")
        derived = " ".join(f"list({_q(key)} {_q(value)})" for key, value in checks.items())
        bindings[name] = f"funcall(applyParams i list({' '.join(inputs)}) list({derived}))"
    return bindings


def _draw_cdf_update_skill() -> str:
    """Apply PDK callbacks to a draft instance and check the resulting CDF."""
    return '''lambda((inst inputs checks)
      let((cdf defaults saved row fields key p ip text converted cb initProc actual expected cdfNotes)
        cdf=cdfGetInstCDF(inst)
        defaults=cdfGetCellCDF(ddGetObj(inst~>libName inst~>cellName))
        unless(cdf && defaults error("Missing CDF for %L" inst~>name))
        foreach(row inputs
          key=car(setof(candidate cadr(row)
            let((param) param=cdfFindParamByName(cdf candidate)
              param && param~>editable!="nil" && cdfFindParamByName(defaults candidate))))
          unless(key
            let((editable)
              editable=mapcar(lambda((ep) ep~>name)
                setof(ep cdf~>parameters ep~>editable!="nil" && cdfFindParamByName(defaults ep~>name)))
              error("No editable CDF field for %L.%L (editable fields: %L)" inst~>name car(row) editable)))
          when(assoc(key fields) error("Duplicate CDF field for %L.%L" inst~>name key))
          fields=cons(list(key caddr(row)) fields))
        fields=reverse(fields)
        saved=makeTable('savedCDF)
        foreach(p defaults~>parameters
          saved[p~>name]=p~>value)
        let(((cdfgData (or (cdfGetInstCDF inst) defaults)) (cdfgForm nil))
          unwindProtect(
            progn(
              initProc=or(cdfgData~>formInitProc defaults~>formInitProc)
              when(stringp(initProc) && initProc!="" initProc=stringToSymbol(initProc))
              when(symbolp(initProc) && fboundp(initProc)
                errset(funcall(initProc cdfgData) nil))
              foreach(row fields
                p=cdfFindParamByName(cdfgData car(row))
                text=cadr(row)
                cond(
                  ((p~>paramType=="boolean")
                    unless(member(text '("t" "nil" "true" "false" "True" "False"))
                      error("Expected boolean for CDF %L" car(row)))
                    p~>value=if(member(text '("t" "true" "True")) then t else nil))
                  ((p~>paramType=="int" || p~>paramType=="integer" || fixp(p~>value))
                    converted=atoi(text)
                    unless(fixp(converted) && sprintf(nil "%d" converted)==text
                      error("Expected integer for CDF %L" car(row)))
                    p~>value=converted)
                  ((p~>paramType=="float" || numberp(p~>value))
                    converted=cdfParseFloatString(text)
                    unless(numberp(converted) error("Expected number for CDF %L" car(row)))
                    p~>value=converted)
                  (t p~>value=text))
                cb=p~>callback
                when(stringp(cb) && cb!=""
                  unless(errset(evalstring(cb) nil)
                    error("CDF callback failed for %L.%L: %L" inst~>name car(row) errset.errset))))
              foreach(p defaults~>parameters
                ip=cdfFindParamByName(cdfgData p~>name)
                when(ip p~>value=ip~>value))
              when(cdf && cdf!=cdfgData
                foreach(p cdf~>parameters
                  ip=cdfFindParamByName(cdfgData p~>name)
                  when(ip p~>value=ip~>value)))
              unless(car(errset(cdfUpdateInstParam(inst) nil))
                error("CDF update failed for %L: %L" inst~>name errset.errset)))
            foreach(p defaults~>parameters p~>value=saved[p~>name])))
        cdf=cdfGetInstCDF(inst)
        cdfNotes=nil
        foreach(row append(fields checks)
          p=cdfFindParamByName(cdf car(row))
          unless(p error("Missing CDF readback for %L.%L" inst~>name car(row)))
          actual=p~>value expected=cadr(row)
          when(p~>paramType=="boolean"
            actual=if(actual then "t" else "nil")
            expected=if(member(expected '("t" "true" "True")) then "t" else "nil"))
          unless(equal(actual expected)
            when(stringp(actual) actual=car(errset(cdfParseFloatString(actual) nil)))
            expected=car(errset(cdfParseFloatString(expected) nil))
            cond(
              ((numberp(actual) && numberp(expected) &&
                abs(actual-expected)<=1e-9*max(1e-30 abs(expected)))
                t)
              ((numberp(actual) && numberp(expected) && expected!=0 &&
                (abs(actual-expected)<=2e-8 || abs(actual-expected)<=0.02*abs(expected)))
                cdfNotes=cons(sprintf(nil "cdf_grid_snapped: %s.%s requested %L snapped to %L" inst~>name car(row) cadr(row) p~>value) cdfNotes))
              (t
                error("CDF readback differs for %L.%L: %L vs %L (PDK callback clamped or recomputed value beyond grid-snap tolerance)" inst~>name car(row) p~>value cadr(row))))))
        reverse(cdfNotes)))'''


def _device_wire_skill(plan: Plan, point=_pt) -> list[str]:
    bindings = _device_cdf_skill(plan)
    lines = []
    if bindings:
        lines.append(f"applyParams={_draw_cdf_update_skill()}")
    for name, mlib, mcell, xy, orient, params in plan.instances:
        view = plan.master_views.get(name, "symbol")
        lines.append(f'm=dbOpenCellViewByType({_q(mlib)} {_q(mcell)} {_q(view)} nil "r") '
                     f'unless(m error("Cannot open master for %L" {_q(name)})) '
                     f'unwindProtect(i=schCreateInst(cv m {_q(name)} {point(xy)} {_q(orient)}) dbClose(m)) '
                     f'unless(i error("Cannot create instance %L" {_q(name)}))')
        if params:
            lines.append(bindings[name])
    lines.append("ws=nil")
    for _, a, b in plan.wires:
        lines.append(f'ws=cons(car(schCreateWire(cv "draw" "full" list({point(a)} {point(b)}) 0 0 0)) ws)')
    lines.append("ws=reverse(ws)")
    for net, index, at, justify in plan.labels:
        lines.append(f'when(nth({index} ws) schCreateWireLabel(cv nth({index} ws) {point(at)} {_q(net)} {_q(justify)} '
                     '"R0" "stick" 0.0625 nil))')
    return lines


def _schematic_snapshot_skill(plan: Plan) -> str:
    """Read stable drawing content and requested CDF values without relying on OA IDs."""
    parameters = " ".join(_q(name) for name, _, _, _, _, params in plan.instances if params)
    return f'''lambda((view)
      let((instances shapes values inst cdf)
        instances=mapcar(lambda((i)
          sprintf(nil "%L" list(i~>name i~>libName i~>cellName i~>viewName i~>xy i~>orient
            sort(mapcar(lambda((it) sprintf(nil "%L" list(it~>name it~>net~>name))) i~>instTerms)
                 'alphalessp)))) view~>instances)
        shapes=mapcar(lambda((shape)
          sprintf(nil "%L" list(shape~>objType shape~>lpp shape~>bBox
            when(member(shape~>objType list("line" "path")) shape~>points)
            when(shape~>objType=="label" list(shape~>theLabel shape~>xy shape~>justify)))))
          view~>shapes)
        foreach(name list({parameters})
          inst=dbFindAnyInstByName(view name)
          unless(inst error("Missing schematic instance during readback: %L" name))
          cdf=cdfGetInstCDF(inst)
          unless(cdf error("Missing CDF during readback: %L" name))
          foreach(param cdf~>parameters
            values=cons(sprintf(nil "%L" list(name param~>name param~>value)) values)))
        list(sort(instances 'alphalessp) sort(shapes 'alphalessp) sort(values 'alphalessp))))'''


def open_edit_guard(lcv: str) -> str:
    """Check this LCV for unsaved changes or an edit lease. Read-only references are safe."""
    return (f'let((openCv) openCv=dbFindOpenCellViewByName({lcv}) '
            'openCv && (openCv~>modifiedButNotSaved || openCv~>mode!="r"))')


def schematic_skill(lib: str, cell: str, plan: Plan, *, replace: bool = True) -> str:
    """Publish the schematic only after the draft passes schCheck and terminal readback."""
    _validate_cellview_name(lib, "lib")
    _validate_cellview_name(cell, "cell")
    for inst_name, mlib, mcell, _, _, params in plan.instances:
        if not isinstance(inst_name, str) or _has_control_chars(inst_name) or not NAME.fullmatch(inst_name):
            raise ValueError(f"invalid schematic instance name {inst_name!r}")
        _validate_cellview_name(mlib, "master lib")
        _validate_cellview_name(mcell, "master cell")
        for pk, pv in (params or {}).items():
            if not isinstance(pk, str) or _has_control_chars(pk) or _has_control_chars(str(pv)):
                raise ValueError(f"{inst_name}: illegal control character in parameter {pk!r}")
    for pin_name, *_ in plan.pins:
        if not isinstance(pin_name, str) or _has_control_chars(pin_name) or not NET.fullmatch(pin_name):
            raise ValueError(f"invalid schematic pin name {pin_name!r}")
    if plan.notes:
        raise ValueError("Schematic has unrouted connections: " + "; ".join(plan.notes))
    names = f"{_q(lib)} {_q(cell)}"
    target = f'{names} "schematic"'
    draft_name = f"edastack_schematic_{uuid4().hex}"
    draft = f'{names} {_q(draft_name)}'
    closed_target = (f'when({open_edit_guard(target)} '
                     'error("Target schematic has unsaved changes or is open for editing"))')
    lines = [f'cv=dbOpenCellViewByType({draft} "schematic" "w")',
             'unless(cv error("cannot open the schematic draft"))', *_device_wire_skill(plan)]
    for name, direction, origin, orient in plan.pins:
        master = {"input": "ipin", "output": "opin", "inputOutput": "iopin"}[direction]
        lines.append(f'pm=dbOpenCellViewByType("basic" {_q(master)} "symbol" nil "r") '
                     f'unless(pm error("Cannot open basic pin master")) '
                     f'unwindProtect(schCreatePin(cv pm {_q(name)} {_q(direction)} nil {_pt(origin)} {_q(orient)}) '
                     'dbClose(pm))')
    if plan.no_conns:
        lines.append('ncm=dbOpenCellViewByType("basic" "noConn" "symbol" nil "r")')
        no_conns = " ".join(f'schCreateInst(cv ncm {_q(name)} {_pt(xy)} {_q(orient)})'
                            for name, xy, orient in plan.no_conns)
        lines.append(f'when(ncm unwindProtect(progn({no_conns}) dbClose(ncm)))')
    expected = " ".join(f"list({_q(inst)} {_q(term)} {_q(net)})" for (inst, term), net in plan.expected.items())
    overwrite = "t" if replace else "nil"
    check = ('ck && car(ck)==0 && cadr(ck)==0' if plan.strict_wires else 'ck && car(ck)==0')
    lines += [
        'let((oldVic oldCrossView oldSchCross) '
        'oldVic=errset(envGetVal("schematic" "vicCheckPin") nil) '
        'oldCrossView=errset(envGetVal("schematic" "srcCheckCrossView") nil) '
        'oldSchCross=errset(schGetEnv("checkCrossView") nil) '
        'unwindProtect('
        'progn('
        'errset(envSetVal("schematic" "vicCheckPin" \'boolean nil) nil) '
        'errset(envSetVal("schematic" "srcCheckCrossView" \'string "ignored") nil) '
        'errset(schSetEnv("checkCrossView" nil) nil) '
        'ck=schCheck(cv)) '
        'progn('
        'when(oldVic errset(envSetVal("schematic" "vicCheckPin" \'boolean car(oldVic)) nil)) '
        'when(oldCrossView && stringp(car(oldCrossView)) errset(envSetVal("schematic" "srcCheckCrossView" \'string car(oldCrossView)) nil)) '
        'when(oldSchCross errset(schSetEnv("checkCrossView" car(oldSchCross)) nil))))) '
        'let((cvIgnored mmsgs mtxt effWarn) '
        'cvIgnored=0 '
        'foreach(mk copy(cv~>markers) '
        'mtxt=or(mk~>msg mk~>shortMsg) '
        f'if(stringp(mtxt) && rexMatchp("not found in" mtxt) && (rexMatchp("Terminal" mtxt) || rexMatchp("Pin" mtxt)) && rexMatchp({_q(draft_name)} mtxt) then '
        'cvIgnored=add1(cvIgnored) '
        'errset(dbDeleteObject(mk) nil) '
        'else '
        'when(length(mmsgs)<5 && stringp(mtxt) && mtxt!="" mmsgs=cons(mtxt mmsgs)))) '
        'when(ck && cvIgnored>0 '
        'effWarn=max(0 difference(cadr(ck) cvIgnored)) '
        'ck=list(car(ck) effWarn)) '
        f'unless({check} '
        'error("Schematic draft failed schCheck: %L markers=%L" ck reverse(mmsgs))))',
        f'foreach(row list({expected}) '
        'i=dbFindAnyInstByName(cv car(row)) '
        'it=when(i car(setof(term i~>instTerms term~>name==cadr(row)))) '
        'unless(it && it~>net~>name==caddr(row) error("Schematic draft connection differs: %L" row)))',
        'sv=dbSave(cv) unless(sv error("Cannot save the verified schematic draft"))',
        'draftContents=funcall(snapshot cv) verified=t',
        closed_target,
        f'let((staleCv) staleCv=dbFindOpenCellViewByName({target}) '
        'when(staleCv && !staleCv~>modifiedButNotSaved && staleCv~>mode=="r" '
        'if(!isCallable(\'geGetCellViewWindow) || !geGetCellViewWindow(staleCv) '
        'then errset(dbPurge(staleCv) nil) '
        'else when(isCallable(\'dbRefreshCellView) errset(dbRefreshCellView(staleCv) nil)))))',
        'publishStarted=t',
        f'published=dbCopyCellView(cv {target} nil nil {overwrite}) '
        f'unless(published error("Cannot publish the verified schematic draft %L" {_q(draft_name)}))',
        'unless(dbClose(published) error("Published schematic could not be closed"))',
        'published=nil',
        f'published=dbOpenCellViewByType({target} "schematic" "r") '
        'unless(published && !published~>modifiedButNotSaved && equal(draftContents funcall(snapshot published)) '
        f'error("Published schematic differs from the checked draft %L" {_q(draft_name)}))',
        'complete=t list("saved" car(ck) cadr(ck) t)',
    ]
    return ("let((cv m i applyParams ws pm ncm ck sv it snapshot draftContents published draftObj "
            "verified complete publishStarted checked) "
            f"{closed_target} "
            f'when(ddGetObj({draft}) error("Schematic draft view name already exists")) '
            f"snapshot={_schematic_snapshot_skill(plan)} "
            "unwindProtect(progn(checked=errset(progn(" + " ".join(lines) + ') t) '
            'if(checked then car(checked) else '
            f'list(if(publishStarted then "publication_unverified" else "draft_rejected") '
            f'{_q(draft_name)} sprintf(nil "%L" errset.errset)))) '
            'progn(when(published dbClose(published)) '
            'when(cv if(sv then dbClose(cv) else dbPurge(cv))) '
            f'draftObj=ddGetObj({draft}) '
            'when(draftObj && (complete || !verified) '
            'unless(ddDeleteObj(draftObj) error("Cannot remove the schematic draft"))))))')


def _dummy_sandbox(source: dict, sandbox: dict) -> tuple[dict, dict]:
    for cell in (source, sandbox):
        if (any(not isinstance(cell.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", cell[key])
                or cell[key] in (".", "..") for key in ("lib", "cell"))
                or cell.get("view", "schematic") != "schematic"):
            raise ValueError("Dummy sync requires an exact source and sandbox schematic cellview")
    if source["lib"].casefold() == sandbox["lib"].casefold():
        raise ValueError("Dummy sync requires a separate sandbox library")
    paths = {}
    for key in ("project_root", "library_path"):
        value = sandbox.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_./+-]{1,1023}", value):
            raise ValueError("Dummy sync requires absolute sandbox project and library paths")
        path = PurePosixPath(value)
        if str(path) != value or ".." in path.parts or value.startswith("//"):
            raise ValueError("Dummy sync sandbox paths must be canonical")
        paths[key] = path
    from .settings import configured_readonly_prefixes

    root, lib = paths["project_root"], paths["library_path"]
    if (root == lib or not lib.is_relative_to(root)
            or any(root.is_relative_to(prefix) for prefix in configured_readonly_prefixes())):
        raise ValueError("Dummy sync library must be inside the owned sandbox project")
    return ({**source, "view": "schematic"}, {**sandbox, "view": "schematic"})


def build_dummy_sync_patches(dummy_report: dict, *, source: dict, sandbox: dict, model_map: dict,
                             net_aliases: dict | None = None) -> dict:
    """Plan additions to an existing private copy using explicit CDL-to-OA master mappings."""
    source, sandbox = _dummy_sandbox(source, sandbox)
    if dummy_report.get("status") != "classified":
        raise ValueError("Dummy sync needs both layout and schematic readback")
    aliases = {"0": "gnd!", **(net_aliases or {})}
    patches, skipped = [], []
    models = {model.casefold(): spec for model, spec in model_map.items()}
    for row in dummy_report["layout_only_dummies"]:
        name = row["instance"]
        mapping = models.get(row["model"].casefold())
        if not row["syncable"] or not mapping or not NAME.fullmatch(name):
            skipped.append(name)
            continue
        terms = {term: aliases.get(net, net) for term, net in sorted(row["terminals"].items())}
        extracted = {key.casefold(): value for key, value in row["parameters"].items()}
        bindings = mapping.get("parameters", {})
        if any(key.casefold() not in extracted for key in bindings):
            raise ValueError(f"{name}: layout readback lacks a mapped dummy parameter")
        params = {field: extracted[key.casefold()] for key, field in bindings.items()}
        patches.append({"name": name, "master": mapping["master"], "row": len(patches) // 10, "col": len(patches) % 10,
                        "params": params, "nets": terms})
    if patches:
        patches = _validate_dummy_devices(patches)
    return {"source": source, "sandbox": sandbox, "patches": patches, "skipped": skipped}


def _validate_dummy_devices(devices: list[dict]) -> list[dict]:
    patches = validate({"devices": devices})["devices"]
    names = set()
    for row in patches:
        nets = row["nets"]
        if (row["name"].casefold() in names or not {"D", "G", "S"} <= nets.keys() <= {"D", "G", "S", "B"}
                or len({nets[term] for term in ("D", "G", "S")}) != 1
                or any(net == "NC" for net in nets.values())):
            raise ValueError("Dummy sync requires unique MOS devices with a common D/G/S tie net")
        names.add(row["name"].casefold())
        for value in row["params"].values():
            number = si(value)
            if number is None or not math.isfinite(number) or number <= 0:
                raise ValueError(f"{row['name']}: dummy geometry needs positive literal CDF inputs")
    return patches


def sync_schematic_dummies_skill(sync: dict, masters: dict) -> str:
    """Generate the guarded edit for a private draft admitted by prepare_schematic_dummy_sync."""
    _source, target = _dummy_sandbox(sync["source"], sync["sandbox"])
    patches = _validate_dummy_devices(sync["patches"])
    drawing = plan_schematic({"devices": patches, "pins": []}, masters)
    args = " ".join(_q(target[key]) for key in ("lib", "cell", "view"))
    library = _q(target["lib"])
    expected_path = _q(target["library_path"])
    expected_schematic = _q(target["library_path"] + "/" + target["cell"] + "/schematic/sch.oa")
    left = min([a[0] for _, a, _ in drawing.wires] + [b[0] for _, _, b in drawing.wires]
               + [xy[0] + masters[f"{lib}/{cell}"]["bbox"][0][0] for _, lib, cell, xy, _, _ in drawing.instances])
    names = " ".join(_q(row["name"]) for row in patches)
    rails = " ".join(_q(net) for net in sorted({net for row in patches for net in row["nets"].values()}))

    def shifted(point):
        x, y = point
        return f"list(plus(shift {x:g}) {y:g})"

    verifies = []
    for row in patches:
        name = row["name"]
        master_lib, master_cell = row["master"].split("/")
        verifies.append(f'i=dbFindAnyInstByName(cv {_q(name)}) '
                        f'unless(i && i~>libName=={_q(master_lib)} && i~>cellName=={_q(master_cell)} '
                        'error("Dummy master readback mismatch"))')
        for term, net in sorted(row["nets"].items()):
            verifies.append(f'term=car(setof(it i~>instTerms it~>name=={_q(term)})) '
                            f'unless(term && term~>net~>name=={_q(net)} error("Dummy terminal readback mismatch"))')
        for field, value in sorted(row["params"].items()):
            verifies.append(f'p=cdfFindParamByName(cdfGetInstCDF(i) {_q(field)}) '
                            'unless(p error("Dummy CDF field missing")) '
                            'actual=if(stringp(p~>value) then cdfParseFloatString(p~>value) else p~>value) '
                            f'expected=cdfParseFloatString({_q(value)}) unless(numberp(actual) && numberp(expected) '
                            '&& abs(actual-expected)<=1e-9*abs(expected) error("Dummy CDF readback mismatch"))')
    return (
        "let((cv lib oa m i applyParams p ws ck sv term shift actual expected) "
        f'lib=ddGetObj({library}) unless(lib && lib~>readPath=={expected_path} error("Sandbox library mapping changed")) '
        f'oa=ddGetObj({args} "sch.oa") unless(oa && oa~>readPath=={expected_schematic} && !dbFindOpenCellViewByName({args}) '
        'error("Sandbox schematic mapping changed or view is open")) '
        f'cv=dbOpenCellViewByType({args} nil "a") unless(cv error("Cannot edit sandbox schematic")) '
        f'unwindProtect(progn(foreach(name list({names}) '
        'when(dbFindAnyInstByName(cv name) error("Dummy instance already exists"))) '
        f'foreach(net list({rails}) unless(dbFindNetByName(cv net) error("Sandbox rail is missing"))) '
        f'shift=times(add1(fix(quotient(plus(difference(xCoord(cadr(cv~>bBox)) {left:g}) 2.0) {GRID:g}))) {GRID:g}) '
        + " ".join(_device_wire_skill(drawing, shifted))
        + ' ck=schCheck(cv) unless(ck && car(ck)==0 error("Dummy schematic check failed")) '
        + " ".join(verifies)
        + ' sv=dbSave(cv) unless(sv error("Sandbox save failed")) list("saved" car(ck) cadr(ck))) '
        'when(cv if(sv then dbClose(cv) else dbPurge(cv)))))'
    )


def validate_patch(lib: str, cell: str, updates, view: str = "schematic") -> list[dict]:
    """Validate and normalize incremental parameter updates for patch_params_skill."""
    for label, val in (("lib", lib), ("cell", cell), ("view", view)):
        _validate_cellview_name(val, label)
    items: list[tuple[str, dict]] = []
    if isinstance(updates, dict):
        if not updates:
            raise ValueError("updates must specify at least one instance")
        items = list(updates.items())
    elif isinstance(updates, list):
        if not updates:
            raise ValueError("updates must specify at least one instance")
        for entry in updates:
            if not isinstance(entry, dict) or set(entry) - {"name", "instance", "params"}:
                raise ValueError("each update entry must have name and params")
            inst_name = entry.get("name", entry.get("instance"))
            items.append((inst_name, entry.get("params")))
    else:
        raise ValueError("updates must be a list of {name, params} or an object {name: params}")
    normalized, seen = [], set()
    for inst_name, raw_params in items:
        if not isinstance(inst_name, str) or not NAME.fullmatch(inst_name) or inst_name in seen:
            raise ValueError(f"instance name {inst_name!r} must be a unique identifier")
        seen.add(inst_name)
        if not isinstance(raw_params, dict) or not 1 <= len(raw_params) <= 20:
            raise ValueError(f"{inst_name}: params must be a non-empty object of 1 to 20 CDF parameters")
        params = {}
        for k, v in raw_params.items():
            if not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", k) or isinstance(v, bool):
                raise ValueError(f"{inst_name}: invalid parameter name/value {k!r}={v!r}")
            sv = str(v)
            if not VALUE.fullmatch(sv):
                raise ValueError(f"{inst_name}: parameter {k} value {sv!r} is invalid")
            params[k] = sv
        w, fingers, wf = (si(params[k]) if k in params else None for k in ("w", "fingers", "wf"))
        if None not in (w, fingers, wf) and abs(w * fingers - wf) > 1e-3 * wf:
            raise ValueError(f"{inst_name}: wf must equal w x fingers ({params['w']} x {params['fingers']} != {params['wf']})")
        normalized.append({"name": inst_name, "params": params})
    return normalized


def patch_params_skill(lib: str, cell: str, updates, view: str = "schematic") -> str:
    """Open an existing schematic in 'a' mode, update params + trigger CDF callbacks, schCheck + dbSave, read back."""
    items = validate_patch(lib, cell, updates, view=view)
    lines = [
        f'cv=dbOpenCellViewByType({_q(lib)} {_q(cell)} {_q(view)} nil "a")',
        'unless(cv error("cannot open the schematic for editing"))',
        "out=nil",
    ]
    for item in items:
        inst_name = item["name"]
        params = item["params"]
        read_keys = list(dict.fromkeys([*params.keys(), "w", "wf", "fingers", "l"]))
        key_list = " ".join(_q(k) for k in read_keys)
        lines.append(f'i=dbFindAnyInstByName(cv {_q(inst_name)})')
        body = ['cdf=cdfGetInstCDF(i)']
        # Set each parameter and immediately trigger its CDF callback in deterministic order
        # (l -> fingers/nf -> wf/fw -> w -> other -> multipliers), matching Virtuoso Property Editor.
        setter_stmts = []
        for k, v in _ordered_cdf_items(params):
            setter_stmts.append(
                f'p=when(cdf cdfFindParamByName(cdf {_q(k)})) '
                f'if(p then p~>value={_q(v)} '
                'when(stringp(p~>callback) && p~>callback != "" '
                f'unless(errset(evalstring(p~>callback) nil) '
                f'error("CDF callback failed for %L.%L: %L" {_q(inst_name)} {_q(k)} errset.errset))) '
                f'else dbReplaceProp(i {_q(k)} "string" {_q(v)}))'
            )
        # Re-apply explicit w/wf/fingers/l after callbacks so caller-supplied synced values are preserved.
        sync_stmts = []
        for k in ("w", "wf", "fingers", "l"):
            if k in params:
                sync_stmts.append(
                    f'p=when(cdf cdfFindParamByName(cdf {_q(k)})) '
                    f'if(p then p~>value={_q(params[k])} else dbReplaceProp(i {_q(k)} "string" {_q(params[k])}))'
                )
        init_form = (
            'initProc=when(cdfgData cdfgData~>formInitProc) '
            'when(stringp(initProc) && initProc!="" initProc=stringToSymbol(initProc)) '
            'when(symbolp(initProc) && fboundp(initProc) errset(funcall(initProc cdfgData) nil))'
        )
        body.append(
            "let((cdfgData cdfgForm initProc) cdfgData=cdf cdfgForm=nil "
            + init_form + " " + " ".join(setter_stmts) + " " + " ".join(sync_stmts) + ")"
        )
        body.append(
            f'vals=nil foreach(pk list({key_list}) '
            'p=when(cdf cdfFindParamByName(cdf pk)) '
            'pv=cond((p p~>value) (dbGetPropByName(i pk) dbGetPropByName(i pk)~>value)) '
            'when(pv vals=cons(list(pk sprintf(nil "%L" pv)) vals))) '
            f'out=cons(list({_q(inst_name)} "ok" reverse(vals)) out)'
        )
        lines.append(
            f'if(!i then out=cons(list({_q(inst_name)} "missing" nil) out) else ' + " ".join(body) + ")"
        )
    lines.append('ck=schCheck(cv) sv=dbSave(cv) when(sv errset(dbClose(cv) nil)) list(car(ck) cadr(ck) sv reverse(out))')
    return "let((cv i cdf p pv vals ck sv out) " + " ".join(lines) + ")"


def verify_skill(lib: str, cell: str) -> str:
    """Read-only: ((inst term net) ...) of the saved schematic."""
    _validate_cellview_name(lib, "lib")
    _validate_cellview_name(cell, "cell")
    return (f'let((cv out) cv=dbOpenCellViewByType({_q(lib)} {_q(cell)} "schematic" nil "r") '
            'when(cv unwindProtect(progn(foreach(i cv~>instances unless(i~>purpose == "pin" foreach(it i~>instTerms '
            'out=cons(list(i~>name it~>name it~>net~>name) out)))) out) dbClose(cv))))')


def mismatches(expected: dict, record: list) -> list[str]:
    found = {(inst, term): net for inst, term, net in record or []}
    return [f"{inst}.{term}: expected {net}, got {found.get((inst, term))}" for (inst, term), net in sorted(expected.items())
            if found.get((inst, term)) != net]


# ---------------------------------------------------------------- symbol

def symbol_geometry(spec: dict) -> dict:
    """Body outline, pin points with their stubs, and decoration lines for the symbol."""
    shape = spec["shape"]
    left, right, top, bottom = spec["left"], spec["right"], spec["top"], spec["bottom"]
    pitch = spec.get("pitch", 0.25)
    if shape == "box":
        width = max(1.0, spec.get("min_width", 0), spec.get("column_pitch", pitch) * (max(len(top), len(bottom)) + 1))
        height = max(0.75, pitch * (max(len(left), len(right)) + 1))
        x0, x1, y0, y1 = 0.25, snap(0.25 + width), snap(-height / 2), snap(height / 2)
        outline = [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]
        edge_top = lambda x: y1
        edge_bottom = lambda x: y0
        edge_right = lambda y: x1
    else:
        half = max(0.75, pitch * (len(left) + 1) / 2 + 0.25)
        x0, x1 = 0.25, snap(0.25 + 1.25 * half / 0.75)
        y0, y1 = -half, half
        outline = [(x0, y0), (x0, y1), (x1, 0.0)]
        slope = half / (x1 - x0)
        edge_top = lambda x: snap(half - slope * (x - x0))
        edge_bottom = lambda x: -edge_top(x)
        edge_right = lambda y: snap(x1 - abs(y) / slope)
    pins, lines = [], []
    spread = lambda n: [snap(pitch * (n - 1) / 2) - pitch * k for k in range(n)]
    triangle = shape != "box"
    # (name, pin point, body edge point, side, label point, label justification)
    for name, y in zip(left, spread(len(left))):
        at = (snap(x0 + (0.25 if triangle else 0.0625)), y)
        pins.append((name, (0.0, y), (x0, y), "left", at, "centerLeft"))
    rx = snap(x1 + 0.25) if not triangle else snap(x1 + 0.125)
    for k, (name, y) in enumerate(zip(right, spread(len(right)))):
        edge = (edge_right(y), y)
        if triangle:
            # The apex is narrow: name the outputs outside, over or under their stubs.
            mid = snap((edge[0] + rx) / 2)
            above = y > 0 or (y == 0 and k == 0)
            label = ((mid, y + GRID / 2), "lowerCenter") if above else ((mid, y - GRID / 2), "upperCenter")
        else:
            label = ((snap(x1 - 0.0625), y), "centerRight")
        pins.append((name, (rx, y), edge, "right", *label))
    span = lambda n: [snap(x0 + (x1 - x0) * (k + 1) / (n + 1)) for k in range(n)]
    xs_top = span(len(top)) if not triangle else [snap(x0 + 0.375 + 0.25 * k) for k in range(len(top))]
    xs_bottom = span(len(bottom)) if not triangle else [snap(x0 + 0.375 + 0.25 * k) for k in range(len(bottom))]
    for name, x in zip(top, xs_top):
        pin = (x, snap(y1 + 0.25) if not triangle else snap(y1 + 0.125))
        edge = (x, edge_top(x))
        label = ((x, snap(edge[1] - 0.0625)), "upperCenter") if not triangle else \
            ((snap(x + 0.04), snap((pin[1] + edge[1]) / 2)), "centerLeft")
        pins.append((name, pin, edge, "up", *label))
    for name, x in zip(bottom, xs_bottom):
        pin = (x, snap(y0 - 0.25) if not triangle else snap(y0 - 0.125))
        edge = (x, edge_bottom(x))
        label = ((x, snap(edge[1] + 0.0625)), "lowerCenter") if not triangle else \
            ((snap(x + 0.04), snap((pin[1] + edge[1]) / 2)), "centerLeft")
        pins.append((name, pin, edge, "down", *label))
    if triangle and len(left) >= 2:
        # + on the first input, - on the second, drawn inside the body next to the pins.
        ya, yb = pins[0][1][1], pins[1][1][1]
        cx = x0 + 0.125
        lines += [((cx - 0.05, ya), (cx + 0.05, ya)), ((cx, ya - 0.05), (cx, ya + 0.05)), ((cx - 0.05, yb), (cx + 0.05, yb))]
    for name, pin, edge, side, _, _ in pins:
        if shape == "comparator" and side == "down" and re.search(r"CLK|CK", name, re.I):
            # Clock wedge where the clock enters the body.
            x, y = edge
            lines += [((x - 0.0625, y), (x, snap(y + 0.0625))), ((x, snap(y + 0.0625)), (x + 0.0625, y))]
    xs = [p[0] for p in outline] + [p[1][0] for p in pins]
    ys = [p[1] for p in outline] + [p[1][1] for p in pins]
    name_at = (snap(x0 + 0.6 * (x1 - x0)), snap(edge_top(x0 + 0.6 * (x1 - x0)) + 0.0625)) if triangle else (x0, snap(y1 + 0.0625))
    return {"outline": outline, "pins": pins, "lines": lines, "box": ((min(xs), min(ys)), (max(xs), max(ys))),
            "name_at": name_at, "cell_at": _cell_name_at(spec, left, x0, x1, triangle)}


def _cell_name_at(spec, left, x0, x1, triangle):
    """Centre of the cell name: inside the body, right of the input names (about 0.04 per character)."""
    if not triangle:
        return (snap(x0 + (x1 - x0) / 2), 0.0)
    labels_end = x0 + 0.25 + 0.04 * max((len(n) for n in left), default=0) + 0.1
    return (round(max(x0 + 0.4 * (x1 - x0), labels_end + 0.02 * len(spec.get("cell", "")) + 0.2), 4), 0.0)


def symbol_skill(lib: str, cell: str, spec: dict, directions: dict) -> str:
    _validate_cellview_name(lib, "lib")
    _validate_cellview_name(cell, "cell")
    from .virtuoso_symbol import inline_symbol_skill

    return inline_symbol_skill(lib, cell, spec, directions)


def _checked_cdf_values(plan: dict, *, old: bool) -> str:
    """Fixed CDF property reads keyed by exact instance and exact master."""
    pieces = []
    for group in plan["updates"]:
        keys = group["original"] if old else group["expected"]
        fields = " ".join(_q(key) for key in keys)
        instance = _q(group["instance"])
        pieces.extend([
            f'i=dbFindAnyInstByName(cv {instance})',
            f'unless(i && i~>libName=={_q(group["master_lib"])} && i~>cellName=={_q(group["master_cell"])} error("CDF master changed"))',
            'cdf=cdfGetInstCDF(i) unless(cdf error("Missing instance CDF"))',
            f'vals=nil foreach(key list({fields}) p=cdfFindParamByName(cdf key) '
            'unless(p error("Missing CDF field")) '
            'actual=if(stringp(p~>value) then p~>value else sprintf(nil "%L" p~>value)) '
            'vals=cons(list(key actual) vals))',
            f'out=cons(list({instance} reverse(vals)) out)',
        ])
    return " ".join(pieces)


def _cdf_cell_args(plan):
    target = plan["target"]
    return " ".join(_q(target[key]) for key in ("lib", "cell", "view"))


def checked_cdf_patch_skill(plan: dict) -> str:
    """Check every original value before mutation and discard an unsaved private draft on errors."""
    groups = plan["updates"]
    target = plan["target"]
    validate_patch(target["lib"], target["cell"], {row["instance"]: row["values"] for row in groups}, target["view"])
    read = _checked_cdf_values(plan, old=True)
    expected_rows = []
    for group in groups:
        values = " ".join(f'list({_q(key)} {_q(item)})' for key, item in group["original"].items())
        expected_rows.append(f'list({_q(group["instance"])} list({values}))')
    verify = f'unless(equal(reverse(out) list({" ".join(expected_rows)})) error("Stale CDF originals"))'
    setters = []
    for group in groups:
        setters.extend([f'i=dbFindAnyInstByName(cv {_q(group["instance"])})', 'cdf=cdfGetInstCDF(i)'])
        per_field = []
        for key, value in _ordered_cdf_items(group["values"]):
            quoted = _q(value)
            per_field.append(
                f'p=cdfFindParamByName(cdf {_q(key)}) unless(p error("Missing writable CDF field")) '
                f'p~>value=cond((stringp(p~>value) {quoted}) (fixp(p~>value) atoi({quoted})) '
                f'(numberp(p~>value) cdfParseFloatString({quoted})) (t error("Unsupported CDF type"))) '
                'when(stringp(p~>callback) && p~>callback!="" '
                'unless(errset(evalstring(p~>callback) nil) '
                f'error("Native CDF callback failed for %L.%L: %L" i~>name {_q(key)} errset.errset)))'
            )
        init_form = (
            'initProc=when(cdfgData cdfgData~>formInitProc) '
            'when(stringp(initProc) && initProc!="" initProc=stringToSymbol(initProc)) '
            'when(symbolp(initProc) && fboundp(initProc) errset(funcall(initProc cdfgData) nil))'
        )
        setters.append('let((cdfgData cdfgForm initProc) cdfgData=cdf cdfgForm=nil '
                       + init_form + " " + " ".join(per_field) + ")")
    after = _checked_cdf_values(plan, old=False)
    verify_updates = []
    for row_number, group in enumerate(groups):
        for key, expected in group["expected"].items():
            verify_updates.append(
                f'actual=cadr(assoc({_q(key)} cadr(nth({row_number} reverse(out))))) '
                f'unless(equal(actual {_q(expected)}) || '
                f'(numberp(cdfParseFloatString(actual)) && numberp(cdfParseFloatString({_q(expected)})) '
                f'&& abs(cdfParseFloatString(actual)-cdfParseFloatString({_q(expected)})) '
                f'<=1e-9*max(1e-30 abs(cdfParseFloatString({_q(expected)})))) '
                'error("CDF callback produced unexpected values"))'
            )
    return (
        'let((cv i cdf p key vals out actual check saved) '
        f'cv=dbOpenCellViewByType({_cdf_cell_args(plan)} nil "a") '
        'unless(cv error("Draft cannot be opened for editing")) '
        'unwindProtect(progn(' + read + " " + verify + " " + " ".join(setters) + " out=nil " + after + " "
        + " ".join(verify_updates) + " "
        'check=schCheck(cv) unless(check && car(check)==0 error("Native schematic check failed")) '
        'saved=dbSave(cv) unless(saved error("dbSave failed")) list("saved" car(check) reverse(out))) '
        'when(cv unless(saved dbPurge(cv)) when(saved dbClose(cv)))))'
    )


def checked_cdf_readback_skill(plan: dict) -> str:
    args = _cdf_cell_args(plan)
    return (
        'let((cv i cdf p key vals out actual) '
        f'cv=dbOpenCellViewByType({args} nil "r") '
        'unless(cv && !cv~>modifiedButNotSaved error("Saved draft cannot be reopened")) '
        'unwindProtect(progn(' + _checked_cdf_values(plan, old=False) +
        ' list("readback" reverse(out))) dbClose(cv)))'
    )
