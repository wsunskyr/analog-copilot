"""Calibre physical-verification staging, parsing and admission."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, deque
from datetime import datetime, timezone
from decimal import DecimalException
from fnmatch import fnmatchcase
import hashlib
from heapq import heapify, heappop, heappush
import inspect
from itertools import islice
import json
import os
import posixpath
import re
import shlex
import math
import time
from pathlib import Path
import subprocess
from typing import Any
import uuid

from . import analog_layout_planner as analog
from .pdk_config import block_drc_waivers
from .pdk_registry import PV_MODES, PdkConfigView, config_digest, get_pdk_config, load_pdk_registry, pdk_config_dir
from .pdk_profile import PROFILE_DIR, load_pdk_profile, load_pdk_profiles
from .spectre_guard import logical_netlist_lines, netlist_number

from . import analog_layout_planner as analog
from .layout_vxl import (
    _CELL_NAME, _CRAFT_READ_SKILL, _INSTANCE_SKILL, _SkillRecordError, VXL_ACTIONS,
    _graph_devices, _skill_record, _validate_remote_path, _vxl_cells, q,
)
from .layout_router import _layout_revision

_DRC_FINGERPRINT_SCRIPT = r"""
import hashlib
import json
from pathlib import Path
import sys

remaining = 64 * 1024 * 1024

def sha(path):
    global remaining
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            remaining -= len(block)
            if remaining < 0:
                raise ValueError("DRC input fingerprint exceeds byte budget")
            digest.update(block)
    return digest.hexdigest()

def fingerprint(path):
    if not path.exists() and not path.is_symlink():
        return None
    root = path.resolve(strict=True)
    if root.is_file():
        return sha(root)
    if not root.is_dir():
        raise ValueError("DRC auxiliary is not a regular file or directory")
    rows = {}
    for index, child in enumerate(root.rglob("*")):
        if index >= 10000 or child.is_symlink():
            raise ValueError("DRC auxiliary tree cannot be fingerprinted")
        if child.is_file():
            rows[child.relative_to(root).as_posix()] = sha(child)
        elif not child.is_dir():
            raise ValueError("DRC auxiliary contains a special file")
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

deck, directory, *aux = sys.argv[1:]
print(json.dumps({"deck": sha(Path(deck)), "aux": {name: fingerprint(Path(directory) / name) for name in aux}}))
"""
_DRC_FINGERPRINT_FILES = ("drc-inputs-before.json", "drc-inputs-after.json")
_PV_ADMISSION_PROOF = "pv-admission.ok"
_PV_ADMISSION_MARKERS = ("pv-admission-before", "pv-admission-after")
PV_ADMISSION_FILES = frozenset({"inputs", "deck.input", "deck.sha256", "pv-admission.json",
                               "pv-admission.py", "calibre_erc.sum", _PV_ADMISSION_PROOF})
_PV_PREFLIGHT_REJECTED = 78
_PV_POSTFLIGHT_REJECTED = 79
_PV_MACHINE_CHECK = """import hashlib
from pathlib import Path
import sys
with Path("/etc/machine-id").open("rb") as stream:
    identity = hashlib.sha256(b"edastack-host\\0" + stream.read(64).strip()).hexdigest()
