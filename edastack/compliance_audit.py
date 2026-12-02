"""Audit tracked release inputs and test a vendor-stripped source snapshot."""
from __future__ import annotations

import ast
import hashlib
from io import StringIO
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory


PROJECT_ROOT = Path(__file__).resolve().parents[1]
_RES_CADENCE = "resources/" + "cadence/"
_VENDOR_PREFIXES = (
    "skills/cadence/",
    "rules/vendor-",
    _RES_CADENCE,
    "reference/cadence-",
    "exam" + "ples/",
    "edastack/seed_families/",
    "tests/data/",
    "tests/test_m2_",
    "tests/test_redteam_",
    "tests/test_wave6_",
    "tests/test_wave7_",
    "tests/test_seeds_",
    "tests/test_p1c_",
    "tests/test_p4_",
    "tests/test_ref",
    "tests/test_opamp_",
    "tests/test_v10_",
    "tests/test_v121_",
    "tests/test_v13_",
    "tests/test_v14_",
    "tests/test_v15",
)
_VENDOR_RECORDS = frozenset({
    "skills/PROVENANCE.txt", "docs/API_CATALOG.md", "docs/VM_INVENTORY.md", "docs/VENDOR_RESIDUAL.md",
    "docs/PROVENANCE_AUDIT.md", "docs/CADENCE_ASSET_ORGANIZATION.md", "docs/CADENCE_IMPORT.md",
    "docs/CADENCE_REPAIR_AUDIT.md", "docs/CADENCE_REPAIR_ROUND2.md", "docs/PARITY.md", "docs/ACCEPTANCE_V2.md",
    "docs/benchmark_v15_3model_results.md", "docs/PI_VS_DSH.md", "docs/DSH_ANALOG_TRAJECTORY_AUDIT.md",
    "docs/knowledge_gateway.md",
    # Internal development design notes pruned from the lightweight public release.
    "docs/harness.md", "docs/ROADMAP.md", "docs/VALIDATION.md", "docs/INTERFACES.md",
    "docs/runtime_modules.md", "docs/knowledge_modules.md", "docs/plugin_modules.md",
    "docs/eda_adapters.md", "docs/virtuoso_adapter.md",
    # Vendor/obsolete reference snapshots and root packaging artifacts not needed for OSS pip/MCP install.
    "reference/README.md",
    "reference/chipstack-observed-mcp.json", "reference/virastack_proxy-observed-mcp.json",
    "reference/harness-source-audit.json", "reference/validation-v2.json",
    "reference/four_track_contracts.json", "reference/runtime-tools.json",
    "findings.md", "progress.md", "task_plan.md",
    "Dockerfile", "compose.yaml", ".dockerignore", "requirements.lock", "requirements-rag.txt",
    # Concrete PDK declarations & legacy v1 process-bound topologies kept out of the PDK-agnostic OSS core.
    "configs/pdk/" + "ts" + "mc" + "65.json",
    "configs/pdk/" + "ts" + "mc" + "28.json",
    "configs/pdk/" + "sm" + "ic" + "55.json",
    "configs/pdk/" + "um" + "c" + "180.json",
    "configs/pdk/" + "sky" + "130.json",
    "configs/topologies/" + "inv_" + "dut.json",
    "configs/topologies/" + "DIV4_" + "CMOS.json",
    "configs/topologies/" + "COMP_" + "SA.json",
    "configs/topologies/" + "OTA" + "5T.json",
    # Internal/vendor-only helpers, workflows, and scripts.
    "edastack/cadence_import.py",
    "workflows/analog-virastack-closure.json",
    "scripts/build-api-catalog",
    "scripts/eval-virastack-routing.py",
    "scripts/audit-analog-trajectory.py",
    "scripts/import-cadence-assets",
    "scripts/ingest-jedai-kb",
    "scripts/parity-check",
    # Private dev-repo test suites (public release keeps only clean core contract & smoke tests).
    "tests/_synthetic_pdk.py",
    "tests/test_ams_verification_and_review.py",
    "tests/test_analog_layout_craftsmanship.py",
    "tests/test_awr_repair.py",
    "tests/test_cadence_assets.py",
    "tests/test_cadence_import.py",
    "tests/test_circuit_scheduler.py",
    "tests/test_context.py",
    "tests/test_document_parser.py",
    "tests/test_eda.py",
    "tests/test_engine.py",
    "tests/test_execution_backend.py",
    "tests/test_external_mcp.py",
    "tests/test_incremental_stage_options.py",
    "tests/test_jedai_kb.py",
    "tests/test_knowledge.py",
    "tests/test_m3_bootstrap_compliance.py",
    "tests/test_m3_redlines.py",
    "tests/test_m3_stages_signoff.py",
    "tests/test_maestro_setup.py",
    "tests/test_maestro_waveform.py",
    "tests/test_open_eda.py",
    "tests/test_oss_ci_and_bench.py",
    "tests/test_parity.py",
    "tests/test_pdk_profile_v2.py",
    "tests/test_plugins.py",
    "tests/test_prism_repair.py",
    "tests/test_reranking.py",
    "tests/test_runtime_shim_repair.py",
    "tests/test_schematic_craftsmanship.py",
    "tests/test_schematic_draw.py",
    "tests/test_sizing_optimizers_plots.py",
    "tests/test_skill_bilingual_routing.py",
    "tests/test_skill_capabilities.py",
    "tests/test_skill_repair.py",
    "tests/test_stages.py",
    "tests/test_topology_library.py",
    "tests/test_virtuoso_adapter.py",
    "tests/test_virtuoso_context.py",
    "tests/test_virtuoso_symbol.py",
    "tests/test_virtuoso_vxl_pv.py",
})
# Build sensitive site/personal/foundry patterns dynamically so this audit
# module never embeds literal personal identifiers or foundry filenames.
_SITE_LEAK_RE = re.compile(
    r"(?i)(?:"
    + r"\b" + "wsun" + "skyr" + r"\b|"
    + r"\b" + "user" + "one" + r"\b|"
    + r"\b" + "xuni" + "pc" + r"\b|"
    + r"\b" + "IC" + "261_" + "wsun" + "skyr" + r"\b|"
    + r"(?<![A-Za-z0-9_])/" + "AA" + "PDK(?:/|\b)|"
    + r"(?<![A-Za-z0-9_])/opt/eda/" + "site(?:/|\b)|"
    + r"\b" + "baidu" + "netdisk" + r"\b|"
    + r"\b" + "AIC_" + "flow" + r"\b|"
    + r"\b" + "AAA" + "IC" + r"\b|"
    + r"\b" + "aic-" + "cockpit" + r"\b|"
    + r"(?<![A-Za-z0-9_])" + "resources/" + "cadence(?:/|\b)"
    + r")"
)
_PUBLIC_REPO_URL_RE = re.compile(
    r"https://github\.com/" + "wsun" + r"skyr/analog-copilot(?:\.git|/issues)?(?![A-Za-z0-9_.-])"
)
_UPSTREAM_BRIDGE_URL_RE = re.compile(
    r"(?:(?:git\+)?https://github\.com/)?Arcadia-1/" + "virtuoso-bridge-" + r"lite(?:\.git)?(?![A-Za-z0-9_.-])"
)
_HOME_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/home/([A-Za-z][A-Za-z0-9._-]{1,31})/")
_ALLOWED_HOME_PLACEHOLDERS = frozenset({
    "user", "copilot", "runner", "designer", "engineer", "eda", "app", "example", "ubuntu", "ci", "demo", "work", "sandbox", "your-user",
})
_FOUNDRY_MODEL_LEAK_RE = re.compile(
    r"(?i)\b(?:"
    + "crn65" + "gplus|"
    + "l0055" + "ll|"
    + "toplevel_" + "extended|"
    + "mosCAPrf_" + "ahdl|"
    + "mosCap_" + "ahdl|"
    + "ts" + "mc" + "N65|"
    + "ts" + "mc" + "N28|"
    + "sm" + "ic" + "55llrf|"
    + "UMC_" + "18_CMOS|"
    + "rppoly" + "wo|"
    + "mimcap_" + "9m_2p0|"
    + "cfmom_" + "2t|"
    + "rupolym_" + "m"
    + r")\b"
)
_LAN_HOST_IP_RE = re.compile(r"\b192\.168\.(?!0\.0(?:/|\b))\d{1,3}\.\d{1,3}\b")
_PUBLIC_RESIDUAL_RE = re.compile(
    r"(?i)(?:"
    + r"\b" + "sky" + "130\b|"
    + r"\b" + "inv_" + "dut\b|"
    + r"\b" + "DIV4_" + "N65\b|"
    + r"\b" + "DIV4_" + "CMOS\b|"
    + r"\b" + "aic_" + "root\b|"
    + "virtuoso-bridge-" + "lite|"
    + "cockpit/" + "remote|"
    + "counter\\." + "sv|"
    + r"\b" + "iver" + "ilog\b"
    + r")"
)
# Match the private prefixes without embedding native identifiers in the audit module.
_PRIVATE_SYMBOL = r"(?:[_]viraAni|[_]{2}aniPreview|[_]aniAPI)\w*"
_PRIVATE_MENTION = re.compile(rf"(?<!\w){_PRIVATE_SYMBOL}")
_PRIVATE_CALL = re.compile(rf"(?<!\w){_PRIVATE_SYMBOL}\s*\(|\(\s*{_PRIVATE_SYMBOL}(?=[\s);])|"
                           rf"\b(?:funcall|apply|getd|symbolFunction)\s*\(?\s*'\s*{_PRIVATE_SYMBOL}\b")
