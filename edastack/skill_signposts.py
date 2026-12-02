"""Lightweight, non-blocking skill signposts attached to failing/warning MCP responses.

Never blocks execution. Only attaches 1-3 concise ``recommended_skills`` entries when
a tool response or ``job_status`` payload exhibits a failure, blocked state,
``all_ok=False``, non-empty ``errors``/``warnings``, or ``schCheck`` issues.
Clean passing responses are returned untouched.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any


# Exact 26 domain skills present under skills/analog/
VALID_ANALOG_SKILLS: frozenset[str] = frozenset({
    "ams-behavioral-binding",
    "analog-matching-constraints",
    "analog-testbench-stimulus",
    "bandgap-ldo-bias-design",
    "calibre-drc-triage",
    "calibre-lvs-debug",
    "dcop-headroom-audit",
    "diffusion-abutment-chaining",
    "dspf-parasitic-integrity",
    "electrical-assertions-signoff",
    "gmid-device-characterization",
    "guardring-substrate-isolation",
    "leakage-power-debug",
    "maestro-calcval-cross-test",
    "maestro-error-triage",
    "maestro-measurement-formulas",
    "modgen-common-centroid",
    "montecarlo-mismatch-yield",
    "opamp-compensation-sizing",
    "postlayout-degradation-closure",
    "pvt-corner-closure",
    "schematic-cdf-pitfalls",
    "schematic-connectivity-audit",
    "schematic-layout-craftsmanship",
    "spectre-convergence-debug",
    "vxl-connectivity-flightlines",
})

_DEFAULT_REASONS: dict[str, str] = {
    "ams-behavioral-binding": "Debug Verilog-A/AMS port, discipline, or view-binding mismatches.",
    "analog-matching-constraints": "Check differential-pair symmetry, matching, and orientation constraints.",
    "analog-testbench-stimulus": "Verify testbench sources, probes, biasing, and AC/DC/STB stimulus setup.",
    "bandgap-ldo-bias-design": "Review bandgap, LDO, startup, and bias-network stability/headroom sizing.",
    "calibre-drc-triage": "Triage Calibre DRC rule violations, spacing, density, and antenna fixes.",
    "calibre-lvs-debug": "Debug Calibre LVS net/device/pin mismatches, shorts, opens, and ERC errors.",
    "dcop-headroom-audit": "Audit transistor operating regions, Vdsat headroom, cascode/mirror bias.",
    "diffusion-abutment-chaining": "Fix diffusion abutment, finger chaining, and source/drain sharing issues.",
    "dspf-parasitic-integrity": "Validate PEX/DSPF netlist extraction, port mapping, and parasitic integrity.",
    "electrical-assertions-signoff": "Check electrical assertions, SOA/overvoltage limits, and signoff specs.",
    "gmid-device-characterization": "Use gm/Id device curves and sizing methodology to retarget W/L and bias.",
    "guardring-substrate-isolation": "Check guardring, well-tap, bulk tie, and substrate isolation rules.",
    "leakage-power-debug": "Diagnose excess quiescent current, subthreshold leakage, and power budget.",
    "maestro-calcval-cross-test": "Fix Maestro calcVal cross-test expressions and test-dependency ordering.",
    "maestro-error-triage": "Triage Maestro run failures, netlisting errors, and output evaluation errors.",
    "maestro-measurement-formulas": "Fix Maestro/OCEAN measurement expressions, nil/eval-err, and stb_margin.",
    "modgen-common-centroid": "Configure Modgen common-centroid arrays, interdigitation, and dummies.",
    "montecarlo-mismatch-yield": "Debug Monte Carlo sample validity, mismatch spread, Cpk, and yield.",
    "opamp-compensation-sizing": "Tune op-amp/OTA compensation, phase margin, UGBW, and pole-zero placement.",
    "postlayout-degradation-closure": "Close post-layout parasitic degradation in gain, bandwidth, or margin.",
    "pvt-corner-closure": "Analyze worst-case PVT corners, margins, and corner naming/coverage.",
    "schematic-cdf-pitfalls": "Fix PDK CDF parameter callbacks, finger/width/length rules, and PCell limits.",
    "schematic-connectivity-audit": "Resolve schCheck markers, floating nets, shorts, and pin/terminal mismatches.",
    "schematic-layout-craftsmanship": "Clean up schematic wire routing, overlaps, grid alignment, and hierarchy.",
    "spectre-convergence-debug": "Resolve Spectre DC/tran convergence, singular matrix, gmin, and timestep errors.",
    "vxl-connectivity-flightlines": "Resolve Virtuoso XL binding, connectivity flightlines, and incomplete nets.",
}

_TOOL_ALIASES: dict[str, str] = {
    "virtuoso_schematic_patch": "virtuoso_schematic_draw",
    "virtuoso_symbol_generate": "virtuoso_schematic_draw",
    "verification_matrix_pvt": "verification_pvt",
    "verification_monte_carlo": "verification_mc",
    "verification_dc_op": "verification_dcop",
    "ams_model_bind": "ams_bind",
}

_FAIL_STATUSES = frozenset({"failed", "error", "blocked", "not_run", "unknown"})

_SCHCHECK_NONZERO_RE = re.compile(
    r"schcheck[^.\n;]*?\b([1-9]\d*)\s+(?:error|warning)s?\b|"
    r"schcheck\s+\d+\s+errors?\s+([1-9]\d*)\s+warnings?\b",
    re.IGNORECASE,
)

_STAGE_ALIASES: dict[str, str] = {
    "schematic": "schematic",
    "sch": "schematic",
    "pre_sim": "pre_sim",
    "presim": "pre_sim",
    "pre-sim": "pre_sim",
    "layout": "layout",
    "vxl": "layout",
    "drc": "drc",
    "lvs": "lvs",
    "pex": "pex",
    "rcx": "pex",
    "dspf": "pex",
    "post_sim": "post_sim",
    "postsim": "post_sim",
    "post-sim": "post_sim",
    "postlayout": "post_sim",
    "post-layout": "post_sim",
}


def make_signpost(skill_name: str, reason: str | None = None) -> dict[str, str]:
    """Build one validated signpost entry referencing an existing skills/analog/ skill."""
    if skill_name not in VALID_ANALOG_SKILLS:
        raise ValueError(f"Unknown analog skill signpost: {skill_name!r}")
    return {
        "name": skill_name,
        "call": f"skill_read(name='{skill_name}')",
        "reason": reason or _DEFAULT_REASONS[skill_name],
    }


def _iter_payload_nodes(payload: Any, *, max_depth: int = 5) -> list[Mapping[str, Any]]:
    """Collect relevant dict nodes from an MCP / Observation / job payload."""
    nodes: list[Mapping[str, Any]] = []
    if not isinstance(payload, Mapping):
        return nodes
    queue: list[tuple[Mapping[str, Any], int]] = [(payload, 0)]
    seen: set[int] = set()
    nested_keys = (
        "observation",
        "data",
        "job",
        "summary",
        "stage_control",
        "sch_check",
        "schCheck",
        "check",
        "checks",
        "stages",
        "result",
        "results",
        "spec_summary",
    )
    while queue:
        current, depth = queue.pop(0)
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        nodes.append(current)
        if depth >= max_depth:
            continue
        for key in nested_keys:
            child = current.get(key)
            if isinstance(child, Mapping):
                queue.append((child, depth + 1))
    return nodes


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_non_empty_collection(value: Any) -> bool:
    if isinstance(value, (str, bytes, bytearray)):
        return bool(value.strip())
    if isinstance(value, (Mapping, Sequence, set, frozenset)):
        return len(value) > 0
    return False


def needs_skill_signpost(payload: Any, *, is_error: bool = False) -> bool:
    """Return True iff payload indicates a failure, blocked state, warning, or check issue."""
    if is_error:
        return True
    if not isinstance(payload, Mapping):
        return False
    # Never clutter in-flight async job receipts.
    if str(payload.get("status") or "").strip().lower() == "pending" and "observation" not in payload:
        return False

    for node in _iter_payload_nodes(payload):
        for status_key in ("status", "execution_status", "verification_status", "state"):
            raw = node.get(status_key)
            if isinstance(raw, str) and raw.strip().lower() in _FAIL_STATUSES:
                return True
        if node.get("blocked") is True:
            return True
        for bool_key in ("all_ok", "all_points_ok", "all_specs_passed", "ok", "valid", "passed"):
            if node.get(bool_key) is False:
                return True
        err_val = node.get("error")
        if err_val is not None and err_val is not False and _is_non_empty_collection(err_val):
            return True
        for list_key in ("errors", "warnings", "mismatches", "failed_specs", "unevaluated_specs", "missing_measurements"):
            val = node.get(list_key)
            if _is_positive_int(val) or (
                isinstance(val, (list, tuple, set, frozenset, dict)) and len(val) > 0
            ):
                return True
        for count_key in (
            "check_errors",
            "check_warnings",
            "sch_check_errors",
            "sch_check_warnings",
            "error_count",
            "warning_count",
        ):
            if _is_positive_int(node.get(count_key)):
                return True
        hints = node.get("diagnostic_hints")
        if isinstance(hints, list):
            for hint in hints:
                if isinstance(hint, Mapping):
                    sev = str(hint.get("severity") or "").strip().lower()
                    if sev in {"error", "warning"}:
                        return True
        for text_key in ("summary", "message", "sch_check", "schCheck"):
            txt = node.get(text_key)
            if isinstance(txt, str) and _SCHCHECK_NONZERO_RE.search(txt):
                return True
    return False


def _collect_signal_text(payload: Any, arguments: Mapping[str, Any] | None = None) -> str:
    """Gather concise error/warning/context strings for keyword routing."""
    parts: list[str] = []

    def add(val: Any) -> None:
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
        elif isinstance(val, (list, tuple)):
            for item in val[:20]:
                if isinstance(item, str) and item.strip():
                    parts.append(item.strip())
                elif isinstance(item, Mapping):
                    for k in ("message", "code", "reason", "error", "summary", "metric", "name", "stage"):
                        v = item.get(k)
                        if isinstance(v, str) and v.strip():
                            parts.append(v.strip())

    for node in _iter_payload_nodes(payload):
        for key in (
            "error",
            "errors",
            "warnings",
            "summary",
            "reason",
            "message",
            "detail",
            "action",
            "stage",
            "blocked_stage",
            "failed_stage",
            "current_stage",
            "next_stage",
            "op",
            "mismatches",
            "markers",
            "failed_specs",
            "unevaluated_specs",
            "missing_measurements",
            "diagnostic_hints",
            "alerts",
        ):
            if key in node:
                add(node.get(key))

    if isinstance(arguments, Mapping):
        for key in ("action", "stage", "op", "target_stage", "metric", "analysis"):
            if key in arguments:
                add(arguments.get(key))
        for key in ("mc_options", "corners", "calcval", "specs"):
            if arguments.get(key):
                parts.append(key)

    return " ".join(parts).lower()


def _extract_embedded_skills(payload: Any) -> list[str]:
    """Read any validated analog skill names already emitted by lower-level diagnostics."""
    found: list[str] = []
    for node in _iter_payload_nodes(payload):
        direct = node.get("recommended_skill")
        if isinstance(direct, str) and direct in VALID_ANALOG_SKILLS and direct not in found:
            found.append(direct)
        hints = node.get("diagnostic_hints")
        if isinstance(hints, list):
            for hint in hints:
                if isinstance(hint, Mapping):
                    sk = hint.get("recommended_skill")
                    if isinstance(sk, str) and sk in VALID_ANALOG_SKILLS and sk not in found:
                        found.append(sk)
    return found


def _extract_stage_name(payload: Any, arguments: Mapping[str, Any] | None = None, text: str = "") -> str | None:
    """Resolve workflow stage name from payload fields, arguments, or error text."""
    stage_keys = ("failed_stage", "blocked_stage", "stage", "current_stage", "target_stage")
    for source in ([arguments] if isinstance(arguments, Mapping) else []) + _iter_payload_nodes(payload):
        if not isinstance(source, Mapping):
            continue
        for key in stage_keys:
            raw = source.get(key)
            if isinstance(raw, str):
                mapped = _STAGE_ALIASES.get(raw.strip().lower())
                if mapped:
                    return mapped
    # Fallback keyword check in text (ordered from most specific to general)
    for pattern, stage in (
        (r"\bpost[_ -]?sim\b|\bpost[_ -]?layout\b", "post_sim"),
        (r"\bpex\b|\bdspf\b|\bparasitic\b", "pex"),
        (r"\blvs\b", "lvs"),
        (r"\bdrc\b", "drc"),
        (r"\bpre[_ -]?sim\b|\bmaestro\b|\bspectre\b", "pre_sim"),
        (r"\blayout\b|\bvxl\b|\bmodgen\b|\bflightline\b", "layout"),
        (r"\bschematic\b|\bschcheck\b|\bcdf\b", "schematic"),
    ):
        if re.search(pattern, text):
            return stage
    return None


def _extract_action(payload: Any, arguments: Mapping[str, Any] | None = None) -> str:
    if isinstance(arguments, Mapping) and isinstance(arguments.get("action"), str):
        return arguments["action"].strip().lower()
    for node in _iter_payload_nodes(payload):
        act = node.get("action")
        if isinstance(act, str) and act.strip():
            return act.strip().lower()
    return ""


def _keyword_score(text: str, keywords: Sequence[str]) -> int:
    score = 0
    for kw in keywords:
        if " " in kw or "_" in kw or "-" in kw or "=" in kw:
            if kw in text:
                score += 1
        else:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text) or (len(kw) >= 5 and kw in text):
                score += 1
    return score


def _rank_candidates(
    text: str,
    rules: Sequence[tuple[str, Sequence[str]]],
    *,
    defaults: Sequence[str],
    pinned_first: Sequence[str] = (),
    embedded: Sequence[str] = (),
    allowed: frozenset[str] | None = None,
    max_items: int = 3,
) -> list[str]:
    scored: list[tuple[int, int, str]] = []
    for idx, (skill, keywords) in enumerate(rules):
        hits = _keyword_score(text, keywords)
        if hits > 0:
            scored.append((hits, -idx, skill))
    scored.sort(reverse=True)

    ordered: list[str] = []

    def push(skill: str) -> None:
        if skill not in VALID_ANALOG_SKILLS:
            return
        if allowed is not None and skill not in allowed:
            return
        if skill not in ordered:
            ordered.append(skill)

    for skill in pinned_first:
        push(skill)
    for _, _, skill in scored:
        push(skill)
    for skill in embedded:
        push(skill)
    if not ordered:
        for skill in defaults:
            push(skill)
    elif len(ordered) == 1 and pinned_first and not scored and not embedded:
        for skill in defaults:
            push(skill)
            if len(ordered) >= max_items:
                break
    return ordered[:max_items]


def _skills_for_schematic(text: str, embedded: Sequence[str], max_items: int) -> list[str]:
    rules = (
        ("schematic-cdf-pitfalls", ("cdf", "param", "parameter", "callback", "pcell", "fingers", "wf", "multiplier", "min width", "min length", "property")),
        ("schematic-connectivity-audit", ("float", "floating", "short", "marker", "pin", "terminal", "unconnected", "open", "connectivity", "dangling", "mismatch", "schcheck", "net")),
        ("schematic-layout-craftsmanship", ("wire", "overlap", "hierarchy", "grid", "route", "routing", "crossing", "placement", "spacing", "symbol")),
    )
    allowed = frozenset(name for name, _ in rules)
    return _rank_candidates(
        text,
        rules,
        defaults=("schematic-connectivity-audit", "schematic-cdf-pitfalls", "schematic-layout-craftsmanship"),
        embedded=embedded,
        allowed=allowed,
        max_items=max_items,
    )


_SPECTRE_NONZERO_ERR_RE = re.compile(r"completes with\s+[1-9]\d*\s+errors?\b", re.IGNORECASE)


def _skills_for_maestro(text: str, embedded: Sequence[str], max_items: int) -> list[str]:
    effective_text = text
    if _SPECTRE_NONZERO_ERR_RE.search(text):
        effective_text = f"{text} spectre_error completes with 1 error"
    rules = (
        ("maestro-measurement-formulas", ("expression", "eval", "eval err", "nil", "stb_margin", "outputs", "output", "formula", "ocean", "calculator", "phasemargin", "gainmargin", "db20")),
        ("maestro-calcval-cross-test", ("calcval", "cross-test", "cross test", "upstream test", "dependency")),
        ("spectre-convergence-debug", (
            "convergence", "converge", "matrix", "singular", "timestep", "gmin", "homotopy", "newton", "non-converg",
            "fatal error", "fatal", "topology check", "topology", "completes with 1 error", "spectre_error",
            "sim err", "rigid loop", "voltage source loop",
        )),
        ("montecarlo-mismatch-yield", ("monte carlo", "montecarlo", "mc_options", "mismatch", "cpk", "yield", "sigma", "statistical", "zero variance", "random variables", "mismatch_lib")),
        ("pvt-corner-closure", ("corner", "pvt", "process corner", "temperature", "worst-case", "worst case", "section switching")),
        ("analog-testbench-stimulus", ("stimulus", "source", "vsource", "isource", "testbench", "tb", "iprobe", "balun", "acmag")),
    )
    allowed = frozenset({"maestro-error-triage", *(name for name, _ in rules)})
    return _rank_candidates(
        effective_text,
        rules,
        defaults=("maestro-error-triage",),
        pinned_first=("maestro-error-triage",),
        embedded=embedded,
        allowed=allowed,
        max_items=max_items,
    )


def _skills_for_vxl(text: str, embedded: Sequence[str], max_items: int) -> list[str]:
    rules = (
        ("vxl-connectivity-flightlines", ("flightline", "connectivity", "unrouted", "incomplete", "bind", "binding", "gen_from_source", "pin", "open", "short", "net")),
        ("analog-matching-constraints", ("match", "matching", "symmetry", "differential", "pair", "constraint", "orientation", "mirror")),
        ("modgen-common-centroid", ("modgen", "common-centroid", "common centroid", "interdigit", "array", "dummy", "centroid")),
        ("diffusion-abutment-chaining", ("abut", "abutment", "chain", "chaining", "diffusion", "finger", "sharing", "od")),
        ("guardring-substrate-isolation", ("guardring", "guard ring", "substrate", "well", "tap", "latchup", "isolation", "bulk", "ptap", "ntap")),
    )
    allowed = frozenset(name for name, _ in rules)
    return _rank_candidates(
        text,
        rules,
        defaults=("vxl-connectivity-flightlines", "analog-matching-constraints"),
        embedded=embedded,
        allowed=allowed,
        max_items=max_items,
    )


def _skills_for_pv(text: str, action: str, embedded: Sequence[str], max_items: int) -> list[str]:
    if action == "drc":
        return _rank_candidates(
            text,
            (("calibre-drc-triage", ("drc", "rule", "density", "spacing", "width", "antenna")),),
            defaults=("calibre-drc-triage",),
            pinned_first=("calibre-drc-triage",),
            embedded=embedded,
            allowed=frozenset({"calibre-drc-triage", "calibre-lvs-debug", "dspf-parasitic-integrity", "postlayout-degradation-closure"}),
            max_items=max_items,
        )
    if action == "lvs":
        return _rank_candidates(
            text,
            (("calibre-lvs-debug", ("lvs", "mismatch", "short", "open", "port", "erc")),),
            defaults=("calibre-lvs-debug",),
            pinned_first=("calibre-lvs-debug",),
            embedded=embedded,
            allowed=frozenset({"calibre-lvs-debug", "calibre-drc-triage", "vxl-connectivity-flightlines"}),
            max_items=max_items,
        )
    if action in {"pex", "rcx", "dspf", "post_sim"}:
        pex_rules = (
            ("postlayout-degradation-closure", ("degrad", "postlayout", "post-layout", "post_sim", "bandwidth", "margin", "ugbw")),
            ("dspf-parasitic-integrity", ("dspf", "pex", "parasitic", "rc", "netlist", "extract", "capacitance", "resistance")),
        )
        # If PEX is explicitly blocked on LVS (e.g. embedded calibre-lvs-debug), honor it!
        if "calibre-lvs-debug" in embedded or ("lvs" in text and "clean" in text):
            return _rank_candidates(
                text,
                pex_rules,
                defaults=("calibre-lvs-debug", "dspf-parasitic-integrity"),
                pinned_first=("calibre-lvs-debug",),
                embedded=embedded,
                allowed=frozenset({"calibre-lvs-debug", "dspf-parasitic-integrity", "postlayout-degradation-closure"}),
                max_items=max_items,
            )
        ranked = _rank_candidates(
            text,
            pex_rules,
            defaults=("dspf-parasitic-integrity", "postlayout-degradation-closure"),
            embedded=embedded,
            allowed=frozenset({"dspf-parasitic-integrity", "postlayout-degradation-closure"}),
            max_items=max_items,
        )
        for companion in ("dspf-parasitic-integrity", "postlayout-degradation-closure"):
            if len(ranked) < max_items and companion not in ranked:
                ranked.append(companion)
        return ranked[:max_items]

    rules = (
        ("calibre-drc-triage", ("drc", "rulecheck", "density", "spacing", "width", "enclosure", "antenna")),
        ("calibre-lvs-debug", ("lvs", "incorrect", "mismatch", "device mismatch", "net mismatch", "missing port", "erc", "short", "open")),
        ("dspf-parasitic-integrity", ("pex", "dspf", "parasitic", "rc", "extraction", "back-annotat", "capacitance")),
        ("postlayout-degradation-closure", ("postlayout", "post-layout", "post_sim", "degrad")),
    )
    allowed = frozenset(name for name, _ in rules)
    return _rank_candidates(
        text,
        rules,
        defaults=("calibre-drc-triage", "calibre-lvs-debug", "dspf-parasitic-integrity"),
        embedded=embedded,
        allowed=allowed,
        max_items=max_items,
    )


def _skills_for_workflow_stage(
    payload: Any,
    arguments: Mapping[str, Any] | None,
    text: str,
    embedded: Sequence[str],
    max_items: int,
) -> list[str]:
    stage = _extract_stage_name(payload, arguments=arguments, text=text)
    if stage == "schematic":
        return _skills_for_schematic(text, embedded, max_items)
    if stage == "pre_sim":
        # Check if pre_sim failure specifically targets DCOP headroom/leakage (not Spectre convergence)
        has_conv = _keyword_score(text, ("convergence", "converge", "matrix", "singular", "timestep", "gmin", "homotopy")) > 0
        if not has_conv and _keyword_score(text, ("headroom", "triode", "vdsat", "cutoff", "crushed", "leakage")) > 0:
            return _rank_candidates(
                text,
                (
                    ("dcop-headroom-audit", ("dcop", "headroom", "triode", "vdsat", "cutoff", "crushed")),
                    ("leakage-power-debug", ("leakage", "power", "idd", "subthreshold")),
                    ("maestro-error-triage", ("maestro", "eval", "error", "sim")),
                ),
                defaults=("dcop-headroom-audit", "maestro-error-triage"),
                embedded=embedded,
                max_items=max_items,
            )
        return _skills_for_maestro(text, embedded, max_items)
    if stage == "layout":
        return _skills_for_vxl(text, embedded, max_items)
    if stage == "drc":
        return _skills_for_pv(text, "drc", embedded, max_items)
    if stage == "lvs":
        return _skills_for_pv(text, "lvs", embedded, max_items)
    if stage == "pex":
        return _skills_for_pv(text, "pex", embedded, max_items)
    if stage == "post_sim":
        rules = (
            ("postlayout-degradation-closure", ("degrad", "post_sim", "postlayout", "post-layout", "margin", "gain", "ugbw", "bandwidth", "spec")),
            ("dspf-parasitic-integrity", ("dspf", "pex", "parasitic", "rc", "netlist", "port")),
            ("maestro-error-triage", ("maestro", "spectre", "eval", "convergence", "sim")),
        )
        return _rank_candidates(
            text,
            rules,
            defaults=("postlayout-degradation-closure", "dspf-parasitic-integrity"),
            pinned_first=("postlayout-degradation-closure",),
            embedded=embedded,
            allowed=frozenset({"postlayout-degradation-closure", "dspf-parasitic-integrity", "maestro-error-triage", "spectre-convergence-debug"}),
            max_items=max_items,
        )
    # Generic workflow_stage fallback using embedded skills or text hints
    if embedded:
        return list(embedded[:max_items])
    return _skills_for_maestro(text, embedded, max_items)


def _unwrap_job_status_target(payload: Any) -> Mapping[str, Any] | None:
    """Extract the underlying job dict from a job_status Observation/job payload."""
    if not isinstance(payload, Mapping):
        return None
    obs = payload.get("observation")
    if isinstance(obs, Mapping):
        data = obs.get("data")
        if isinstance(data, Mapping) and isinstance(data.get("job"), Mapping):
            return data["job"]
    data = payload.get("data")
    if isinstance(data, Mapping) and isinstance(data.get("job"), Mapping):
        return data["job"]
    if isinstance(payload.get("job"), Mapping):
        return payload["job"]
    return None


def recommend_skills(
    tool_name: str | None,
    payload: Any,
    *,
    arguments: Mapping[str, Any] | None = None,
    is_error: bool = False,
    max_items: int = 3,
) -> list[dict[str, str]]:
    """Return 1-3 concise skill signposts when a mapped tool fails or warns, else []."""
    effective_tool = tool_name
    effective_args = arguments
    target_payload = payload

    if (not effective_tool or effective_tool == "job_status") and isinstance(payload, Mapping):
        unwrapped = _unwrap_job_status_target(payload)
        if unwrapped is not None:
            target_payload = unwrapped
        inferred = target_payload.get("tool") if isinstance(target_payload, Mapping) else None
        if (not isinstance(inferred, str) or not inferred.strip() or inferred.strip() == "job_status") and isinstance(payload, Mapping):
            obs = payload.get("observation")
            if isinstance(obs, Mapping) and isinstance(obs.get("tool"), str):
                inferred = obs["tool"]
        if isinstance(inferred, str) and inferred.strip() and inferred.strip() != "job_status":
            effective_tool = inferred.strip()
        if isinstance(target_payload, Mapping) and isinstance(target_payload.get("arguments"), Mapping):
            effective_args = target_payload["arguments"]

    if not needs_skill_signpost(target_payload, is_error=is_error):
        return []

    if not isinstance(effective_tool, str) or not effective_tool.strip():
        return []

    canonical_tool = _TOOL_ALIASES.get(effective_tool.strip(), effective_tool.strip())
    text = _collect_signal_text(target_payload, effective_args)
    embedded = _extract_embedded_skills(target_payload)
    limit = max(1, min(int(max_items), 3))

    skills: list[str] = []
    if canonical_tool == "virtuoso_schematic_draw":
        skills = _skills_for_schematic(text, embedded, limit)
    elif canonical_tool == "virtuoso_maestro":
        skills = _skills_for_maestro(text, embedded, limit)
    elif canonical_tool == "virtuoso_vxl":
        skills = _skills_for_vxl(text, embedded, limit)
    elif canonical_tool == "virtuoso_pv":
        skills = _skills_for_pv(text, _extract_action(target_payload, effective_args), embedded, limit)
    elif canonical_tool == "verification_dcop":
        skills = _rank_candidates(
            text,
            (
                ("leakage-power-debug", ("leakage", "power", "idd", "subthreshold", "standby", "quiescent")),
                ("dcop-headroom-audit", ("headroom", "triode", "linear", "saturation", "vdsat", "vds", "crushed", "cascode", "mirror", "cutoff", "region", "dcop")),
            ),
            defaults=("dcop-headroom-audit", "leakage-power-debug"),
            embedded=embedded,
            allowed=frozenset({"dcop-headroom-audit", "leakage-power-debug"}),
            max_items=limit,
        )
    elif canonical_tool == "verification_pvt":
        skills = _rank_candidates(
            text,
            (
                ("pvt-corner-closure", ("corner", "pvt", "worst", "margin", "missing", "temperature", "process")),
                ("electrical-assertions-signoff", ("assertion", "signoff", "soa", "breakdown", "overvoltage", "checklimit", "safe operating")),
            ),
            defaults=("pvt-corner-closure", "electrical-assertions-signoff"),
            pinned_first=("pvt-corner-closure",),
            embedded=embedded,
            allowed=frozenset({"pvt-corner-closure", "electrical-assertions-signoff"}),
            max_items=limit,
        )
    elif canonical_tool == "verification_mc":
        skills = ["montecarlo-mismatch-yield"]
    elif canonical_tool == "analog_optimize":
        skills = _rank_candidates(
            text,
            (
                ("opamp-compensation-sizing", ("opamp", "ota", "phase margin", "pm", "ugbw", "gbw", "miller", "compensation", "pole", "zero", "stability", "slew", "gain")),
                ("gmid-device-characterization", ("gmid", "gm/id", "gm_id", "ft", "vov", "ro", "sizing", "device", "characteriz", "inversion")),
                ("bandgap-ldo-bias-design", ("bandgap", "ldo", "vref", "ptat", "ctat", "dropout")),
            ),
            defaults=("opamp-compensation-sizing", "gmid-device-characterization"),
            embedded=embedded,
            allowed=frozenset({"opamp-compensation-sizing", "gmid-device-characterization", "bandgap-ldo-bias-design"}),
            max_items=limit,
        )
    elif canonical_tool == "ams_bind":
        skills = ["ams-behavioral-binding"]
    elif canonical_tool == "workflow_stage":
        skills = _skills_for_workflow_stage(target_payload, effective_args, text, embedded, limit)
    else:
        return []

    return [make_signpost(name) for name in skills[:limit]]


def attach_recommended_skills(
    payload: Any,
    *,
    tool_name: str | None = None,
    arguments: Mapping[str, Any] | None = None,
    is_error: bool = False,
) -> Any:
    """Return payload with ``recommended_skills`` attached only when failure/warning applies."""
    if not isinstance(payload, dict):
        return payload
    recs = recommend_skills(tool_name, payload, arguments=arguments, is_error=is_error)
    if not recs:
        return payload
    updated = dict(payload)
    updated["recommended_skills"] = recs
    return updated


__all__ = [
    "VALID_ANALOG_SKILLS",
    "attach_recommended_skills",
    "make_signpost",
    "needs_skill_signpost",
    "recommend_skills",
]
