"""Small, authoritative on-demand document registry for Analog Copilot.

The registry deliberately stores metadata only in memory.  Document bodies are
read when :func:`read` is called, so attaching a Harness never copies the task
guides into its system prompt.  User and project overrides under
``~/.analog-copilot/`` (or ``$ANALOG_COPILOT_HOME``) and
``<root>/.analog-copilot/`` layer cleanly over repository defaults.  The
dynamic ``analog-copilot://runtime/policy`` resource reflects live interaction
mode switches immediately without restarting the server.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from . import local_overrides
from .interaction_mode import analog_copilot_home, build_runtime_policy_payload
from .skill_registry import SkillRegistry, default_skill_roots
from .skill_router import STAGES


URI_PREFIX = "analog-copilot://"
LEGACY_URI_PREFIXES = ("edastack://",)
CATEGORIES = ("runtime", "guides", "rules", "pdk", "workflows")
_ALLOWED_CATEGORIES = (*CATEGORIES, "skills")
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,180}$")
_PDKS = tuple(local_overrides.list_pdk_ids())


@dataclass(frozen=True)
class DocumentEntry:
    """Indexed metadata for one on-disk, built-in, or dynamic document."""

    uri: str
    name: str
    category: str
    description: str
    mime_type: str
    path: Path | None = None
    text: str | None = None
    sha256: str | None = None
    dynamic: Callable[[], str] | None = None

    def descriptor(self, *, rendered_text: str | None = None) -> dict[str, Any]:
        if rendered_text is not None:
            encoded = rendered_text.encode("utf-8")
            size = len(encoded)
            digest = _sha256(encoded)
        elif self.dynamic is not None:
            encoded = self.dynamic().encode("utf-8")
            size = len(encoded)
            digest = _sha256(encoded)
        elif self.text is not None:
            encoded = self.text.encode("utf-8")
            size = len(encoded)
            digest = self.sha256 or _sha256(encoded)
        else:
            size = self.path.stat().st_size if self.path and self.path.exists() else 0
            digest = self.sha256
        return {
            "uri": self.uri,
            "name": self.name,
            "title": self.name.replace("-", " ").replace("_", " ").title(),
            "description": self.description,
            "mimeType": self.mime_type,
            "size": size,
            "sha256": digest,
            "category": self.category,
        }


_PLAYBOOKS: Mapping[str, str] = {
    "action-required": """# HITL action_required playbook

Action cards are durable, non-blocking records. Present the options through the
Harness native ask_user/ask_question surface, then resume with the prompt ID.
The server compares the submitted card snapshot with the current Engineering
State Card before accepting a decision. Drift creates a fresh card.

Native presentation mapping is explicit in every card. Antigravity and agy use
`ask_question`, Codex uses `request_user_input` (or numbered options in a
non-interactive pipe), and Claude Code uses `AskUserQuestion`.

When `interaction_mode` is `autonomous`, consult `analog-copilot://runtime/policy`:
do not invoke host user-prompt tools; proceed automatically with safe defaults
and isolated side-by-side drafts on live locks.

Architecture selection cards use `kind=architecture_choice` and include
gain, UGBW, swing/headroom, power, and complexity trade-offs for each option.

For DRC warnings the supported choices are `confirm_waive_and_proceed`,
`open_rve_and_pause`, and `abort`.
""",
    "design-dm": """# DesignDM playbook

Treat verified OA and physical-verification receipts as the source of truth.
Every revision records its PDK, tool version, source identities, and SHA-256
evidence. A missing or stale receipt pauses the stage until the user chooses a
new checked-out revision or an isolated draft.
""",
    "v15-pvt-verification": """# v1.5 PVT verification guide

Use the offline PVT planner for the five process corners, three supply scales,
and three temperatures. `smart_prune=true` retains supply and temperature
extremes plus the nominal anchor, while the default plan covers all 45 points.
Model-section names come from the selected PDK profile and are retained in the
receipt for review.
""",
    "v15-monte-carlo": """# v1.5 Monte Carlo guide

Monte Carlo receipts report sample count, mean, sigma, Cp, Cpk, outliers, and
specification yield. A capability result remains `not_evaluated` when samples
are unavailable or below the configured minimum. The analyzer never fabricates
native simulator measurements.
""",
    "v15-ams-modeling": """# v1.5 AMS modeling guide