_GUARD_DECLARATION = re.compile(r"(?i)^\s*(?:const\s+|let\s+)?\w*(?:denylist|blocklist|forbidden)\w*\s*=\s*"
                                r"(?:[\[({'\"/]|re\.compile\()")
_JS_GUARD_ASSERTION = re.compile(r"\bassert\.match\([^\n]*,\s*/")
_GUARD_MESSAGE = re.compile(r"(?i)\b(?:avoid|deny(?:list|listed)?|forbidden|disallow(?:ed)?|blocklist)\b")
_VENDOR_NOTICE = re.compile(
    r"(?im)^(?=[^\n]*(?:copyright|confidential|proprietary|all rights reserved))"
    r"[^\n]*(?:Cadence Design Systems|Mentor Graphics|Siemens EDA|Synopsys,? Inc|Keysight Technologies|"
    r"Taiwan Semiconductor Manufacturing Company|United Microelectronics Corporation)\b"
)
_PROTECTED_BODY = re.compile(r"(?im)^[ \t]*(?:<encrypted_body\b|v\d+\.\d+::|\.?pragma\s+protect\b|"
                             r"version\s+https://git-lfs\.github\.com/spec/v1\b)")
_VENDOR_SKILL_METADATA = re.compile(r"(?m)^[ \t]*cadence_product\s*:\s*(?:virastack|chipstack|prism|awr)\b")
_SECRET_FIELD = (r"(?:(?:[A-Za-z0-9]+[_-])*(?:password|passwd|api[_-]?key|api[_-]?token|"
                 r"license[_-]?(?:key|token)|access[_-]?token|refresh[_-]?token|secret[_-]?(?:key|token)|"
                 r"client[_-]?secret|auth[_-]?token))")
