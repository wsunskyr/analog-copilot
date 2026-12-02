import argparse
import asyncio
from copy import deepcopy
import getpass
import json
import os
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from pathlib import Path

import httpx

from . import __version__
from .settings import Settings
from .state import TERMINAL


def _run_topology(opts, settings):
    from .topology_library import TopologyLibrary

    library = TopologyLibrary.from_settings(settings)
    if opts.command == "topology-list":
        return {"topologies": library.search(opts.query, pdk=opts.pdk, family=opts.family, source_kind=opts.source_kind)}
    if opts.command == "topology-learn" and opts.step == "confirm":
        return library.confirm_learn_from_run(opts.proposal_id, approved_by=opts.approved_by, notes=opts.notes)

    options = {"family": opts.family, "tags": opts.tags, "contract": opts.contract}
    if opts.command == "topology-learn":
        return library.propose_learn_from_run(opts.run_id, base=opts.base, **options)

    options.update(subckt=opts.subckt, pdk=opts.pdk)
    approved_by, preview_sha256 = opts.approved_by, opts.preview_sha256
    if opts.yes:
        if not approved_by or not preview_sha256:
            raise ValueError("--yes requires --approved-by and --preview-sha256 from an earlier preview")
    else:
        if preview_sha256 is not None:
            raise ValueError("--preview-sha256 requires --yes")
        preview = library.import_user_design(opts.path, **options)
        if not opts.interactive:
            return preview
        print(json.dumps(preview, indent=2, ensure_ascii=False), file=sys.stderr)
        print("Approve this topology import? [y/N] ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().casefold() not in {"y", "yes"}:
            return preview
        if approved_by is None:
            print("Enter approver name > ", end="", file=sys.stderr, flush=True)
            approved_by = sys.stdin.readline().strip()
        preview_sha256 = preview["preview_sha256"]
    return library.import_user_design(opts.path, approved_by=approved_by, preview_sha256=preview_sha256,
                                      notes=opts.notes, **options)


def _prompt(label, default=None):
    print(f"{label}{f' [{default}]' if default is not None else ''} > ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip() or default


def _show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), file=sys.stderr)


def _openapi_snapshot(root: Path) -> dict:
    """Build the local FastAPI schema without starting a service or network."""
    from .app import create_app

    with TemporaryDirectory(prefix="analog-copilot-openapi-") as temporary:
        temporary_root = Path(temporary)
        settings = Settings(
            root=root,
            data_dir=temporary_root / "runtime",
            api_token="",
        )
        return create_app(settings, []).openapi()


def _add_harness_options(command):
    """Add the common offline attachment controls to a Harness action parser."""
    command.add_argument("harness", nargs="?", metavar="HARNESS",
                         help="opencode, codex, claude, gemini or antigravity")
    command.add_argument("--home-dir", type=Path, help="Isolated home directory used by the Harness")
    command.add_argument("--project-dir", type=Path, help="Project directory receiving project-scoped MCP config")
    command.add_argument("--base-url", default=None, help="Local Analog Copilot base URL")
    command.add_argument("--endpoint", default="auto", choices=("auto", "mcp", "aai", "/mcp", "/api/aai/mcp"),
                         help="MCP endpoint path, or auto")
    command.add_argument("--token-env", default="ANALOG_COPILOT_API_TOKEN", metavar="ENV",
                         help="Environment variable referenced by the generated Bearer header")
    command.add_argument("--auth", dest="auth_mode", choices=("env", "inline-loopback"), default="env",
                         help="Authorization mode: env variable reference (default) or inline-loopback static token (home scope + loopback only)")
    command.add_argument("--token-file", type=Path, default=None,
                         help="Optional token file read when --auth inline-loopback is selected")
    command.add_argument("--purge-legacy-instruction-markers", action="store_true",
                         help="Opt-in: strip legacy marker blocks from non-symlinked instruction files")
    command.add_argument("--no-hooks", action="store_true", help="Pure MCP mode without optional hooks")
    command.add_argument("--scope", choices=("auto", "project", "home"), default="auto",
                         help="Write project-local or user-level configuration")
    command.add_argument("--dry-run", action="store_true", help="Print a plan without writing files")
    command.add_argument("--non-interactive", action="store_true", help="Do not ask a TTY selector")
    command.add_argument("--instruction-filename", help="Legacy Gemini/Antigravity instruction filename")
    command.add_argument("--config-path", type=Path, help="Override the Harness MCP configuration path")