sys.exit(0 if identity == sys.argv[1] else 1)
"""
# Executed rule names from registered native runsets.
_DRC_RULE_SETS = {
    "cd05cb7147375c38e8563bcb95c4ba74c9ea5ebf76075be95fc5ebdc52ef986a": {
        "block": "b26b35a8f8adf9c5e17c04459167fcf2d0bce27f0094dd00ee72a7ee1d7a813f",
        "chip": "b29f2ad5bad2586cf490bc98c87baae499e053036018cd0a1c0cf0e6cf0b01ba",
    },
}


from .settings import DEFAULT_REMOTE_ROOT, configured_readonly_prefixes

READONLY_PREFIXES = configured_readonly_prefixes()
MIN_PV_AVAIL_MB = 3072
MAX_PV_TURBO = 2


def _profile_for_config(config=None, pdk=None, technology=None):
    if pdk:
        try:
            return load_pdk_profile(pdk)
        except (FileNotFoundError, TypeError, ValueError):
            pass
    if config and config.get("pdk_id"):
        try:
            return load_pdk_profile(config["pdk_id"])
        except (FileNotFoundError, TypeError, ValueError):
            pass
    for profile in load_pdk_profiles().values():
        if technology and profile.oa_library == technology:
            return profile
    return None


def _profile_has_mim(profile):
    roles = profile.get("device_targets", {}).get("roles", {}) if profile else {}
    return isinstance(roles.get("mim"), dict) and bool(roles["mim"].get("master"))


def _profile_mim_masters(profile):
    if not profile:
        result = set()
        for candidate in load_pdk_profiles().values():
            result |= _profile_mim_masters(candidate)
        return result
    roles = profile.get("device_targets", {}).get("roles", {})
    result = set()
    role = roles.get("mim")
    if isinstance(role, dict) and role.get("master"):
        result.add("/".join(str(role["master"]).casefold().split("/")[:2]))
    for master in profile.device_catalog.get("capacitors", {}):
        if "mim" in str(master).casefold():
            result.add("/".join(str(master).casefold().split("/")[:2]))
    return result

_CELL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,200}")
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_PARAM_TOKEN = re.compile(r"[A-Za-z0-9_.:+-]{1,120}")
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_HI_DIALOG_CALL = re.compile(
    r"\b([a-z]{1,4}Hi[A-Z][A-Za-z0-9_]*|hiDisplay[A-Za-z0-9_]*|hiShow[A-Za-z0-9_]*Form)\s*\("
)

def _pv_view(config: dict) -> dict:
    pv = config["pv"]
    return {
        "layermap": pv.get("legacy_layermap", config["layermap"]),
        **{mode: {key: pv[mode][key] for key in ("deck", "aux_dir", "aux_files", "extra_aux")} for mode in PV_MODES},
    }


PDK_PV_CONFIG = PdkConfigView(_pv_view)

PV_ACTIONS = (*PV_MODES, "all")
_PV_PEX_GUIDANCE = (
    "virtuoso_pv provides report-level Calibre xRC evidence. "
    "Use eda_pex_dspf for a validated signoff .pex.dspf netlist for post-layout simulation."
)


def validate_pv(args: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    if action not in PV_ACTIONS:
        raise ValueError("pv action must be drc, lvs, pex or all")
    pdk = args.get("pdk")
    config_dir = pdk_config_dir()
    config = get_pdk_config(pdk, config_dir)
    for key in ("lib", "cell"):
        if not isinstance(args.get(key), str) or not _CELL_NAME.fullmatch(args[key]):
            raise ValueError(f"{key} must be a valid library or cell name")
    view = args.get("view", "layout")
    sch_view = args.get("sch_view", "schematic")
    for key, val in (("view", view), ("sch_view", sch_view)):
        if not isinstance(val, str) or not _CELL_NAME.fullmatch(val):
            raise ValueError(f"{key} must be a valid cellview name")
    turbo = args.get("turbo", 2)
    if type(turbo) is not int or not 1 <= turbo <= MAX_PV_TURBO:
        raise ValueError(f"turbo must be an integer between 1 and {MAX_PV_TURBO}")
    block_mode = args.get("block_mode", True)
    if not isinstance(block_mode, bool):
        raise ValueError("block_mode must be true or false")
    scope = "block" if block_mode else "chip"
    extract_type = args.get("extract_type", "rcc")
    if extract_type not in ("rcc", "rc", "c"):
        raise ValueError("extract_type must be rcc, rc or c")
    out = {
        "action": action,
        "pdk": pdk,
        "pdk_config_dir": str(config_dir),
        "config_sha256": config["config_sha256"],
        "lib": args["lib"],
        "cell": args["cell"],
        "view": view,
        "sch_view": sch_view,
        "turbo": turbo,
        "block_mode": block_mode,
        "verification_scope": scope,
        "drc_scope": scope,
        "extract_type": extract_type,
        "open_rve": bool(args.get("open_rve", False)),
    }
    if type(args.get("open_rve", False)) is not bool:
        raise ValueError("open_rve must be true or false")
    if args.get("rve_title") is not None:
        if not isinstance(args["rve_title"], str) or not 1 <= len(args["rve_title"]) <= 120:
            raise ValueError("rve_title must be 1 to 120 characters")
        out["rve_title"] = args["rve_title"]
    if args.get("layout_server_port") is not None:
        if type(args["layout_server_port"]) is not int or not 1 <= args["layout_server_port"] <= 65535:
            raise ValueError("layout_server_port must be a valid TCP port")
        out["layout_server_port"] = args["layout_server_port"]
    if args.get("deck_path") is not None:
        out["deck_path"] = _validate_remote_path(args["deck_path"], "deck_path", allow_readonly=True)
    if args.get("gds_path") is not None:
        out["gds_path"] = _validate_remote_path(args["gds_path"], "gds_path", allow_readonly=True)
    if args.get("cdl_path") is not None:
        out["cdl_path"] = _validate_remote_path(args["cdl_path"], "cdl_path", allow_readonly=True)
    if args.get("results_db") is not None:
        out["results_db"] = _validate_remote_path(args["results_db"], "results_db", allow_readonly=True)
    return out


def parse_free_m(text: str) -> int:
    """Parse available MB from `free -m` stdout."""
    for line in (text or "").splitlines():
        parts = line.split()
        if parts and parts[0].rstrip(":") == "Mem":
            if len(parts) >= 7:
                return int(parts[6])
            if len(parts) >= 4:
                return int(parts[3])
    raise ValueError("could not parse available memory from `free -m` output")


def parse_calibre_drc_summary(text: str) -> dict[str, Any]:
    """Pure parser for Calibre DRC summary report (`drc.summary`)."""
    if not isinstance(text, str) or not text.strip():
        return {"parsed": False, "passed": False, "total_results": None, "total_rules_checked": None,
                "rules_with_violations": [], "rule_details_complete": False, "all_rules_checked": False,
                "native_summary": False, "rule_inventory_reported": False, "rules_not_executed": None,
                "executed_rule_set_sha256": None}
    totals = re.findall(
        r"^[ \t]*TOTAL[ \t]+DRC[ \t]+Results[ \t]+Generated[ \t]*[:=][ \t]*(\d+)\b([ \t]*\(\d+\))?",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    rule_totals = re.findall(
        r"^[ \t]*TOTAL[ \t]+(?:Rules[ \t]+Checked|DRC[ \t]+RuleChecks[ \t]+Executed)[ \t]*[:=][ \t]*(\d+)",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    violations, seen, executed_rules = [], set(), []
    details_complete = True
    executed, skipped = 0, 0
    native_summary = bool(re.search(r"(?im)^[= \t]*CALIBRE::DRC(?:-H)? SUMMARY REPORT\b", text))
    rule_inventory_reported = native_summary or any(hierarchical for _, hierarchical in totals)
    result_count = re.compile(r"\bTOTAL\s+Result\s+Count\s*[:=]\s*(\d+)\b", re.I)
    entries = re.finditer(r"(?ims)^[ \t]*RULECHECK[ \t]+(\S+)(.*?)"
                          r"(?=^[ \t]*(?:RULECHECK|TOTAL[ \t]+(?:DRC|Rules))\b|\Z)", text)
    for entry in entries:
        name, body = entry.groups()
        counts = result_count.findall(body)
        first_line = body.partition("\n")[0].rstrip()
        # Calibre's inline counts and explicit zero-count rules identify
        # detailed reports even when collection lost the banner.
        rule_inventory_reported |= bool(result_count.search(first_line) or "0" in counts)
        key = name.casefold()
        details_complete &= key not in seen
        seen.add(key)
        if re.fullmatch(r"[. \t]+NOT[ \t]+EXECUTED", first_line, re.I):
            skipped += 1
            details_complete &= not counts
        elif len(counts) == 1:
            executed += 1
            executed_rules.append(key)
        else:
            details_complete = False
        if counts and (count := int(counts[0])) > 0:
            violations.append({"rule": name, "count": count})
    raw = int(totals[0][0]) if len(totals) == 1 else None
    rules_checked = int(rule_totals[0]) if len(rule_totals) == 1 else None
    if skipped or rule_inventory_reported:
        details_complete &= executed == rules_checked
    parsed = raw is not None and bool(rules_checked)
    all_rules_checked = bool(parsed and details_complete and executed == rules_checked and not skipped)
    rule_set = hashlib.sha256("\n".join(sorted(executed_rules)).encode()).hexdigest() if all_rules_checked else None
    result = {"parsed": parsed, "passed": parsed and raw == 0 and not violations and details_complete and not skipped,
              "total_results": raw, "total_rules_checked": rules_checked,
              "rules_with_violations": violations, "rule_details_complete": details_complete,
              "all_rules_checked": all_rules_checked, "native_summary": native_summary,
              "rule_inventory_reported": rule_inventory_reported, "rules_not_executed": skipped,
              "executed_rule_set_sha256": rule_set}
    if rules_checked == 0:
        result["errors"] = ["Calibre DRC executed 0 rule checks"]
    return result


_HARD_RULE = re.compile(
    r"(?:^|[._:+-])(?:S|SP|W|A|EN|ENC|EX|LU|LUP|GRID|SPACING|WIDTH|SHORTS?|OPEN|ENCLOSURE|EXTENSION|"
    r"LATCH[_-]?UP|MIN[_-]?(?:AREA|SPACE|WIDTH|SPACING|ENCLOSURE)|LOCAL|WINDOW)(?:\d+)?(?=$|[._:+-])", re.I,
)
_DENSITY_RULE = re.compile(r"(?:^|[._-])(?:DN|DENSITY)(?:$|[._-])", re.I)
_EXPLICIT_DIE_DENSITY = re.compile(
    r"(?:(?:FULL|WHOLE)_CHIP.*|(?:CHIP|DIE)[._-](?:DN|DENSITY)(?:[._-].*)?)"
)


def classify_drc(parsed: dict, verification_scope: str, waivers=(), *, require_all_rules=False,
                 expected_rule_set=None, technology=None) -> dict:
    """Partition complete rule counts and fail closed on incomplete or hard findings."""
    if verification_scope not in ("block", "chip"):
        raise ValueError("verification_scope must be block or chip")
    raw = parsed["total_results"]
    findings = sorted(parsed["rules_with_violations"], key=lambda row: row["rule"].upper())
    detailed = sum(row["count"] for row in findings)
    complete = parsed["parsed"] and parsed["rule_details_complete"] and raw == detailed
    registered_coverage = expected_rule_set is not None and expected_rule_set == parsed["executed_rule_set_sha256"]
    coverage_error = None
    if require_all_rules and parsed["parsed"]:
        if not parsed["all_rules_checked"]:
            coverage_error = "Rule coverage is incomplete"
        elif expected_rule_set is not None and not registered_coverage:
            coverage_error = f"Rule coverage differs from the registered {verification_scope} runset"
    audited = complete and coverage_error is None
    if isinstance(technology, dict):
        legacy_density_rules = {
            pattern
            for policy in technology.get("drc_waivers", {}).get("block_waivable_patterns", ())
            for pattern in policy.get("rule_scope_patterns", ())
            if re.match(r"^(?:OD|PO|M9)\.DN\.", pattern, re.I)
        }
    else:
        legacy_density_rules = ()
    hard, waived, physical, density, waived_density = [], [], [], [], []
    for row in findings:
        rule = row["rule"].upper()
        is_hard = bool(_HARD_RULE.search(rule))
        is_density = bool(_DENSITY_RULE.search(rule)) and not is_hard
        if is_density:
            density.append(row)
        waiver = next((policy for policy in waivers if fnmatchcase(rule, policy["pattern"].upper())
                       and (not policy.get("rule_scope_patterns") or any(
                           fnmatchcase(rule, pattern.upper()) for pattern in policy["rule_scope_patterns"]))), None)
        # Whole-die scope follows the admitted rule ID and OA technology.
        legacy_density = rule in legacy_density_rules or _EXPLICIT_DIE_DENSITY.fullmatch(rule)
        covered = not is_density or registered_coverage or legacy_density
        if audited and waiver and not is_hard and covered and verification_scope == "block":
            entry = {**row, "pattern": waiver["pattern"], "rationale": waiver["rationale"]}
            waived.append(entry)
            if is_density:
                waived_density.append(entry)
        else:
            hard.append(row)
            if not is_density:
                physical.append(row)
    unclassified = max(0, raw - detailed) if raw is not None else None
    return {
        "verification_scope": verification_scope,
        "drc_scope": verification_scope,
        "raw_violation_count": raw,
        "physical_results": sum(row["count"] for row in physical) if complete else None,
        "density_results": sum(row["count"] for row in density) if complete else None,
        "density_rules": density,
        "waived_density_rules": waived_density,
        "hard_violation_count": sum(row["count"] for row in hard) + (unclassified or 0),
        "waived_block_finding_count": sum(row["count"] for row in waived),
        "hard_violations": hard,
        "waived_block_findings": waived,
        "rule_count_reconciled": complete,
        "expected_rule_set_sha256": expected_rule_set,
        "registered_rule_set_verified": registered_coverage,
        "coverage_error": coverage_error,
        "unclassified_violation_count": unclassified,
        "strict_passed": audited and parsed["passed"],
        "passed": audited and not hard,
    }


def _classify_pv_drc(parsed, scope, config, deck, proof):
    waivers = block_drc_waivers(config, deck, proof)
    registered = deck == config["pv"]["drc"]["deck"]
    technology = config
    fingerprint = config.get("drc_waivers", {}).get("input_fingerprints", {}).get("deck")
    expected = _DRC_RULE_SETS.get(fingerprint, {}).get(scope) if registered else None
    # Legacy violation-only summaries can still apply the original whole-die
    # policy. A totals-only report cannot establish clean block coverage.
    require_all = (parsed["rule_inventory_reported"] or bool(parsed["rules_not_executed"])
                   or (registered and bool(expected is not None or fingerprint) and (
                       scope == "chip" or parsed["all_rules_checked"] or not parsed["rules_with_violations"])))
    return classify_drc(parsed, scope, waivers, require_all_rules=require_all, expected_rule_set=expected,
                        technology=technology)


def _scoped_drc_report(parsed: dict, classification: dict, completed: bool) -> dict:
    # The stage gates consume these two fields as mandatory violation counts.
    # The original summary and classification retain every raw finding.
    classification["passed"] = completed and classification["passed"]
    count = 0 if classification["passed"] else classification["hard_violation_count"] or None
    if not parsed["parsed"]:
        count = parsed["total_results"]
    classification["strict_passed"] = completed and classification["strict_passed"]
    report = {**parsed, "passed": classification["passed"], "total_results": count,
              "rules_with_violations": classification["hard_violations"],
              **{key: classification[key] for key in ("drc_scope", "physical_results", "density_results",
                                                       "density_rules", "waived_density_rules")},
              "raw_violation_count": parsed["total_results"],
              "raw_rules_with_violations": parsed["rules_with_violations"]}
    if error := classification["coverage_error"]:
        report["errors"] = [*report.get("errors", []), error]
    return report


def parse_calibre_lvs_report(text: str) -> dict[str, Any]:
    """Pure parser for Calibre LVS report (`lvs.report`)."""
    if not isinstance(text, str) or not text.strip():
        return {
            "parsed": False,
            "passed": False,
            "status": "UNKNOWN",
            "erc_errors": None,
            "mismatches": [],
        }
    # Check INCORRECT before CORRECT because 'INCORRECT' contains 'CORRECT'.
    if re.search(r"\bNOT\s+EXTRACTED\b", text, re.IGNORECASE):
        status = "NOT_EXTRACTED"
    elif re.search(r"\bINCORRECT\b", text):
        status = "INCORRECT"
    elif re.search(r"(?:#\s*CORRECT\s*#|COMPARISON\s+RESULT\s*:\s*CORRECT|\bCORRECT\b)", text):
        status = "CORRECT"
    else:
        status = "UNKNOWN"

    erc_match = re.search(r"TOTAL\s+ERC\s+Result\s+Count\s*[:=]\s*(\d+)", text, re.IGNORECASE)
    mismatches = []
    for line in text.splitlines():
        stripped = line.strip()
        if re.fullmatch(r"LVS\s+SHORT\s+EQUIVALENT\s+NODES\s+(?:YES|NO)", stripped, re.IGNORECASE):
            continue
        if re.search(r"\b(Incorrect\s+(?:nets|instances|ports)|Property\s+errors|Parameter\s+errors|Discrepancy|Short|Open)\b", stripped, re.IGNORECASE):
            mismatches.append(stripped)

    return {
        "parsed": status != "UNKNOWN",
        "passed": status == "CORRECT",
        "status": status,
        "erc_errors": int(erc_match.group(1)) if erc_match else None,
        "mismatches": mismatches[:40],
    }


_MOS_TERMS = {"D": "D", "DRAIN": "D", "G": "G", "GATE": "G", "S": "S", "SOURCE": "S",
              "B": "B", "BODY": "B", "BULK": "B"}
_MOS_MODEL = re.compile(r"(?:nch|pch|nmos|pmos|nfet|pfet|mos)", re.I)
_DUMMY_NAME = re.compile(r"dmy|dummy", re.I)
_CDL_ASSIGNMENT = re.compile(r"(?<!\S)\$?([A-Za-z_]\w*)\s*=\s*([^\s]+)")
_CDL_LIMIT = 8 * 1024 * 1024
_STAGE_CDL_LIMIT = 24 * 1024 * 1024
_SOURCE_ADDED_LIMIT = 1024 * 1024
_AUCDL_SUPPLEMENT = "aucdl-supplement.json"


def _cdl_instances(text: str, top_cell: str | None) -> list[dict]:
    """Read direct CDL instances from a selected subcircuit or a flat netlist."""
    if not text.strip() or len(text) > _CDL_LIMIT:
        raise ValueError("CDL readback is empty or exceeds the analysis bound")
    by_cell: dict[str, list[dict]] = {"": []}
    opaque = set()
    current = ""
    for line in logical_netlist_lines(text, cdl=True):
        parts = line.split()
        keyword = parts[0].casefold()
        if keyword == ".subckt":
            if current or len(parts) < 2 or parts[1].casefold() in by_cell:
                raise ValueError("Ambiguous CDL subcircuit definition")
            current = parts[1].casefold()
            by_cell[current] = []
        elif keyword == ".ends":
            if not current or len(parts) > 1 and parts[1].casefold() != current:
                raise ValueError("Unmatched CDL subcircuit end")
            current = ""
        elif keyword in {".include", ".inc", ".lib"}:
            opaque.add(current)
        elif keyword[0].isalpha():
            args = _CDL_ASSIGNMENT.search(line)
            fields = [token for token in (line[:args.start()].split() if args else parts) if token != "/"]
            for index, token in enumerate(fields[1:], 1):
                if token.startswith(("$", ";")):
                    fields = fields[:index]
                    break
            mos = keyword.startswith("m") or (keyword.startswith("x") and len(fields) in (5, 6)
                                               and bool(_MOS_MODEL.match(fields[-1])))
            if mos and len(fields) not in (5, 6):
                raise ValueError(f"Unsupported CDL MOS terminals for {parts[0]}")
            model = fields[-1] if len(fields) > 1 else ""
            terms = dict(zip(("D", "G", "S", "B"), fields[1:-1])) if mos else {}
            by_cell[current].append({"instance": parts[0], "model": model, "terminals": terms, "mos": mos,
                                     "parameters": dict(_CDL_ASSIGNMENT.findall(line)) if mos else {}})
    if current:
        raise ValueError("Unterminated CDL subcircuit")
    if top_cell is not None:
        selected = top_cell.casefold() if len(by_cell) > 1 else ""
    elif len(by_cell) <= 2:
        selected = next(reversed(by_cell))
    else:
        raise ValueError("CDL with multiple subcircuits needs a top cell")
    if selected not in by_cell or selected in opaque:
        raise ValueError("The selected CDL cell is missing or has unresolved inline includes")
    return by_cell[selected]


def _mim_cdl_inventory(text: str, top_cell: str) -> dict[str, Any]:
    """Return the explicit MIM units that the LVS source deck will compare."""
    rows = _cdl_instances(text, top_cell)
    instances = [row for row in rows if row.get("model", "").casefold() == "mimcap_sin"]
    groups: dict[str, list[str]] = {}
    for row in instances:
        base = re.sub(r"__ary[0-9]+\Z", "", row["instance"], flags=re.IGNORECASE)
        groups.setdefault(base, []).append(row["instance"])
    return {
        "count": len(instances),
        "instances": [row["instance"] for row in instances],
        "models": sorted({row["model"] for row in instances}),
        "array_groups": {base: sorted(names) for base, names in groups.items()},
        "four_unit_arrays": bool(groups) and all(len(names) == 4 for names in groups.values()),
    }


def _lvs_devices(readback, top_cell: str | None) -> dict[str, dict]:
    rows = _cdl_instances(readback, top_cell) if isinstance(readback, str) else readback
    if not isinstance(rows, (list, tuple)):
        raise ValueError("Expected CDL text or OA instance records")
    devices = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Expected an OA instance record for each device")
        instance = row.get("instance", row.get("name"))
        if not isinstance(instance, str) or not instance or instance.casefold() in devices:
            raise ValueError("LVS readback contains an invalid or duplicate instance")
        terminals = row.get("terminals", {})
        if not isinstance(terminals, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                                   for key, value in terminals.items()):
            raise ValueError("LVS instance terminals must map terminal names to nets")
        mapped = {_MOS_TERMS.get(key.upper(), key.upper()): value for key, value in terminals.items()}
        if len(mapped) != len(terminals):
            raise ValueError("LVS readback contains ambiguous terminal names")
        model = row.get("model", row.get("master", ""))
        if not isinstance(model, str):
            raise ValueError("LVS instance model must be a string")
        mos = row.get("mos", {"D", "G", "S"} <= mapped.keys() and (
            row.get("kind") == "mos" or bool(_MOS_MODEL.match(model.rsplit("/", 1)[-1]))))
        parameters = row.get("parameters", {})
        if not isinstance(parameters, dict):
            raise ValueError("LVS instance parameters must be a mapping")
        devices[instance.casefold()] = {"instance": instance, "model": model, "terminals": mapped,
                                        "mos": mos is True, "parameters": parameters}
    return devices


def classify_lvs_dummies(layout, schematic, *, top_cell: str | None = None, supply_nets=()) -> dict:
    """Identify layout-only named dummies and MOS gate/source/drain ties."""
    from .schematic_draw import SUPPLY_BOTTOM, SUPPLY_TOP

    layout_devices, schematic_devices = (_lvs_devices(readback, top_cell) for readback in (layout, schematic))
    explicit = {net.casefold() for net in supply_nets}

    def supply(net):
        return bool(net and (net == "0" or net.casefold() in explicit or SUPPLY_TOP.fullmatch(net)
                            or not net.startswith("0") and SUPPLY_BOTTOM.fullmatch(net)))

    def topology(row):
        terms = tuple(sorted((key, value.casefold()) for key, value in row["terminals"].items()))
        return row["model"].casefold(), terms

    def geometry(row):
        dims = {}
        aliases = {"w": "w", "l": "l", "m": "m", "multi": "m", "nf": "nf", "fingers": "nf"}
        for key, value in row["parameters"].items():
            kind = aliases.get(key.casefold()) if isinstance(key, str) else None
            if kind:
                try:
                    number = netlist_number(str(value).strip(), spice=True)
                except (DecimalException, KeyError, ValueError):
                    return None
                if number <= 0 or kind in dims and dims[kind] != number:
                    return None
                dims[kind] = number
        if {"w", "l"} <= dims.keys():
            return dims["w"], dims["l"], dims.get("m", 1), dims.get("nf", 1)
        return None

    def signatures(devices, counterparts):
        return Counter((topology(row), geometry(row)) for name, row in devices.items()
                       if name not in counterparts and row["mos"])

    alternatives = signatures(schematic_devices, layout_devices)
    unmatched_layout = signatures(layout_devices, schematic_devices)
    source_topologies = {top for top, _ in alternatives}
    remaining = alternatives.copy()
    dummies = []
    for name, row in sorted(layout_devices.items()):
        if name in schematic_devices:
            continue
        terms = row["terminals"]
        nets = {terms.get(term, "").casefold() for term in ("G", "S", "D")}
        rail = terms.get("G")
        tied = row["mos"] and len(nets) == 1 and supply(rail)
        named = bool(_DUMMY_NAME.search(row["instance"]) or _DUMMY_NAME.search(row["model"]))
        if not (tied or named):
            continue
        signature = topology(row), geometry(row)
        if row["mos"] and remaining[signature]:
            remaining[signature] -= 1
            continue
        top, dims = signature
        ambiguous = row["mos"] and (0 < alternatives[signature] < unmatched_layout[signature]
                                    or top in source_topologies and (dims is None or alternatives[top, None]))
        reason = "ambiguous_renamed_mos" if ambiguous else "supply_tied_mos" if tied else "dummy_name"
        dummies.append({**row, "reason": reason,
                        "tie_net": rail if tied else None,
                        "syncable": bool(tied and not ambiguous and set(terms) <= {"D", "G", "S", "B"}
                                         and ("B" not in terms or supply(terms["B"])))})
    return {"status": "classified", "layout_instance_count": len(layout_devices),
            "schematic_instance_count": len(schematic_devices), "dummy_count": len(dummies),
            "layout_only_dummies": dummies}


def detect_layout_dummies(layout, schematic, *, top_cell: str | None = None, supply_nets=()) -> list[dict]:
    return classify_lvs_dummies(layout, schematic, top_cell=top_cell, supply_nets=supply_nets)["layout_only_dummies"]


def prepare_schematic_dummy_sync(client, plan: dict, directory: Path, remaining, *, private_project: str) -> str:
    """Bind a dummy edit to the actual private OA path and read the masters without editing."""
    from . import schematic_draw as sd

    source, sandbox = sd._dummy_sandbox(plan["source"], plan["sandbox"])
    if private_project != sandbox["project_root"]:
        raise ValueError("The requested dummy draft is outside the admitted private project")
    library_path = sandbox["library_path"]
    schematic_path = f"{library_path}/{sandbox['cell']}/schematic/sch.oa"
    target = " ".join(q(sandbox[key]) for key in ("lib", "cell", "view"))
    readback = _skill_record(client, f'let((src lib oa) src=ddGetObj({q(source["lib"])}) '
                             f'lib=ddGetObj({q(sandbox["lib"])}) oa=ddGetObj({target} "sch.oa") '
                             'list(when(src src~>readPath) when(lib lib~>readPath) when(oa oa~>readPath)))',
                             remaining, directory, "dummy_sandbox_paths")
    if len(readback) != 3 or not isinstance(readback[0], str) or readback[1:] != [library_path, schematic_path]:
        raise ValueError("The native dummy draft or source library could not be identified")
    runner = _ssh_runner(client)
    source_path = _validate_remote_path(readback[0], "Dummy source library", allow_readonly=True)
    rc, resolved, _ = _run_remote(runner, shlex.join(
        ["/usr/bin/realpath", "-e", "--", source_path, private_project, library_path, schematic_path]), remaining())
    paths = resolved.splitlines()
    if rc or len(paths) != 4 or paths[1:] != [private_project, library_path, schematic_path]:
        raise ValueError("The dummy draft aliases another library or escapes the private project")
    source_dir, draft_dir = Path(paths[0]), Path(library_path)
    if draft_dir.is_relative_to(source_dir) or source_dir.is_relative_to(draft_dir):
        raise ValueError("The source and dummy draft library paths overlap")
    rc, count, _ = _run_remote(runner, shlex.join(
        ["/usr/bin/stat", "-Lc", "%h", "--", schematic_path]), remaining())
    if rc or count.strip() != "1":
        raise ValueError("The dummy draft schematic must be an independent OA file")
    patches = sd._validate_dummy_devices(plan["patches"])
    masters = sorted({patch["master"] for patch in patches})
    geometry = sd.parse_masters(_skill_record(client, sd.masters_skill(masters), remaining, directory, "dummy_masters"))
    return sd.sync_schematic_dummies_skill(plan, geometry)


def _dummy_unavailable(reason: str) -> dict:
    return {"status": "unavailable", "dummy_count": None, "layout_only_dummies": [], "reason": reason}


def _dummy_report(layout, schematic, cell: str) -> dict:
    try:
        texts = [value.decode("utf-8") if isinstance(value, bytes) else value for value in (layout, schematic)]
        return classify_lvs_dummies(*texts, top_cell=cell)
    except (TypeError, ValueError) as exc:
        return _dummy_unavailable(str(exc))


def _bounded_cdl(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(_CDL_LIMIT + 1)
    if len(data) > _CDL_LIMIT:
        raise ValueError("CDL readback exceeds the analysis bound")
    return data


def _remote_cdl(runner, path: str, remaining) -> str:
    ro_cases = "|".join(f"{shlex.quote(p)}|{shlex.quote(p)}/*" for p in configured_readonly_prefixes())
    cmd = (f'p=$(/usr/bin/realpath -e -- {shlex.quote(path)}) && '
           f'case "$p" in {ro_cases}|*/.cadence/*|*/license/*|*.lic) exit 1;; esac && '
           f'test -f "$p" && /usr/bin/head -c {_CDL_LIMIT + 1} -- "$p"')
    rc, text, _ = _run_remote(runner, cmd, min(20, remaining()))
    if rc != 0 or not text:
        raise ValueError("CDL readback is unavailable")
    if len(text.encode("utf-8")) > _CDL_LIMIT:
        raise ValueError("CDL readback exceeds the analysis bound")
    return text


def render_pv_summary(data: dict, *, summary: str | None = None) -> str:
    from .post_sim import markdown_table

    stages = data.get("stages", {})
    rows = []
    for name, stage in stages.items():
        report = stage["report"]
        verdict = ("pass" if report["passed"] else "fail") if stage["completed"] else "unavailable"
        detail = {
            "drc": lambda: ", ".join(report["errors"]) if report.get("errors") else (
                f"{report['total_rules_checked']} rule checks" if report.get("total_rules_checked") is not None else None),
            "lvs": lambda: report["status"],
            "pex": lambda: ", ".join(report["errors"]),
        }[name]()
        rows.append(("PEX report" if name == "pex" else name.upper(), verdict, stage["returncode"], detail))
    if not rows:
        return markdown_table(("State", "Details"), [("Unavailable", summary)])
    sections = [markdown_table(("Check", "Result", "Exit code", "Details"), rows)]
    if drc := data.get("drc_classification"):
        sections.append(markdown_table(("Scope", "Raw violations", "Hard violations", "Physical", "Density",
                                        "Block waivers", "Unclassified"),
                                       [(drc["verification_scope"], drc["raw_violation_count"], drc["hard_violation_count"],
                                         drc["physical_results"], drc["density_results"],
                                         drc["waived_block_finding_count"], drc["unclassified_violation_count"])]))
        findings = [(row["rule"], row["count"], "hard", None) for row in drc["hard_violations"]]
        findings += [(row["rule"], row["count"], "block waiver", row["rationale"]) for row in drc["waived_block_findings"]]
        if findings:
            sections.append(markdown_table(("DRC rule", "Count", "Disposition", "Rationale"), findings))
    if lvs := stages.get("lvs"):
        report = lvs["report"]
        sections.append(markdown_table(("LVS status", "ERC violations"), [(report["status"], report["erc_errors"])]))
        if report["mismatches"]:
            sections.append(markdown_table(("LVS finding",), [(line,) for line in report["mismatches"]]))
    if dummy := data.get("dummy_report"):
        dummies = dummy["layout_only_dummies"]
        sections.append(markdown_table(("Dummy readback", "Layout-only candidates"), [(dummy["status"], dummy["dummy_count"])]))
        if dummies:
            sections.append(markdown_table(("Layout-only instance", "Model", "Tie net", "Ready to map to sandbox"),
                                           [(row["instance"], row["model"], row["tie_net"], "yes" if row["syncable"] else "no")
                                            for row in dummies]))
    if data.get("pex_capability"):
        sections.append(_PV_PEX_GUIDANCE)
    return "\n\n".join(sections)


def parse_calibre_pex_report(text: str) -> dict[str, Any]:
    """Pure parser for Calibre xRC/PEX report or extraction log."""
    if not isinstance(text, str) or not text.strip():
        return {"parsed": False, "passed": False, "errors": ["empty PEX report"]}
    err_lines = [ln.strip() for ln in text.splitlines() if re.search(r"^\s*(?:ERROR|\*Error\*)", ln, re.I)]
    completed = bool(
        re.search(
            r"\b(?:PEX|xRC|EXTRACTION)[ \t]+(?:(?:SUCCESSFULLY|IS)[ \t]+)?(?:COMPLETED?|FINISHED)\b", text, re.I
        )
        or (
            re.search(r"(?im)^\s*LAYOUT\s+NAME\s*:", text)
            and re.search(r"(?im)^\s*CELL\s+NAME\s*:", text)
            and re.search(r"(?im)\bNetid\b.*\bNetname\b", text)
        )
    )
    return {
        "parsed": completed,
        "passed": completed and not err_lines,
        "errors": err_lines[:20],
    }


def build_calibre_run_files(
    *,
    mode: str,
    pdk: str,
    cell: str,
    gds_path: str,
    cdl_path: str | None = None,
    deck_path: str | None = None,
    block_mode: bool = True,
    extract_type: str = "rcc",
    pdk_config: dict | None = None,
) -> dict[str, Any]:
    """Build Calibre SVRF wrapper header, aux file staging specs, and metadata."""
    if mode not in PV_MODES:
        raise ValueError(f"Unsupported Calibre mode: {mode}")
    config = pdk_config if pdk_config is not None else get_pdk_config(pdk)
    profile = _profile_for_config(config=config, pdk=pdk)
    cfg = config["pv"][mode]
    deck = deck_path or cfg["deck"]
    aux_dir = posixpath.dirname(deck) if deck_path else cfg["aux_dir"]
    aux_sources = [posixpath.join(aux_dir, f) for f in cfg["aux_files"]] + list(cfg["extra_aux"])
    pex_engine = profile.calibre.get("pex_engine") if profile else None
    xrc_layout = profile.calibre.get("xrc_rule_layout", {}) if profile else {}
    if mode == "pex" and pex_engine == "starrc" and xrc_layout.get("kind") == "per_corner":
        corners = xrc_layout.get("corners", {})
        selected = corners.get("TYPICAL") or next(iter(corners.values()), {})
        aux_sources = [{"src": path, "dst": f"rules.{suffix}"} for suffix, path in sorted(selected.items())]
        deck = next(iter(selected.values()), deck)
        aux_dir = posixpath.dirname(deck)
    undefines = cfg["block_mode_undefines"] if block_mode else []
    defines = cfg["block_mode_defines"] if block_mode else []
    colon = cfg["virtual_connect_colon"]

    notes = []
    header_lines = [
        "// Auto-generated by edastack.virtuoso_vxl_pv",
        f'LAYOUT PATH "{gds_path}"',
        f'LAYOUT PRIMARY "{cell}"',
        "LAYOUT SYSTEM GDSII",
    ]
    if mode == "drc":
        header_lines.extend([
            'DRC RESULTS DATABASE "drc.db" ASCII',
            'DRC SUMMARY REPORT "drc.summary" REPLACE',
        ])
    elif mode == "lvs":
        if not cdl_path:
            raise ValueError("LVS run requires cdl_path")
        header_lines.extend([
            f'SOURCE PATH "{cdl_path}"',
            f'SOURCE PRIMARY "{cell}"',
            "SOURCE SYSTEM SPICE",
            'LVS REPORT "lvs.report"',
        ])
    else:
        if not cdl_path:
            raise ValueError("PEX run requires cdl_path")
        header_lines.extend([
            f'SOURCE PATH "{cdl_path}"',
            f'SOURCE PRIMARY "{cell}"',
            "SOURCE SYSTEM SPICE",
            'MASK SVDB DIRECTORY "svdb" XRC',
            'LVS REPORT "pex_lvs.report"',
            f'PEX NETLIST "{cell}.pex.netlist" SPECTRE 1 SOURCENAMES',
            'PEX REPORT "pex.report" SOURCENAMES',
            f"// extract_type={extract_type}",
        ])
    if colon is not None:
        header_lines.extend([f"VIRTUAL CONNECT COLON {colon}", "VIRTUAL CONNECT REPORT NO"])
    header_lines.extend(f"#UNDEFINE {macro}" for macro in undefines)
    header_lines.extend(f"#DEFINE {macro}" for macro in defines)
    if undefines:
        notes.append(f"{mode.upper()} block mode disabled {', '.join(undefines)}")
    if defines:
        notes.append(f"{mode.upper()} block mode enabled {', '.join(defines)}")
    required_aux = [] if deck_path else cfg.get("required_aux", [])
    if mode == "pex" and pex_engine == "starrc" and xrc_layout.get("kind") == "per_corner":
        required_aux = [f"rules.{suffix}" for suffix in sorted((xrc_layout.get("corners", {}).get("TYPICAL") or
                                                                  next(iter(xrc_layout.get("corners", {}).values()), {})))]

    return {
        "mode": mode,
        "config_sha256": config["config_sha256"],
        "deck_path": deck,
        "aux_sources": aux_sources,
        # A custom deck keeps the previous best-effort auxiliary staging.
        "required_aux": required_aux,
        "header_text": "\n".join(header_lines) + "\n",
        "virtual_connect_colon": colon,
        "block_mode": block_mode,
        "block_mode_undefines": undefines,
        "block_mode_defines": defines,
        "drc_input_fingerprints": (config.get("drc_waivers", {}).get("input_fingerprints")
                                   if mode == "drc" and deck == cfg["deck"] else None),
        "notes": notes,
        "pex_engine": pex_engine or "calibre_xrc",
        "xrc_rule_layout": xrc_layout,
        "deck_format": profile.calibre.get(f"{mode}_deck_format") if profile else ("TVF" if cfg.get("tvf") else "SVRF"),
        "tvf": bool(cfg.get("tvf")),
    }


def _ssh_runner(client):
    runner = getattr(client, "ssh_runner", None)
    if runner is None:
        tunnel = getattr(client, "tunnel", None) or getattr(client, "_tunnel", None)
        runner = getattr(tunnel, "ssh_runner", None)
        if runner is None and (
            tunnel is not None
            or getattr(client, "local", False)
            or getattr(client, "is_local", False)
        ):
            from .host_target import LocalHostTarget

            return LocalHostTarget().as_runner()
    if runner is None:
        raise RuntimeError("No SSH runner available on Virtuoso client for remote PV execution")
    return runner


def _run_remote(runner, cmd: str, timeout: float):
    res = runner.run_command(cmd, timeout=max(5, int(timeout)))
    rc = getattr(res, "returncode", 1)
    return (
        int(rc) if rc is not None else None,
        str(getattr(res, "stdout", "") or ""),
        str(getattr(res, "stderr", "") or ""),
    )


def launch_calibre_rve(runner, results_db: str, *, desktop: dict[str, Any] | None = None,
                       layout_server_port: int | None = None, title: str = "EDA AgentStack RVE",
                       directory: Path | None = None, timeout: float = 30,
                       run_mode: str = "drc") -> dict[str, Any]:
    """Launch the empirically verified native RVE command on the desktop.

    The SKILL ``mgc_calibre_start_rve`` path is intentionally not used.  It
    invokes Calibre's Qt MIME initialisation and can crash before a window is
    created.  This helper starts ``calibre -rve`` directly and records the
    desktop, process, window and layout-server observations in one receipt.
    """
    from .virtuoso.gui_attached import discover_active_desktop

    desktop = desktop or discover_active_desktop(runner=runner)
    if not desktop.get("available"):
        return {"status": "unavailable", "reason": "active desktop unavailable", "desktop": desktop}
    if not isinstance(results_db, str) or not results_db.startswith("/") or ".." in results_db.split("/"):
        raise ValueError("results_db must be an absolute remote path without traversal")
    if layout_server_port is not None and (type(layout_server_port) is not int or not 1 <= layout_server_port <= 65535):
        raise ValueError("layout_server_port must be a valid TCP port")
    if run_mode not in {"drc", "lvs"}:
        raise ValueError("run_mode must be drc or lvs")
    # Keep the GNOME/Xwayland session awake before mapping RVE.  The command is
    # intentionally best-effort because headless CI desktops may not expose
    # either D-Bus or xset, while the native RVE launch remains observable.
    anti_blank = (
        "dbus-send --session --dest=org.gnome.ScreenSaver "
        "--type=method_call /org/gnome/ScreenSaver org.gnome.ScreenSaver.SetActive boolean:false "
        ">/dev/null 2>&1 || true; xset s off >/dev/null 2>&1 || true; "
    )
    # 9189 is the native Virtuoso layout server convention.  Discover it on
    # the desktop without claiming a link when no listener is present.
    server_probe = ""
    if layout_server_port is None:
        server_probe = (
            "if (ss -ltn 2>/dev/null | grep -Eq '[.:]9189[[:space:]]'); then "
            "export MGC_CALIBRE_LAYOUT_SERVER=localhost:9189; printf 'layout_server=localhost:9189\\n'; "
            "fi; "
        )
    else:
        server_probe = f"export MGC_CALIBRE_LAYOUT_SERVER=localhost:{layout_server_port}; printf 'layout_server=localhost:{layout_server_port}\\n'; "
    command = (
        f"export DISPLAY={shlex.quote(str(desktop['display']))} "
        f"XAUTHORITY={shlex.quote(str(desktop['xauthority']))}"
        f" DBUS_SESSION_BUS_ADDRESS={shlex.quote(str(desktop.get('dbus_session_bus_address', '')))}; "
        + anti_blank + server_probe
        + f"nohup calibre -nowait -rve -{run_mode} {shlex.quote(results_db)} -win_title {shlex.quote(title)} "
        f"> /tmp/edastack-rve-{uuid.uuid4().hex[:10]}.log 2>&1 < /dev/null & printf 'rve_pid=%s\\n' \"$!\""
    )
    result = runner.run_command(command, timeout=max(5, int(timeout)))
    stdout = str(getattr(result, "stdout", "") or "")
    match = re.search(r"rve_pid=(\d+)", stdout)
    pid = int(match.group(1)) if match else None
    # Window lookup is best effort.  Poll briefly so Xwayland can finish
    # mapping the native RVE window before we seal the receipt.
    window = None
    try:
        xrc, xout, _ = _run_remote(
            runner,
            f"for _i in 1 2 3 4 5 6; do "
            f"out=$(DISPLAY={shlex.quote(str(desktop['display']))} XAUTHORITY={shlex.quote(str(desktop['xauthority']))} "
            "xwininfo -root -tree 2>/dev/null | grep -iE 'Calibre.*RVE|Calibre - RVE' | head -n 1); "
            "if [ -n \"$out\" ]; then printf '%s\\n' \"$out\"; break; fi; sleep 1; done",
            min(15, timeout),
        )
        if xrc == 0 and xout.strip():
            window = xout.strip().splitlines()[0].strip()
    except Exception:
        pass
    server_match = re.search(r"layout_server=(localhost:\d+)", stdout)
    discovered_server = f"localhost:{layout_server_port}" if layout_server_port else (
        server_match.group(1) if server_match else None)
    window_id = window.split()[0] if window else None
    receipt = {
        "status": "started" if pid else "unknown", "pid": pid, "rve_pid": pid,
        "window": window, "window_id": window_id,
        "results_db": results_db, "desktop": desktop,
        "layout_server": discovered_server,
        "command": command, "stdout": stdout, "stderr": str(getattr(result, "stderr", "") or ""),
        "run_mode": run_mode, "returncode": getattr(result, "returncode", None), "recipe": "direct_calibre_rve",
    }
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "rve_popup.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return receipt


launch_rve_popup = launch_calibre_rve
launch_native_rve = launch_calibre_rve


def _drc_input_proof(rows):
    try:
        before, after = [json.loads(row) for row in rows]
    except (OSError, TypeError, ValueError):
        return None
    return {"before": before, "after": after}


def _pv_admission_script():
    from .bootstrap_probe import _host_fingerprint

    return inspect.getsource(_host_fingerprint) + """