_SECRET_QUOTED = re.compile(rf"(?i)(?<![\w/.-]){_SECRET_FIELD}\b['\"]?(?:\s*:\s*str(?:\s*\|\s*None)?)?"
                             r"\s*[:=]\s*[rubf]?(?:\"([^\"\n]*)\"|'([^'\n]*)')")
_SECRET_BARE = re.compile(rf"(?i)^[ \t]*(?:export[ \t]+)?{_SECRET_FIELD}\b[ \t]*[:=][ \t]*"
                          r"([^ \t'\"#\n][^\n]*?)(?:[ \t]+#[^\n]*)?[ \t]*$")
_SECRET_SIGNATURE = re.compile(
    r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|"
    r"github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16})\b|"
    r"\b(?:https?|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?)://[\w.%+-]+:[\w.%+!#*=-]+@[\w.\-]+|"
    r"(?im:^\s*(?:INCREMENT|FEATURE)\s+\S+\s+(?:cdslmd|mgcld|snpslmd)\s+.*\bSIGN2?=)"
)
_PLACEHOLDERS = {"", "...", "none", "null", "false", "changeme", "your-api-key", "your-password", "replace-me"}
_FIXTURE_VALUES = {"test-only", "test-only-token", "test-token", "fixture-token", "fixture-only-token", "fixture",
                   "local-demo-token", "offline-fixture", "stage-fixture-token", "test", "secret", "token", "x"}