def _run_harness(opts, parser):
    from .harness_attach import HarnessAttachError, HarnessAttachment, list_harnesses

    action = getattr(opts, "harness_action", None) or getattr(opts, "attach_action", None)
    selected = getattr(opts, "harness", None)
    if action is None and selected in {"list", "plan", "dry-run", "apply", "doctor", "detach", "uninstall", "attach"}:
        action, selected = selected, None
    if action is None:
        if not opts.non_interactive and sys.stdin.isatty():
            names = [entry["name"] for entry in list_harnesses()]
            selected = _prompt(f"Harness ({', '.join(names)}, all)", "all")
            action = _prompt("Action (list, plan, apply, doctor, detach)", "apply")
            if selected.casefold() in {"", "all"}:
                selected = None
        else:
            action = "list"
    action = {"dry-run": "plan", "uninstall": "detach", "attach": "apply"}.get(action, action)
    if action == "list":
        print(json.dumps(list_harnesses(), ensure_ascii=False, indent=2))
        return
    try:
        attachment = HarnessAttachment(
            home_dir=opts.home_dir,
            project_dir=opts.project_dir,
            base_url=opts.base_url or "http://127.0.0.1:18440",
            endpoint=opts.endpoint,
            token_env=opts.token_env,
            no_hooks=opts.no_hooks,
            scope=opts.scope,
            instruction_filename=opts.instruction_filename,
            config_path=opts.config_path,
            auth_mode=opts.auth_mode,
            token_file=opts.token_file,
            purge_legacy_instruction_markers=opts.purge_legacy_instruction_markers,
        )
        if action == "plan":
            value = attachment.plan(selected)
        elif action == "apply":
            value = attachment.apply(selected, dry_run=opts.dry_run)
        elif action == "doctor":
            value = attachment.doctor(selected)
        elif action == "detach":
            value = attachment.detach(selected, dry_run=opts.dry_run)
        else:
            parser.error(f"unknown harness action: {action}")
            return
    except (HarnessAttachError, OSError, ValueError) as exc:
        parser.error(str(exc))
        return
    print(json.dumps(value, ensure_ascii=False, indent=2))
    if value.get("status") in {"issues", "failed"}:
        sys.exit(2)


def _complete_candidate(session):
    candidates = {row["pdk_id"]: row for row in session.inventory["pdk_candidates"]}
    if not candidates or not (choice := _prompt(f"Fill in a scanned candidate ({', '.join(candidates)}, optional)")):
        return None
    if choice not in candidates:
        raise ValueError("Select a candidate from the current scan")
    row = candidates[choice]
    config = deepcopy(row["config"])
    config["pdk_id"] = session.spec.pdk_id
    unresolved = set(row["unresolved_fields"])
    fields = ["oa_tech_lib", "default_metal_stack", "supported_stacks", "layermap", "pin_layers", "routing_layers",
              "spectre.model_file", "spectre.default_section", "pv", "cdf"]
    for field in fields:
        if field not in unresolved and not any(name.startswith(field + ".") for name in unresolved):
            continue
        section, separator, key = field.partition(".")
        destination, key = (config[section], key) if separator else (config, section)
        existing = destination.get(key)
        value = _prompt(f"{field} (JSON)", json.dumps(existing, ensure_ascii=False))
        destination[key] = json.loads(value)
    if section := config["spectre"]["default_section"]:
        config["spectre"]["sections"] = sorted({*config["spectre"]["sections"], section})
    techlibs = row["evidence"]["oa_techlibs"]
    library = _prompt("OA library directory", techlibs[0] if len(techlibs) == 1 else None)
    config["oa"] = {"library_path": library, "techfile_path": _prompt("OA tech.db path", f"{library}/tech.db" if library else None)}
    for field in ("device_targets", "dspf"):
        if value := _prompt(f"{field} (optional JSON)"):
            config[field] = json.loads(value)
    return config


