"""Build a fixed Virtuoso inspection query and route from its symbol evidence.

The caller owns the bridge and the selected Virtuoso session. Like the existing
version query, this expression belongs in a structured query handler. The raw
SKILL policy in this checkout does not allow getVersion or fboundp.
"""
from __future__ import annotations

import json
import re
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_CONFIG = _ROOT / "configs/capabilities/virtuoso_symbol_families.json"
_CARD = _ROOT / "docs/AGENT_STARTUP_CARD.md"
_FAMILIES = ("animate", "ead", "tsg", "vxl", "maestro", "waveform_ocean")
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,63}")
_SKILL_TOKEN = re.compile(r'\s+|[()]|"(?:[^"\\]|\\.)*"|[^\s()"]+', re.S)
_SKILL_ATOMS = {"nil": None, "t": True}
_VERSION = re.compile(r"(?<![A-Z0-9])(?:IC6\.1\.8|IC618|ICADVM20\.1|IC(?:23|25|26)\.1)(?!\d)", re.I)
_VERSION_FAMILIES = ("IC618", "ICADVM20.1", "IC23.1", "IC25.1", "IC26.1", "unknown")
_TIER_1 = "## Tier 1 — Stage-On-Demand Pointers"
_UNPROBED = "Active Virtuoso: unprobed. Use the registered tool schema and verify the target before choosing an optional route."


def _resource(path: Path, root: Path | None) -> Path:
    if root is not None and path.is_relative_to(_ROOT):
        candidate = root / path.relative_to(_ROOT)
        if candidate.is_file():
            return candidate
    return path


def _configured_symbols(root: Path | None = None) -> tuple[str, ...]:
    config = json.loads(_resource(_CONFIG, root).read_text(encoding="utf-8"))
    if not isinstance(config, dict) or config.get("schema_version") != 1:
        raise ValueError("Unexpected Virtuoso symbol family configuration version")
    families = config.get("families", {})
    if not isinstance(families, dict) or set(families) != set(_FAMILIES):
        raise ValueError("Unexpected Virtuoso symbol family configuration")
    symbols = []
    for family in _FAMILIES:
        names = families[family]
        if not isinstance(names, list) or not names or any(
                not isinstance(name, str) or not _SYMBOL.fullmatch(name) for name in names):
            raise ValueError(f"Invalid SKILL symbol in {family}")
        symbols.extend(names)
    if len(symbols) > 128 or len(set(symbols)) != len(symbols):
        raise ValueError("Virtuoso probe symbols must be unique and bounded")
    return tuple(symbols)


def build_capability_probe_skill(*, root: Path | None = None) -> str:
    """Return one query expression. A binding is tested without calling it."""
    # fboundp can return a function object. Normalize it before printing with %L.
    rows = " ".join(f'list("{name}" when(fboundp(\'{name}) t))' for name in _configured_symbols(root))
    return f'list("ok" getVersion(t) getVersion() list({rows}))'