_SIGNATURE_FIXTURES = {
    "tests/test_knowledge.py": "-----BEGIN " + "PRIVATE KEY-----\\nsynthetic-credential",
}
_MAX_CORE_BYTES = 8 * 1024 * 1024
_EXPECTED_TOOLS = 24
_PROJECT_SKILLS = {
    "analog-copilot",
    "run-workflow",
    # Stage: architecture_sizing
    "gmid-device-characterization",
    "opamp-compensation-sizing",
    "bandgap-ldo-bias-design",
    # Stage: schematic_testbench
    "schematic-cdf-pitfalls",
    "schematic-layout-craftsmanship",
    "analog-testbench-stimulus",
    "schematic-connectivity-audit",
    "ams-behavioral-binding",
    # Stage: maestro_measurements
    "maestro-measurement-formulas",
    "maestro-calcval-cross-test",
    "dcop-headroom-audit",
    # Stage: simulation_debug
    "maestro-error-triage",
    "spectre-convergence-debug",
    "leakage-power-debug",
    # Stage: pvt_mc_verification
    "pvt-corner-closure",
    "montecarlo-mismatch-yield",
    "electrical-assertions-signoff",
    # Stage: layout_matching_vxl
    "analog-matching-constraints",
    "modgen-common-centroid",
    "diffusion-abutment-chaining",
    "guardring-substrate-isolation",
    "vxl-connectivity-flightlines",
    # Stage: pv_pex_postsim
    "calibre-drc-triage",
    "calibre-lvs-debug",
    "dspf-parasitic-integrity",
    "postlayout-degradation-closure",
}


@dataclass(frozen=True)
class _CoreFile:
    path: str
    mode: int
    sha256: str
    size: int


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=30)
    if result.returncode != 0:
        raise ValueError("compliance audit requires a Git working tree with a readable index")
    return result.stdout


def _classification(path):
    if path.startswith(_VENDOR_PREFIXES) or path in _VENDOR_RECORDS:
        return "vendor_derived_optional"
    return "open_source_core"


def _protected_path(path):
    parts = Path(path).parts
    if any(part.lower() in {"lic_bak", "license", "licenses", "secrets", "credentials", "tls"} for part in parts[:-1]):
        return True
    return any(re.fullmatch(r"(?i)(?:\.env(?:\.(?!(?:example|sample)$).*)?|\.git|\.runtime|\.venv|"
                            r"\.(?:netrc|pgpass|pypirc|git-credentials|authinfo)|config\.local\.json|api-token|"
                            r"id_(?:rsa|dsa|ecdsa|ed25519)|license\.dat|(?:secrets?|credentials?)\.(?:json|ya?ml)|"
                            r".*\.(?:enc|vault|vlt|kb|lic|pem|key|p12|pfx|sdp|sqlite3?|gds|oas|dspf|psf|log))",
                            part) for part in parts)


def _read_regular(root, relative, mode):
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("unsafe_index_path")
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[:-1]:
            child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child_fd
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("non_regular_or_linked_file")
        if bool(info.st_mode & stat.S_IXUSR) != bool(mode & stat.S_IXUSR):
            raise ValueError("tracked_mode_mismatch")
        if info.st_size > _MAX_CORE_BYTES:
            raise ValueError("oversized_core_file")
        data = stream.read(_MAX_CORE_BYTES + 1)
        if len(data) > _MAX_CORE_BYTES:
            raise ValueError("oversized_core_file")
        return data


def _placeholder(path, value):
    if value.lower() in _PLACEHOLDERS or value.startswith(("$", "<")) and value.endswith(("}", ">")):
        return True
    if re.fullmatch(r"\$[A-Za-z_]\w*", value):
        return True
    return value in _FIXTURE_VALUES and bool({"test", "tests"}.intersection(Path(path).parts[:-1]))


def _mask_python_guards(path, text):
    if not path.endswith(".py") or not _PRIVATE_MENTION.search(text):
        return text
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError):
        return text
    literals = [node.left for node in ast.walk(tree)
                if isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.NotIn)
                and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)
                and _PRIVATE_MENTION.search(node.left.value)]
    if not literals:
        return text

    # AST columns count UTF-8 bytes. Preserve every line and inspect any other
    # string on the same line independently from the literal used by the guard.
    guard_lines = {line for node in literals for line in (node.lineno, node.end_lineno)}
    offsets = {}
    offset = 0
    for line_number, line in enumerate(StringIO(text), 1):
        if line_number in guard_lines:
            offsets[line_number] = (offset, line.encode("utf-8"))
        offset += len(line)

    def character_index(line_number, column):
        offset, line = offsets[line_number]
        return offset + len(line[:column].decode("utf-8"))

    spans = sorted((character_index(node.lineno, node.col_offset), character_index(node.end_lineno, node.end_col_offset))
                   for node in literals)
    masked, previous = [], 0
    for start, end in spans:
        masked.extend((text[previous:start], re.sub(r"[^\r\n]", " ", text[start:end])))
        previous = end
    masked.append(text[previous:])
    return "".join(masked)