def _run_onboard(opts, settings):
    from .onboarding import (OnboardingError, OnboardingService, OnboardingSpec, _ImportCommit, _ImportPreview,
                             _IMPORT_LIMIT, _read_json)
    from .topology_library import TopologyLibrary

    interactive = opts.spec is None and not opts.commit and sys.stdin.isatty()
    service = OnboardingService(settings, TopologyLibrary.from_settings(settings))
    if opts.resume:
        session = service.get(opts.resume)
    elif opts.spec:
        spec = OnboardingSpec.model_validate(_read_json(opts.spec))
        if opts.commit:
            session = service.find_approval(spec, opts.expect_plan_sha256)
        else:
            session = service.create(spec)
    elif interactive:
        hosts = sorted(settings.onboarding_host_profiles)
        if not hosts:
            raise OnboardingError(422, "Configure a site host profile before running onboarding")
        host = _prompt(f"Site host ({', '.join(hosts)})", hosts[0])
        bridges = sorted(name for name, bridge in settings.onboarding_bridge_profiles.items()
                         if bridge["host_profile"] == host)
        bridge = _prompt(f"Virtuoso bridge ({', '.join(bridges)}, optional)") if bridges else None
        session = service.create(OnboardingSpec(site_id=_prompt("Site ID"), pdk_id=_prompt("PDK ID"),
                                                host_profile=host, bridge_profile=bridge,
                                                scope=_prompt("Scope (spectre_baseline or analog_pv)", "spectre_baseline")))
    else:
        raise OnboardingError(422, "Use --spec or --resume when standard input is not a TTY")

    if opts.commit:
        return service.commit(session.id, session.revision, opts.expect_plan_sha256)
    if session.state == "created":
        session = service.scan(session.id, session.revision)
    if interactive and session.state == "scanned":
        _show({key: session.inventory[key] for key in ("pdk_candidates", "tools", "bridge")})
        path = _prompt("Edited PDK declaration JSON path (optional)")
        declaration = _read_json(Path(path)) if path else _complete_candidate(session)
        if declaration is not None:
            session = service.update_profile(session.id, session.revision, declaration)
    if session.state == "scanned":
        session = service.validate(session.id, session.revision)
    if not interactive:
        return session.model_dump()
    if session.state == "validated":
        _show({key: session.model_dump()[key] for key in ("id", "plan_sha256", "config_sha256", "admission_sha256")})
        if _prompt("Commit this profile? Type yes", "no").casefold() != "yes":
            return session.model_dump()
        receipt = service.commit(session.id, session.revision, session.plan_sha256)
    else:
        receipt = session.model_dump()
    if path := _prompt("Historical project file (optional)"):
        source = Path(path)
        with source.open("rb") as stream:
            content = stream.read(_IMPORT_LIMIT + 1)
        if len(content) > _IMPORT_LIMIT:
            raise OnboardingError(413, "Historical file exceeds 16 MiB")
        preview = service.preview_import(session.id, _ImportPreview(
            filename=source.name, content_utf8=content.decode("utf-8"), subckt=_prompt("Subcircuit (optional)"),
            verification_tier=_prompt("Verification tier (draft or verified)")))
        _show(preview)
        if _prompt("Commit this historical import? Type yes", "no").casefold() == "yes":
            receipt = {**receipt, "historical_import": service.commit_import(session.id, _ImportCommit(
                import_id=preview["import_id"], preview_sha256=preview["preview_sha256"]), getpass.getuser())}
    return receipt


def _run_kb(opts, settings):
    from .cadence_assets import AssetStore
    from .doc_registry import DocumentRegistry
    from .kb_engine import LocalKBEngine

    scope = "project" if getattr(opts, "project", False) else "user"
    engine = LocalKBEngine(root=settings.root, user_kb_dir=opts.kb_dir)
    if opts.kb_action == "import":
        return engine.import_path(
            opts.path,
            category=opts.category,
            pdk=opts.pdk,
            tags=tuple(opts.tags or ()),
            scope=scope,
            root=settings.root,
        )
    if opts.kb_action == "search":
        docs = DocumentRegistry(settings.root)
        docs.settings = settings
        assets = AssetStore(settings.root)
        return engine.search(
            opts.query,
            scope=opts.scope,
            category=opts.category,
            pdk=opts.pdk,
            entity=opts.entity,
            limit=opts.limit,
            settings=settings,
            doc_registry=docs,
            asset_store=assets,
            root=settings.root,
        )
    if opts.kb_action == "read":
        docs = DocumentRegistry(settings.root)
        docs.settings = settings
        assets = AssetStore(settings.root)
        return engine.read(
            opts.item_id,
            offset=opts.offset,
            max_chars=opts.max_chars,
            neighbors_depth=opts.neighbors_depth,
            settings=settings,
            doc_registry=docs,
            asset_store=assets,
            root=settings.root,
        )
    if opts.kb_action == "remove":
        return engine.remove(opts.item_id, scope=scope, root=settings.root)
    return engine.status(root=settings.root)


def _run_mode(opts, settings):
    from .interaction_mode import build_runtime_policy_payload, resolve_interaction_mode, set_runtime_mode

    if opts.mode in ("interactive", "autonomous"):
        written = set_runtime_mode(opts.mode, home_dir=opts.home_dir)
        resolved = resolve_interaction_mode(data_dir=settings.data_dir, settings=settings, home_dir=opts.home_dir)
        return {**written, "effective": resolved, "policy": build_runtime_policy_payload(settings=settings, home_dir=opts.home_dir)}
    resolved = resolve_interaction_mode(data_dir=settings.data_dir, settings=settings, home_dir=opts.home_dir)
    return {"effective": resolved, "policy": build_runtime_policy_payload(settings=settings, home_dir=opts.home_dir)}