def _unique_keys(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate probe JSON key")
    return value


def _parse_skill_list(text):
    """Decode the shallow list format emitted by this probe without the bridge."""
    lists = []
    record = None
    end = 0
    for match in _SKILL_TOKEN.finditer(text):
        if match.start() != end or record is not None:
            return None
        end = match.end()
        token = match[0]
        if token.isspace():
            continue
        if token == "(":
            if len(lists) >= 8:
                return None
            lists.append([])
        elif not lists:
            return None
        elif token == ")":
            values = lists.pop()
            if lists:
                lists[-1].append(values)
            else:
                record = values
        else:
            value = json.loads(token) if token.startswith('"') else _SKILL_ATOMS.get(token, token)
            lists[-1].append(value)
    return record if end == len(text) and not lists else None


def _decode_probe(raw):
    if isinstance(raw, str):
        if len(raw) > 16_384:
            return None
        raw = raw.strip()
        try:
            raw = _parse_skill_list(raw) if raw.startswith("(") else json.loads(raw, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            return None
    if isinstance(raw, dict) and isinstance(raw.get("symbols"), dict):
        return raw.get("version"), raw.get("product_version"), raw["symbols"].items(), False
    if isinstance(raw, list) and len(raw) in (3, 4) and raw[0] == "ok":
        if not (isinstance(raw[-1], list) or raw[-1] is None):
            return None
        return raw[1], raw[2] if len(raw) == 4 else None, raw[-1] or [], True
    return None


def _version_text(value) -> str | None:
    if isinstance(value, str) and len(value) <= 256 and value.strip().isprintable():
        return value.strip()
    return None


def _version_family(*versions) -> str:
    for version in versions:
        if match := _VERSION.search(version or ""):
            family = match[0].upper()
            return "IC618" if family == "IC6.1.8" else family
    return "unknown"


def _probe_flags(symbols, rows, *, skill):
    flags = dict.fromkeys(symbols)
    seen = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        name, value = row
        if not isinstance(name, str) or name not in flags:
            continue
        if name in seen:
            flags[name] = None
        elif value is True:
            flags[name] = True
        elif value is False or (skill and value is None):
            flags[name] = False
        seen.add(name)
    return flags


def _route(status, preferred, instructions, *, fallback=None) -> dict:
    return {"status": status, "preferred_edastack_tool": preferred, "fallback_edastack_tool": fallback,
            "instructions": instructions}


def _workflow_routes(bound, *, calibre_ready):
    has = bound.issuperset
    if has(("schCreateInst", "schCreatePin", "schCreateWire", "schCreateWireLabel", "schCheck")):
        schematic = _route("native_full", "virtuoso_schematic_draw", "Draw, check and read back the saved schematic.")
    elif "schCheck" in bound:
        schematic = _route("degraded_supported", "virtuoso_schematic_draw",
                           "Patch CDF parameters on an existing saved schematic only.", fallback="virtuoso_schematic_patch")
    else:
        schematic = _route("unavailable", "virtuoso_schematic_draw", "Inspect a saved view with virtuoso_query.")

    symbol_ok = has(("schCreateSymbolPin", "schCreateSymbolLabel", "schGetPinOrder", "schSymbolToPinList"))
    symbol = _route("native_full" if symbol_ok else "unavailable", "virtuoso_symbol_generate",
                    "Generate from the saved schematic's pin contract." if symbol_ok else
                    "Reuse only a saved symbol with a verified matching pin contract.")

    maestro_core = (
        "maeGetSessions", "maeOpenSetup", "maeCloseSession", "maeCreateTest", "maeSetAnalysis", "maeSetEnvOption",
        "maeSetVar", "maeAddOutput", "maeSetSpec", "maeGetSetup", "maeGetTestSession", "maeGetEnvOption",
        "maeGetAnalysis", "maeGetVar", "maeSaveSetup", "maeRunSimulation", "maeGetTestOutputs", "maeExportOutputView",
        "axlGetMainSetupDB", "axlGetSpecData", "axlGetSessionLibName", "axlGetSessionCellName", "axlGetSessionViewName",
        "axlIsSessionReadOnly", "axlSetNominalCornerEnabled", "axlGetNominalCornerEnabled",
    )
    if has(maestro_core):
        maestro = _route("native_full", "virtuoso_maestro", "Use setup, run, then results with the returned history and marker.")
    elif bound.intersection(maestro_core):
        maestro = _route("degraded_supported", "virtuoso_maestro",
                         "Use Spectre transient for standalone diagnostics with explicit netlist, models and specs. "
                         "Managed Pre-Sim requires native Maestro receipts.",
                         fallback="analog_simulate")
    else:
        maestro = _route("unavailable", "virtuoso_maestro", "Verify a usable Maestro session and reprobe.")

    waveform_core = ("results", "getResult", "getData", "drIsWaveform", "drGetWaveformXVec", "drGetWaveformYVec",
                     "drVectorLength", "drGetElem", "mag", "db20", "phaseDegUnwrapped", "ymin")
    if has(waveform_core):
        waveform = _route("native_full", "virtuoso_waveform_plot", "Bind an exact history, test, point and analysis for native readback.")
    else:
        waveform = _route("degraded_supported", "virtuoso_waveform_plot",
                          "For a completed eda_post_simulate job, preserve prior_job_id and the exact test, point and analysis. "
                          "Use psf_dir for independent authorized local PSF ASCII files. Skip native PSF/PSFXL capture.",
                          fallback="virtuoso_waveform_plot")

    vxl_ok = has(("lxGenFromSource", "lxSetConnRef", "lxGetConnRef"))
    if vxl_ok:
        vxl = _route("native_full", "virtuoso_vxl", "Generate, place pins, route and verify the saved revision and route_summary.")
    elif "lxGetConnRef" in bound:
        vxl = _route("degraded_supported", "virtuoso_vxl", "Use check_binding only on the saved layout.", fallback="virtuoso_vxl")
    else:
        vxl = _route("unavailable", "virtuoso_vxl", "Resolve missing Layout XL binding APIs before generating layout.")

    animate_ok = has(("_aniGetCurrentProcess", "_aniRunAnimatePreview", "_aniCustomizeCallBack", "_aniSaveButtonCallBack"))
    if animate_ok:
        animate_steps = ("For standalone prototypes use a ready Layout Explorer GUI and respect the bounded stall result. "
                         "Use VXL for managed layout.")
    elif vxl_ok:
        animate_steps = "Skip Animate start and polling. Use virtuoso_vxl gen_from_source, place_pins and route."
    else:
        animate_steps = "Skip Animate start and polling. Resolve layout prerequisites before authoring."
    animate = _route("native_full" if animate_ok else "unavailable", "virtuoso_animate", animate_steps,
                     fallback="virtuoso_vxl" if vxl_ok else None)

    ead_observed = "EAD job bindings observed. " if has(("eadJobSubmit", "eadJobStatus")) else ""
    ead = _route("degraded_supported" if calibre_ready else "unavailable", None,
                 ead_observed + "Use the post-layout extraction stage after matching LVS. AgentStack has no EAD runner.",
                 fallback="eda_pex_dspf" if calibre_ready else None)
    calibre = _route("native_full" if calibre_ready else "unavailable", "virtuoso_pv",
                     "Use the matched DRC/LVS decks and the LVS-bound eda_pex_dspf path." if calibre_ready else
                     "Confirm executable, license and matching PDK decks for DRC, LVS and xRC independently.")
    return {"schematic_authoring": schematic, "symbol_generation": symbol, "simulation_maestro": maestro,
            "waveform_headless": waveform, "layout_autonomous_animate": animate, "layout_vxl_scripted": vxl,
            "in_design_ead": ead, "physical_verification_calibre": calibre}


def parse_capability_probe(raw, *, calibre_ready: bool = False, attached: bool = True, root: Path | None = None) -> dict:
    """Decode a SKILL list, its parsed bridge record, or a JSON object.

    SKILL returns ("ok" version product_version ((symbol t/nil) ...)). JSON uses
    version, product_version, and a symbols object with boolean values. Missing,
    malformed and conflicting flags are unknown. Versions label observed bindings
    at probe time. Only positive observations select native routes. The caller may separately
    attest Calibre executable, license and matching decks with calibre_ready.
    """
    symbols = _configured_symbols(root)
    record = _decode_probe(raw) if attached else None
    version = product_version = None
    probe_status = "invalid" if attached else "unprobed"
    flags = dict.fromkeys(symbols)
    if record is not None:
        long, short, rows, skill = record
        version, product_version = _version_text(long), _version_text(short)
        flags = _probe_flags(symbols, rows, skill=skill)
        complete = (version or product_version) and all(value is not None for value in flags.values())
        probe_status = "complete" if complete else "partial"

    bound = {name for name, present in flags.items() if present is True}
    return {"version": version or product_version, "product_version": product_version,
            "version_family": _version_family(version, product_version), "probe_status": probe_status,
            "symbols": flags, "capabilities": _workflow_routes(bound, calibre_ready=calibre_ready is True)}


def _capability_summary(matrix: dict) -> str:
    version = matrix["version_family"]
    if version not in _VERSION_FAMILIES:
        version = "unknown"
    lines = [f"Active Virtuoso: `{version}` ({matrix['probe_status']} symbol probe).", "",
             "| Capability | Status | Route |", "|---|---|---|"]
    for capability, row in matrix["capabilities"].items():
        status = row["status"]
        tool = row["preferred_edastack_tool"] if status == "native_full" else row["fallback_edastack_tool"]
        route = f"`{tool}`" if tool else "—"
        if capability == "simulation_maestro" and status == "degraded_supported":
            route += " (standalone transient)"
        if capability == "layout_autonomous_animate" and status == "native_full":
            route += " (standalone GUI)"
        if capability == "waveform_headless" and status == "degraded_supported":
            route += " (post-sim receipt or local PSF ASCII)"
        if capability == "layout_vxl_scripted" and status == "degraded_supported":
            route += " (`check_binding` only)"
        lines.append(f"| `{capability}` | {status} | {route} |")
    return "\n".join(lines)


def render_startup_card(matrix: dict | None = None, mode: str = "hot", *, root: Path | None = None) -> str:
    """Render Tier 0 for mode='hot', or all tiers for mode='full'."""
    if mode not in ("hot", "full"):
        raise ValueError("Startup card mode must be 'hot' or 'full'")
    card = _resource(_CARD, root).read_text(encoding="utf-8")
    if mode == "hot":
        card = card.split("\n" + _TIER_1, 1)[0].rstrip() + "\n"
    return card if matrix is None else card.replace(_UNPROBED, _capability_summary(matrix), 1)