import hashlib
import json
from pathlib import Path
import sys

spec = json.loads(Path(sys.argv[1] if len(sys.argv) > 1 else "pv-admission.json").read_text())
actual = _host_fingerprint(*spec["arguments"], project_cds_lib=sys.argv[2] if len(sys.argv) > 2 else None)
if "error" in actual:
    sys.exit(1)
fingerprint = {key: actual[key] for key in ("inputs", "aliases", "symlinks", "machine_sha256", "resolved_pdk_roots")}
digest = hashlib.sha256(json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
sys.exit(0 if digest == spec["sha256"] else 1)
"""


def _upload_pv_admission(runner, admission, directory, workdir, project_cds_lib, remaining):
    files = {"pv-admission.py": _pv_admission_script(), "pv-admission.json": json.dumps(admission)}
    copies, checksums = [], []
    for name, content in files.items():
        path = directory / name
        data = content.encode()
        path.write_bytes(data)
        remote = posixpath.join(workdir, name)
        copies.append((path, remote))
        checksums.append(f"{hashlib.sha256(data).hexdigest()}  {remote}")
    result = runner.upload_batch(copies, timeout=min(30, remaining()))
    if result.returncode:
        raise OSError("Could not upload the Calibre site probe")
    argv = ["/usr/bin/python3", "-I", "-S", "-B", copies[0][1], copies[1][1]]
    if project_cds_lib:
        argv.append(project_cds_lib)
    verify = shlex.join(["printf", "%s\\n", *checksums]) + " | /usr/bin/sha256sum --check --status"
    return f"{{ {verify} && {shlex.join(argv)}; }}"


def _guarded_calibre_command(guard, deck, snapshot, sha256, command, *, proof_file=None):
    copy = shlex.join(["/bin/cp", "--", deck, snapshot])
    verify = ("printf '%s\\n' " + shlex.quote(f"{sha256}  {snapshot}")
              + " | /usr/bin/sha256sum --check --status")
    before, after = (shlex.join(["printf", "%s\\n", mark]) for mark in _PV_ADMISSION_MARKERS)
    if proof_file:
        before += f" > {shlex.quote(proof_file)}"
        after += f" >> {shlex.quote(proof_file)}"
    return (f"{{ {guard} && {copy} && {verify} && {before}; }} || exit {_PV_PREFLIGHT_REJECTED}; "
            f'({command}); rc=$?; {{ {guard} && {after}; }} || exit {_PV_POSTFLIGHT_REJECTED}; exit "$rc"')


_HEADLESS_DISALLOWED_CALIBRE_FLAGS = frozenset({"-rve", "-gui", "-rve_batch"})


def _sanitize_batch_calibre_args(args: list[str]) -> list[str]:
    """Ensure batch Calibre invocations never include GUI/RVE flags."""
    cleaned: list[str] = []
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        low = str(token).lower()
        if low in _HEADLESS_DISALLOWED_CALIBRE_FLAGS:
            continue
        if low == "-win_title":
            skip_next = True
            continue
        cleaned.append(str(token))
    return cleaned


def _stage_and_run_calibre_cmd(
    *,
    mode_dir: str,
    run_spec: dict[str, Any],
    turbo: int,
    cell: str,
    calibre: str = "calibre",
    timeout_seconds: float | None = None,
) -> str:
    """Shell command that stages aux files, filters deck macros/virtual-connect, and executes calibre."""
    mode = run_spec["mode"]
    run_file = posixpath.join(mode_dir, f"run.{mode}")
    outputs = {
        f"run.{mode}", f"calibre_{mode}.log", "drc.db", "drc.summary", "lvs.report", "pex.report", "svdb",
        f"{cell}.sp", f"{cell}.pex.netlist", *_DRC_FINGERPRINT_FILES,
    }
    aux_cmds = []
    for item in run_spec["aux_sources"]:
        src, dst = (item["src"], item["dst"]) if isinstance(item, dict) else (item, posixpath.basename(item))
        if dst in outputs:
            raise ValueError(f"Calibre {mode} auxiliary target {dst!r} collides with a job output")
        qsrc = shlex.quote(src)
        qdst = shlex.quote(posixpath.join(mode_dir, dst))
        missing = ""
        if dst in run_spec["required_aux"]:
            message = shlex.quote(f"Missing Calibre {mode} auxiliary input: {src}")
            missing = f" else printf '%s\\n' {message} >&2; exit 1;"
        aux_cmds.append(f"if [ -e {qsrc} ]; then ln -sfnT -- {qsrc} {qdst};{missing} fi")
    deck_q = shlex.quote(run_spec["deck_path"])
    run_q = shlex.quote(run_file)
    header_q = shlex.quote(run_spec["header_text"])

    # Filter native directives that conflict with the generated header.
    block_sed = ""
    for directive, macros in (("DEFINE", run_spec["block_mode_undefines"]), ("UNDEFINE", run_spec["block_mode_defines"])):
        if macros:
            block_sed += rf"; s/^([[:space:]]*#{directive}[[:space:]]+({'|'.join(macros)})\b)/\/\/ \1/"
    if run_spec["virtual_connect_colon"] is not None:
        block_sed += r"; s/^([[:space:]]*VIRTUAL[[:space:]]+CONNECT[[:space:]]+(COLON|REPORT)[[:space:]]+)/\/\/ \1/I"
    if mode == "lvs":
        filter_expr = (
            "sed -E "
            "'/^#![[:space:]]*tvf/d; "
            "s/^([[:space:]]*(LAYOUT[[:space:]]+(PATH|PRIMARY|SYSTEM)|SOURCE[[:space:]]+(PATH|PRIMARY|SYSTEM)|LVS[[:space:]]+REPORT)[[:space:]]+)/\\/\\/ \\1/I"
            + block_sed
            + "'"
        )
    elif mode == "pex":
        filter_expr = (
            "sed -E "
            "'/^#![[:space:]]*tvf/d; "
            "s/^([[:space:]]*(LAYOUT[[:space:]]+(PATH|PRIMARY|SYSTEM)|SOURCE[[:space:]]+(PATH|PRIMARY|SYSTEM)|LVS[[:space:]]+REPORT|MASK[[:space:]]+SVDB[[:space:]]+DIRECTORY|PEX[[:space:]]+(NETLIST|REPORT))[[:space:]]+)/\\/\\/ \\1/I"
            + block_sed
            + "'"
        )
    else:
        filter_expr = (
            "sed -E "
            "'s/^([[:space:]]*(LAYOUT[[:space:]]+(PATH|PRIMARY|SYSTEM)|DRC[[:space:]]+(RESULTS[[:space:]]+DATABASE|SUMMARY[[:space:]]+REPORT))[[:space:]]+)/\\/\\/ \\1/I"
            + block_sed
            + "'"
        )

    if mode == "pex":
        pex_phases = [
            ["-64", "-lvs", "-hier", "-spice", posixpath.join("svdb", cell + ".sp"), "-turbo", str(turbo), run_file],
            ["-64", "-xrc", "-pdb", "-rc", "-turbo", str(turbo), run_file],
            ["-64", "-xrc", "-fmt", "-all", run_file],
        ]
        phase_cmds = []
        for raw_args in pex_phases:
            argv = [
                "env", "-u", "DISPLAY", "-u", "WAYLAND_DISPLAY", "-u", "XAUTHORITY", "-u", "MGC_CALIBRE_LAYOUT_SERVER",
                calibre, *_sanitize_batch_calibre_args(raw_args),
            ]
            if timeout_seconds is not None:
                limit = max(10, int(timeout_seconds))
                argv = ["timeout", "--kill-after=5s", f"{limit}s", *argv]
            phase_cmds.append(shlex.join(argv))
        calibre_exec = "(mkdir -p svdb && " + " && ".join(phase_cmds) + ")"
    else:
        if mode == "drc":
            raw_calibre_args = ["-64", "-drc", "-hier", "-turbo", str(turbo), run_file]
        else:
            raw_calibre_args = ["-64", "-lvs", "-hier", "-spice", posixpath.join(mode_dir, cell + ".sp"), "-turbo", str(turbo), run_file]
        calibre_argv = [
            "env", "-u", "DISPLAY", "-u", "WAYLAND_DISPLAY", "-u", "XAUTHORITY", "-u", "MGC_CALIBRE_LAYOUT_SERVER",
            calibre, *_sanitize_batch_calibre_args(raw_calibre_args),
        ]
        if timeout_seconds is not None:
            limit = max(10, int(timeout_seconds))
            calibre_argv = ["timeout", "--kill-after=5s", f"{limit}s", *calibre_argv]
        calibre_exec = shlex.join(calibre_argv)

    missing_deck = shlex.quote(f"Missing Calibre {mode} deck: {run_spec['deck_path']}")
    write_run_cmd = (
        f"if [ ! -f {deck_q} ]; then printf '%s\\n' {missing_deck} >&2; exit 1; fi && "
        f"if head -n 1 {deck_q} | grep -q '^#![[:space:]]*tvf'; then "
        f"printf '#!tvf\\ntvf::VERBATIM {{\\n%s\\n}}\\n' {header_q} > {run_q}; "
        f"else printf '%s' {header_q} > {run_q}; fi && "
        f"{filter_expr} < {deck_q} >> {run_q}"
    )
    parts = [f"mkdir -p {shlex.quote(mode_dir)}", *aux_cmds]
    # GNU `timeout --kill-after=5s` runs Calibre in its own process group and terminates
    # the entire group on timeout/INT/TERM. Do NOT wrap in `(trap 'pkill -TERM -P $$' EXIT ...)`:
    # inside a POSIX subshell `(...)`, `$$` expands to the PARENT shell PID, causing the EXIT
    # trap to SIGTERM/SIGSEGV the subshell itself (rc=143 / rc=139) after Calibre exits 0.
    execute = f"cd {shlex.quote(mode_dir)} && {calibre_exec} > calibre_{mode}.log 2>&1"
    if expected := run_spec.get("drc_input_fingerprints"):
        fingerprint = shlex.join(["/usr/bin/python3", "-I", "-B", "-c", _DRC_FINGERPRINT_SCRIPT,
                                  run_spec["deck_path"], mode_dir, *sorted(expected["aux"])])
        before, after = [shlex.quote(posixpath.join(mode_dir, name)) for name in _DRC_FINGERPRINT_FILES]
        parts.append(f"({fingerprint} > {before} || true)")
        execute = f'{{ ({execute}); rc=$?; {fingerprint} > {after} || true; exit "$rc"; }}'
    parts.extend((write_run_cmd, execute))
    return " && ".join(parts)


def cdl_environment(lib, cell, view, directory, filename):
    return (
        'simStopList = \'("auCdl")\n'
        'simViewList = \'("auCdl" "schematic")\n'
        'globalGndSig = ""\n'
        'globalPowerSig = ""\n'
        'shrinkFACTOR = 0\n'
        'checkScale = "meter"\n'
        'diodeCheck = "none"\n'
        'capacitorCheck = "none"\n'
        'resistorCheck = "none"\n'
        'resistorModel = ""\n'
        'shortRES = 2000\n'
        "simNetlistHier = 't\n"
        "pinMAP = 'nil\n"
        "displayPININFO = 't\n"
        "checkLDD = 'nil\n"
        'incFILE = ""\n'
        'connects = ""\n'
        'setEQUIV = ""\n'
        f'simRunDir = "{directory}"\n'
        f'hnlNetlistFileName = "{filename}"\n'
        'simSimulator = "auCdl"\n'
        f'simViewName = "{view}"\n'
        f'simCellName = "{cell}"\n'
        f'simLibName = "{lib}"\n'
        'cdlSimViewList = \'("auCdl" "schematic")\n'
        'cdlSimStopList = \'("auCdl")\n'
    )


def _cdl_positional_fields(line: str) -> list[str]:
    assignment = _CDL_ASSIGNMENT.search(line)
    fields = (line[:assignment.start()] if assignment else line).split()
    if fields and fields[-1].casefold() == "params:":
        fields.pop()
    return fields


def _unresolved_aucdl_calls(source: str) -> dict[str, set[int]]:
    declared = set()
    called: dict[str, set[int]] = {}
    for line in logical_netlist_lines(source, cdl=True):
        fields = line.split()
        if fields[0].casefold() == ".subckt":
            if len(fields) < 2:
                raise ValueError("Missing auCdl subcircuit name")
            declared.add(fields[1].casefold())
        elif fields[0][0].casefold() == "x":
            positional = _cdl_positional_fields(line)
            if len(positional) >= 2:
                pins = positional[1:-1]
                if pins and pins[-1] == "/":
                    pins.pop()
                called.setdefault(positional[-1].casefold(), set()).add(len(pins))
    return {name: arities for name, arities in called.items() if name not in declared}


def _aucdl_declaration_stubs(calls: dict[str, set[int]], vendor: str) -> dict[str, str]:
    stubs = {}
    rows = iter(logical_netlist_lines(vendor, cdl=True))
    for header in rows:
        fields = _cdl_positional_fields(header)
        if len(fields) < 2 or fields[0].casefold() != ".subckt" or fields[1].casefold() not in calls:
            continue
        name = fields[1].casefold()
        end = next(rows, "")
        if end.casefold().split() not in ([".ends"], [".ends", name]) or name in stubs:
            raise ValueError(f"Native source addition for {name} is not one unambiguous device declaration")
        pins = len(fields) - 2
        if pins == 0 or calls[name] != {pins}:
            raise ValueError(f"Native source addition for {name} disagrees with auCdl call terminal counts")
        stubs[name] = f"{header}\n{end}\n"
    return stubs


def _complete_aucdl(source: str, vendor: str, *, calls: dict[str, set[int]] | None = None) -> tuple[str, list[str]]:
    """Add referenced vendor declarations with the same terminal count as every call."""
    if calls is None:
        calls = _unresolved_aucdl_calls(source)
    stubs = _aucdl_declaration_stubs(calls, vendor) if calls else {}
    if not stubs:
        return source, []
    additions = "\n" + "\n".join(stubs[name] for name in sorted(stubs))
    if end := re.search(r"(?im)^[ \t]*\.end(?:[ \t]+(?:[;$]|//)[^\r\n]*)?[ \t]*\r?$", source):
        source = source[:end.start()] + additions + source[end.start():]
    else:
        source = source.rstrip() + "\n" + additions
    return source, sorted(stubs)


def _extract_aucdl_supplement(cdl: Path, vendor: Path) -> dict:
    with cdl.open("rb") as stream:
        source = stream.read(_STAGE_CDL_LIMIT + 1)
    if len(source) > _STAGE_CDL_LIMIT:
        raise ValueError("auCdl stage export exceeds the input byte budget")
    calls = _unresolved_aucdl_calls(source.decode("ascii"))
    if not calls:
        return {"declarations": "", "sha256": None}
    if not vendor.is_file():
        raise ValueError(f"Native source.added is unavailable for auCdl masters {', '.join(sorted(calls))}")
    with vendor.open("rb") as stream:
        declarations = stream.read(_SOURCE_ADDED_LIMIT + 1)
    if len(declarations) > _SOURCE_ADDED_LIMIT:
        raise ValueError("Native source.added exceeds the input byte budget")
    stubs = _aucdl_declaration_stubs(calls, declarations.decode("latin-1"))
    if missing := sorted(calls.keys() - stubs.keys()):
        raise ValueError(f"Native source.added has no declaration for auCdl masters {', '.join(missing)}")
    return {"declarations": "\n".join(stubs[name] for name in sorted(stubs)),
            "sha256": hashlib.sha256(declarations).hexdigest()}


def _aucdl_supplement_program() -> str:
    from . import spectre_guard

    patterns = {"_CDL_ASSIGNMENT": _CDL_ASSIGNMENT}
    patterns.update({name: getattr(spectre_guard, name)
                     for name in ("_COMMENTS", "_CDL_COMMENT", "_SPICE_COMMENT", "_LANGUAGE")})
    definitions = "\n".join(f"{name} = re.compile({pattern.pattern!r}, {pattern.flags})"
                            for name, pattern in patterns.items())
    helpers = (logical_netlist_lines, _cdl_positional_fields, _unresolved_aucdl_calls,
               _aucdl_declaration_stubs, _extract_aucdl_supplement)
    return "\n\n".join((
        "from __future__ import annotations\n"
        "import hashlib, json, re, sys\n"
        "from io import StringIO\nfrom pathlib import Path",
        f"_STAGE_CDL_LIMIT = {_STAGE_CDL_LIMIT}\n_SOURCE_ADDED_LIMIT = {_SOURCE_ADDED_LIMIT}",
        definitions,
        *(inspect.getsource(helper) for helper in helpers),
        "try:\n"
        "    result = _extract_aucdl_supplement(Path(sys.argv[1]), Path(sys.argv[2]))\n"
        "except (OSError, ValueError) as exc:\n"
        "    result = {'error': str(exc)}\n"
        f"Path({_AUCDL_SUPPLEMENT!r}).write_text(json.dumps(result), encoding='utf-8')\n",
    ))


def array_unit_cdl(text, cell, devices):
    """Generate explicit parallel entries from the source design for decks that trace LT/WT exactly.

    The native deck may disable LVS SPICE REPLICATE DEVICES. Keep all other source
    statements verbatim and reject a model, pin order, parameter or instance-name conflict.
    """
    from .schematic_draw import si

    needed = {"x" + d["name"].casefold(): d for d in devices}
    if len(needed) != len(devices):
        raise ValueError("Duplicate MIM devices in source CDL plan")
    used = {row["instance"].casefold() for row in _cdl_instances(text, cell)}
    lines = text.splitlines(keepends=True)
    active, seen, result, index = False, set(), [], 0
    while index < len(lines):
        raw = lines[index]
        index += 1
        words = raw.split()
        key = words[0].lower() if words else ""
        if key == ".subckt":
            active = words[1].casefold() == cell.casefold()
        elif key == ".ends":
            active = False
        if not active or key not in needed:
            result.append(raw)
            continue
        while index < len(lines) and lines[index].lstrip().startswith("+"):
            raw = raw.rstrip() + " " + lines[index].lstrip()[1:]
            index += 1
        device = needed[key]
        terms = {k.lower(): v for k, v in device["nets"].items()}
        pins = [next((terms[k] for k in ks if k in terms), None)
                for ks in (("plus", "+", "p", "pos"), ("minus", "-", "n", "neg"))]
        fields = raw.split()
        assignments = _CDL_ASSIGNMENT.findall(raw)
        params = {k.lower(): v for k,v in assignments}
        orig = device["params"]
        source_dims = [si(orig.get(k, orig.get(alias))) for k,alias in (("lt","l"),("wt","w"))]
        if (key in seen or len(fields)<4 or fields[1:3] != pins or fields[3].lower() != "mimcap_sin"
                or len(params) != len(assignments) or params.get("mimflag") != str(orig.get("mimflag", "3"))
                or si(params.get("m", "1")) != float(orig.get("m", 1))
                or any(not math.isclose(si(params.get(k)) or 0, target or -1, rel_tol=1e-9)
                       for k,target in zip(("lt","wt"), source_dims))
                or re.sub(_CDL_ASSIGNMENT, "", raw).split() != fields[:4]):
            raise ValueError("Native MIM CDL differs in model, pins, unit dimensions or multiplicity")
        array = analog.cap_array(device, device.get("array"))
        if not array:
            raise ValueError("CDL source is ineligible for a native MIM array")
        for unit in range(4):
            name = fields[0] if unit == 0 else f"{fields[0]}__ary{unit+1}"
            if unit and name.casefold() in used:
                raise ValueError("Generated MIM array name collides with an existing CDL instance")
            used.add(name.casefold())
            values = {**params, "lt": f'{array["unit_lt_um"]:.12g}u', "wt": f'{array["unit_wt_um"]:.12g}u', "m":"1"}
            result.append(" ".join([name, *fields[1:4], *(f"{k}={v}" for k,v in values.items())]) + "\n")
        seen.add(key)
    if seen != needed.keys():
        raise ValueError("Missing MIM array in native CDL")
    return "".join(result)


def _pv_array_source_skill(request):
    """Bind source-driven CDL expansion to the same saved schematic and layout as native streamout."""
    _, sch, layout = _vxl_cells(request)
    external_gds = "t" if request.get("gds_path") else "nil"
    profile = _profile_for_config(pdk=request.get("pdk"))
    mim_masters = " ".join(q(master.rsplit("/", 1)[-1]) for master in _profile_mim_masters(profile))
    mim_predicate = (f'i~>libName=={q(profile.oa_library)} && member(i~>cellName list({mim_masters}))'
                     if profile and mim_masters else "nil")
    return _INSTANCE_SKILL + _CRAFT_READ_SKILL + f"""
      list("ok" getWorkingDir() let((cv src arrays file)
        unwindProtect(progn(
          file=ddGetObj({layout} "layout.oa")
          cv=when(file dbOpenCellViewByType({layout} "maskLayout" "r"))
          unless((cv && !cv~>modifiedButNotSaved) || (!file && {external_gds})
            error("A saved layout is required for MIM readback"))
          foreach(i when(cv cv~>instances)
            when({mim_predicate} && esVxlFirstProp(i list("edastackTargetFarads"))
              unless(esCraftNum(i "aryX")==2 && esCraftNum(i "aryY")==2 && esCraftNum(i "m")==1
                     && length(esCraftPlates(i))==4
                error("Previously prepared native MIM array has changed"))
              arrays=cons(list(i~>name esCraftNum(i "lt") esCraftNum(i "wt") esCraftParam(i "mimflag")) arrays)))
          if(arrays then
            src=dbOpenCellViewByType({sch} nil "r")
            unless(src && !src~>modifiedButNotSaved error("A saved MIM source is required"))
            list("array_source" arrays esCraftGraph(src) ddGetObj({sch} "sch.oa")~>readPath
                 ddGetObj({layout} "layout.oa")~>readPath)
          else list("array_source")))
        progn(when(src dbClose(src)) when(cv dbClose(cv))))))
    """


def _standalone_mim_source(client, record, remaining, *, pdk=None):
    if record == ["array_source"]:
        return [], {}
    if len(record) != 5 or record[0] != "array_source":
        raise ValueError("Missing native MIM source readback")
    _, arrays, graph, *paths = record
    profile = _profile_for_config(pdk=pdk)
    mim_masters = _profile_mim_masters(profile)
    source = {d["name"]: d for d in _graph_devices(graph)
              if "/".join(d["master"].casefold().split("/")[:2]) in mim_masters}
    devices = []
    for name, length, width, flag in arrays:
        device = source.pop(name, None)
        if not device or flag != device["params"].get("mimflag"):
            raise ValueError("Saved MIM array has no matching schematic model")
        spec = {"device": name, "unit_lt_um": 1e6 * float(length), "unit_wt_um": 1e6 * float(width)}
        array = analog.cap_array(device, spec)
        if not all(math.isclose(spec[key], array[key], rel_tol=0, abs_tol=1e-9) for key in ("unit_lt_um", "unit_wt_um")):
            raise ValueError("Saved MIM unit dimensions differ from the manufacturing grid")
        devices.append({**device, "nets": device["terminals"], "array": spec})
    revisions = {path: _layout_revision(client, path, remaining) for path in paths}
    if len(revisions) != 2 or not all(revisions.values()):
        raise ValueError("Incomplete native MIM source or revision")
    return devices, revisions


def publish_stage_schematic(ctx, args, directory, proof):
    from .eda import RemoteJob, run_with_native_limits
    from .native_contracts import artifact_ref, canonical_hash, emit_stage_receipt, publish_json
    from .pex_dspf import _logical_dspf

    lib, cell = args["lib"], args["cell"]
    configs = (get_pdk_config(name) for name in load_pdk_profiles())
    config = next((entry for entry in configs if entry["oa_tech_lib"] == proof["technology"]), None)
    if config is None:
        raise ValueError("Schematic stage has no registered PDK for the saved OA technology")
    if not all(_CELL_NAME.fullmatch(name) for name in (lib, cell)):
        raise ValueError("Schematic stage export requires a canonical library and cell name")
    oa = _validate_remote_path(proof["path"], "saved schematic path", allow_readonly=True)
    mapping = posixpath.join(_validate_remote_path(proof["workdir"], "native working directory",
                                                   allow_readonly=True), "cds.lib")
    job = RemoteJob(ctx, "aucdl-stage")
    cdl_name = cell + ".cdl"
    sources = {"si.env": cdl_environment(lib, cell, "schematic", posixpath.join(job.remote, "run"), cdl_name)}
    identity = shlex.quote(proof["sha256"] + "  " + oa)
    check = f"printf '%s\\n' {identity} | /usr/bin/sha256sum --check --status"
    script = (f"{check} && ln -s -- {shlex.quote(mapping)} cds.lib && "
              f"si -batch -command netlist > si.log 2>&1 && {check}")
    collect = [f"run/{cdl_name}", "run/si.log"]
    lvs = config["pv"]["lvs"]
    augment = "source.added" in lvs["aux_files"]
    if augment:
        source_additions = posixpath.join(lvs["aux_dir"], "source.added")
        sources["aucdl-supplement.py"] = _aucdl_supplement_program()
        script += " && " + shlex.join(["/usr/bin/python3", "-I", "-B", "aucdl-supplement.py", cdl_name, source_additions])
        collect.append(f"run/{_AUCDL_SUPPLEMENT}")
    state = run_with_native_limits(job, sources, ["/bin/bash", "-c", script], timeout=120, collect=tuple(collect),
                                   cadence_mps=True)
    if not state.get("termination_verified"):
        raise RuntimeError("Original auCdl export requires reconciliation")
    if (state.get("state") != "completed" or state.get("returncode") != 0
            or not state.get("termination_verified") or state.get("collection_error")):
        raise ValueError("Native auCdl export did not verify the saved schematic revision")
    cdl = job.local / "evidence/run" / cdl_name
    if cdl.stat().st_size > _STAGE_CDL_LIMIT:
        raise ValueError("auCdl stage export exceeds the input byte budget")
    extra_cdl_evidence = []
    if augment:
        raw = cdl.read_text()
        if calls := _unresolved_aucdl_calls(raw):
            supplement_path = cdl.with_name(_AUCDL_SUPPLEMENT)
            if not supplement_path.is_file():
                raise ValueError(f"Native auCdl supplement is unavailable for {', '.join(sorted(calls))}")
            supplemental = json.loads(supplement_path.read_text())
            if not isinstance(supplemental, dict):
                raise ValueError("Invalid native auCdl supplement receipt")
            if failure := supplemental.get("error"):
                raise ValueError(failure)
            declarations, digest = supplemental.get("declarations"), supplemental.get("sha256")
            if not isinstance(declarations, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid native auCdl supplement receipt")
            merged, names = _complete_aucdl(raw, declarations, calls=calls)
            if missing := sorted(calls.keys() - names):
                raise ValueError(f"Native auCdl supplement is missing declarations for {', '.join(missing)}")
            merged_bytes = merged.encode("ascii")
            if len(merged_bytes) > _STAGE_CDL_LIMIT:
                raise ValueError("Completed auCdl exceeds the input byte budget")
            extra_cdl_evidence.append(artifact_ref(ctx, cdl, "raw_aucdl"))
            extra_cdl_evidence.append(publish_json(ctx, "cdl-device-declarations.json", "cdl_device_declarations", {
                "subcircuits": names, "source": source_additions,
                "sha256": digest,
            }))
            cdl = directory / cdl_name
            cdl.write_bytes(merged_bytes)
    with cdl.open("rb") as stream:
        definitions = [row.split() for row, _, _ in _logical_dspf(stream, max_items=1_000_000)
                       if row.upper().startswith(".SUBCKT ")]
    primary = [row for row in definitions if row[1].casefold() == cell.casefold()]
    pins = [pin["name"] for pin in args["pins"]]
    if (len(primary) != 1 or primary[0][1] != cell
            or sorted(primary[0][2:]) != sorted(pins)
            or len({pin.casefold() for pin in pins}) != len(pins)):
        raise ValueError("auCdl source interface does not match the saved schematic")
    design = {"lib": lib, "cell": cell, "view": "schematic", "pdk": config["pdk_id"],
              "stack": config["default_metal_stack"], "revision_sha256": proof["sha256"],
              "interface_sha256": canonical_hash(primary[0][2:])}
    units = directory / "schematic-mim-units.json"
    if units.is_file():
        original_cdl = cdl
        expanded = array_unit_cdl(cdl.read_text(), cell, json.loads(units.read_bytes()))
        cdl = directory / (cell + "-mim-units.cdl")
        cdl.write_text(expanded, encoding="ascii")
        extra_cdl_evidence.extend((artifact_ref(ctx, original_cdl, "pre_array_cdl"),
                                   artifact_ref(ctx, units, "schematic_mim_units")))
    geometry = directory / "saved-geometry.json"
    if geometry.is_file():
        extra_cdl_evidence.append(artifact_ref(ctx, geometry, "saved_schematic_geometry"))
    outputs = {
        "schematic_rev": publish_json(ctx, "schematic-revision.json", "schematic_rev", design),
        "pin_contract": publish_json(ctx, "schematic-pins.json", "pin_contract", {
            "design": design, "cdl_primary": cell, "ordered_pins": primary[0][2:], "aliases": {}, "ground": "0",
        }),
        "cdl": artifact_ref(ctx, cdl, "cdl"),
    }
    native_proof = artifact_ref(ctx, directory / "schematic-oa.json", "schematic_readback")
    evidence = [native_proof, outputs["cdl"], *extra_cdl_evidence]
    release = directory / "schematic-instance-release.json"
    if release.is_file():
        evidence.append(artifact_ref(ctx, release, "managed_instance_release"))
    return emit_stage_receipt("schematic", args, "completed", [ctx.job_id], evidence, outputs)


def perform_stage_pv(args, request, ctx):
    """Run DRC or LVS on the exact files the stage composer admitted."""
    from .contracts import Observation
    from .eda import RemoteJob, run_with_native_limits
    from .native_contracts import COMMON_DEFS, artifact_ref, canonical_hash, emit_stage_receipt, publish_json
    from .native_contracts import read_artifact, read_json_artifact
    from .onboarding import calibre_admission
    from .pex_dspf import clean_lvs_report

    stage = request["action"]
    refs = ctx.stage_inputs
    config = get_pdk_config(request["pdk"], request["pdk_config_dir"])
    layout_doc = read_json_artifact(ctx, refs["layout_rev"])
    layout = layout_doc.get("layout", layout_doc.get("design", layout_doc))
    rev_fields = COMMON_DEFS["DesignRev"]["required"]
    layout = {key: layout[key] for key in rev_fields}
    if "gds" in layout_doc and layout_doc["gds"] != refs["gds"]:
        return Observation(execution_status="not_run", summary="GDS differs from the frozen layout export",
                           evidence_level="administrative")
    stack = layout["stack"]
    if (stack != config["default_metal_stack"] or config["pv"]["availability"][stack][stage] != "available"
            or config["config_sha256"] != request["config_sha256"]):
        return Observation(execution_status="not_run", summary="The frozen PV stack is unavailable",
                           evidence_level="administrative")
    deck = config["pv"][stage]["deck"]
    if request.get("deck_path", deck) != deck:
        return Observation(execution_status="not_run", summary="The stage requires the registered PV deck",
                           evidence_level="administrative")
    try:
        admission = calibre_admission(config, stage, request["pdk_config_dir"], settings=ctx.settings)
    except ValueError as exc:
        return Observation(execution_status="not_run", summary="Calibre site admission rejected",
                           evidence_level="administrative", data={"reason": str(exc)})
    sources = {"inputs/layout.gds": read_artifact(ctx, refs["gds"], limit=72 * 1024 * 1024)}
    cdl_path = None
    if stage == "lvs":
        cdl_path = "inputs/source.cdl"
        sources[cdl_path] = read_artifact(ctx, refs["cdl"], limit=24 * 1024 * 1024)
    spec = build_calibre_run_files(mode=stage, pdk=request["pdk"], cell=request["cell"],
                                   gds_path="inputs/layout.gds", cdl_path=cdl_path,
                                   block_mode=request["block_mode"], pdk_config=config)
    connectivity = canonical_hash({key: spec[key] for key in ("virtual_connect_colon", "block_mode",
                                                              "block_mode_defines", "block_mode_undefines")})
    spec["deck_path"] = "./deck.input"
    command = _stage_and_run_calibre_cmd(mode_dir=".", run_spec=spec, turbo=request["turbo"], cell=request["cell"],
                                         calibre=config["dspf"]["calibre"])
    record_deck = "sha256sum -- deck.input > deck.sha256"
    if admission:
        sources.update({"pv-admission.py": _pv_admission_script(), "pv-admission.json": json.dumps(admission)})
        command = _guarded_calibre_command(
            "/usr/bin/python3 -I -S -B pv-admission.py", deck, "deck.input", admission["deck_sha256"],
            record_deck + " && " + command, proof_file=_PV_ADMISSION_PROOF)
    else:
        command = f"cp -- {shlex.quote(deck)} deck.input && {record_deck} && {command}"
    report_name = "drc.summary" if stage == "drc" else "lvs.report"
    evidence = (report_name, "deck.sha256", f"calibre_{stage}.log", "calibre_erc.sum")
    if admission:
        evidence += (_PV_ADMISSION_PROOF,)
    if stage == "drc" and spec["drc_input_fingerprints"]:
        evidence += _DRC_FINGERPRINT_FILES
    if stage == "lvs":
        evidence += (request["cell"] + ".sp",)
    job = RemoteJob(ctx, f"calibre-{stage}")
    state = run_with_native_limits(job, sources, ["/bin/bash", "-c", command],
                                   timeout=min(180, request["timeout_seconds"]),
                                   collect=tuple("run/" + name for name in evidence))
    if not state.get("termination_verified") or state.get("collection_error"):
        return job.observation(f"Calibre {stage.upper()} lacks verified terminal evidence")

    root = job.local / "evidence/run"
    rc = state.get("returncode")
    if admission:
        if state.get("state") not in ("completed", "failed"):
            return job.observation(f"Calibre {stage.upper()} did not reach completion", evidence_level="administrative")
        try:
            with (root / _PV_ADMISSION_PROOF).open() as proof_file:
                marks = tuple(proof_file.read(128).splitlines())
        except (OSError, ValueError):
            marks = ()
        if not marks and rc == _PV_PREFLIGHT_REJECTED:
            return Observation(execution_status="not_run", summary="Calibre site inputs changed before execution",
                               evidence_level="administrative", data={"reason": "input_drift"})
        if marks != _PV_ADMISSION_MARKERS:
            return job.observation("Calibre site input verification failed", data={"reason": "input_drift"})
        try:
            if (root / "deck.sha256").read_text().split()[0] != admission["deck_sha256"]:
                raise ValueError("Deck digest mismatch")
        except (OSError, ValueError, IndexError):
            return job.observation("Calibre staged deck does not match its admission", data={"reason": "input_drift"})
    report_path = root / report_name
    if not report_path.is_file():
        return job.observation(f"Calibre {stage.upper()} did not produce a report")
    raw = report_path.read_text(errors="replace")
    receipt = {"gds": refs["gds"], "layout": layout}
    detail = {}
    mim_lvs_binding = None
    if stage == "drc":
        parsed = parse_calibre_drc_summary(raw)
        completed = parsed["parsed"] and (rc == 0 or (rc == 1 and parsed["total_results"] > 0))
        scope = "block" if request["block_mode"] else "chip"
        try:
            proof = _drc_input_proof((root / name).read_text() for name in _DRC_FINGERPRINT_FILES)
        except OSError:
            proof = None
        classification = _classify_pv_drc(parsed, scope, config, deck, proof)
        parsed = _scoped_drc_report(parsed, classification, completed)
        clean = parsed["passed"]
        detail.update(verification_scope=scope, drc_scope=scope, raw_violation_count=classification["raw_violation_count"],
                      drc_classification=classification, drc_input_fingerprints=proof)
        metrics = {"drc_violations": parsed["total_results"], "drc_rules_checked": parsed["total_rules_checked"],
                   "drc_physical_results": parsed["physical_results"], "drc_density_results": parsed["density_results"],
                   "drc_raw_violations": parsed["raw_violation_count"]}
        receipt.update(verdict="clean" if clean else "violations", passed=clean, **detail)
    else:
        parsed = parse_calibre_lvs_report(raw)
        parsed["overall_correct"] = clean_lvs_report(raw)
        erc = root / "calibre_erc.sum"
        if erc.is_file():
            counts = re.findall(r"(?im)^TOTAL ERC RuleCheck Results Generated:[ \t]*(\d+)\b",
                                erc.read_text(errors="replace"))
            parsed["erc_errors"] = int(counts[0]) if len(counts) == 1 else None
        completed = rc == 0 and parsed["parsed"] and parsed["status"] != "NOT_EXTRACTED"
        clean = completed and parsed["overall_correct"] and parsed["erc_errors"] == 0
        parsed["passed"] = clean
        metrics = {"lvs_status": parsed["status"], "lvs_erc_errors": parsed["erc_errors"]}
        mim_inventory = _mim_cdl_inventory(sources[cdl_path].decode("ascii", errors="replace"), request["cell"])
        detail["mim_lvs_binding"] = {
            **mim_inventory,
            "deck_sha256": (root / "deck.sha256").read_text().split()[0],
        }
        profile = _profile_for_config(config=config, pdk=request["pdk"])
        if _profile_has_mim(profile) and mim_inventory["count"] and not mim_inventory["four_unit_arrays"]:
            clean = False
            detail["mim_lvs_binding"]["validation_error"] = "Native MIM LVS source is not bound to four explicit aryX=2, aryY=2 units"
        if completed:
            try:
                extracted = _bounded_cdl(root / (request["cell"] + ".sp"))
                detail["dummy_report"] = _dummy_report(extracted, sources[cdl_path], request["cell"])
            except (OSError, ValueError) as exc:
                detail["dummy_report"] = _dummy_unavailable(str(exc))
        else:
            detail["dummy_report"] = _dummy_unavailable("Calibre LVS did not complete")
        schematic_doc = read_json_artifact(ctx, refs["schematic_rev"])
        schematic = schematic_doc.get("design", schematic_doc)
        receipt.update(verdict="correct", design={key: schematic[key] for key in rev_fields}, cdl=refs["cdl"],
                       layout_primary=request["cell"], source_primary=request["cell"],
                       deck_sha256=(root / "deck.sha256").read_text().split()[0], connectivity_sha256=connectivity,
                       mim_lvs_binding=detail["mim_lvs_binding"])
    report = artifact_ref(ctx, report_path, f"calibre_{stage}_report")
    data = {"stages": {stage: {"completed": completed, "returncode": rc, "report": parsed}}, **detail}
    data["summary_markdown"] = render_pv_summary(data)
    if clean or (stage == "drc" and completed):
        role = f"{stage}_receipt"
        output = publish_json(ctx, role + ".json", role, {**receipt, "report": report})
        data["native_receipt"] = emit_stage_receipt(stage, args, "completed", [ctx.job_id], [report], {role: output})
    verdict = "passed" if clean else "partial" if completed and stage == "lvs" and parsed["erc_errors"] is None else "failed"
    return Observation(execution_status="succeeded" if completed else "failed",
                       verification_status=verdict if completed else "not_evaluated", metrics=metrics, data=data,
                       evidence_level="native" if completed else "administrative",
                       summary=f"Calibre {stage.upper()} frozen-input check {verdict}")


def perform_rve_open(runner, request: dict[str, Any], directory: Path, remaining) -> dict[str, Any]:
    """Open an existing remote Calibre DRC/LVS results DB directly in native RVE."""
    results_db = request["results_db"]
    run_mode = "lvs" if request.get("action") == "lvs" else "drc"
    lib, cell, view = request["lib"], request["cell"], request.get("view", "layout")
    provenance = {"pdk": request["pdk"], "results_db": results_db, "run_mode": run_mode}
    rc, _, err = _run_remote(runner, f"test -f {shlex.quote(results_db)}", min(15, remaining()))
    if rc != 0:
        return {
            "execution_status": "failed",
            "verification_status": "not_evaluated",
            "summary": f"Calibre RVE results_db not found on remote host: {results_db}",
            "errors": [err.strip() or f"Missing results_db: {results_db}"],
            "data": provenance,
        }
    rve_receipt = launch_calibre_rve(
        runner, results_db, layout_server_port=request.get("layout_server_port"),
        title=request.get("rve_title", f"EDA AgentStack RVE - {lib}/{cell}"),
        directory=directory, timeout=min(30, remaining()), run_mode=run_mode,
    )
    metrics: dict[str, Any] = {}
    stages: dict[str, Any] = {}
    mode_dir = posixpath.dirname(results_db)
    summary_name = "drc.summary" if run_mode == "drc" else "lvs.report"
    summary_path = posixpath.join(mode_dir, summary_name)
    s_rc, s_text, _ = _run_remote(runner, f"cat {shlex.quote(summary_path)} 2>/dev/null", min(15, remaining()))
    if s_rc == 0 and s_text.strip():
        if run_mode == "drc":
            parsed = parse_calibre_drc_summary(s_text)
            metrics.update(drc_violations=parsed.get("total_results"),
                           drc_rules_checked=parsed.get("total_rules_checked"))
        else:
            parsed = parse_calibre_lvs_report(s_text)
            metrics.update(lvs_status=parsed.get("status"), lvs_erc_errors=parsed.get("erc_errors"))
        stages[run_mode] = {"completed": bool(parsed.get("parsed")), "returncode": 0,
                            "mode_dir": mode_dir, "report_path": summary_path, "report": parsed}
    started = rve_receipt.get("status") == "started" and bool(rve_receipt.get("rve_pid"))
    return {
        "execution_status": "succeeded" if started else "failed",
        "verification_status": "not_evaluated",
        "metrics": metrics,
        "errors": [] if started else [str(rve_receipt.get("reason") or "Calibre RVE failed to start")],
        "artifacts": [{"path": str(directory / "rve_popup.json"), "kind": "calibre_rve_handoff"}],
        "summary": (f"Opened native Calibre RVE ({run_mode.upper()}) for {lib}/{cell}/{view} "
                    f"on {results_db} (pid={rve_receipt.get('rve_pid')}, window={rve_receipt.get('window_id')})"
                    if started else f"Failed to open Calibre RVE for {results_db}"),
        "data": {**provenance, "rve_handoff": rve_receipt, "stages": stages},
    }


def perform_pv(client, request: dict[str, Any], directory, remaining) -> dict[str, Any]:
    if request.get("open_rve") and request.get("results_db"):
        return perform_rve_open(_ssh_runner(client), request, directory, remaining)
    result = _perform_pv(client, request, directory, remaining)
    data = result.setdefault("data", {})
    if request["action"] in {"pex", "all"}:
        data["pex_capability"] = {"report_only": True, "signoff_dspf_tool": "eda_pex_dspf"}
        result["summary"] += f" {_PV_PEX_GUIDANCE}"
    data["summary_markdown"] = render_pv_summary(data, summary=result["summary"])
    return result


def _perform_pv(client, request: dict[str, Any], directory, remaining) -> dict[str, Any]:
    from .onboarding import calibre_admission

    config = get_pdk_config(request["pdk"], request.get("pdk_config_dir"))
    stack = config["default_metal_stack"]
    action = request["action"]
    modes = PV_MODES if action == "all" else (action,)
    scope = "block" if request["block_mode"] else "chip"
    provenance = {"pdk": request["pdk"], "metal_stack": stack, "config_sha256": config["config_sha256"],
                  "verification_scope": scope}
    expected_hash = request.get("config_sha256")
    if expected_hash is not None and expected_hash != config["config_sha256"]:
        return {
            "execution_status": "not_run",
            "verification_status": "not_evaluated",
            "summary": "PDK configuration changed after PV validation. Validate the request again.",
            "data": {**provenance, "requested_config_sha256": expected_hash},
        }
    try:
        admission = calibre_admission(config, action, request.get("pdk_config_dir"), worker_dir=directory)
        if admission:
            if request.get("_site_pv_admission_sha256") != config_digest(admission):
                raise ValueError("input_drift")
            if request.get("deck_path", config["pv"][action]["deck"]) != config["pv"][action]["deck"]:
                raise ValueError("An onboarded site requires the admitted PV deck")
    except ValueError as exc:
        return {"execution_status": "not_run", "verification_status": "not_evaluated", "summary": str(exc),
                "data": {**provenance, "reason": str(exc)}}
    availability = config["pv"]["availability"][stack]
    unavailable = [f"{mode}={availability[mode]}" for mode in modes if availability[mode] != "available"]
    if unavailable:
        return {
            "execution_status": "not_run",
            "verification_status": "not_evaluated",
            "summary": f"PV unavailable for {request['pdk']} stack {stack} ({', '.join(unavailable)})",
            "data": provenance,
        }

    remote_root = _validate_remote_path(
        request.get("remote_root") or DEFAULT_REMOTE_ROOT, "PV remote_root",
    )
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:6]
    lib, cell, view, sch_view = request["lib"], request["cell"], request["view"], request["sch_view"]
    workdir = f"{remote_root.rstrip('/')}/pv/{lib}__{cell}__{ts}"
    provenance["workdir"] = workdir
    runner = _ssh_runner(client)
    if admission:
        identity = shlex.join(["/usr/bin/python3", "-I", "-S", "-B", "-c", _PV_MACHINE_CHECK,
                               admission["machine_sha256"]])
        try:
            rc, _, _ = _run_remote(runner, identity, min(20, remaining()))
        except (OSError, TimeoutError, subprocess.TimeoutExpired):
            rc = None
        if rc != 0:
            return {"execution_status": "not_run", "verification_status": "not_evaluated",
                    "summary": "Calibre site preflight could not verify the execution host",
                    "data": {**provenance, "reason": "input_drift" if rc == 1 else "site_probe_unavailable"}}

    # 1. Check remote free memory >= 3072 MB before touching anything.
    rc, mem_out, mem_err = _run_remote(runner, "free -m", min(30, remaining()))
    if rc != 0:
        return {
            "execution_status": "failed",
            "verification_status": "not_evaluated",
            "summary": f"PV preflight `free -m` failed (rc={rc}): {mem_err.strip()}",
            "data": {**provenance, "stderr": mem_err},
        }
    avail_mb = parse_free_m(mem_out)
    if avail_mb < MIN_PV_AVAIL_MB:
        return {
            "execution_status": "not_run",
            "verification_status": "not_evaluated",
            "summary": (
                f"PV refused: remote available memory {avail_mb} MB < {MIN_PV_AVAIL_MB} MB required; "
                "no export or Calibre job launched."
            ),
            "data": {**provenance, "available_mb": avail_mb, "required_mb": MIN_PV_AVAIL_MB},
        }

    # Resolve Virtuoso working directory (where cds.lib lives) for strmout / si.
    gds_path = request.get("gds_path")
    cdl_path = request.get("cdl_path")
    export_cdl = any(m in ("lvs", "pex") for m in modes) and not cdl_path
    cds_workdir = "."
    array_devices, array_inputs = [], {}
    profile = _profile_for_config(config=config, pdk=request["pdk"])
    needs_source = (_profile_has_mim(profile) and any(mode in {"lvs", "pex"} for mode in modes)
                    and not request.get("cdl_path"))
    query = _pv_array_source_skill({**request, "layout_view": view}) if needs_source else 'list("ok" getWorkingDir())'
    try:
        wd_rec = _skill_record(client, query, remaining, directory, "pv_workdir")
    except (OSError, ValueError, _SkillRecordError):
        if needs_source:
            raise
        wd_rec = []
    if len(wd_rec) >= 2 and wd_rec[0] == "ok" and isinstance(wd_rec[1], str) and wd_rec[1]:
        cds_workdir = wd_rec[1]
        if len(wd_rec) == 3 and needs_source:
            array_devices, array_inputs = _standalone_mim_source(client, wd_rec[2], remaining, pdk=request["pdk"])
            if array_devices and request.get("gds_path"):
                return {
                    "execution_status": "not_run",
                    "verification_status": "not_evaluated",
                    "summary": "Supply the matching parallel-unit cdl_path with external GDS for this MIM array.",
                    "data": {**provenance, "gds_path": request["gds_path"]},
                }

    project_cds_lib = None
    if admission and (not gds_path or export_cdl):
        try:
            cds_workdir = _validate_remote_path(cds_workdir, "Virtuoso project directory", allow_readonly=True)
            if any(char in cds_workdir for char in '"\\'):
                raise ValueError("Invalid project library path")
            project_cds_lib = posixpath.join(cds_workdir, "cds.lib")
        except ValueError:
            return {"execution_status": "not_run", "verification_status": "not_evaluated",
                    "summary": "Could not identify the project library used for native export",
                    "data": {**provenance, "reason": "input_drift"}}

    create = f"umask 077; mkdir -p {shlex.quote(workdir)}" if admission else f"mkdir -p {shlex.quote(workdir)}"
    rc, mk_out, mk_err = _run_remote(runner, create, min(20, remaining()))
    if rc != 0:
        return {
            "execution_status": "failed",
            "verification_status": "not_evaluated",
            "summary": f"Failed to create remote PV workdir {workdir}: {mk_err}",
            "data": provenance,
        }
    if admission:
        try:
            guard = _upload_pv_admission(runner, admission, directory, workdir, project_cds_lib, remaining)
            rc, _, _ = _run_remote(runner, guard, min(90, remaining()))
        except (OSError, TimeoutError, subprocess.TimeoutExpired, AttributeError):
            rc = None
        if rc != 0:
            return {"execution_status": "not_run", "verification_status": "not_evaluated",
                    "summary": "Calibre site preflight could not verify the admitted inputs or project library",
                    "data": {**provenance, "reason": "input_drift" if rc == 1 else "site_probe_unavailable"}}

    # Stage locally-supplied GDS/CDL artifacts onto the remote PV workdir when running over SSH.
    # Skip redundant staging when executing locally on the same host.
    upload_batch = getattr(runner, "upload_batch", None)
    if callable(upload_batch) and not getattr(runner, "is_local", False):
        staged_copies: list[tuple[Path, str]] = []
        remote_gds = None
        remote_cdl = None
        if gds_path and Path(gds_path).is_file():
            remote_gds = posixpath.join(workdir, f"{cell}.gds")
            staged_copies.append((Path(gds_path), remote_gds))
        if cdl_path and Path(cdl_path).is_file():
            remote_cdl = posixpath.join(workdir, f"{cell}.cdl")
            staged_copies.append((Path(cdl_path), remote_cdl))
        if staged_copies:
            up_res = upload_batch(staged_copies, timeout=min(60, remaining()))
            if up_res.returncode != 0:
                return {
                    "execution_status": "failed",
                    "verification_status": "not_evaluated",
                    "summary": f"Failed to upload local PV inputs to {workdir}",
                    "data": provenance,
                }
            if remote_gds:
                gds_path = remote_gds
            if remote_cdl:
                cdl_path = remote_cdl

    # 2. Export GDS (strmout) unless caller supplied gds_path.
    if not gds_path:
        gds_path = posixpath.join(workdir, f"{cell}.gds")
        strm_log = posixpath.join(workdir, "strmout.log")
        lmap = shlex.quote(_pv_view(config)["layermap"])
        strm_cmd = (
            f"cd {shlex.quote(cds_workdir)} && "
            f"if [ -f {lmap} ]; then set -- -layerMap {lmap}; else set --; fi && "
            f"strmout -library {shlex.quote(lib)} -topCell {shlex.quote(cell)} -view {shlex.quote(view)} "
            f'-strmFile {shlex.quote(gds_path)} -logFile {shlex.quote(strm_log)} "$@"'
        )
        rc, _, strm_err = _run_remote(runner, strm_cmd, min(120, remaining()))
        if rc != 0:
            return {
                "execution_status": "failed",
                "verification_status": "not_evaluated",
                "summary": f"GDS strmout failed for {lib}/{cell}/{view} (rc={rc}): {strm_err.strip()}",
                "data": {**provenance, "gds_path": gds_path, "stderr": strm_err},
            }

    # 3. Export CDL (si -batch auCdl) if LVS or PEX is requested and cdl_path wasn't supplied.
    if export_cdl:
        cdl_dir = posixpath.join(workdir, "cdl")
        cdl_path = posixpath.join(cdl_dir, f"{cell}.cdl")
        si_env = cdl_environment(lib, cell, sch_view, cdl_dir, f"{cell}.cdl")
        bind_cds = (
            f"if [ -f {shlex.quote(posixpath.join(cds_workdir, 'cds.lib'))} ]; then "
            f"ln -sfn {shlex.quote(posixpath.join(cds_workdir, 'cds.lib'))} {shlex.quote(posixpath.join(cdl_dir, 'cds.lib'))}; fi"
        )
        if project_cds_lib:
            declaration = shlex.join(["printf", "%s\\n", f'INCLUDE "{project_cds_lib}"'])
            bind_cds = f"{declaration} > {shlex.quote(posixpath.join(cdl_dir, 'cds.lib'))}"
        si_cmd = (
            f"mkdir -p {shlex.quote(cdl_dir)} && {bind_cds} && "
            f"printf '%s' {shlex.quote(si_env)} > {shlex.quote(posixpath.join(cdl_dir, 'si.env'))} && "
            f"cd {shlex.quote(cdl_dir)} && si -batch -command netlist > si.log 2>&1"
        )
        rc, _, si_err = _run_remote(runner, si_cmd, min(120, remaining()))
        if rc != 0:
            return {
                "execution_status": "failed",
                "verification_status": "not_evaluated",
                "summary": f"CDL si -batch auCdl export failed for {lib}/{cell}/{sch_view} (rc={rc}): {si_err.strip()}",
                "data": {**provenance, "gds_path": gds_path, "cdl_path": cdl_path, "stderr": si_err},
            }

        if array_devices:
            source = _remote_cdl(runner, cdl_path, remaining)
            expanded = array_unit_cdl(source, cell, array_devices)
            raw_hash = hashlib.sha256(source.encode()).hexdigest()
            derived_hash = hashlib.sha256(expanded.encode()).hexdigest()
            if (any(_layout_revision(client, path, remaining) != digest for path, digest in array_inputs.items())
                    or _layout_revision(client, cdl_path, remaining) != raw_hash):
                raise ValueError("Native MIM inputs changed during GDS or CDL export")
            derived = posixpath.join(cdl_dir, cell+"-mim-units.cdl")
            if (runner.upload_text(expanded, derived, timeout=remaining()).returncode
                    or _layout_revision(client, derived, remaining) != derived_hash):
                raise ValueError("Cannot verify explicit MIM parallel-unit CDL")
            provenance["mim_cdl"] = {"source_path": cdl_path, "source_sha256": raw_hash, "path": derived,
                                     "sha256": derived_hash, "oa_inputs": array_inputs}
            cdl_path = derived

    # 4. Run requested Calibre stages and parse reports.
    stages: dict[str, Any] = {}
    notes: list[str] = []
    completed_count = 0
    verification_failed = False
    execution_unknown = False
    metrics: dict[str, Any] = {}
    errors: list[str] = []
    artifacts: list[dict[str, Any]] = []

    detail = {}
    mim_lvs_binding = None
    for mode in modes:
        mode_dir = posixpath.join(workdir, mode)
        run_spec = build_calibre_run_files(
            mode=mode,
            pdk=request["pdk"],
            cell=cell,
            gds_path=gds_path,
            cdl_path=cdl_path,
            deck_path=request.get("deck_path") if not admission and len(modes) == 1 else None,
            block_mode=request["block_mode"],
            extract_type=request["extract_type"],
            pdk_config=config,
        )
        notes.extend(run_spec["notes"])
        timeout = min(180, remaining())
        batch_timeout = max(10, int(timeout) - 5)
        if admission:
            snapshot = posixpath.join(mode_dir, "deck.input")
            native = _stage_and_run_calibre_cmd(
                mode_dir=mode_dir, run_spec={**run_spec, "deck_path": snapshot},
                turbo=request["turbo"], cell=cell, calibre=config["dspf"]["calibre"],
                timeout_seconds=batch_timeout)
            cmd = (f"mkdir -p {shlex.quote(mode_dir)} && "
                   + _guarded_calibre_command(guard, run_spec["deck_path"], snapshot,
                                              admission["deck_sha256"], native))
        else:
            cmd = _stage_and_run_calibre_cmd(
                mode_dir=mode_dir, run_spec=run_spec, turbo=request["turbo"], cell=cell,
                timeout_seconds=batch_timeout)
        try:
            rc, cal_out, cal_err = _run_remote(runner, cmd, timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            rc, cal_out, cal_err = None, "", str(exc)
        if admission and rc not in (None, 255):
            marks = tuple(line for line in cal_out.splitlines() if line in _PV_ADMISSION_MARKERS)
            if marks != _PV_ADMISSION_MARKERS:
                return {"execution_status": "failed" if marks else "not_run", "verification_status": "not_evaluated",
                        "summary": "Calibre site input verification failed",
                        "data": {**provenance, "reason": "input_drift"}}
        execution_unknown = rc is None or rc == 255
        report_file = {"drc": "drc.summary", "lvs": "lvs.report", "pex": "pex.report"}[mode]
        report_path = posixpath.join(mode_dir, report_file)
        report_source = report_path
        r_text = ""
        try:
            # Retain the log if Calibre did not emit a standalone report.
            for report_source in (report_path, posixpath.join(mode_dir, f"calibre_{mode}.log")):
                cat_rc, stdout, cat_err = _run_remote(runner, f"cat {shlex.quote(report_source)}", min(20, remaining()))
                if cat_rc is None or cat_rc == 255:
                    execution_unknown = True
                    errors.append(f"Calibre {mode.upper()} report collection (return code {cat_rc}): {cat_err.strip()}")
                    break
                if cat_rc == 0 and stdout.strip():
                    r_text = stdout
                    break
        except (OSError, subprocess.TimeoutExpired) as exc:
            execution_unknown = True
            errors.append(f"Calibre {mode.upper()} report collection: {exc}")
        if r_text.strip():
            local_report = directory / posixpath.basename(report_source)
            local_report.write_text(r_text, encoding="utf-8")
            artifacts.append({"path": str(local_report), "kind": f"calibre_{mode}_report"})

        if mode == "drc":
            parsed = parse_calibre_drc_summary(r_text)
            proof = None
            findings = parsed["rules_with_violations"]
            if (run_spec["drc_input_fingerprints"] and findings and parsed["rule_details_complete"]
                    and sum(row["count"] for row in findings) == parsed["total_results"]):
                command = shlex.join(["/bin/cat", "--", *(posixpath.join(mode_dir, name)
                                                          for name in _DRC_FINGERPRINT_FILES)])
                try:
                    proof_rc, proof_text, _ = _run_remote(runner, command, min(20, remaining()))
                    if proof_rc == 0:
                        proof = _drc_input_proof(proof_text.splitlines())
                except (OSError, subprocess.TimeoutExpired):
                    pass
            classification = _classify_pv_drc(parsed, scope, config, run_spec["deck_path"], proof)
            detail.update(drc_scope=scope, drc_classification=classification, raw_violation_count=classification["raw_violation_count"],
                          drc_input_fingerprints=proof)
        elif mode == "lvs":
            parsed = parse_calibre_lvs_report(r_text)
            metrics.update(lvs_status=parsed["status"], lvs_erc_errors=parsed["erc_errors"])
            if array_devices and cdl_path:
                try:
                    source_cdl = _remote_cdl(runner, cdl_path, remaining())
                    mim_inventory = _mim_cdl_inventory(source_cdl, cell)
                    deck_sha = None
                    sha_rc, sha_text, _ = _run_remote(
                        runner, f"cat {shlex.quote(posixpath.join(mode_dir, 'deck.sha256'))}", min(20, remaining())
                    )
                    if sha_rc == 0:
                        match = re.search(r"\b([0-9a-fA-F]{64})\b", sha_text)
                        deck_sha = match.group(1).lower() if match else None
                    expected_count = 4 * len(array_devices)
                    mim_lvs_binding = {**mim_inventory, "expected_count": expected_count, "deck_sha256": deck_sha}
                    if (mim_inventory["count"] != expected_count
                            or not mim_inventory["four_unit_arrays"] or not deck_sha):
                        verification_failed = True
                        errors.append("Calibre LVS: native MIM array/deck binding is incomplete")
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    verification_failed = True
                    errors.append(f"Calibre LVS: native MIM binding readback failed: {exc}")
        else:
            parsed = parse_calibre_pex_report(r_text)
            metrics["pex_errors"] = len(parsed["errors"]) if parsed["parsed"] else None

        normal_rc = rc == 0 or (rc == 1 and mode == "drc" and parsed["parsed"] and parsed["total_results"] > 0)
        abnormal_exit = not execution_unknown and not normal_rc
        if execution_unknown or abnormal_exit:
            # Keep the report for diagnostics when normal completion was not confirmed.
            parsed["passed"] = False
        completed = (not execution_unknown and not abnormal_exit and parsed["parsed"]
                     and parsed.get("status") != "NOT_EXTRACTED")
        if mode == "drc":
            parsed = _scoped_drc_report(parsed, classification, completed)
            metrics.update(drc_violations=parsed["total_results"], drc_rules_checked=parsed["total_rules_checked"],
                           drc_physical_results=parsed["physical_results"], drc_density_results=parsed["density_results"],
                           drc_raw_violations=parsed["raw_violation_count"])
        stages[mode] = {
            "config_sha256": run_spec["config_sha256"],
            "returncode": rc,
            "mode_dir": mode_dir,
            "report_path": report_path,
            "report_source": report_source,
            "deck_path": run_spec["deck_path"],
            "aux_sources": run_spec["aux_sources"],
            "virtual_connect_colon": run_spec["virtual_connect_colon"],
            "report": parsed,
            "completed": completed,
            **({"mim_lvs_binding": mim_lvs_binding} if mode == "lvs" and mim_lvs_binding else {}),
        }
        label = f"Calibre {mode.upper()}"
        if cal_err.strip():
            errors.append(f"{label}: {cal_err.strip()}")
        if completed:
            completed_count += 1
            if not parsed["passed"]:
                verification_failed = True
                if mode == "drc":
                    if parsed["total_results"] or not parsed.get("errors"):
                        errors.append(f"{label}: {parsed['total_results']} violations")
                elif mode == "lvs":
                    errors.append(f"{label}: {parsed['status']}")
        else:
            errors.append(f"{label}: no completed check report (return code {rc})")
        errors.extend(f"{label}: {error}" for error in parsed.get("errors", []))
        if execution_unknown:
            break

    if "lvs" in stages:
        if stages["lvs"]["completed"] and not execution_unknown:
            try:
                layout_cdl = posixpath.join(stages["lvs"]["mode_dir"], cell + ".sp")
                detail["dummy_report"] = _dummy_report(_remote_cdl(runner, layout_cdl, remaining),
                                                       _remote_cdl(runner, cdl_path, remaining), cell)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                detail["dummy_report"] = _dummy_unavailable(str(exc))
        else:
            detail["dummy_report"] = _dummy_unavailable("Calibre LVS readback was not confirmed")

    # Launch native Calibre RVE ONLY when explicitly requested via open_rve=True.
    # Headless batch DRC/LVS/PEX runs must never spawn background GUI/RVE processes.
    rve_receipt = None
    drc_stage = stages.get("drc")
    lvs_stage = stages.get("lvs")
    drc_report = drc_stage.get("report", {}) if drc_stage else {}
    rve_stage = drc_stage or (lvs_stage if request.get("open_rve") else None)
    rve_mode = "drc" if drc_stage else "lvs"
    if rve_stage and request.get("open_rve") is True:
        try:
            rve_db = posixpath.join(rve_stage["mode_dir"], f"{rve_mode}.db")
            rve_receipt = launch_calibre_rve(
                runner, rve_db, layout_server_port=request.get("layout_server_port"),
                title=request.get("rve_title", "EDA AgentStack RVE"), directory=directory,
                timeout=min(30, remaining()), run_mode=rve_mode,
            )
            detail["rve_handoff"] = rve_receipt
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            detail["rve_handoff"] = {"status": "failed", "reason": str(exc), "recipe": "direct_calibre_rve"}
    elif drc_stage and drc_stage.get("completed") and drc_report.get("total_results", 0):
        rve_db = posixpath.join(drc_stage["mode_dir"], "drc.db")
        detail["rve_handoff"] = {
            "status": "skipped",
            "reason": "headless_batch_mode",
            "results_db": rve_db,
        }
    all_completed = completed_count == len(modes)
    execution_status = "succeeded" if all_completed else "unknown" if execution_unknown else "failed"
    verification_status = ("failed" if verification_failed else "passed" if all_completed else
                           "partial" if completed_count else "not_evaluated")

    stage_parts = []
    for mode, st in stages.items():
        rep = st["report"]
        if not st["completed"]:
            stage_parts.append(f"{mode.upper()}=unavailable")
        elif mode == "drc":
            stage_parts.append(f"DRC={'PASS' if rep['passed'] else 'FAIL'}"
                               f"(raw={rep['raw_violation_count']}, hard={rep['total_results']})")
        elif mode == "lvs":
            stage_parts.append(f"LVS={rep.get('status')}")
        else:
            stage_parts.append(f"PEX report={'PASS' if rep.get('passed') else 'FAIL'}")

    return {
        "execution_status": execution_status,
        "verification_status": verification_status,
        "metrics": metrics,
        "errors": errors,
        "artifacts": artifacts,
        "summary": (
            f"PV ({request['pdk']} {action}) on {lib}/{cell}/{view} [turbo={request['turbo']}, "
            f"avail_mem={avail_mb}MB]: " + ", ".join(stage_parts)
            + (f" ({'; '.join(notes)})" if notes else "")
        ),
        "data": {
            **provenance,
            **detail,
            "gds_path": gds_path,
            "cdl_path": cdl_path,
            "available_mb": avail_mb,
            "turbo": request["turbo"],
            "block_mode": request["block_mode"],
            "notes": notes,
            "stages": stages,
            **({"mim_lvs_binding": mim_lvs_binding} if mim_lvs_binding else {}),
            **({"rve_handoff": rve_receipt} if rve_receipt else {}),
        },
    }


def build_tool_specs() -> list[tuple]:
    """Tool metadata tuples consumed by virtuoso_adapter.build_tools()."""
    return [
        (
            "virtuoso_write_file",
            "Safely write or append a text file on the Virtuoso host through the CIW. Refuses '..' path traversal "
            "and read-only system/PDK paths (configured readonly_prefixes).",
            "write_file",
            "write",
            {
                "filePath": {"type": "string", "minLength": 2, "maxLength": 1024},
                "content": {"type": "string", "maxLength": 256000},
                "append": {"type": "boolean", "default": False},
                "createParents": {"type": "boolean", "default": True},
            },
            ["filePath", "content"],
        ),
        (
            "virtuoso_execute_shortcut",
            "Substitute {param} placeholders safely into a SKILL shortcut template, block interactive/*Hi* dialog "
            "functions, and execute in the Virtuoso CIW.",
            "shortcut",
            "write",
            {
                "template": {"type": "string", "minLength": 1, "maxLength": 20000},
                "command": {"type": "string", "minLength": 1, "maxLength": 20000},
                "params": {"type": "object"},
                "expected_virtuoso_pid": {"type": "integer", "minimum": 1},
            },
            [],
        ),
        (
            "virtuoso_schematic_patch",
            "Incrementally patch instance CDF parameters (w, wf, fingers, l, etc.) on an existing schematic view, "
            "trigger CDF callbacks, run schCheck + dbSave, and read back saved parameter values.",
            "schematic_patch",
            "write",
            {
                "lib": {"type": "string", "minLength": 1},
                "cell": {"type": "string", "minLength": 1},
                "view": {"type": "string", "default": "schematic"},
                "updates": {
                    "type": ["array", "object"],
                    "description": "List of {name, params} or mapping {instanceName: {param: value}}",
                },
            },
            ["lib", "cell", "updates"],
        ),
        (
            "virtuoso_vxl",
            "Generate a bound placement, place and read back grid-aligned PDK pins, or check saved binding. "
            "Action route uses a bounded lower-metal maze with standard via drops to upper-metal terminals, "
            "then checks geometric connectivity on the saved OA revision. Action export_gds runs headless strmout. "
            "Close the target layout before editing. "
            "A partial route lists unresolved nets. Physical signoff uses virtuoso_pv.",
            "vxl",
            "write",
            {
                "action": {"enum": list(VXL_ACTIONS)},
                "lib": {"type": "string", "minLength": 1},
                "cell": {"type": "string", "minLength": 1},
                "layout_view": {"type": "string", "default": "layout"},
                "sch_view": {"type": "string", "default": "schematic"},
                "source_view": {"type": "string", "default": "layout_pulsic"},
                "expected_endpoint": {"type": "string", "pattern": "^[0-9a-f]{64}$",
                                      "description": "promote_pulsic: endpoint SHA-256 from the Animate save receipt"},
                "source_revision": {"type": "string", "pattern": "^[0-9a-f]{64}$",
                                    "description": "promote_pulsic: saved source OA revision SHA-256 from the Animate save receipt"},
                "replace": {"type": "boolean", "default": False},
                "pdk": {"type": "string", "description": "Optional registered PDK assertion for the layout technology."},
                "channel_spacing_um": {"type": "number", "minimum": 0, "maximum": 50,
                                       "description": "Generation spacing between devices and rows. Defaults to 1.5 µm."},
                "nets": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 160},
                         "uniqueItems": True, "minItems": 1, "maxItems": 128,
                         "description": "Exact schematic net names for route. Omit to route all multi-terminal nets."},
                "pin_layer": {"type": "string", "description": "Defaults to the first registered routing pin layer."},
                "pin_size": {"type": "number", "exclusiveMinimum": 0, "maximum": 50, "default": 0.2},
                "pins": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name", "x", "y"],
                        "properties": {
                            "name": {"type": "string"},
                            "layer": {"type": "string"},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "width": {"type": "number", "exclusiveMinimum": 0},
                            "height": {"type": "number", "exclusiveMinimum": 0},
                            "direction": {"enum": ["input", "output", "inputOutput"]},
                        },
                    },
                },
            },
            ["action", "lib", "cell"],
        ),
        (
            "virtuoso_pv",
            "Run automated GDS (strmout) + CDL (si -batch auCdl) export and Calibre DRC/LVS/PEX for a registered PDK "
            "under <remote_root>/pv/<lib>__<cell>__<timestamp>/. Checks free -m >= 3072 MB, caps turbo <= 2, stages "
            "deck aux files, and supports block_mode and deck-specific virtual connect settings. " + _PV_PEX_GUIDANCE,
            "pv",
            "write",
            {
                "action": {"enum": list(PV_ACTIONS)},
                "pdk": {"type": "string", "minLength": 1, "pattern": "^[a-z][a-z0-9_-]*$"},
                "lib": {"type": "string", "minLength": 1},
                "cell": {"type": "string", "minLength": 1},
                "view": {"type": "string", "default": "layout"},
                "sch_view": {"type": "string", "default": "schematic"},
                "turbo": {"type": "integer", "minimum": 1, "maximum": MAX_PV_TURBO, "default": 2},
                "block_mode": {"type": "boolean", "default": True},
                "extract_type": {"enum": ["rcc", "rc", "c"], "default": "rcc"},
                "open_rve": {"type": "boolean", "default": False,
                              "description": "After completed DRC/LVS results, launch direct calibre -rve on the native desktop."},
                "results_db": {"type": "string",
                               "description": "Optional existing remote Calibre DRC/LVS results DB (.db) to open directly in native Calibre RVE when open_rve is true."},
                "rve_title": {"type": "string", "maxLength": 120},
                "layout_server_port": {"type": "integer", "minimum": 1, "maximum": 65535,
                                        "description": "Optional active Virtuoso layout server port, e.g. 9189."},
                "deck_path": {"type": "string"},
                "gds_path": {"type": "string"},
                "cdl_path": {"type": "string"},
            },
            ["action", "pdk", "lib", "cell"],
        ),
    ]


def perform_checked_cdf_patch(client, plan: dict, directory: Path, deadline: float) -> dict:
    """Bind the private saved schematic bytes and verify CDF after a separate OA reopen."""
    from . import schematic_draw as sd
    from .virtuoso_adapter import _write

    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError("CDF writeback deadline expired")
        return value

    def fingerprint():
        target = plan["target"]
        names = " ".join(q(target[key]) for key in ("lib", "cell", "view"))
        skill = (f'let((f cv) f=ddGetObj({names} "sch.oa") '
                 f'cv=dbFindOpenCellViewByName({names}) list(when(f f~>readPath) when(cv cv~>modifiedButNotSaved)))')
        path, dirty = _skill_record(client, skill, remaining, directory, f"oa_snapshot_{time.monotonic_ns()}")
        if dirty or not isinstance(path, str) or not path.startswith("/") or "\n" in path:
            raise ValueError("Saved schematic bytes cannot be identified")
        rc, resolved, _ = _run_remote(_ssh_runner(client), shlex.join(["/usr/bin/realpath", "-e", "--", path]), remaining())
        private = Path(plan["private_project"])
        if rc or not Path(resolved.strip()).is_relative_to(private):
            raise ValueError("Draft schematic path escapes the admitted private OA root")
        rc, output, _ = _run_remote(_ssh_runner(client), shlex.join(["/usr/bin/sha256sum", "--", resolved.strip()]), remaining())
        checksum = output.split(maxsplit=1)[0] if output else ""
        if rc or not re.fullmatch(r"[0-9a-f]{64}", checksum):
            raise ValueError("Saved schematic bytes could not be hashed")
        return checksum

    before = fingerprint()
    if before != plan["expected_dut_sha256"]:
        return {"state": "discarded", "reason": "draft_revision_drift"}
    skill = sd.checked_cdf_patch_skill(plan)
    (directory / "checked-cdf.il").write_text(skill)
    try:
        saved = _skill_record(client, skill, remaining, directory, "checked_cdf_patch")
        readback = _skill_record(client, sd.checked_cdf_readback_skill(plan), remaining, directory, "checked_cdf_reopen")
        after = fingerprint()
    except _SkillRecordError as exc:
        return {"state": "unknown" if exc.execution_status == "unknown" else "discarded",
                "reason": str(exc), "before_sha256": before}
    try:
        values = {instance: dict(values) for instance, values in readback[1]}
        expected = {group["instance"]: group["expected"] for group in plan["updates"]}

        def equal(a, b):
            if a == b:
                return True
            left, right = sd.si(a), sd.si(b)
            return left is not None and right is not None and math.isclose(left, right, rel_tol=1e-9)

        valid = (saved[:2] == ["saved", "0"] and readback[0] == "readback"
                 and expected.keys() == values.keys()
                 and all(fields.keys() == values[instance].keys()
                         and all(equal(value, values[instance][key]) for key, value in fields.items())
                         for instance, fields in expected.items()))
    except (ValueError, TypeError, IndexError):
        valid = False
    receipt = {"state": "saved" if valid else "discarded", "before_sha256": before, "after_sha256": after,
               "check_errors": 0 if saved[:2] == ["saved", "0"] else None, "readback": readback}
    _write(directory / "checked-cdf-receipt.json", receipt)
    return receipt