def _content_findings(path, text):
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    private_text = _mask_python_guards(path, text)
    site_text = _PUBLIC_REPO_URL_RE.sub(lambda m: " " * len(m.group(0)), text)
    residual_text = _UPSTREAM_BRIDGE_URL_RE.sub(lambda m: " " * len(m.group(0)), text)
    for rule, pattern, source in (("forbidden_skill_call", _PRIVATE_CALL, private_text),
                                  ("vendor_copyright", _VENDOR_NOTICE, text),
                                  ("protected_or_external_payload", _PROTECTED_BODY, text),
                                  ("vendor_skill_provenance", _VENDOR_SKILL_METADATA, text),
                                  ("site_or_personal_leak", _SITE_LEAK_RE, site_text),
                                  ("foundry_model_leak", _FOUNDRY_MODEL_LEAK_RE, text),
                                  ("lan_host_ip_leak", _LAN_HOST_IP_RE, text),
                                  ("public_residual_leak", _PUBLIC_RESIDUAL_RE, residual_text)):
        if rule == "vendor_skill_provenance" and not path.endswith("/SKILL.md"):
            continue
        previous, line_number = 0, 1
        for match in pattern.finditer(source):
            line_number += source.count("\n", previous, match.start())
            previous = match.start()
            yield rule, line_number
    previous, line_number = 0, 1
    for match in _HOME_USER_PATH_RE.finditer(text):
        line_number += text.count("\n", previous, match.start())
        previous = match.start()
        if match.group(1).lower() not in _ALLOWED_HOME_PLACEHOLDERS:
            yield "personal_home_path_leak", line_number
    suffix = Path(path).suffix
    documentation = suffix in {".md", ".rst", ".txt"}
    fixture = _SIGNATURE_FIXTURES.get(path)
    for line_number, (line, private_line) in enumerate(zip(StringIO(text), StringIO(private_text)), 1):
        if _PRIVATE_MENTION.search(private_line) and not (
            documentation or _GUARD_DECLARATION.search(private_line)
            or suffix in {".js", ".mjs", ".ts", ".tsx"} and _JS_GUARD_ASSERTION.search(private_line)
            or suffix in {".yml", ".yaml", ".json"} and _GUARD_MESSAGE.search(private_line)
        ):
            yield "unguarded_private_symbol", line_number
        quoted = (match[1] if match[1] is not None else match[2] for match in _SECRET_QUOTED.finditer(line))
        bare = _SECRET_BARE.match(line) if suffix not in {".py", ".js", ".mjs", ".ts", ".tsx"} else None
        signature_text = line.replace(fixture, "") if fixture is not None else line
        if (_SECRET_SIGNATURE.search(signature_text) or any(not _placeholder(path, value) for value in quoted)
                or bare and not _placeholder(path, bare[1])):
            yield "hardcoded_credential", line_number


def _worktree_vendor_copies(root, vendor_paths, manifest):
    # Core bytes come from the worktree. Compare same-sized vendor files there
    # too, since a pending vendor edit may differ from the indexed fingerprint.
    by_size = {}
    for item in manifest:
        if item.size:
            by_size.setdefault(item.size, {}).setdefault(item.sha256, []).append(item.path)
    for relative in sorted(vendor_paths):
        if _protected_path(relative):
            continue
        try:
            info = (root / relative).lstat()
            matches = by_size.get(info.st_size)
            if not stat.S_ISREG(info.st_mode) or not matches:
                continue
            data = _read_regular(root, relative, info.st_mode)
        except (OSError, ValueError):
            continue
        if data.strip():
            for path in matches.get(hashlib.sha256(data).hexdigest(), ()):
                yield path, "vendor_blob_copy", 0


_CLEAN_TREE_SKIP_DIRS = frozenset({
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".runtime",
    "build",
    "dist",
})


