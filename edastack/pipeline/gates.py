"""Stage contract gates for the analog pipeline.

The legacy stage controller still owns persistence and dispatch.  These small
functions make the acceptance contracts independently testable and provide a
stable seam for the next pipeline iteration.  Collaborators are resolved from
``edastack.stages`` at call time so existing monkeypatches continue to work.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Mapping

from . import engine as _engine

ActionRequired = _engine.ActionRequired


def _legacy(name: str):
    """Return a patchable collaborator from the compatibility facade."""
    try:
        import edastack.stages as stages
        return getattr(stages, name)
    except (ImportError, AttributeError):
        return getattr(_engine, name)


def gate1_functional(stage_id, options, refs, calls, jobs, output_ok, job_dir, maestro_bound=False):
    """Evaluate the functional Gate 1 checks for one completed stage."""
    return _legacy("_exit_gates")(stage_id, options, refs, calls, jobs, output_ok, job_dir, maestro_bound)[
        "gate1_functional"
    ]


def gate2_spec(stage_id, options, refs, observation, report=None):
    """Evaluate quantitative and measured-spec Gate 2 checks."""
    return _legacy("_spec_gate")(stage_id, options, refs, observation, report or {})


def gate3_publication(gate1: Mapping[str, Any], gate2: Mapping[str, Any], outputs: Mapping[str, Any] | None = None):
    """Return the publication gate after Gate 1 and Gate 2 have settled."""
    functional = gate1.get("status") == "passed"
    specification = gate2.get("status") in {"passed", "not_applicable"}
    artifacts = outputs is None or bool(outputs)
    return {
        "status": "passed" if functional and specification and artifacts else "failed",
        "checks": {"gate1_passed": functional, "gate2_passed": specification,
                   "outputs_present": artifacts},
    }


def exit_gates(stage_id, options, refs, calls, jobs, output_ok, job_dir, maestro_bound=False):
    """Evaluate all legacy exit gates and add the explicit publication gate."""
    result = _legacy("_exit_gates")(stage_id, options, refs, calls, jobs, output_ok, job_dir, maestro_bound)
    return {**result, "gate3_publication": gate3_publication(
        result["gate1_functional"], result["gate2_spec"], {} if not output_ok else {"verified": True}
    )}


stage_exit_gates = exit_gates
evaluate_stage_gates = exit_gates


def pre_sim_to_layout(gate: Mapping[str, Any], *, outputs: Mapping[str, Any] | None = None):
    """Check that Pre-Sim evidence is sufficient to enter Layout."""
    provided = outputs is not None
    outputs = outputs or {}
    passed = gate.get("status") in {"passed", "not_applicable"}
    missing = [role for role in ("pre_baseline", "schematic_rev") if role not in outputs] if provided else []
    return {"status": "passed" if passed and not missing else "blocked",
            "required": ["gate1_functional", "gate2_spec"], "missing_outputs": missing}


pre_sim_layout_gate = pre_sim_to_layout


def layout_acceptance(options, jobs, revision, *, published=()):
    """Evaluate the Layout route, binding, and physical-view acceptance."""
    return _legacy("_layout_acceptance")(options, jobs, revision, published=published)


def _drc_has_hard_violations(report: Mapping[str, Any], *, block_mode: bool = True) -> tuple[bool, int]:
    """Return (has_hard_violation, count) for a DRC report dict."""
    if not isinstance(report, Mapping):
        return False, 0
    hard_list = report.get("hard_violations")
    if isinstance(hard_list, list) and hard_list:
        return True, len(hard_list)
    for key in ("hard_violation_count", "physical_results", "unclassified_violation_count"):
        val = report.get(key)
        if type(val) is int and val > 0:
            return True, val
    classification = report.get("classification") if isinstance(report.get("classification"), Mapping) else {}
    for key in ("hard_violation_count", "physical_results", "unclassified_violation_count"):
        val = classification.get(key)
        if type(val) is int and val > 0:
            return True, val
    if report.get("passed") is False or report.get("clean") is False:
        total = report.get("total_results")
        rules = report.get("rules_with_violations")
        count = total if type(total) is int and total > 0 else (len(rules) if isinstance(rules, list) and rules else 1)
        return True, count
    if report.get("verification_status") in {"failed", "mismatch", "not_clean"} or report.get("status") in {"failed", "dirty", "violations", "not_clean"}:
        total = report.get("total_results")
        return True, total if type(total) is int and total > 0 else 1
    rules = report.get("rules_with_violations")
    total = report.get("total_results")
    waived = (
        report.get("waived_density_rules")
        or report.get("waived_block_findings")
        or classification.get("waived_density_rules")
        or classification.get("waived_block_findings")
    )
    if not block_mode or not waived:
        if type(total) is int and total > 0:
            return True, total
        if isinstance(rules, list) and rules:
            return True, len(rules)
    return False, 0


def drc_to_lvs(drc_report: Mapping[str, Any], *, sources: Mapping[str, Any] | None = None,
               block_mode: bool = True):
    """Enforce the hard DRC-to-LVS handoff contract and attach DRC triage skill signpost on failure."""
    sources = sources or {}
    if not isinstance(drc_report, Mapping):
        return {
            "status": "blocked",
            "sources_match": False,
            "reason_codes": ["drc_report_required"],
            "recommended_skill": "calibre-drc-triage",
        }
    has_hard, count = _drc_has_hard_violations(drc_report, block_mode=block_mode)
    declared = drc_report.get("sources")
    sources_match = True
    if isinstance(declared, Mapping) and sources:
        # DRC attests to layout/GDS revisions; check every source key declared by DRC (plus any layout/GDS key in sources).
        layout_keys = {"layout", "layout_rev", "layout_sha256", "gds"}
        check_keys = set(declared) | (set(sources) & layout_keys)
        sources_match = all(declared.get(key) == sources.get(key) for key in check_keys if key in sources)
    reasons = []
    if has_hard:
        reasons.append("drc_violations_block_lvs")
    if not sources_match:
        reasons.extend(["drc_sources_changed", "pv_revision_drift"])
    result: dict[str, Any] = {
        "status": "blocked" if reasons else "passed",
        "sources_match": sources_match,
        "reason_codes": reasons,
        "violation_count": count,
    }
    if has_hard:
        result["recommended_skill"] = "calibre-drc-triage"
    return result


drc_lvs_gate = drc_to_lvs


def lvs_to_pex(lvs_receipt: Mapping[str, Any], *, sources: Mapping[str, Any] | None = None,
               drc_report: Mapping[str, Any] | None = None, drc_confirmed: bool = False,
               data_dir=None, settings=None, source_hashes=None, context_snapshot=None,
               drc_require_confirmation: bool = False, waive_drc: bool = False,
               allow_drc_waiver: bool = False, interactive: bool = False):
    """Enforce the hard LVS-to-PEX handoff contract, DRC waiver gate, PV revision match, and skill signposts."""
    sources = sources or {}
    # A report can use either the pipeline verification status or the native
    # LVS verdict. Treat every explicit mismatch as a hard physical gate (NEVER waivable).
    verdict = str(lvs_receipt.get("verdict") or "").strip().lower()
    status_val = str(lvs_receipt.get("status") or "").strip().lower()
    mismatch = (lvs_receipt.get("verification_status") not in (None, "passed")
                or status_val in {"mismatch", "failed", "incorrect", "not_clean", "not_extracted"}
                or verdict in {"mismatch", "failed", "incorrect", "not_clean", "not_extracted"}
                or lvs_receipt.get("passed") is False
                or lvs_receipt.get("clean") is False
                or bool(lvs_receipt.get("mismatches")))
    lvs_passed = (
        lvs_receipt.get("verification_status") == "passed"
        or (lvs_receipt.get("verification_status") is None and (verdict == "correct" or status_val == "correct"))
    )
    valid = not mismatch and lvs_passed
    declared = lvs_receipt.get("sources")
    sources_match = True
    if declared is not None and sources:
        sources_match = all(declared.get(key) == value for key, value in sources.items())
        valid = valid and sources_match
    reasons = []
    recommended_skill = None
    if mismatch:
        reasons.append("lvs_mismatch_blocks_pex")
        recommended_skill = "calibre-lvs-debug"
    elif not lvs_passed:
        reasons.append("lvs_receipt_required")
        recommended_skill = "calibre-lvs-debug"
    elif not sources_match:
        reasons.extend(["lvs_sources_changed", "pv_revision_drift"])
    result: dict[str, Any] = {
        "status": "passed" if valid else "blocked",
        "sources_match": valid and sources_match,
        "reason_codes": reasons,
    }
    if mismatch or not lvs_passed:
        result["waivable"] = False
    if recommended_skill:
        result["recommended_skill"] = recommended_skill
        result["recommended_skills"] = [recommended_skill]
    if valid and isinstance(drc_report, Mapping):
        drc_check = drc_to_lvs(drc_report, sources=sources)
        if drc_check["status"] == "blocked":
            if not drc_check["sources_match"]:
                # Revision drift can never be waived.
                result.update({
                    "status": "blocked",
                    "sources_match": False,
                    "reason_codes": list(drc_check["reason_codes"]),
                    "waivable": False,
                })
                if drc_check.get("recommended_skill"):
                    result["recommended_skill"] = drc_check["recommended_skill"]
                    result["recommended_skills"] = [drc_check["recommended_skill"]]
                return result
            # LVS is CORRECT and revisions match, but DRC has residual violations.
            # Surface explicit risk warning and honor explicit user waiver or confirmation gate.
            violation_count = drc_check.get("violation_count", 0)
            warning_msg = (
                f"drc_residual_violations_warning: DRC reported {violation_count} residual violation(s) "
                "while LVS is CORRECT. Proceeding to PEX with DRC violations carries physical/signoff risk."
            )
            waived = bool(waive_drc or allow_drc_waiver or drc_confirmed)
            if waived:
                result.update({
                    "status": "passed",
                    "sources_match": True,
                    "reason_codes": [],
                    "drc_waived": True,
                    "drc_residual_violations_warning": True,
                    "warning_codes": ["drc_residual_violations_warning"],
                    "warnings": [warning_msg],
                    "violation_count": violation_count,
                    "recommended_skill": "calibre-drc-triage",
                    "recommended_skills": ["calibre-drc-triage"],
                })
                return result
            if interactive or drc_require_confirmation:
                warning_report = {
                    **dict(drc_report),
                    "warnings": [*list(drc_report.get("warnings") or ()), warning_msg],
                }
                card = drc_warning_confirmation(
                    warning_report, confirmed=False, data_dir=data_dir, settings=settings,
                    source_hashes=source_hashes, context_snapshot=context_snapshot,
                    require_confirmation=True,
                )
                result.update({
                    "status": "action_required",
                    "sources_match": True,
                    "reason_codes": ["drc_residual_violations_warning", *drc_check["reason_codes"]],
                    "drc_residual_violations_warning": True,
                    "warning_codes": ["drc_residual_violations_warning"],
                    "warnings": [warning_msg],
                    "violation_count": violation_count,
                    "waivable": True,
                    "action": card.get("action"),
                    "options": card.get("options"),
                    "recommended_skill": "calibre-drc-triage",
                    "recommended_skills": ["calibre-drc-triage"],
                })
                if "action_required" in card:
                    result["action_required"] = card["action_required"]
                return result
            result.update({
                "status": "blocked",
                "sources_match": True,
                "reason_codes": list(drc_check["reason_codes"]),
                "drc_residual_violations_warning": True,
                "warning_codes": ["drc_residual_violations_warning"],
                "warnings": [warning_msg],
                "violation_count": violation_count,
                "waivable": True,
                "recommended_skill": drc_check.get("recommended_skill", "calibre-drc-triage"),
                "recommended_skills": [drc_check.get("recommended_skill", "calibre-drc-triage")],
            })
            return result
        warning = drc_warning_confirmation(
            drc_report, confirmed=drc_confirmed or waive_drc or allow_drc_waiver,
            data_dir=data_dir, settings=settings,
            source_hashes=source_hashes, context_snapshot=context_snapshot,
            require_confirmation=drc_require_confirmation,
        )
        if warning["status"] == "action_required":
            result.update({"status": "action_required", "action_required": warning.get("action_required"),
                           "action": warning.get("action"), "warnings": warning.get("warnings", [])})
    return result


lvs_pex_hard_gate = lvs_to_pex


def pv_revision_gate(drc_receipt: Mapping[str, Any] | None, lvs_receipt: Mapping[str, Any] | None, *,
                     current_sources: Mapping[str, Any]):
    """Verify DRC and LVS receipts still match the current schematic & layout SHA-256 revisions."""
    reasons: list[str] = []
    drifted: list[str] = []
    recommended_skill = None

    if not isinstance(drc_receipt, Mapping):
        reasons.append("drc_receipt_required")
    else:
        drc_check = drc_to_lvs(drc_receipt, sources=current_sources)
        if drc_check["status"] == "blocked":
            for code in drc_check["reason_codes"]:
                if code not in reasons:
                    reasons.append(code)
            if drc_check.get("recommended_skill") and recommended_skill is None:
                recommended_skill = drc_check["recommended_skill"]
        declared_drc = drc_receipt.get("sources") if isinstance(drc_receipt.get("sources"), Mapping) else {}
        for key, value in current_sources.items():
            if key in declared_drc and declared_drc[key] != value and key not in drifted:
                drifted.append(key)

    if not isinstance(lvs_receipt, Mapping):
        reasons.append("lvs_receipt_required")
    else:
        lvs_check = lvs_to_pex(lvs_receipt, sources=current_sources)
        if lvs_check["status"] == "blocked":
            for code in lvs_check["reason_codes"]:
                if code not in reasons:
                    reasons.append(code)
            if lvs_check.get("recommended_skill") and recommended_skill is None:
                recommended_skill = lvs_check["recommended_skill"]
        declared_lvs = lvs_receipt.get("sources") if isinstance(lvs_receipt.get("sources"), Mapping) else {}
        for key, value in current_sources.items():
            if key in declared_lvs and declared_lvs[key] != value and key not in drifted:
                drifted.append(key)

    result: dict[str, Any] = {
        "status": "blocked" if reasons else "passed",
        "sources_match": not drifted and "pv_revision_drift" not in reasons,
        "reason_codes": reasons,
        "drifted_keys": drifted,
    }
    if recommended_skill:
        result["recommended_skill"] = recommended_skill
    return result


def dspf_integrity_gate(dspf_input: str | Mapping[str, Any], *,
                        expected_subckt: str | None = None,
                        expected_pins: list[str] | tuple[str, ...] | None = None):
    """Verify DSPF parasitic netlist integrity and attach dspf-parasitic-integrity on failure."""
    reasons: list[str] = []
    text: str | None = None
    if isinstance(dspf_input, str):
        text = dspf_input
    elif isinstance(dspf_input, Mapping):
        if dspf_input.get("integrity_ok") is False or dspf_input.get("passed") is False:
            reasons.append("dspf_integrity_failed")
        if dspf_input.get("schematic_fallback") is True:
            reasons.append("dspf_schematic_fallback")
        if dspf_input.get("errors"):
            reasons.append("dspf_errors_present")
        if dspf_input.get("missing_nets") or dspf_input.get("open_nets"):
            reasons.append("dspf_missing_or_open_nets")
        if dspf_input.get("pin_mismatch"):
            reasons.append("dspf_pin_order_mismatch")
        raw_text = dspf_input.get("dspf_text") or dspf_input.get("content")
        if isinstance(raw_text, str):
            text = raw_text
    else:
        reasons.append("dspf_missing")

    if text is not None:
        if not text.strip():
            reasons.append("dspf_empty")
        else:
            if not re.search(r"(?im)^\*\|DSPF\b", text):
                reasons.append("dspf_header_missing")
            if re.search(r"SFE-2957|schematic fallback", text, re.I):
                reasons.append("dspf_schematic_fallback")
            subckts = re.findall(r"(?im)^[ \t]*\.subckt[ \t]+(\S+)[ \t]+([^\r\n]+)", text)
            if len(subckts) != 1:
                reasons.append("dspf_subckt_missing_or_ambiguous")
            else:
                cell, pin_line = subckts[0]
                pins = pin_line.split()
                if expected_subckt and cell.casefold() != expected_subckt.casefold():
                    reasons.append("dspf_subckt_name_mismatch")
                if expected_pins is not None:
                    if [p.casefold() for p in pins] != [p.casefold() for p in expected_pins]:
                        if sorted(p.casefold() for p in pins) != sorted(p.casefold() for p in expected_pins):
                            reasons.append("dspf_pin_set_mismatch")
                        else:
                            reasons.append("dspf_pin_order_mismatch")
            if not re.search(r"(?im)^[ \t]*\.ends\b", text):
                reasons.append("dspf_ends_missing")

    unique_reasons = list(dict.fromkeys(reasons))
    result: dict[str, Any] = {
        "status": "blocked" if unique_reasons else "passed",
        "reason_codes": unique_reasons,
    }
    if unique_reasons:
        result["recommended_skill"] = "dspf-parasitic-integrity"
    return result


def _drc_warning_options():
    return [
        {"id": "confirm_waive_and_proceed", "label": "Confirm waive and proceed",
         "description": "Record the minor or waivable DRC warning and continue to PEX."},
        {"id": "open_rve_and_pause", "label": "Open RVE and pause",
         "description": "Open the native RVE review and keep PEX paused."},
        {"id": "abort", "label": "Abort", "description": "Stop the physical-verification run."},
    ]


def issue_drc_warning_action(report: Mapping[str, Any], *, data_dir=None, settings=None,
                             source_hashes: Mapping[str, Any] | None = None,
                             context_snapshot: Mapping[str, Any] | None = None):
    """Persist a non-blocking DRC warning card in the shared ActionRequiredStore."""
    from ..mcp_server import issue_action_required

    snapshot = dict(context_snapshot or {})
    snapshot.setdefault("report", dict(report))
    if source_hashes is not None:
        snapshot["source_hashes"] = dict(source_hashes)
    return issue_action_required(
        data_dir=data_dir, settings=settings, kind="drc_warning",
        title="DRC warnings need confirmation",
        summary="DRC produced minor or waivable warnings. Choose whether PEX may proceed.",
        options=_drc_warning_options(), context_snapshot=snapshot,
        resume_tool="resume_drc_warning",
        resume_args_template={"source_hashes": dict(source_hashes or {})},
    )


def drc_warning_confirmation(report: Mapping[str, Any], *, confirmed: bool = False,
                             data_dir=None, settings=None, source_hashes=None,
                             context_snapshot=None, require_confirmation: bool = False,
                             user_requested: bool = False):
    """Expose the human confirmation seam for non-blocking DRC warnings."""
    warnings = report.get("warnings", report.get("rules_with_warnings", [])) if isinstance(report, Mapping) else []
    has_warnings = bool(warnings) or bool(report.get("warning_count", 0)) if isinstance(report, Mapping) else False
    if (has_warnings or require_confirmation or user_requested) and not confirmed:
        result = {"status": "action_required", "warnings": warnings,
                  "action": "confirm_drc_warnings", "options": _drc_warning_options()}
        if data_dir is not None or settings is not None:
            result.update(issue_drc_warning_action(report, data_dir=data_dir, settings=settings,
                                                   source_hashes=source_hashes,
                                                   context_snapshot=context_snapshot))
        return result
    return {"status": "passed", "warnings": warnings, "action": None}


def require_drc_warning_confirmation(report: Mapping[str, Any], *, confirmed: bool = False,
                                      data_dir=None, settings=None, source_hashes=None,
                                      context_snapshot=None, require_confirmation: bool = False,
                                      user_requested: bool = False):
    result = drc_warning_confirmation(report, confirmed=confirmed, data_dir=data_dir, settings=settings,
                                      source_hashes=source_hashes, context_snapshot=context_snapshot,
                                      require_confirmation=require_confirmation, user_requested=user_requested)
    if result["status"] == "action_required":
        raise _engine.ActionRequired(result["action"], result)
    return result


def resume_drc_warning(prompt_id, decision, *, data_dir=None, settings=None,
                       live_context_snapshot=None, live_state_probe=None):
    """Resume a DRC warning only after the server verifies the snapshot hash."""
    from ..mcp_server import resume_action_required
    if decision not in {item["id"] for item in _drc_warning_options()}:
        raise ValueError("unknown DRC warning decision")
    return resume_action_required(prompt_id, decision, data_dir=data_dir, settings=settings,
                                  live_context_snapshot=live_context_snapshot,
                                  live_state_probe=live_state_probe)


def post_sim_delta_checks(metrics: Mapping[str, Any], baseline: Mapping[str, Any], specs: Mapping[str, Any]):
    """Calculate paired Pre-Sim/Post-Sim deltas and attach degradation closure signpost on failure."""
    result, checks = dict(metrics), {}
    failed_deltas: list[str] = []
    for name, spec in specs.items():
        definition = spec if isinstance(spec, Mapping) else {}
        pre_metric = definition.get("pre_metric", name)
        before = _legacy("_metric")(baseline, pre_metric) if isinstance(pre_metric, str) else None
        after = _legacy("_metric")(metrics, name)
        both_numeric = _legacy("_numeric")(before) and _legacy("_numeric")(after)
        value = abs(after - before) if both_numeric else None
        rel_delta = (value / max(abs(before), 1e-30)) if (both_numeric and value is not None) else None
        passed: bool | None = None
        if value is not None:
            passed = True
            if "max" in definition and _legacy("_numeric")(definition["max"]) and value > definition["max"]:
                passed = False
            if "min" in definition and _legacy("_numeric")(definition["min"]) and value < definition["min"]:
                passed = False
            if "max_abs" in definition and _legacy("_numeric")(definition["max_abs"]) and value > definition["max_abs"]:
                passed = False
            if "max_rel" in definition and _legacy("_numeric")(definition["max_rel"]) and rel_delta is not None and rel_delta > definition["max_rel"]:
                passed = False
            if ("max_degradation_pct" in definition
                    and _legacy("_numeric")(definition["max_degradation_pct"])
                    and rel_delta is not None and rel_delta * 100.0 > definition["max_degradation_pct"]):
                passed = False
            if not passed:
                failed_deltas.append(name)
        key = f"delta.{name}"
        result[key] = value
        checks[key] = {"value": value, "rel_delta": rel_delta, "spec": spec,
                       "evaluated": value is not None, "passed": passed}
    if failed_deltas:
        status = "failed"
    elif all(item["evaluated"] for item in checks.values()):
        status = "passed"
    else:
        status = "not_evaluated"
    out: dict[str, Any] = {"metrics": result, "checks": checks, "status": status}
    if failed_deltas:
        out["failed_deltas"] = failed_deltas
        out["reason_codes"] = ["post_sim_degradation_exceeds_limit"]
        out["recommended_skill"] = "postlayout-degradation-closure"
    return out


post_sim_delta_gate = post_sim_delta_checks


def v15_verification_gate(receipt: Mapping[str, Any] | None, *, required: bool = False):
    """Report optional PVT/MC/DC OP/AMS evidence without false promotion.

    The default is advisory.  A caller that explicitly marks the check as
    required receives ``blocked`` for missing, unavailable, or failed evidence.
    """
    receipt = receipt if isinstance(receipt, Mapping) else {}
    status = str(receipt.get("status", "not_evaluated"))
    if status == "passed":
        return {"status": "passed", "required": bool(required), "evidence": dict(receipt)}
    if required and status in {"failed", "unavailable", "not_evaluated", "incomplete"}:
        return {"status": "blocked", "required": True, "reason_codes": [f"v15_verification_{status}"],
                "evidence": dict(receipt)}
    return {"status": "not_evaluated" if status in {"not_evaluated", "incomplete"} else status,
            "required": bool(required), "evidence": dict(receipt)}


verification_gate = v15_verification_gate
ams_verification_gate = v15_verification_gate


# Common spelling variants used by clients that imported a gate by its role.
functional_gate = gate1_functional
specification_gate = gate2_spec
publication_gate = gate3_publication
layout_gate = layout_acceptance
drc_gate = drc_warning_confirmation

__all__ = [name for name in globals() if not name.startswith("_")]
