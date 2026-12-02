"""Bounded, provenance-bearing access to authorized plaintext assets and layered rules.

The import is data, never a plugin installation or a tool grant. Originals are
hash checked; local customizations live in overrides/ with the same relative path,
and user/project rules overlay via .analog-copilot/rules/ -> ~/.analog-copilot/rules/.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import threading

from .contracts import Observation, ToolDefinition
from .skill_registry import SkillError, SkillRegistry, default_skill_roots
from .skill_router import bm25_scores, resolve_native_skill_synonym

_PEGASUS_UNAVAILABLE = (
    "Pegasus executor unavailable. Use virtuoso_pv for Calibre DRC/LVS/PEX. Never fabricate Pegasus results."
)
_VOLTUS_UNAVAILABLE = (
    "Voltus-XFi executor unavailable. Report Voltus-XFi analysis as unavailable and never fabricate results. "
    "Use virtuoso_pv for Calibre DRC/LVS/PEX."
)

# Static fallback mapping for optional user-installed legacy skills in ~/.analog-copilot/skills/.
_VENDOR_TOOL_MAP: dict[str, tuple[str | None, str]] = {
    "user_ask": (None, "Use host-native question UI when interactive; in autonomous mode do not prompt."),
    "search_ai_skills": ("skill_search", "Route by query or stage, then read the chosen skill with skill_read."),
    "virtuoso_ai_skills": ("skill_read", "Read a named skill with skill_read(name=...)."),
    "virtuoso_ai_skills_references": ("skill_read", "Pass name and resource=<relative path> to skill_read."),
    "ai_skills_references": ("skill_read", "Pass name and resource=<relative path> to skill_read."),
    "virtuoso_context_query": ("eda_state_card", "Inspect active session, cellview, and revision state via eda_state_card / eda_preflight."),
    "virtuoso_skill_interpreter": (None, "Raw SKILL execution is disabled; use bounded Analog Copilot MCP tools."),
    "virtuoso_smartsearch": ("eda_kb_search", "Search documentation, PDKs, knowledge graphs, and rules via eda_kb_search."),
    "virtuoso_loganalyzer": ("job_status", "Inspect simulation receipts and failure summaries via job_status / virtuoso_maestro."),
    "virtuoso_ade_debug": ("virtuoso_maestro", "Inspect Maestro setup, variables, outputs, and results via virtuoso_maestro."),
    "virtuoso_schematic_patch": ("virtuoso_schematic_draw", "Update schematic parameters and connectivity via virtuoso_schematic_draw."),
    "virtuoso_symbol_generate": ("virtuoso_schematic_draw", "Generate or refresh symbols via virtuoso_schematic_draw."),
    "virtuoso_waveform_plot": ("virtuoso_maestro", "Inspect bounded simulation results via virtuoso_maestro."),
    "eda_pex_dspf": ("virtuoso_pv", "Run Calibre PEX/DSPF extraction via virtuoso_pv and workflow_stage."),
    "eda_post_simulate": ("workflow_stage", "Replay frozen post-layout simulation via workflow_stage / virtuoso_maestro."),
    "cadence_asset_search": ("eda_kb_search", "Search local knowledge and rules via eda_kb_search."),
    "cadence_asset_read": ("eda_kb_read", "Read documents via eda_kb_read or skill_read(name=..., resource=...)."),
    "virtuoso_doc": ("eda_kb_search", "Search documentation and rules via eda_kb_search."),
    "virtuoso_retrieval": ("eda_kb_search", "Search and read full excerpts via eda_kb_search / eda_kb_read."),
    "read_knowledge_source": ("eda_kb_read", "Read bounded excerpts via eda_kb_read(id=...)."),
    "virtuoso_run_script": (None, "Arbitrary vendor skill scripts are not executed."),
    "virtuoso_run_av": (None, "Analog Verifier batch runs are not integrated; use virtuoso_pv for DRC/LVS/PEX."),
    "virtuoso_run_mim": (None, "MIM runs are not integrated; do not claim a MIM result."),
    "virtuoso_fill": (None, "Fill flow is not integrated."),
    "virtuoso_launch_session": ("virtuoso_session_ensure", "Ensure or attach to a Virtuoso session via virtuoso_session_ensure."),
    "virtuoso_attach_session": ("virtuoso_session_ensure", "Attach to a Virtuoso session via virtuoso_session_ensure."),
    "quantus_query": (None, "Quantus is not integrated."),
    "virtuoso_run_pegasus": (None, _PEGASUS_UNAVAILABLE),
    "pegasus_drc": (None, _PEGASUS_UNAVAILABLE),
    "pegasus_lvs": (None, _PEGASUS_UNAVAILABLE),
    "run_pegasus": (None, _PEGASUS_UNAVAILABLE),
    "virtuoso_pegasus": (None, _PEGASUS_UNAVAILABLE),
    "virtuoso_run_voltus": (None, _VOLTUS_UNAVAILABLE),
    "voltus_xfi_run": (None, _VOLTUS_UNAVAILABLE),
    "virtuoso_voltus_xfi": (None, _VOLTUS_UNAVAILABLE),
}
_VENDOR_TOOL_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _VENDOR_TOOL_MAP), key=len, reverse=True)) + r")\b")

# Clean-room redirect map for removed legacy ViraStack / Cadence vendor skill names.
_LEGACY_SKILL_REDIRECTS: dict[str, dict[str, str]] = {
    "vse-place-instances": {
        "native_skill": "schematic-cdf-pitfalls",
        "recommended_tool": "virtuoso_schematic_draw",
    },
    "vse-edit-properties": {
        "native_skill": "schematic-cdf-pitfalls",
        "recommended_tool": "virtuoso_schematic_draw",
    },
    "vse-create-reference-schematic": {
        "native_skill": "analog-testbench-stimulus",
        "recommended_tool": "virtuoso_schematic_draw",
    },
    "vse-modify-schematic-wiring": {
        "native_skill": "schematic-connectivity-audit",
        "recommended_tool": "virtuoso_schematic_draw",
    },
    "vse-generate-symbol-from-cellview": {
        "native_skill": "schematic-connectivity-audit",
        "recommended_tool": "virtuoso_schematic_draw",
    },
    "vse-compare-schematics": {
        "native_skill": "schematic-connectivity-audit",
        "recommended_tool": "virtuoso_schematic_draw",
    },
    "ipegasus-drc": {
        "native_skill": "calibre-drc-triage",
        "recommended_tool": "virtuoso_pv",
    },
    "ipegasus-lvs": {
        "native_skill": "calibre-lvs-debug",
        "recommended_tool": "virtuoso_pv",
    },
    "ipegasus-eco-verify": {
        "native_skill": "calibre-drc-triage",
        "recommended_tool": "virtuoso_pv",
    },
    "ipegasus-fill": {
        "native_skill": "calibre-drc-triage",
        "recommended_tool": "virtuoso_pv",
    },
    "maestro-create-measurement": {
        "native_skill": "maestro-measurement-formulas",
        "recommended_tool": "virtuoso_maestro",
    },
    "maestro-calcval-debug": {
        "native_skill": "maestro-calcval-cross-test",
        "recommended_tool": "virtuoso_maestro",
    },
    "maestro-error-analysis": {
        "native_skill": "maestro-error-triage",
        "recommended_tool": "virtuoso_maestro",
    },
    "spectre-tran-convergence-debug": {
        "native_skill": "spectre-convergence-debug",
        "recommended_tool": "virtuoso_maestro",
    },
    "spectre-tran-convergence-debug-simdb": {
        "native_skill": "spectre-convergence-debug",
        "recommended_tool": "virtuoso_maestro",
    },
    "device-characterization": {
        "native_skill": "gmid-device-characterization",
        "recommended_tool": "virtuoso_maestro",
    },
    "modgen-generation": {
        "native_skill": "modgen-common-centroid",
        "recommended_tool": "virtuoso_vxl",
    },
    "vxl-check-layout-connectivity": {
        "native_skill": "vxl-connectivity-flightlines",
        "recommended_tool": "virtuoso_vxl",
    },
    "idspf-integrity-checker": {
        "native_skill": "dspf-parasitic-integrity",
        "recommended_tool": "virtuoso_pv",
    },
    "voltus-xfi-debug": {
        "native_skill": "leakage-power-debug",
        "recommended_tool": "virtuoso_pv",
    },
}


def _legacy_skill_redirect(name: str) -> dict | None:
    if not isinstance(name, str):
        return None
    entry = _LEGACY_SKILL_REDIRECTS.get(name.strip().casefold())
    if entry is None:
        return None
    native_skill = entry["native_skill"]
    recommended_tool = entry["recommended_tool"]
    return {
        "status": "not_run",
        "kind": "legacy_skill_redirect",
        "name": name,
        "reason": "removed_legacy_vendor_skill",
        "redirect_skill": native_skill,
        "recommended_tool": recommended_tool,
        "message": (
            f"Legacy vendor skill {name!r} has been removed in clean-room Analog Copilot. "
            f"Read native skill {native_skill!r} via skill_read(name={native_skill!r}) "
            f"and use bounded MCP tool {recommended_tool!r}."
        ),
        "next_action": {
            "tool": "skill_read",
            "arguments": {"name": native_skill},
        },
    }


def tool_mapping(text: str) -> list[dict[str, str | None]]:
    """Rows for vendor tool names that appear in text, in first-seen order."""
    seen = dict.fromkeys(_VENDOR_TOOL_RE.findall(text))
    return [{"vendor_tool": name, "use": _VENDOR_TOOL_MAP[name][0], "note": _VENDOR_TOOL_MAP[name][1]} for name in seen]


def _user_rules_dir() -> Path:
    env_home = os.environ.get("ANALOG_COPILOT_HOME")
    base = Path(env_home).expanduser().resolve() if env_home else (Path.home() / ".analog-copilot").resolve()
    return base / "rules"


DEFAULT_SKILL_READ_MAX_CHARS = 32000
MAX_SKILL_READ_CHARS = 32000


def page(text, offset=0, max_chars=DEFAULT_SKILL_READ_MAX_CHARS):
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= len(text):
        raise ValueError("Offset is outside the text")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= MAX_SKILL_READ_CHARS:
        raise ValueError(f"max_chars must be between 1 and {MAX_SKILL_READ_CHARS}")
    fragment = text[offset:offset + max_chars]
    next_offset = offset + len(fragment) if offset + len(fragment) < len(text) else None
    return {
        "text": fragment,
        "offset": offset,
        "total_characters": len(text),
        "next_offset": next_offset,
        "truncated": next_offset is not None,
    }


def _resolve_vendor_asset_dir(root: Path) -> Path:
    env_dir = os.environ.get("ANALOG_COPILOT_VENDOR_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return root / "resources" / "vendor"


class AssetStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.directory = _resolve_vendor_asset_dir(self.root)
        self._lock = threading.RLock()
        self.files, self.skills, self._search_cache = {}, {}, {}
        self.fingerprint = None
        self.refresh()

    def refresh(self):
        with self._lock:
            manifest = self.directory / "manifest.json"
            raw = manifest.read_bytes() if manifest.exists() else b""
            digest = hashlib.sha256(raw).hexdigest()
            if digest == self.fingerprint:
                return
            value = json.loads(raw) if raw else {"schema_version": 1, "files": [], "skills": []}
            if value.get("schema_version") != 1:
                raise ValueError("Unsupported Cadence asset manifest version")
            files = {item["path"]: item for item in value["files"]}
            skills = {item["name"]: item for item in value["skills"]}
            if len(files) != len(value["files"]) or len(skills) != len(value["skills"]):
                raise ValueError("Duplicate asset/skill identity in manifest")
            for name in files:
                self._safe_path("source", name)
            self.files, self.skills, self.fingerprint = files, skills, digest
            self._search_cache.clear()

    def _safe_path(self, area, name):
        relative = PurePosixPath(name)
        if not name or relative.is_absolute() or ".." in relative.parts or "\\" in name:
            raise ValueError("Asset path must be a relative registered path")
        base = self.directory / area
        target = base / relative
        # Reject symlinks in every component, including the configured asset root.
        for candidate in (target, *target.parents):
            if candidate.is_symlink():
                raise ValueError("Symlinks are not admitted in asset paths")
            if candidate == self.directory or candidate == self.root:
                break
        if not target.resolve().is_relative_to(base.resolve()):
            raise ValueError("Asset path escaped its collection")
        return target

    def text(self, name, *, refresh=True):
        if refresh:
            self.refresh()
        with self._lock:
            if name not in self.files:
                raise ValueError("Unknown asset: " + name)
            row = dict(self.files[name])
        original = self._safe_path("source", name)
        raw = original.read_bytes()
        original_sha = hashlib.sha256(raw).hexdigest()
        if original_sha != row["sha256"]:
            raise ValueError("Imported original changed; re-import or use overrides/: " + name)
        override = self._safe_path("overrides", name)
        custom = override.is_file()
        if custom:
            with override.open("rb") as stream:
                raw = stream.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("Asset exceeds the read limit")
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Asset must be valid UTF-8") from exc
        return decoded, {"path": name, "kind": row["kind"], "product": row.get("product"),
            "sha256": hashlib.sha256(raw).hexdigest(), "source_sha256": original_sha,
            "customized": custom}

    def read(self, name, offset=0, max_chars=DEFAULT_SKILL_READ_MAX_CHARS):
        text, info = self.text(name)
        return {**info, **page(text, offset, max_chars)}

    def resources(self, name):
        self.refresh()
        item = self.skills.get(name)
        if not item:
            return []
        if "resources" in item:
            return sorted(item["resources"])
        parent = str(PurePosixPath(item["source_path"]).parent) + "/"
        return sorted(path for path in self.files if path.startswith(parent) and path != item["source_path"])

    def resolve_resource(self, name, path):
        self.refresh()
        if name not in self.skills:
            raise ValueError("Skill has no imported resource collection: " + name)
        if path.startswith("/") or "\\" in path:
            raise ValueError("Resource path must be relative")
        item = self.skills[name]
        if path in item.get("ambiguous_aliases", {}):
            raise ValueError("Ambiguous resource reference: " + path)
        if path in item.get("aliases", {}):
            target = item["aliases"][path]
            self._safe_path("source", target)
            if target not in self.files:
                raise ValueError("Missing registered resource: " + path)
            return target
        base = str(PurePosixPath(self.skills[name]["source_path"]).parent)
        candidate = posixpath.normpath(posixpath.join(base, path.split("#", 1)[0]))
        self._safe_path("source", candidate)
        if candidate in self.files:
            return candidate
        candidates = [candidate]
        if PurePosixPath(candidate).suffix.lower() in {".md", ".yaml", ".yml", ".json", ".py", ".scs", ".mim", ".nt", ".il", ".tcl", ".csv"}:
            candidates += [str(PurePosixPath(candidate).with_suffix(".txt")), candidate + ".txt"]
        found = sorted({item for item in candidates if item in self.files})
        if len(found) != 1:
            raise ValueError(("Ambiguous" if found else "Missing") + " resource reference: " + path)
        return found[0]

    def search(self, query, *, product=None, kind=None, limit=10):
        self.refresh()
        rows, documents = [], []
        # Search originals and overrides without introducing a vendor vector DB
        # dependency. Duplicate flat copies stay accessible by exact path.
        for name, item in sorted(self.files.items()):
            if product and item.get("product") != product or kind and item["kind"] != kind:
                continue
            if not kind and ("/all_skills_flat_txt/" in "/" + name or name.startswith("eval_sets_flat_txt/")):
                continue
            text, info = self.text(name, refresh=False)
            key = (name, info["sha256"])
            if key not in self._search_cache:
                self._search_cache = {k: v for k, v in self._search_cache.items() if k[0] != name}
                self._search_cache[key] = name.replace("/", " ").replace("-", " ") + "\n" + text
            documents.append(self._search_cache[key])
            rows.append(info)
        scores = bm25_scores(query, documents)
        ranked = sorted(((score, row) for score, row in zip(scores, rows) if score > 0),
                        key=lambda pair: (-pair[0], pair[1]["path"]))[:limit]
        return {"scoring": "lexical_bm25", "manifest_sha256": self.fingerprint,
                "results": [{**row, "score": round(score, 6)} for score, row in ranked]}

    def _iter_local_rule_files(self, directory: Path, *, kind: str, product: str, path_prefix: str):
        if not directory.is_dir() or directory.is_symlink():
            return
        resolved_dir = directory.resolve()
        for path in sorted(directory.iterdir()):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in {".md", ".mdc"}:
                continue
            if not path.resolve().is_relative_to(resolved_dir):
                continue
            raw = path.read_bytes()
            is_override = kind in {"project_override_rule", "user_override_rule"}
            if len(raw) > 1_000_000:
                if is_override:
                    continue
                raise ValueError("Rule exceeds the read limit: " + path.name)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                if is_override:
                    continue
                raise ValueError("Rule must be valid UTF-8: " + path.name) from exc
            sha = hashlib.sha256(raw).hexdigest()
            info = {
                "path": f"{path_prefix}/{path.name}",
                "kind": kind,
                "product": product,
                "sha256": sha,
                "source_sha256": sha,
                "customized": kind in {"project_override_rule", "user_override_rule"},
            }
            yield path, text, info

    def _collect_rule_records(self):
        """Collect all rule records across layers with highest-priority override by rule name.

        Precedence (highest -> lowest):
        1. <root>/.analog-copilot/rules/*.md
        2. ~/.analog-copilot/rules/*.md (respects ANALOG_COPILOT_HOME)
        3. <root>/rules/*.md
        4. optional vendor asset rules (when ANALOG_COPILOT_VENDOR_DIR is configured)
        """
        self.refresh()
        by_name: dict[str, dict] = {}

        def _parse_rule(text: str, *, allow_plain_stem: str | None = None):
            try:
                return SkillRegistry._frontmatter(text)
            except SkillError:
                if allow_plain_stem is None:
                    return None, None
                return {"name": allow_plain_stem}, text

        # 4. Imported vendor rules (lowest precedence)
        for name in sorted(n for n in self.files if n.startswith("rules/")):
            text, info = self.text(name, refresh=False)
            meta, body = _parse_rule(text)
            if meta is None or not isinstance(meta.get("name"), str) or not meta["name"]:
                continue
            by_name[meta["name"]] = {"meta": meta, "body": body, "info": info, "imported": True}

        # 3. Repo project rules (<root>/rules/*.md)
        for path, text, info in self._iter_local_rule_files(
            self.root / "rules", kind="project_rule", product="project", path_prefix="rules",
        ):
            meta, body = _parse_rule(text)
            if meta is None or not isinstance(meta.get("name"), str) or not meta["name"]:
                continue
            by_name[meta["name"]] = {"meta": meta, "body": body, "info": info, "imported": False}

        # 2. User override rules (~/.analog-copilot/rules/*.md)
        for path, text, info in self._iter_local_rule_files(
            _user_rules_dir(), kind="user_override_rule", product="user", path_prefix="user_rules",
        ):
            meta, body = _parse_rule(text, allow_plain_stem=path.stem)
            if meta is None or not isinstance(meta.get("name"), str) or not meta["name"]:
                continue
            by_name[meta["name"]] = {"meta": meta, "body": body, "info": info, "imported": False}

        # 1. Project override rules (<root>/.analog-copilot/rules/*.md)
        for path, text, info in self._iter_local_rule_files(
            self.root / ".analog-copilot" / "rules", kind="project_override_rule", product="project", path_prefix=".analog-copilot/rules",
        ):
            meta, body = _parse_rule(text, allow_plain_stem=path.stem)
            if meta is None or not isinstance(meta.get("name"), str) or not meta["name"]:
                continue
            by_name[meta["name"]] = {"meta": meta, "body": body, "info": info, "imported": False}

        return by_name

    def rules(self, *, agent_type=None, query=""):
        records = self._collect_rule_records()
        query_folded = str(query or "").casefold()
        result = []
        for rule_name in sorted(records):
            entry = records[rule_name]
            meta, body, info, imported_name = entry["meta"], entry["body"], entry["info"], entry["imported"]
            if meta.get("enabled") is False:
                continue
            scope = (meta.get("metadata") or {}).get("agent-type")
            scopes = scope if isinstance(scope, list) else [scope] if scope else []
            if scopes and agent_type not in scopes:
                continue
            patterns = meta.get("patterns", [])
            name_match = rule_name.casefold() in query_folded or rule_name.removeprefix("analog-").casefold() in query_folded
            if patterns and (not query_folded or not name_match and not any(str(pattern).casefold() in query_folded for pattern in patterns)) and imported_name:
                continue
            result.append({**info, "name": rule_name, "agent_types": scopes,
                           "env_disable_original": meta.get("env-disable"), "text": body})
        return result


PAGE_FIELDS = {
    "offset": {"type": "integer", "minimum": 0},
    "max_chars": {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_SKILL_READ_CHARS,
        "default": DEFAULT_SKILL_READ_MAX_CHARS,
    },
}


def _validate_relative_resource(resource: str) -> PurePosixPath:
    if (
        not isinstance(resource, str)
        or not resource.strip()
        or resource.startswith("/")
        or "\\" in resource
        or "\x00" in resource
    ):
        raise ValueError("Resource path must be relative")
    normalized = PurePosixPath(posixpath.normpath(resource.split("#", 1)[0]))
    if (
        not str(normalized)
        or str(normalized) in {".", ".."}
        or normalized.is_absolute()
        or ".." in normalized.parts
    ):
        raise ValueError("Resource path must be relative")
    return normalized


def _read_local_skill_resource(registry: SkillRegistry, name: str, resource: str, offset: int, max_chars: int) -> dict:
    normalized = _validate_relative_resource(resource)
    spec = registry.get(name, refresh=True)
    if spec is None:
        raise SkillError(f"Skill not found: {name}")
    base = Path(spec.path).parent.resolve()
    target = base / Path(*normalized.parts)
    for candidate in (target, *target.parents):
        if candidate.is_symlink():
            raise ValueError("Symlinks are not admitted in skill resource paths")
        if candidate == base:
            break
    if not target.is_file() or not target.resolve().is_relative_to(base):
        raise ValueError("Missing skill resource reference: " + resource)
    raw = target.read_bytes()
    if len(raw) > 1_000_000:
        raise ValueError("Resource exceeds the read limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Skill resource must be valid UTF-8") from exc
    sha = hashlib.sha256(raw).hexdigest()
    return {
        "skill": name,
        "requested_path": resource,
        "path": normalized.as_posix(),
        "kind": "skill_resource",
        "product": "project",
        "sha256": sha,
        "source_sha256": sha,
        "customized": False,
        **page(text, offset, max_chars),
    }


def build_tools(settings, registry=None, store=None):
    if registry is None:
        roots = default_skill_roots(settings.root)
        registry = SkillRegistry(
            roots,
            allow_override=True,
            roots_provider=lambda: default_skill_roots(settings.root),
        )
    elif (
        settings is not None
        and getattr(registry, "_roots_provider", None) is None
        and not registry.allow_override
        and tuple(registry.roots) == ((Path(settings.root).expanduser().resolve() / "skills").resolve(),)
    ):
        registry.enable_dynamic_overrides(settings.root)
    store = store or AssetStore(settings.root)

    def read_skill(args):
        store.refresh()
        requested_name = args["name"]
        name = requested_name
        resolved_from: str | None = None
        offset = args.get("offset", 0)
        max_chars = args.get("max_chars", DEFAULT_SKILL_READ_MAX_CHARS)
        resource = args.get("resource")

        if resource is not None:
            if name in store.skills:
                path = store.resolve_resource(name, resource)
                return {"skill": name, "requested_path": resource, **store.read(path, offset, max_chars)}
            _validate_relative_resource(resource)
            registry.refresh_if_changed()
            if registry.get(name, refresh=False) is None:
                redirect = _legacy_skill_redirect(name)
                if redirect is not None:
                    return redirect
                synonym_target = resolve_native_skill_synonym(name)
                if synonym_target and registry.get(synonym_target, refresh=False) is not None:
                    resolved_from = requested_name
                    name = synonym_target
            payload = _read_local_skill_resource(registry, name, resource, offset, max_chars)
            if resolved_from is not None:
                payload["resolved_from"] = resolved_from
            return payload

        rule_records = store._collect_rule_records()
        if name in rule_records:
            return {"name": name, "kind": "rule", "redirect": "eda_kb_search",
                    "message": f"{name} is a project or vendor rule. Query it with eda_kb_search(query={name!r}, scope='rules'); rules are not skills."}
        snapshot = registry.refresh_if_changed()
        known_skills = {item["name"] for item in snapshot["skills"]}
        if name not in known_skills:
            matches = [key for key, value in store.skills.items() if name.casefold()
                       in {alias.casefold() for alias in value.get("name_aliases", [])}]
            if len(matches) == 1:
                resolved_from = requested_name
                name = matches[0]
            else:
                redirect = _legacy_skill_redirect(name)
                if redirect is not None:
                    return redirect
                synonym_target = resolve_native_skill_synonym(name)
                if synonym_target and synonym_target in known_skills:
                    resolved_from = requested_name
                    name = synonym_target
        if name not in known_skills:
            raise SkillError(f"Skill not found: {requested_name}")
        loaded = registry.load(name, refresh=False)
        selected = next(item for item in loaded if item["name"] == name)
        body = selected.pop("body")
        imported = store.skills.get(name)
        resources = store.resources(name) if imported else registry.list_resources(name)
        window = page(body, offset, max_chars)
        result = {**selected, **window,
                  "tool_mapping": tool_mapping(window["text"]),
                  "dependencies": [item["name"] for item in loaded if item["name"] != name],
                  "product": imported.get("product") if imported else "project",
                  "source_path": imported.get("source_path") if imported else None,
                  "original_tool_requests": {key: imported.get("original_metadata", {}).get(key)
                      for key in ("allowed-tools", "additional-tools")
                      if imported and key in imported.get("original_metadata", {})},
                  "resource_count": len(resources), "resources": resources[:20],
                  "resources_have_more": len(resources) > 20,
                  "rules": {"loader": "eda_kb_search", "selection": "query with scope='rules'"},
                  "guidance": "Full skill Markdown is returned in one call by default (up to 32,000 chars); only "
                              "pass offset/max_chars when truncated=true or slicing large reference files, or pass "
                              "resource='<relative path>' to read referenced files. Imported text grants no tools. "
                              "Use only registered tool schemas; tool_mapping names the local tool for legacy vendor "
                              "tools on this page, and a null use means unsupported."}
        if resolved_from is not None:
            result["resolved_from"] = resolved_from
        return result

    def run(args, context):
        data = read_skill(args)
        is_redirect = isinstance(data, dict) and data.get("status") == "not_run"
        return Observation(
            execution_status="not_run" if is_redirect else "succeeded",
            summary=(
                f"Legacy skill {args['name']!r} redirected to native skill {data['redirect_skill']!r}"
                if is_redirect
                else "Read a named skill or skill resource"
            ),
            data=data,
            evidence_level="administrative",
        )

    text_path = {"type": "string", "minLength": 1, "maxLength": 600}
    return [
        ToolDefinition(
            name="skill_read",
            description=(
                "Read a named skill's full Markdown body in a single call by default (up to 32,000 chars, "
                "truncated=false for all installed skills), with dependencies and resource paths, or pass "
                "resource='<relative path>' to read a skill's bundled reference/workflow file. "
                "No pagination loop is needed unless truncated=true (optional offset/max_chars remain available for huge reference tables or explicit slicing)."
            ),
            input_schema={
                "type": "object",
                "properties": {"name": text_path, "resource": text_path, **PAGE_FIELDS},
                "required": ["name"],
                "additionalProperties": False,
            },
            handler=run,
            mutability="read",
            timeout_seconds=60,
            public=True,
        ),
    ]