def _unwrap_exceptions(exc: BaseException) -> list[BaseException]:
    """Collect nested causes and BaseExceptionGroup leaves without cycles."""
    found: list[BaseException] = []
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        found.append(current)
        sub = getattr(current, "exceptions", None)
        if isinstance(sub, (list, tuple)):
            for child in reversed(sub):
                if isinstance(child, BaseException):
                    stack.append(child)
        if isinstance(current.__cause__, BaseException):
            stack.append(current.__cause__)
        if isinstance(current.__context__, BaseException):
            stack.append(current.__context__)
    return found


def _format_daemon_error(exc: BaseException, *, port: int, command: str, base_url: str | None = None) -> str:
    """Return a concise, single-line actionable error for dead/unreachable/unauthorized daemons."""
    url = (base_url or f"http://127.0.0.1:{port}").rstrip("/")
    chain = _unwrap_exceptions(exc)

    for item in chain:
        if isinstance(item, httpx.HTTPStatusError):
            status = item.response.status_code
            if status in (401, 403):
                return (
                    f"Authentication failed (HTTP {status}) connecting to Analog Copilot at {url}. "
                    "Check ANALOG_COPILOT_API_TOKEN or .runtime/api-token."
                )
            detail = ""
            try:
                body = item.response.json()
                if isinstance(body, dict):
                    raw_detail = body.get("detail") or body.get("error") or body.get("message")
                    detail = json.dumps(raw_detail, ensure_ascii=False) if isinstance(raw_detail, (dict, list)) else str(raw_detail or "")
            except ValueError:
                detail = (item.response.text or "").strip()
            detail = " ".join(detail.split())[:220] or item.response.reason_phrase or "request failed"
            return f"Analog Copilot daemon returned HTTP {status} for '{command}' at {url}: {detail}"

    for item in chain:
        if isinstance(item, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError)):
            reason = " ".join(str(item).split())[:160] or "connection refused"
            return (
                f"Analog Copilot daemon is unreachable at {url} ({reason}). "
                "Start it with 'analog-copilot serve' or verify ANALOG_COPILOT_URL / ANALOG_COPILOT_PORT."
            )

    for item in chain:
        if isinstance(item, httpx.TimeoutException):
            return f"Timed out contacting Analog Copilot daemon at {url} during '{command}'."

    for item in chain:
        if isinstance(item, httpx.HTTPError):
            reason = " ".join(str(item).split())[:200] or type(item).__name__
            return f"HTTP error communicating with Analog Copilot at {url} during '{command}': {reason}"

    for item in chain:
        if isinstance(item, OSError):
            reason = " ".join(str(item).split())[:180] or type(item).__name__
            return (
                f"Analog Copilot daemon is unreachable at {url} ({reason}). "
                "Start it with 'analog-copilot serve' or verify ANALOG_COPILOT_URL / ANALOG_COPILOT_PORT."
            )

    leaf = chain[-1] if chain else exc
    reason = " ".join(str(leaf).split())[:220] or type(leaf).__name__
    return f"Analog Copilot '{command}' failed against {url}: {type(leaf).__name__}: {reason}"


def _job_recency_key(job: dict) -> tuple[int, float, str, str]:
    raw_ts = job.get("updated") if job.get("updated") is not None else job.get("created")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return (2, float(raw_ts), "", str(job.get("id") or ""))
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            return (2, float(raw_ts.strip()), "", str(job.get("id") or ""))
        except ValueError:
            return (1, 0.0, raw_ts.strip(), str(job.get("id") or ""))
    return (0, 0.0, "", str(job.get("id") or ""))


def _summarize_status_jobs(raw_jobs: list, *, limit: int = 10) -> dict:
    jobs = [job for job in (raw_jobs or []) if isinstance(job, dict)]
    by_status: dict[str, int] = {}
    for job in jobs:
        st = str(job.get("status") or "unknown")
        by_status[st] = by_status.get(st, 0) + 1
    ordered = sorted(jobs, key=_job_recency_key, reverse=True)
    compact = [
        {
            "id": job.get("id"),
            "tool": job.get("tool"),
            "status": job.get("status"),
            "updated": job.get("updated"),
        }
        for job in ordered[:limit]
    ]
    return {
        "jobs_total": len(jobs),
        "jobs_by_status": dict(sorted(by_status.items())),
        "jobs_truncated": len(jobs) > len(compact),
        "jobs": compact,
    }