def _walk_clean_tree(root: Path) -> list[tuple[str, str, str, str]]:
    """Collect regular and symlink file entries from a .git-less exported clean tree."""
    entries: list[tuple[str, str, str, str]] = []

    def _walk_error(error: OSError) -> None:
        raise ValueError("exported clean tree contains an unreadable directory") from error

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=_walk_error):
        kept_dirs: list[str] = []
        for name in sorted(dirs):
            if name in _CLEAN_TREE_SKIP_DIRS or name.endswith(".egg-info"):
                continue
            candidate = Path(directory) / name
            if candidate.is_symlink():
                entries.append((candidate.relative_to(root).as_posix(), "120000", "", "0"))
                continue
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in sorted(files):
            candidate = Path(directory) / name
            relative = candidate.relative_to(root).as_posix()
            try:
                info = candidate.lstat()
            except OSError:
                entries.append((relative, "100644", "", "0"))
                continue
            if stat.S_ISREG(info.st_mode):
                git_mode = "100755" if (info.st_mode & stat.S_IXUSR) else "100644"
            else:
                git_mode = "120000"
            entries.append((relative, git_mode, "", "0"))
    entries.sort()
    return entries


def audit_repository(root=PROJECT_ROOT):
    """Audit tracked worktree files in Git repos or all files in a .git-less clean tree."""
    root = Path(root).resolve()
    has_git = (root / ".git").exists()
    entries: list[tuple[str, str, str, str]] = []
    if has_git:
        if Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve() != root:
            raise ValueError("compliance audit root must be the Git worktree root")
        for entry in _git(root, "ls-files", "--stage", "-z").split(b"\0"):
            if entry:
                record, path = os.fsdecode(entry).split("\t", 1)
                mode, oid, stage = record.split()
                entries.append((path, mode, oid, stage))
        entries.sort()
        scope = "tracked worktree files"
    else:
        entries = _walk_clean_tree(root)
        scope = "exported clean tree files"
    categories = {"open_source_core": set(), "vendor_derived_optional": set()}
    vendor_blobs = (
        {oid for path, mode, oid, stage in entries if _classification(path) == "vendor_derived_optional"
         and mode in {"100644", "100755"} and stage == "0"}
        if has_git else set()
    )
    manifest, findings = [], set()
    for path, git_mode, oid, stage in entries:
        if not has_git and _classification(path) == "vendor_derived_optional":
            findings.add((path, "vendor_asset_in_clean_tree", 0))
            continue
        category = _classification(path) if has_git else "open_source_core"
        categories[category].add(path)
        if stage != "0":
            findings.add((path, "unmerged_index_entry", 0))
        elif category == "open_source_core":
            if git_mode not in {"100644", "100755"} or _protected_path(path):
                findings.add((path, "unsupported_or_protected_path", 0))
                continue
            mode = int(git_mode[-3:], 8)
            try:
                data = _read_regular(root, path, mode)
            except ValueError as exc:
                findings.add((path, str(exc), 0))
                continue
            except (OSError, RuntimeError):
                findings.add((path, "unreadable_core_file", 0))
                continue
            try:
                text = data.decode("utf-8")
                if "\0" in text:
                    raise ValueError("NUL")
            except ValueError:
                findings.add((path, "binary_core_file", 0))
                continue
            if data.strip() and vendor_blobs:
                blob = hashlib.new("sha256" if len(oid) == 64 else "sha1", f"blob {len(data)}\0".encode())
                blob.update(data)
                if blob.hexdigest() in vendor_blobs:
                    findings.add((path, "vendor_blob_copy", 0))
            findings.update((path, rule, line) for rule, line in _content_findings(path, text))
            manifest.append(_CoreFile(path, mode, hashlib.sha256(data).hexdigest(), len(data)))
    if not entries:
        raise ValueError("compliance audit requires tracked files" if has_git else "compliance audit requires files to inspect")
    if has_git:
        findings.update(_worktree_vendor_copies(root, categories["vendor_derived_optional"], manifest))
    report = {
        "status": "failed" if findings else "passed",
        "scope": scope,
        "provenance_sources": ["skills/PROVENANCE.txt", "docs/PROVENANCE_AUDIT.md", "docs/VENDOR_RESIDUAL.md"],
        "counts": {category: len(paths) for category, paths in categories.items()},
        "paths": {category: sorted(paths) for category, paths in categories.items()},
        "findings": [{"path": path, "rule": rule, **({"line": line} if line else {})}
                     for path, rule, line in sorted(findings)],
    }
    return report, manifest