Describe a top-down block contract once, then bind Verilog-A (`.va`),
Verilog-AMS (`.vams`), digital Verilog (`.v`), schematic, and extracted views.
Local `ngspice` and Spectre Verilog-A co-simulation checks are behavioral evidence and report
`unavailable` when a binary is not installed.
""",
    "v15-design-review": """# v1.5 design-review guide

Design-review export is strictly opt-in with `export_design_review=false` as
the default. Enabled exports are self-contained Markdown and CSP-clean HTML,
with an optional local PDF renderer. References remain local path text and no
external URL or inline script is added.
""",
    "v15-ams-pvt": """# v1.5 AMS and PVT integration guide

The v1.5 pipeline exposes PVT, Monte Carlo, DC OP health, AMS view binding,
behavioral smoke checks, and opt-in design-review export as independent,
offline receipts. Native simulator or signoff evidence is retained with its
original execution scope.
""",
}


def _slug(value: str) -> str:
    value = str(value).strip().replace("\\", "/").strip("/")
    if not value or ".." in value.split("/") or not _SLUG.fullmatch(value):
        raise ValueError("invalid document slug")
    return value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DocumentRegistry:
    """Index guides, rules, PDK summaries, workflows, and live runtime policy."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        docs_root: str | Path | None = None,
        settings: Any | None = None,
        home_dir: str | Path | None = None,
    ):
        default_root = Path(__file__).resolve().parents[1]
        self.root = Path(root or default_root).expanduser().resolve()
        self.docs_root = Path(docs_root or self.root).expanduser().resolve()
        self.settings = settings
        self.home_dir = Path(home_dir).expanduser().resolve() if home_dir is not None else None
        self._entries: dict[str, DocumentEntry] = {}
        self._stamp: tuple[Any, ...] | None = None
        self.refresh()

    @staticmethod
    def _is_pdk_schema_doc(path: Path) -> bool:
        if path.name.startswith("schema_"):
            return True
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(raw, dict) and "$schema" in raw and "pdk_id" not in raw

    def _pdk_slugs_for_file(self, path: Path) -> list[str]:
        slugs = [path.stem]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                pdk_id = raw.get("pdk_id")
                if isinstance(pdk_id, str) and pdk_id.strip() and pdk_id.strip() not in slugs:
                    slugs.append(pdk_id.strip())
        except (OSError, ValueError):
            pass
        return slugs

    def _watched_overlay_stamp(self) -> tuple[Any, ...]:
        """Fast mtime/size snapshot across repo PDK configs and user/project overlay roots."""
        user_overlay = analog_copilot_home(self.home_dir)
        project_overlay = self.root / ".analog-copilot"
        roots = [
            (self.docs_root / "configs" / "pdk", "*.json", False),
            (user_overlay / "pdk", "*.json", False),
            (user_overlay / "rules", "*.md", True),
            (user_overlay / "workflows", "*.md", True),
            (project_overlay / "pdk", "*.json", False),
            (project_overlay / "rules", "*.md", True),
            (project_overlay / "workflows", "*.md", True),
        ]
        items: list[Any] = [str(user_overlay), str(project_overlay)]
        for directory, pattern, recursive in roots:
            if not directory.is_dir():
                items.append((str(directory), False))
                continue
            try:
                dstat = directory.stat()
                items.append((str(directory), True, dstat.st_mtime_ns, dstat.st_ctime_ns))
            except OSError:
                items.append((str(directory), True))
            iterator = directory.rglob(pattern) if recursive else directory.glob(pattern)
            for path in sorted(iterator):
                try:
                    st = path.stat()
                    items.append((str(path), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size))
                except OSError:
                    items.append((str(path), None))
        return tuple(items)

    def refresh_if_changed(self) -> "DocumentRegistry":
        stamp = self._watched_overlay_stamp()
        if stamp != self._stamp:
            self.refresh()
        return self

    def _add_file(
        self,
        category: str,
        path: Path,
        *,
        slug: str | None = None,
        description: str = "",
        base_dir: Path | None = None,
    ) -> None:
        anchor = (base_dir or self.docs_root).resolve()
        try:
            resolved = path.resolve()
            relative = resolved.relative_to(anchor)
        except (OSError, ValueError):
            return
        stem = slug or relative.with_suffix("").as_posix()
        # Category roots are represented by the URI authority, so avoid
        # redundant ``guides/docs``, ``rules/rules``, and ``workflows/workflows`` segments.
        prefixes = {
            "guides": ("docs/",),
            "rules": ("rules/",),
            "workflows": ("workflows/",),
        }.get(category, ())
        for prefix in prefixes:
            if stem.startswith(prefix):
                stem = stem[len(prefix):]
                break
        try:
            normalized_slug = _slug(stem)
        except ValueError:
            return
        uri = f"{URI_PREFIX}{category}/{normalized_slug}"
        try:
            data = resolved.read_bytes()
        except OSError:
            return
        mime = "text/markdown" if resolved.suffix.lower() in {".md", ".markdown"} else "application/json"
        self._entries[uri] = DocumentEntry(
            uri=uri,
            name=normalized_slug,
            category=category,
            description=description or f"{category} document {normalized_slug}",
            mime_type=mime,
            path=resolved,
            sha256=_sha256(data),
        )

    def _index_overlay_root(self, overlay_root: Path, *, source_label: str) -> None:
        if not overlay_root.is_dir():
            return
        rules_dir = overlay_root / "rules"
        if rules_dir.is_dir():
            for path in sorted(rules_dir.rglob("*.md")):
                self._add_file(
                    "rules",
                    path,
                    description=f"Custom craftsmanship rule ({source_label})",
                    base_dir=rules_dir,
                )
        pdk_dir = overlay_root / "pdk"
        if pdk_dir.is_dir():
            for path in sorted(pdk_dir.glob("*.json")):
                if self._is_pdk_schema_doc(path):
                    continue
                for slug in self._pdk_slugs_for_file(path):
                    self._add_file(
                        "pdk",
                        path,
                        slug=slug,
                        description=f"Custom PDK v2 summary for {slug} ({source_label})",
                        base_dir=pdk_dir,
                    )
        workflows_dir = overlay_root / "workflows"
        if workflows_dir.is_dir():
            for path in sorted(workflows_dir.rglob("*.md")):
                self._add_file(
                    "workflows",
                    path,
                    description=f"Custom analog workflow ({source_label})",
                    base_dir=workflows_dir,
                )

    def _render_runtime_policy(self) -> str:
        payload = build_runtime_policy_payload(settings=self.settings, home_dir=self.home_dir)
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"

    def _skill_roots(self) -> list[Path]:
        if self.home_dir is None:
            return default_skill_roots(self.root)
        roots: list[Path] = []
        proj_override = (self.root / ".analog-copilot" / "skills").resolve()
        if proj_override.is_dir() and not proj_override.is_symlink():
            roots.append(proj_override)
        user_override = (self.home_dir / "skills").resolve()
        if user_override.is_dir() and not user_override.is_symlink() and user_override != proj_override:
            roots.append(user_override)
        roots.append((self.root / "skills").resolve())
        return roots

    def _render_skills_catalog(self) -> str:
        registry = SkillRegistry(self._skill_roots(), allow_override=True)
        skills = registry.catalog()["skills"]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in skills:
            stage = item.get("stage") or "general"
            grouped.setdefault(stage, []).append(item)
        stage_order = {name: idx for idx, name in enumerate(STAGES)}
        ordered_stages = sorted(grouped, key=lambda st: (stage_order.get(st, 999), st))
        lines = [
            "# Analog Copilot Skills Catalog",
            "",
            f"Installed skills: **{len(skills)}** (zero-vector progressive disclosure; includes `.analog-copilot/skills/` and `~/.analog-copilot/skills/` overrides).",
            "Call `skill_search(query=..., stage=...)` or `skill_read(name=..., resource=...)` on demand (`skill_read` returns full Markdown in 1 call by default, up to 32,000 chars).",
            "",
        ]
        for stage in ordered_stages:
            lines.append(f"## Stage: `{stage}`")
            lines.append("")
            for item in sorted(grouped[stage], key=lambda s: (not s.get("preferred", False), s["name"])):
                one_line = " ".join(str(item.get("description", "")).split())
                resources = registry.list_resources(item["name"])
                res_suffix = ""
                if resources:
                    res_list = ", ".join(f"`{res}`" for res in resources)
                    res_suffix = f" (resources: {res_list})"
                lines.append(f"- `{item['name']}`: {one_line}{res_suffix}")
            lines.append("")
        return "\n".join(lines)

    def refresh(self) -> "DocumentRegistry":
        self._entries.clear()
        # 1. Dynamic runtime policy & live skills catalog resources (always fresh on read).
        policy_uri = f"{URI_PREFIX}runtime/policy"
        self._entries[policy_uri] = DocumentEntry(
            uri=policy_uri,
            name="policy",
            category="runtime",
            description="Live Analog Copilot interaction mode, client prompt policy, and design-session guardrails (zero-restart)",
            mime_type="application/json",
            dynamic=self._render_runtime_policy,
        )
        skills_catalog_uri = f"{URI_PREFIX}skills/catalog"
        self._entries[skills_catalog_uri] = DocumentEntry(
            uri=skills_catalog_uri,
            name="catalog",
            category="skills",
            description="Dynamic stage-grouped catalog of installed native and override skills with sub-resources",
            mime_type="text/markdown",
            dynamic=self._render_skills_catalog,
        )

        # 2. Repository defaults.
        docs = self.docs_root / "docs"
        if docs.is_dir():
            for path in sorted(docs.rglob("*.md")):
                self._add_file("guides", path, description="Core Analog Copilot task guide")
        rules = self.docs_root / "rules"
        if rules.is_dir():
            for path in sorted(rules.rglob("*.md")):
                self._add_file("rules", path, description="Analog craftsmanship rule")
        for wf_dir in (
            self.docs_root / "workflows",
            self.docs_root / "skills" / "analog-copilot" / "workflows",
        ):
            if wf_dir.is_dir():
                for path in sorted(wf_dir.rglob("*.md")):
                    self._add_file("workflows", path, description="Analog Copilot workflow playbook", base_dir=wf_dir)
        pdk_root = self.docs_root / "configs" / "pdk"
        indexed_pdks: set[str] = set()
        if pdk_root.is_dir():
            for path in sorted(pdk_root.glob("*.json")):
                if self._is_pdk_schema_doc(path):
                    continue
                for slug in self._pdk_slugs_for_file(path):
                    self._add_file("pdk", path, slug=slug, description=f"PDK v2 summary for {slug}", base_dir=pdk_root)
                    indexed_pdks.add(slug)
        discovered_pdks = tuple(local_overrides.list_pdk_ids(self.root))
        for pdk in discovered_pdks:
            if pdk in indexed_pdks:
                continue
            path = pdk_root / f"{pdk}.json"
            if path.is_file():
                self._add_file("pdk", path, slug=pdk, description=f"PDK v2 summary for {pdk}", base_dir=pdk_root)
            else:
                # A deployment may keep the summaries outside the source tree.
                self._entries[f"{URI_PREFIX}pdk/{pdk}"] = DocumentEntry(
                    f"{URI_PREFIX}pdk/{pdk}", pdk, "pdk", f"PDK v2 summary for {pdk}", "application/json",
                    text=json.dumps({"pdk": pdk, "status": "summary_unavailable"}, sort_keys=True, indent=2) + "\n",
                )
        for slug, text in _PLAYBOOKS.items():
            uri = f"{URI_PREFIX}guides/{slug}"
            self._entries[uri] = DocumentEntry(
                uri, slug, "guides", "HITL and DesignDM playbook", "text/markdown",
                text=text, sha256=_sha256(text.encode("utf-8")),
            )
        # Optional external task guides via ANALOG_COPILOT_EXTRA_GUIDES (slug=/path:slug2=/path2 or /path1:/path2).
        external_guides: dict[str, Path] = {}
        raw_extra_guides = os.environ.get("ANALOG_COPILOT_EXTRA_GUIDES", "").strip()
        if raw_extra_guides:
            for item in raw_extra_guides.split(os.pathsep):
                entry = item.strip()
                if not entry:
                    continue
                if "=" in entry:
                    slug, raw_path = entry.split("=", 1)
                    slug = slug.strip()
                    path = Path(raw_path.strip()).expanduser()
                else:
                    path = Path(entry).expanduser()
                    slug = path.stem.replace("_", "-").lower()
                if slug and _SLUG.fullmatch(slug):
                    external_guides[slug] = path
        for slug, path in external_guides.items():
            if path.is_file():
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                uri = f"{URI_PREFIX}guides/{slug}"
                self._entries[uri] = DocumentEntry(
                    uri, slug, "guides", "Authoritative task guide", "text/markdown",
                    path=path.resolve(), sha256=_sha256(data),
                )

        # 3. User-level overrides (~/.analog-copilot or $ANALOG_COPILOT_HOME),
        #    followed by highest-priority project-level overrides (<root>/.analog-copilot).
        user_overlay = analog_copilot_home(self.home_dir)
        project_overlay = self.root / ".analog-copilot"
        self._index_overlay_root(user_overlay, source_label="user")
        if project_overlay.resolve() != user_overlay.resolve():
            self._index_overlay_root(project_overlay, source_label="project")
        self._stamp = self._watched_overlay_stamp()
        return self

    def entries(self, category: str | None = None) -> list[DocumentEntry]:
        self.refresh_if_changed()
        if category is not None and category not in _ALLOWED_CATEGORIES:
            raise ValueError(f"unknown document category: {category}")
        return sorted(
            (entry for entry in self._entries.values() if category is None or entry.category == category),
            key=lambda entry: entry.uri,
        )

    def list_resources(self, category: str | None = None) -> list[dict[str, Any]]:
        return [entry.descriptor() for entry in self.entries(category)]

    resources = list_resources
    list_documents = list_resources

    def list_templates(self) -> list[dict[str, Any]]:
        return [
            {
                "name": f"{category} documents",
                "uriTemplate": f"{URI_PREFIX}{category}/{{slug}}",
                "uri_template": f"{URI_PREFIX}{category}/{{slug}}",
                "description": f"On-demand {category} document",
                "mimeType": "application/json" if category in {"runtime", "pdk"} else "text/markdown" if category == "skills" else "text/plain",
            }
            for category in _ALLOWED_CATEGORIES
        ]

    resource_templates = list_templates

    def _canonical_uri(self, uri: str) -> tuple[str, str]:
        if not isinstance(uri, str):
            raise KeyError(f"unknown document URI: {uri}")
        normalized_uri = uri
        if uri.startswith(URI_PREFIX):
            normalized_uri = uri
        else:
            for legacy_prefix in LEGACY_URI_PREFIXES:
                if uri.startswith(legacy_prefix):
                    normalized_uri = URI_PREFIX + uri[len(legacy_prefix):]
                    break
            else:
                raise KeyError(f"unknown document URI: {uri}")
        parsed = urlparse(normalized_uri)
        category = parsed.netloc
        try:
            slug = _slug(parsed.path)
        except ValueError as exc:
            raise KeyError(f"unknown document URI: {uri}") from exc
        return f"{URI_PREFIX}{category}/{slug}", category

    def _entry(self, uri: str, *, refresh: bool = True) -> DocumentEntry:
        if refresh:
            self.refresh_if_changed()
        canonical, category = self._canonical_uri(uri)
        entry = self._entries.get(canonical)
        if entry is None or category not in _ALLOWED_CATEGORIES:
            raise KeyError(f"unknown document URI: {uri}")
        return entry

    def read(self, uri: str) -> str:
        entry = self._entry(uri)
        if entry.dynamic is not None:
            return entry.dynamic()
        if entry.text is not None:
            return entry.text
        if entry.path is None:
            raise KeyError(f"document has no source: {uri}")
        try:
            data = entry.path.read_bytes()
        except OSError as exc:
            raise KeyError(f"document is unavailable: {uri}") from exc
        if _sha256(data) != entry.sha256:
            # Reindex before returning changed content. This prevents stale
            # metadata from being presented as authoritative evidence.
            self.refresh()
            entry = self._entry(uri)
            data = entry.path.read_bytes() if entry.path else b""
        return data.decode("utf-8")

    read_resource = read

    def get(self, uri: str) -> dict[str, Any]:
        entry = self._entry(uri)
        text = self.read(uri)
        return entry.descriptor(rendered_text=text) | {"text": text}


def default_registry(
    root: str | Path | None = None,
    *,
    settings: Any | None = None,
    home_dir: str | Path | None = None,
) -> DocumentRegistry:
    return DocumentRegistry(root, settings=settings, home_dir=home_dir)


DocRegistry = DocumentRegistry
ResourceRegistry = DocumentRegistry


__all__ = [
    "CATEGORIES",
    "LEGACY_URI_PREFIXES",
    "URI_PREFIX",
    "DocumentEntry",
    "DocumentRegistry",
    "DocRegistry",
    "ResourceRegistry",
    "default_registry",
]