def _offline_status_summary(settings: Settings) -> dict:
    from .app import PDK_SETUP_HINT, _available_pdk_ids
    from .interaction_mode import resolve_interaction_mode
    from .kb_engine import LocalKBEngine

    mode_info = resolve_interaction_mode(data_dir=settings.data_dir, settings=settings)
    kb_summary = LocalKBEngine(root=settings.root).status(root=settings.root)
    pdk_profiles = _available_pdk_ids(settings)
    payload = {
        "status": "offline",
        "service": "analog-copilot",
        "version": __version__,
        "deployment_mode": settings.resolved_deployment_mode,
        "execution_backend": settings.execution_backend,
        "host_id": settings.effective_host_id,
        "interaction_mode": mode_info["interaction_mode"],
        "interaction_mode_source": mode_info["source"],
        "suppress_user_prompt": mode_info["suppress_user_prompt"],
        "pdk_profiles": pdk_profiles,
        "kb": kb_summary,
    }
    if not pdk_profiles:
        payload["pdk_setup_hint"] = PDK_SETUP_HINT
    return payload


def main():
    parser = argparse.ArgumentParser(
        description="Analog Copilot v1.0: pure cross-Harness analog IC MCP gateway, durable EDA jobs, and local KB/KG engine"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    harness = sub.add_parser("harness", help="Plan, attach, inspect or detach an offline MCP Harness adapter")
    harness.set_defaults(harness_action=None, non_interactive=False, dry_run=False, no_hooks=False, endpoint="auto",
                         token_env="ANALOG_COPILOT_API_TOKEN", home_dir=None, project_dir=None, base_url=None,
                         instruction_filename=None, config_path=None, scope="auto",
                         auth_mode="env", token_file=None, purge_legacy_instruction_markers=False)
    harness.add_argument("--non-interactive", action="store_true", help="Do not ask a TTY selector")
    harness_actions = harness.add_subparsers(dest="harness_action")
    harness_actions.add_parser("list", help="List first-class Harness adapters").set_defaults(
        harness=None, non_interactive=True, dry_run=False, no_hooks=False, endpoint="auto",
        token_env="ANALOG_COPILOT_API_TOKEN", home_dir=None, project_dir=None, base_url=None,
        instruction_filename=None, config_path=None, scope="auto",
        auth_mode="env", token_file=None, purge_legacy_instruction_markers=False)
    for action_name, help_text in (
        ("plan", "Show the attachment plan without writing"),
        ("apply", "Apply an idempotent attachment"),
        ("attach", "Apply an idempotent attachment (alias for apply)"),
        ("doctor", "Check local attachment files"),
        ("detach", "Remove this adapter's MCP entries and optional hook"),
        ("uninstall", "Remove this adapter's MCP entries and optional hook (alias for detach)"),
    ):
        action_parser = harness_actions.add_parser(action_name, help=help_text)
        _add_harness_options(action_parser)
    harness_dry = harness_actions.add_parser("dry-run", help="Alias for plan")
    _add_harness_options(harness_dry)
    attach = sub.add_parser("attach", help="Apply one offline Harness adapter (alias for harness apply)")
    attach.set_defaults(attach_action="apply")
    _add_harness_options(attach)

    mode_cmd = sub.add_parser("mode", help="Inspect or live-switch interaction_mode (interactive | autonomous) without restarting")
    mode_cmd.add_argument("mode", nargs="?", default="status", choices=("status", "interactive", "autonomous"))
    mode_cmd.add_argument("--home-dir", type=Path, default=None, help="Override ~/.analog-copilot home directory")

    kb_cmd = sub.add_parser("kb", help="Manage decoupled user/project local documents (PDF/MD/TXT) and Knowledge Graphs (JSON/YAML)")
    kb_sub = kb_cmd.add_subparsers(dest="kb_action", required=True)
    kb_import = kb_sub.add_parser("import", help="Import PDF, Markdown, TXT, JSON/YAML Knowledge Graph, or directory")
    kb_import.add_argument("path", type=Path)
    kb_import.add_argument("--kb-dir", type=Path, default=None, help="Explicit KB storage directory")
    kb_import.add_argument("--project", action="store_true", help="Write into project .analog-copilot/kb/ instead of ~/.analog-copilot/kb/")
    kb_import.add_argument("--category", default="user")
    kb_import.add_argument("--pdk", default=None)
    kb_import.add_argument("--tag", action="append", dest="tags", default=[])
    kb_search = kb_sub.add_parser("search", help="Search local user/project KB and Knowledge Graph")
    kb_search.add_argument("query")
    kb_search.add_argument("--kb-dir", type=Path, default=None)
    kb_search.add_argument("--project", action="store_true")
    kb_search.add_argument("--scope", default="all", choices=("all", "user", "vendor", "graph", "rules", "pdk"))
    kb_search.add_argument("--category", default=None)
    kb_search.add_argument("--pdk", default=None)
    kb_search.add_argument("--entity", default=None)
    kb_search.add_argument("--limit", type=int, default=8)
    kb_read = kb_sub.add_parser("read", help="Read an imported document chunk/source or Knowledge Graph entity/rule")
    kb_read.add_argument("item_id")
    kb_read.add_argument("--kb-dir", type=Path, default=None)
    kb_read.add_argument("--project", action="store_true")
    kb_read.add_argument("--offset", type=int, default=0)
    kb_read.add_argument("--max-chars", type=int, default=4000)
    kb_read.add_argument("--neighbors-depth", type=int, default=1)
    kb_status = kb_sub.add_parser("status", help="Show local KB and Knowledge Graph statistics")
    kb_status.add_argument("--kb-dir", type=Path, default=None)
    kb_status.add_argument("--project", action="store_true")
    kb_remove = kb_sub.add_parser("remove", help="Remove a document or KG item by ID")
    kb_remove.add_argument("item_id")
    kb_remove.add_argument("--kb-dir", type=Path, default=None)
    kb_remove.add_argument("--project", action="store_true")

    sub.add_parser("serve", help="Serve Analog Copilot jobs, retrieval, and MCP on loopback")
    sub.add_parser("mcp", help="Expose a stdio MCP proxy to the running service")
    sub.add_parser("tools")
    status = sub.add_parser("status", help="Inspect PDK/EDA/interaction_mode health and jobs, or one job receipt")
    status.add_argument("job_id", nargs="?")
    status.add_argument("--offline", action="store_true", help="Report local PDK/KB/mode status without contacting the daemon")
    cancel = sub.add_parser("cancel")
    cancel.add_argument("job_id")
    invoke = sub.add_parser("call")
    invoke.add_argument("tool")
    invoke.add_argument("--args", default="{}", help="JSON object or @path.json")
    invoke.add_argument("--run-id")
    invoke.add_argument("--idempotency-key")
    invoke.add_argument("--interaction-mode", choices=("interactive", "autonomous"), default=None)
    invoke.add_argument("--wait", action="store_true")
    invoke.add_argument("--timeout", type=int, default=900)
    bootstrap = sub.add_parser("bootstrap", help="Discover EDA and PDK inputs and write local drafts")
    bootstrap.add_argument("--out-dir", required=True, type=Path, help="New or empty local output directory")
    bootstrap.add_argument("--scan-root", action="append", default=[], metavar="PATH", help="Absolute host scan root (repeatable)")
    bootstrap.add_argument("--pdk-root", action="append", default=[], metavar="PATH", help="Explicit absolute PDK root (repeatable)")
    bootstrap.add_argument("--ssh-alias", help="Inspect a configured SSH host instead of the local filesystem")
    bootstrap.add_argument("--remote-root", help="Override the draft's dedicated job directory on the target host")
    bootstrap.add_argument("--max-depth", type=int, default=8, help="Maximum directory depth beneath each scan root")
    onboard = sub.add_parser("onboard", help="Preview or approve a site PDK admission",
                             epilog="Set EDASTACK_PDK_CONFIG_DIR to the site configuration directory before approval.")
    source = onboard.add_mutually_exclusive_group()
    source.add_argument("--resume", metavar="ID")
    source.add_argument("--spec", type=Path, metavar="SITE_JSON")
    onboard.add_argument("--commit", action="store_true")
    onboard.add_argument("--expect-plan-sha256", metavar="HEX")
    compliance = sub.add_parser("compliance-check", help="Audit tracked paths and verify a vendor-stripped export")
    compliance.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="Git worktree to audit")
    compliance.add_argument("--check", action="store_true", help="Check tracked core files (also done for export and verification)")
    compliance.add_argument("--json", action="store_true", help="Print the complete machine-readable audit")
    compliance.add_argument("--export-clean-tree", type=Path, metavar="DIR", help="Export the audited core into a new or empty directory")
    compliance.add_argument("--verify-stripped", type=Path, metavar="DIR", help="Match and cold-boot an audited stripped tree")
    parity = sub.add_parser("parity-check", help="Regenerate or verify the tracked OpenAPI snapshot")
    parity.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="Repository root")
    parity.add_argument("--write", action="store_true", help="Write reference/openapi.json from the local app schema")
    parity.add_argument("--check", action="store_true", help="Fail when reference/openapi.json differs from the local app schema")
    topology_list = sub.add_parser("topology-list", help="Search the local reference topology catalog")
    topology_list.add_argument("--query", default="")
    for field in ("pdk", "family", "source-kind"):
        topology_list.add_argument(f"--{field}")
    topology_import = sub.add_parser("topology-import", help="Preview or approve a local CDL/SPICE, Spectre or OA JSON export")
    topology_import.add_argument("path", type=Path)
    topology_import.add_argument("--subckt")
    topology_import.add_argument("--pdk")
    approval = topology_import.add_mutually_exclusive_group()
    approval.add_argument("--interactive", action="store_true", help="Display the preview and prompt for approval")
    approval.add_argument("--yes", action="store_true", help="Approve a previously reviewed preview hash")
    topology_import.add_argument("--preview-sha256")
    topology_import.add_argument("--approved-by")
    topology_import.add_argument("--notes", default="")
    topology_learn = sub.add_parser("topology-learn", help="Propose or approve a topology derived from a verified run")
    learn = topology_learn.add_subparsers(dest="step", required=True)
    propose = learn.add_parser("propose", help="Show a proposed topology, evidence and diff")
    propose.add_argument("run_id")
    propose.add_argument("--base", help="Name or content SHA-256 of the comparison topology")
    confirm = learn.add_parser("confirm", help="Reverify and publish an approved proposal")
    confirm.add_argument("proposal_id")
    confirm.add_argument("--approved-by", required=True)
    confirm.add_argument("--notes", default="")
    for command in (topology_import, propose):
        command.add_argument("--family")
        command.add_argument("--tag", action="append", dest="tags", default=[])
        command.add_argument("--contract", type=json.loads, help="Verification contract as a JSON object")
    opts = parser.parse_args()
    if opts.command == "parity-check":
        root = opts.root.resolve()
        generated = _openapi_snapshot(root)
        target = root / "reference" / "openapi.json"
        if opts.write:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(generated, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"OpenAPI snapshot written to {target}")
        if opts.check or not opts.write:
            try:
                current = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                parser.error(f"Cannot read {target}: {exc}")
            if current != generated:
                print(f"OpenAPI parity failed: {target}", file=sys.stderr)
                sys.exit(2)
            print(f"OpenAPI parity passed: {target}")
        return
    if opts.command == "bootstrap":
        from .bootstrap_probe import bootstrap as probe

        try:
            report = probe(opts.out_dir, scan_roots=opts.scan_root, pdk_roots=opts.pdk_root, ssh_alias=opts.ssh_alias,
                           remote_root=opts.remote_root, max_depth=opts.max_depth)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            bootstrap.error(str(exc))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    if opts.command == "compliance-check":
        from .compliance_audit import run_compliance

        try:
            report = run_compliance(opts.root, export_dir=opts.export_clean_tree, verify_dir=opts.verify_stripped)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            report = {"status": "failed", "operation_error": str(exc)}
        if opts.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"Compliance audit {report['status']}")
            for category, count in report.get("counts", {}).items():
                print(f"  {category}: {count}")
            for finding in report.get("findings", []):
                line = f":{finding['line']}" if "line" in finding else ""
                print(f"  {finding['path']}{line} {finding['rule']}")
            if "operation_error" in report:
                print(f"  {report['operation_error']}")
            if "exported_files" in report:
                print(f"  Exported {report['exported_files']} files")
            if "stripped_verification" in report:
                verified = report["stripped_verification"]
                print(f"  Stripped startup verified {verified['native_tools']} native tools and {verified['project_skills']} project skills")
        if report["status"] != "passed":
            sys.exit(2)
        return
    if opts.command in {"harness", "attach"}:
        _run_harness(opts, parser)
        return
    try:
        settings = Settings.load()
    except ValueError as exc:
        parser.error(str(exc))
        return
    service_url = settings.service_url
    if opts.command == "mode":
        try:
            out = _run_mode(opts, settings)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if opts.command == "kb":
        try:
            out = _run_kb(opts, settings)
        except (KeyError, OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if opts.command == "onboard":
        from .onboarding import OnboardingError

        if opts.commit:
            if not (opts.resume or opts.spec) or not re.fullmatch(r"[0-9a-f]{64}", opts.expect_plan_sha256 or ""):
                onboard.error("--commit requires --resume or --spec and --expect-plan-sha256 HEX")
        elif opts.expect_plan_sha256:
            onboard.error("--expect-plan-sha256 requires --commit")
        try:
            result = _run_onboard(opts, settings)
        except OnboardingError as exc:
            _show(exc.detail)
            sys.exit(2)
        except (OSError, ValueError, KeyError) as exc:
            onboard.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if opts.command.startswith("topology-"):
        try:
            result = _run_topology(opts, settings)
        except (KeyError, OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if opts.command == "serve":
        import uvicorn
        from .app import create_app

        host = os.environ.get("ANALOG_COPILOT_HOST") or os.environ.get("EDASTACK_HOST") or settings.host or "127.0.0.1"
        uvicorn.run(create_app(settings), host=host, port=settings.port, access_log=False)
        return
    if opts.command == "mcp":
        from .mcp_server import stdio_proxy

        try:
            asyncio.run(stdio_proxy(settings))
        except KeyboardInterrupt:
            sys.exit(130)
        except BaseException as exc:
            if isinstance(exc, SystemExit):
                raise
            print(f"Error: {_format_daemon_error(exc, port=settings.port, command='mcp', base_url=service_url)}", file=sys.stderr)
            sys.exit(2)
        return
    if opts.command == "status" and opts.offline:
        print(json.dumps(_offline_status_summary(settings), indent=2, ensure_ascii=False))
        return
    headers = {"Authorization": "Bearer " + settings.api_token}
    if opts.command == "call" and getattr(opts, "interaction_mode", None):
        headers["X-Analog-Copilot-Interaction-Mode"] = opts.interaction_mode
    try:
        with httpx.Client(base_url=service_url, headers=headers, timeout=60) as client:
            if opts.command == "tools":
                response = client.get("/api/tools")
            elif opts.command == "status":
                if opts.job_id:
                    response = client.get("/api/jobs/" + opts.job_id)
                else:
                    try:
                        health_resp = client.get("/api/health")
                        jobs_resp = client.get("/api/jobs")
                        health_resp.raise_for_status()
                        jobs_resp.raise_for_status()
                        from .kb_engine import LocalKBEngine

                        job_summary = _summarize_status_jobs(jobs_resp.json().get("jobs", []), limit=10)
                        merged = {
                            **health_resp.json(),
                            "kb": LocalKBEngine(root=settings.root).status(root=settings.root),
                            **job_summary,
                        }
                        print(json.dumps(merged, indent=2, ensure_ascii=False))
                        return
                    except httpx.HTTPStatusError as exc:
                        print(
                            f"Error: {_format_daemon_error(exc, port=settings.port, command='status', base_url=service_url)}",
                            file=sys.stderr,
                        )
                        sys.exit(2)
                    except (httpx.HTTPError, OSError) as exc:
                        offline = _offline_status_summary(settings)
                        offline["daemon_url"] = service_url
                        offline["daemon_error"] = _format_daemon_error(
                            exc, port=settings.port, command="status", base_url=service_url
                        )
                        print(json.dumps(offline, indent=2, ensure_ascii=False))
                        return
            elif opts.command == "cancel":
                response = client.post("/api/jobs/" + opts.job_id + "/cancel")
            else:
                arguments = json.loads(Path(opts.args[1:]).read_text() if opts.args.startswith("@") else opts.args)
                if opts.interaction_mode and "interaction_mode" not in arguments:
                    arguments["interaction_mode"] = opts.interaction_mode
                response = client.post(
                    "/api/tools/" + opts.tool,
                    json={"arguments": arguments, "run_id": opts.run_id, "idempotency_key": opts.idempotency_key},
                )
            response.raise_for_status()
            value = response.json()
            if opts.command == "call" and opts.wait:
                deadline = time.monotonic() + opts.timeout
                job_id = value["job_id"]
                while time.monotonic() < deadline:
                    response = client.get("/api/jobs/" + job_id)
                    response.raise_for_status()
                    value = response.json()
                    if value["status"] in TERMINAL:
                        break
                    time.sleep(0.5)
                else:
                    print(json.dumps({"job_id": job_id, "status": "pending", "message": "Wait deadline reached; job is still tracked"}))
                    sys.exit(3)
            print(json.dumps(value, indent=2, ensure_ascii=False))
            if value.get("status") in ("failed", "cancelled", "interrupted") or (value.get("observation") or {}).get("verification_status") == "failed":
                sys.exit(2)
    except (httpx.HTTPError, OSError) as exc:
        print(f"Error: {_format_daemon_error(exc, port=settings.port, command=opts.command, base_url=service_url)}", file=sys.stderr)
        sys.exit(2)
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"Error: Invalid arguments or response for '{opts.command}': {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