def _materialize(source, destination, manifest):
    for item in manifest:
        try:
            data = _read_regular(source, item.path, item.mode)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"cannot copy audited core file {item.path}") from exc
        if hashlib.sha256(data).hexdigest() != item.sha256:
            raise ValueError(f"audited bytes changed for {item.path}")
        path = destination / item.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(item.mode)


def _export_clean_tree(root, destination, manifest):
    destination = Path(destination).absolute()
    if destination.is_symlink() or destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise ValueError("clean export destination must be a new or empty directory")
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".clean-export-", dir=destination.parent) as tmp:
        staging = Path(tmp) / "tree"
        staging.mkdir(mode=0o700)
        _materialize(root, staging, manifest)
        # The existing Dockerfile copies the top-level directory even without vendor assets.
        if (staging / "Dockerfile").is_file():
            (staging / "resources").mkdir(exist_ok=True)
        staging.rename(destination)
    return len(manifest)


_BOOT_CHECK = r"""
import json, sys
from pathlib import Path
root = Path.cwd()
sys.path.insert(0, str(root))
import edastack
assert Path(edastack.__file__).resolve().parent.parent == root
from edastack.app import create_app
from edastack.settings import Settings
from fastapi.testclient import TestClient

# Reproduce a fresh machine without any external bridge or pre-bundled PDK.
app = create_app(Settings())
with TestClient(app) as client:
    health = client.get('/health/live')
    catalog = client.get('/api/tools', headers={'Authorization': 'Bearer ' + app.state.settings.api_token})
    health.raise_for_status()
    catalog.raise_for_status()
    actual = sorted(tool['name'] for tool in catalog.json()['tools'])
    snapshot = json.loads((root / 'reference' / 'agentstack-tools.json').read_text())
    expected = sorted(tool['name'] for tool in snapshot['tools'])
    skills = sorted(skill['name'] for skill in app.state.skills.catalog()['skills'])
print(json.dumps({'health': health.json()['status'], 'native_tools': len(actual),
                  'native_tool_names_match': actual == expected, 'skills': skills}))
"""


def _verify_stripped(directory, manifest):
    root = Path(directory).absolute()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("stripped tree must be an existing directory")
    root = root.resolve()
    required = {item.path for item in manifest}
    folders = {str(parent) for path in required for parent in Path(path).parents if parent != Path(".")}
    if "Dockerfile" in required:
        folders.add("resources")

    def walk_error(error):
        raise ValueError("stripped tree contains an unreadable directory") from error

    for directory, dirs, files in os.walk(root, onerror=walk_error):
        for name in sorted(dirs + files):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink() or relative not in (folders if name in dirs else required):
                raise ValueError(f"unexpected stripped-tree path {relative}")
    with TemporaryDirectory(prefix="edastack-stripped-") as tmp:
        tmp = Path(tmp)
        sandbox = tmp / "tree"
        sandbox.mkdir()
        _materialize(root, sandbox, manifest)
        child = subprocess.run([sys.executable, "-I", "-B", "-c", _BOOT_CHECK], cwd=sandbox, capture_output=True,
                               env={"HOME": str(tmp), "PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}, timeout=45)
        if child.returncode != 0:
            raise ValueError(f"stripped application failed to boot (exit {child.returncode})")
        result = json.loads(child.stdout)
    result["project_skills"] = len(result["skills"])
    if (result["health"] != "alive" or not result["native_tool_names_match"] or result["native_tools"] != _EXPECTED_TOOLS
            or set(result["skills"]) != _PROJECT_SKILLS or result["project_skills"] != len(_PROJECT_SKILLS)):
        raise ValueError("stripped application tool or skill inventory differs from the release contract")
    return result


def run_compliance(root=PROJECT_ROOT, *, export_dir=None, verify_dir=None):
    root = Path(root).resolve()
    report, manifest = audit_repository(root)
    if report["status"] != "passed":
        return report
    try:
        if export_dir is not None:
            report["exported_files"] = _export_clean_tree(root, export_dir, manifest)
        if verify_dir is not None:
            report["stripped_verification"] = _verify_stripped(verify_dir, manifest)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        report.update(status="failed", operation_error=str(exc))
    return report
