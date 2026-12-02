"""Offline, conflict-free MCP pipe attachments for supported AI Harnesses.

The attachment layer owns only namespaced MCP server entries (plus optional
hooks and DSH patches). It never modifies instruction Markdown files
(``AGENTS.md``, ``GEMINI.md``, ``CLAUDE.md``) unless legacy marker cleanup is
explicitly requested via ``purge_legacy_instruction_markers=True`` on a
non-symlinked file. No operation in this module starts a service or probes the
network.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


SCHEMA_VERSION = 1
DEFAULT_BASE_URL = "http://127.0.0.1:18440"
DEFAULT_TOKEN_ENV = "ANALOG_COPILOT_API_TOKEN"
DEFAULT_ENDPOINT = "/mcp"
DEFAULT_AUTH_MODE = "env"
AUTH_MODES = ("env", "inline-loopback")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
MCP_SERVER_NAME = "analog_copilot"
LEGACY_MCP_SERVER_NAMES = ("eda_agentstack",)
MARKER_BEGIN = "<!-- edastack:begin -->"
MARKER_END = "<!-- edastack:end -->"
HARNESS_NAMES = ("opencode", "codex", "claude", "gemini", "antigravity")
CANONICAL_HARNESSES = ("opencode", "codex", "claude", "gemini")
HARNESS_ALIASES = {"antigravity": "gemini", "gemini-cli": "gemini", "open-code": "opencode"}


class HarnessAttachError(ValueError):
    """Raised when a local Harness configuration cannot be merged safely."""


def canonical_harness(name: str) -> str:
    """Normalize a first-class Harness name while preserving strict validation."""
    if not isinstance(name, str):
        raise HarnessAttachError("Harness name must be a string")
    value = name.strip().casefold()
    value = HARNESS_ALIASES.get(value, value)
    if value not in CANONICAL_HARNESSES:
        raise HarnessAttachError(f"Unsupported Harness: {name}")
    return value


def list_harnesses() -> list[dict[str, Any]]:
    """Return stable metadata for all user-facing names."""
    return [
        {"name": "opencode", "aliases": ["open-code"], "description": "OpenCode"},
        {"name": "codex", "aliases": [], "description": "Codex and ChatGPT/Codex CLI"},
        {"name": "claude", "aliases": [], "description": "Claude Code"},
        {"name": "gemini", "aliases": ["antigravity", "gemini-cli"], "description": "Gemini and Antigravity"},
    ]


available_harnesses = list_harnesses


def normalize_endpoint(endpoint: str | None = None) -> str:
    """Normalize ``/mcp`` or ``/api/aai/mcp`` without doing network detection.

    ``auto`` first honours ``ANALOG_COPILOT_MCP_ENDPOINT`` / ``EDASTACK_MCP_ENDPOINT``
    and otherwise uses the execution endpoint.  A deployment can therefore select
    the knowledge endpoint without changing any Harness-specific configuration code.
    """
    raw = endpoint
    if raw is None or str(raw).strip().casefold() in {"", "auto", "detect"}:
        raw = os.environ.get(
            "ANALOG_COPILOT_MCP_ENDPOINT",
            os.environ.get("EDASTACK_MCP_ENDPOINT", DEFAULT_ENDPOINT),
        )
    value = str(raw).strip()
    aliases = {"mcp": "/mcp", "execution": "/mcp", "aai": "/api/aai/mcp", "knowledge": "/api/aai/mcp"}
    value = aliases.get(value.casefold(), value)
    if not value.startswith("/"):
        value = "/" + value
    value = "/" + "/".join(part for part in value.split("/") if part)
    if value not in {"/mcp", "/api/aai/mcp"}:
        raise HarnessAttachError("endpoint must be /mcp or /api/aai/mcp")
    return value


def normalize_base_url(base_url: str | None = None) -> str:
    default_env_url = os.environ.get(
        "ANALOG_COPILOT_MCP_BASE_URL",
        os.environ.get("EDASTACK_MCP_BASE_URL", DEFAULT_BASE_URL),
    )
    value = str(base_url or default_env_url).strip().rstrip("/")
    if not re.fullmatch(r"https?://[^\s/]+(?::\d+)?(?:/[^\s]*)?", value):
        raise HarnessAttachError("base_url must be an http(s) URL")
    return value


def _env_name(value: str | None) -> str:
    name = str(value or DEFAULT_TOKEN_ENV).strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise HarnessAttachError("token_env must be a shell environment variable name")
    return name


def _mcp_url(base_url: str, endpoint: str) -> str:
    return normalize_base_url(base_url) + normalize_endpoint(endpoint)


def _token_reference(token_env: str) -> str:
    return "Bearer ${" + _env_name(token_env) + "}"


def _normalize_auth_mode(value: str | None) -> str:
    raw = DEFAULT_AUTH_MODE if value is None or str(value).strip() == "" else str(value).strip().casefold()
    if raw not in AUTH_MODES:
        raise HarnessAttachError("auth_mode must be 'env' or 'inline-loopback'")
    return raw


def _is_loopback_base_url(base_url: str) -> bool:
    parsed = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or "").casefold()
    return parsed.scheme in {"http", "https"} and host in LOOPBACK_HOSTS


def _is_static_bearer(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("Bearer ")
        and len(value) > len("Bearer ")
        and not value.startswith("Bearer ${")
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def context_sha256(value: Any) -> str:
    """Hash a JSON-compatible context snapshot deterministically."""
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _entry(
    url: str,
    token_env: str,
    *,
    transport: str = "streamable-http",
    inline_token: str | None = None,
) -> dict[str, Any]:
    authorization = f"Bearer {inline_token}" if inline_token is not None else _token_reference(token_env)
    return {
        "url": url,
        "transport": transport,
        "headers": {"Authorization": authorization},
    }


def _gemini_entry(url: str, token_env: str, *, inline_token: str | None = None) -> dict[str, Any]:
    """Render the native Antigravity/Gemini remote-server entry.

    ``agy mcp add`` writes ``serverUrl`` and an explicit ``disabled`` flag.
    Keep that shape for home and project scopes so the CLI can discover the
    streamable HTTP server without translating the generic adapter schema.
    """
    authorization = f"Bearer {inline_token}" if inline_token is not None else _token_reference(token_env)
    return {
        "disabled": False,
        "headers": {"Authorization": authorization},
        "serverUrl": url,
    }


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessAttachError(f"Cannot read JSON configuration {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise HarnessAttachError(f"JSON configuration must be an object: {path}")
    return value


def _backup_path(path: Path) -> Path:
    candidate = path.with_name(path.name + ".bak")
    index = 1
    while candidate.exists():
        candidate = path.with_name(path.name + f".bak.{index}")
        index += 1
    return candidate


def _write_atomic(
    path: Path,
    text: str,
    *,
    backups: list[str] | None = None,
    file_mode: int | None = None,
) -> str | None:
    """Atomically replace a file and make a side-by-side backup first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    mode = None
    if path.exists():
        backup_path = _backup_path(path)
        shutil.copy2(path, backup_path)
        backup = str(backup_path)
        mode = path.stat().st_mode & 0o777
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        target_mode = file_mode if file_mode is not None else mode
        if target_mode is not None:
            os.chmod(temporary, target_mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    if backups is not None and backup:
        backups.append(backup)
    return backup


def _write_if_changed(
    path: Path,
    text: str,
    *,
    backups: list[str],
    file_mode: int | None = None,
) -> bool:
    current = path.read_text(encoding="utf-8") if path.exists() else None
    if current == text:
        if file_mode is not None and path.exists() and (path.stat().st_mode & 0o777) != file_mode:
            os.chmod(path, file_mode)
        return False
    _write_atomic(path, text, backups=backups, file_mode=file_mode)
    return True


def _remove_marked(text: str) -> tuple[str, bool]:
    pattern = re.compile(
        rf"(?ms)^\s*{re.escape(MARKER_BEGIN)}\s*\n.*?^\s*{re.escape(MARKER_END)}\s*\n?"
    )
    updated, count = pattern.subn("", text)
    return updated.rstrip() + ("\n" if updated.strip() else ""), count > 0


def _merge_marked(path: Path, block: str, *, backups: list[str]) -> bool:
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    marker_pattern = re.compile(
        rf"(?ms)^\s*{re.escape(MARKER_BEGIN)}\s*\n.*?^\s*{re.escape(MARKER_END)}\s*\n?"
    )
    if marker_pattern.search(current):
        updated = marker_pattern.sub(block.rstrip() + "\n", current, count=1)
    else:
        prefix = "" if not current.strip() else current.rstrip() + "\n\n"
        updated = prefix + block.rstrip() + "\n"
    return _write_if_changed(path, updated, backups=backups)


def _json_text(data: Mapping[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def _update_json(
    path: Path,
    updater,
    *,
    backups: list[str],
    file_mode: int | None = None,
) -> bool:
    data = _read_json(path)
    updated = updater(copy.deepcopy(data))
    if not isinstance(updated, dict):
        raise HarnessAttachError("JSON updater must return an object")
    if updated == data:
        if file_mode is not None and path.exists() and (path.stat().st_mode & 0o777) != file_mode:
            os.chmod(path, file_mode)
        return False
    return _write_if_changed(path, _json_text(updated), backups=backups, file_mode=file_mode)


def _toml_section(text: str, section: str) -> tuple[int, int] | None:
    header = re.compile(rf"(?m)^\[{re.escape(section)}\]\s*(?:#.*)?$")
    match = header.search(text)
    if not match:
        return None
    next_header = re.search(r"(?m)^\[[^\n]+\]\s*(?:#.*)?$", text[match.end():])
    end = match.end() + next_header.start() if next_header else len(text)
    return match.start(), end


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _codex_section(url: str, token_env: str, *, inline_token: str | None = None) -> str:
    auth_line = (
        f"http_headers = {{ Authorization = {_toml_string('Bearer ' + inline_token)} }}\n"
        if inline_token is not None else
        f"bearer_token_env_var = {_toml_string(_env_name(token_env))}\n"
    )
    return (
        f"[mcp_servers.{MCP_SERVER_NAME}]\n"
        f"url = {_toml_string(url)}\n"
        f"{auth_line}"
    )


def _strip_toml_section(text: str, section: str) -> tuple[str, bool]:
    bounds = _toml_section(text, section)
    if not bounds:
        return text, False
    start, end = bounds
    prefix = text[:start].rstrip("\n")
    suffix = text[end:].strip("\n")
    updated = prefix + ("\n\n" if prefix and suffix else "") + suffix
    if updated:
        updated += "\n"
    return updated, True


def _merge_toml(
    path: Path,
    url: str,
    token_env: str,
    *,
    backups: list[str],
    inline_token: str | None = None,
    file_mode: int | None = None,
) -> bool:
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        if current:
            tomllib.loads(current)
    except tomllib.TOMLDecodeError as exc:
        raise HarnessAttachError(f"Cannot safely merge TOML configuration {path}: {exc}") from exc
    cleaned = current
    for legacy in LEGACY_MCP_SERVER_NAMES:
        cleaned, _ = _strip_toml_section(cleaned, f"mcp_servers.{legacy}")
    section = _codex_section(url, token_env, inline_token=inline_token)
    bounds = _toml_section(cleaned, f"mcp_servers.{MCP_SERVER_NAME}")
    if bounds:
        start, end = bounds
        prefix = cleaned[:start].rstrip("\n")
        suffix = cleaned[end:].strip("\n")
        updated = (prefix + "\n\n" if prefix else "") + section.rstrip("\n")
        if suffix:
            updated += "\n\n" + suffix
        updated += "\n"
    else:
        updated = cleaned.rstrip("\n") + ("\n\n" if cleaned.strip() else "") + section
    return _write_if_changed(path, updated, backups=backups, file_mode=file_mode)


def _remove_toml(path: Path, *, backups: list[str]) -> bool:
    if not path.exists():
        return False
    current = path.read_text(encoding="utf-8")
    updated = current
    removed_any = False
    for server_name in (MCP_SERVER_NAME, *LEGACY_MCP_SERVER_NAMES):
        updated, removed = _strip_toml_section(updated, f"mcp_servers.{server_name}")
        removed_any = removed_any or removed
    if not removed_any:
        return False
    return _write_if_changed(path, updated, backups=backups)


def instruction_block(harness: str, url: str, token_env: str, *, hooks: bool = False) -> str:
    """Render the legacy portable instruction block (retained for compatibility only)."""
    canonical_harness(harness)
    hook_line = "Optional thin hooks are separate and never required for MCP; pure MCP remains functional when hooks are disabled."
    return "\n".join(
        [
            MARKER_BEGIN,
            "## Analog Copilot MCP (cross-Harness adapter)",
            f"Use the read/write tools at `{url}` with Bearer `${{{_env_name(token_env)}}}` from the host environment.",
            "This block is shared by opencode, codex, claude, gemini and antigravity.",
            "MCP tools never read stdin, open a prompt, or replace the Harness native ask_user/ask_question tool.",
            "When human input is needed, return status `action_required` with prompt_id, options, and context_snapshot_sha256.",
            "Present that card natively, then resume with prompt_id and decision. The backend rechecks live state and rejects drift.",
            "Native card mapping is antigravity/agy -> ask_question, codex -> request_user_input, and claude -> AskUserQuestion.",
            "Read `eda_state_card` for the lossless SQLite Engineering State Card and `eda_prompt_status` for pending cards.",
            "Discover task guidance on demand with MCP `resources/list`, `resources/templates/list`, and `resources/read`; use `analog-copilot://runtime/policy`, `analog-copilot://guides/...`, `analog-copilot://rules/...`, `analog-copilot://pdk/...`, and `analog-copilot://workflows/...` instead of copying documents into the system prompt.",
            hook_line,
            MARKER_END,
        ]
    )


def _hook_payload(name: str, url: str, token_env: str) -> dict[str, Any]:
    events = {
        "codex": ["UserPromptSubmit"],
        "claude": ["PreToolUse", "UserPromptSubmit"],
        "gemini": ["BeforeTool", "BeforePrompt"],
    }.get(name, ["UserPromptSubmit"])
    return {
        "schema_version": SCHEMA_VERSION,
        "harness": name,
        "events": events,
        "blocking": False,
        "reads_stdin": False,
        "command": "analog-copilot harness doctor " + name + " --non-interactive",
        "mcp_url": url,
        "token_env": token_env,
    }


@dataclass(frozen=True)
class HarnessPaths:
    config: Path
    instruction: Path
    hook: Path | None = None
    patch: Path | None = None

    def as_dict(self, *, include_instruction: bool = False) -> dict[str, str]:
        result = {"config": str(self.config)}
        if include_instruction:
            result["instruction"] = str(self.instruction)
        if self.hook:
            result["hook"] = str(self.hook)
        if self.patch:
            result["patch"] = str(self.patch)
        return result


@dataclass
class HarnessAttachment:
    """Plan and mutate one local Harness MCP pipe attachment.

    ``home_dir`` and ``project_dir`` are injectable to keep tests and offline
    automation isolated.  No operation in this class performs an HTTP request,
    and instruction Markdown files (``AGENTS.md``, ``GEMINI.md``, ``CLAUDE.md``)
    are never created, opened, modified, or required by default.
    """

    home_dir: Path | str | None = None
    project_dir: Path | str | None = None
    base_url: str = DEFAULT_BASE_URL
    endpoint: str = "auto"
    token_env: str = DEFAULT_TOKEN_ENV
    no_hooks: bool = False
    scope: str | None = None
    instruction_filename: str | None = None
    config_path: Path | str | None = None
    auth_mode: str = DEFAULT_AUTH_MODE
    inline_token: str | None = None
    token_file: Path | str | None = None
    purge_legacy_instruction_markers: bool = False

    def __post_init__(self):
        self.home_dir = Path(self.home_dir or Path.home()).expanduser().resolve()
        self.project_dir = Path(self.project_dir).expanduser().resolve() if self.project_dir else None
        self.base_url = normalize_base_url(self.base_url)
        requested_endpoint = self.endpoint
        self.endpoint = normalize_endpoint(requested_endpoint)
        self.token_env = _env_name(self.token_env)
        raw_scope = str(self.scope or "auto").strip().casefold()
        if raw_scope not in {"auto", "project", "home", "user", "global"}:
            raise HarnessAttachError("scope must be project or home")
        self.scope = "home" if raw_scope in {"home", "user", "global"} else raw_scope
        if self.config_path is not None:
            self.config_path = Path(self.config_path).expanduser().resolve()
        self.auth_mode = _normalize_auth_mode(self.auth_mode)
        self.purge_legacy_instruction_markers = bool(self.purge_legacy_instruction_markers)
        if self.token_file is not None:
            self.token_file = Path(self.token_file).expanduser().resolve()
        if self.auth_mode == "inline-loopback":
            if not _is_loopback_base_url(self.base_url):
                raise HarnessAttachError("auth_mode='inline-loopback' requires a loopback base_url (127.0.0.1 or localhost)")
            if self.scope == "project":
                raise HarnessAttachError("auth_mode='inline-loopback' is not allowed with project scope")
            if self.config_path is not None and not self._is_under_home(self.config_path):
                raise HarnessAttachError("auth_mode='inline-loopback' requires target config to be under home_dir")
        if (requested_endpoint is None or str(requested_endpoint).strip().casefold() in {"", "auto", "detect"}) \
                and "ANALOG_COPILOT_MCP_ENDPOINT" not in os.environ \
                and "EDASTACK_MCP_ENDPOINT" not in os.environ:
            detected = self._detect_existing_endpoint()
            if detected:
                self.endpoint = detected

    def _is_under_home(self, path: Path) -> bool:
        return path.resolve().is_relative_to(self.home_dir)

    def _validate_auth_target(self, paths: HarnessPaths) -> None:
        if self.auth_mode != "inline-loopback":
            return
        if not _is_loopback_base_url(self.base_url):
            raise HarnessAttachError("auth_mode='inline-loopback' requires a loopback base_url (127.0.0.1 or localhost)")
        if self.scope == "project":
            raise HarnessAttachError("auth_mode='inline-loopback' is not allowed with project scope")
        resolved = paths.config.resolve()
        if not self._is_under_home(resolved):
            raise HarnessAttachError("auth_mode='inline-loopback' requires target config to be under home_dir")
        if self.project_dir is not None and self.scope != "home" and resolved.is_relative_to(self.project_dir):
            raise HarnessAttachError("auth_mode='inline-loopback' is not allowed for project-scoped config paths")

    def _resolve_inline_token(self) -> str | None:
        if self.auth_mode != "inline-loopback":
            return None
        candidate: str | None = None
        if self.inline_token is not None:
            candidate = str(self.inline_token).strip()
        elif self.token_file is not None:
            if not self.token_file.is_file():
                raise HarnessAttachError(f"Token file does not exist: {self.token_file}")
            try:
                candidate = self.token_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise HarnessAttachError(f"Cannot read token file {self.token_file}: {exc}") from exc
        else:
            raw = os.environ.get(self.token_env)
            candidate = raw.strip() if raw is not None else ""
        if not candidate or "\n" in candidate or "\r" in candidate:
            raise HarnessAttachError(
                f"auth_mode='inline-loopback' requires a single-line non-empty token via inline_token, --token-file, or ${self.token_env}"
            )
        return candidate

    def _detect_existing_endpoint(self) -> str | None:
        """Read existing local adapter entries when ``endpoint=auto`` is used."""
        candidates = []
        for name in CANONICAL_HARNESSES:
            try:
                candidates.append((name, self.paths(name).config))
            except HarnessAttachError:
                continue
        for server_name in (MCP_SERVER_NAME, *LEGACY_MCP_SERVER_NAMES):
            for name, path in candidates:
                if not path.exists():
                    continue
                try:
                    if name == "codex":
                        entry = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {}).get(server_name, {})
                    else:
                        data = _read_json(path)
                        key = "mcp" if name == "opencode" else "mcpServers"
                        entry = data.get(key, {}).get(server_name, {})
                    url = None
                    if isinstance(entry, dict):
                        url = entry.get("url") or entry.get("serverUrl")
                    if isinstance(url, str):
                        for candidate in ("/api/aai/mcp", "/mcp"):
                            if url.endswith(candidate):
                                return candidate
                except (OSError, ValueError, tomllib.TOMLDecodeError):
                    continue
        return None

    @property
    def url(self) -> str:
        return _mcp_url(self.base_url, self.endpoint)

    def paths(self, harness: str) -> HarnessPaths:
        name = canonical_harness(harness)
        project = self.project_dir
        home = self.home_dir
        explicit = self.config_path
        project_scope = self.scope != "home" and project is not None
        if name == "opencode":
            config = explicit or ((project / "opencode.json") if project_scope else home / ".config" / "opencode" / "opencode.json")
            instruction = (project / "AGENTS.md") if project_scope else home / ".config" / "opencode" / "AGENTS.md"
            return HarnessPaths(config, instruction)
        if name == "codex":
            config = explicit or home / ".codex" / "config.toml"
            instruction = (project / "AGENTS.md") if project_scope else home / ".codex" / "AGENTS.md"
            hook = (project / ".analog-copilot" / "hooks" / "codex.json") if project_scope and not self.no_hooks else None
            return HarnessPaths(config, instruction, hook)
        if name == "claude":
            config = explicit or ((project / ".mcp.json") if project_scope else home / ".claude.json")
            instruction = (project / "CLAUDE.md") if project_scope else home / ".claude" / "CLAUDE.md"
            hook = (project / ".analog-copilot" / "hooks" / "claude.json") if project_scope and not self.no_hooks else None
            return HarnessPaths(config, instruction, hook)
        config = explicit or ((project / ".gemini" / "mcp_config.json") if project_scope else home / ".gemini" / "config" / "mcp_config.json")
        instruction_name = self.instruction_filename or "GEMINI.md"
        instruction = (project / instruction_name) if project_scope else home / ".gemini" / instruction_name
        hook = (project / ".analog-copilot" / "hooks" / "gemini.json") if project_scope and not self.no_hooks else None
        return HarnessPaths(config, instruction, hook)

    def _plan_paths(self, harness: str) -> HarnessPaths:
        return self.paths(harness)

    def _update_config(
        self,
        name: str,
        paths: HarnessPaths,
        *,
        backups: list[str],
        detach: bool = False,
        inline_token: str | None = None,
    ) -> bool:
        url = self.url
        file_mode = 0o600 if (not detach and self.auth_mode == "inline-loopback") else None
        if not detach:
            self._validate_auth_target(paths)
        if name == "codex":
            if detach:
                return _remove_toml(paths.config, backups=backups)
            return _merge_toml(
                paths.config,
                url,
                self.token_env,
                backups=backups,
                inline_token=inline_token,
                file_mode=file_mode,
            )

        def updater(data: dict[str, Any]) -> dict[str, Any]:
            registry_key = "mcp" if name == "opencode" else "mcpServers"
            if detach:
                root = data.get(registry_key)
                if root is None:
                    return data
            else:
                root = data.setdefault(registry_key, {})
            if not isinstance(root, dict):
                raise HarnessAttachError(f"{paths.config} has a non-object MCP registry")
            if detach:
                root.pop(MCP_SERVER_NAME, None)
                for legacy in LEGACY_MCP_SERVER_NAMES:
                    root.pop(legacy, None)
            else:
                for legacy in LEGACY_MCP_SERVER_NAMES:
                    root.pop(legacy, None)
                if name == "gemini":
                    value = _gemini_entry(url, self.token_env, inline_token=inline_token)
                else:
                    value = _entry(url, self.token_env, inline_token=inline_token)
                if name == "opencode":
                    value = {"type": "remote", **value}
                prior = root.get(MCP_SERVER_NAME)
                if isinstance(prior, dict):
                    merged = dict(prior)
                    if name == "gemini":
                        # Remove the generic adapter keys when upgrading a
                        # pre-v15 entry, leaving the native agy shape exact.
                        merged.pop("url", None)
                        merged.pop("transport", None)
                    merged.update(value)
                    root[MCP_SERVER_NAME] = merged
                else:
                    root[MCP_SERVER_NAME] = value
            return data

        return _update_json(paths.config, updater, backups=backups, file_mode=file_mode)

    def _update_patch(self, paths: HarnessPaths, *, backups: list[str], detach: bool = False) -> bool:
        return False

    def _purge_legacy_instruction(self, paths: HarnessPaths, *, backups: list[str]) -> tuple[bool, bool]:
        """Opt-in cleanup of legacy fenced blocks; never touches symlinks."""
        target = paths.instruction
        if os.path.islink(target) or target.is_symlink():
            return False, True
        if not target.exists() or not target.is_file():
            return False, False
        current = target.read_text(encoding="utf-8")
        updated, found = _remove_marked(current)
        if not found:
            return False, False
        return _write_if_changed(target, updated, backups=backups), False

    def _update_hook(self, name: str, paths: HarnessPaths, *, backups: list[str], detach: bool = False) -> bool:
        if not paths.hook:
            return False
        if detach:
            if not paths.hook.exists():
                return False
            # Only delete the exact task-owned hook file.
            backup = _backup_path(paths.hook)
            shutil.copy2(paths.hook, backup)
            backups.append(str(backup))
            paths.hook.unlink()
            return True
        return _write_if_changed(paths.hook, _json_text(_hook_payload(name, self.url, self.token_env)), backups=backups)

    def plan(
        self,
        harness: str | None = None,
        *,
        no_hooks: bool | None = None,
        purge_legacy_instruction_markers: bool | None = None,
    ) -> dict[str, Any]:
        """Return a side-effect-free attachment plan."""
        if no_hooks is not None:
            self.no_hooks = bool(no_hooks)
        purge = self.purge_legacy_instruction_markers if purge_legacy_instruction_markers is None else bool(purge_legacy_instruction_markers)
        names = [canonical_harness(harness)] if harness else list(CANONICAL_HARNESSES)
        plans = []
        skipped_symlink = False
        for name in names:
            paths = self._plan_paths(name)
            self._validate_auth_target(paths)
            operations = [
                {"operation": "merge", "kind": "mcp", "path": str(paths.config)},
            ]
            if purge:
                if os.path.islink(paths.instruction) or paths.instruction.is_symlink():
                    skipped_symlink = True
                    operations.append({
                        "operation": "skip_symlink",
                        "kind": "legacy_instructions",
                        "path": str(paths.instruction),
                    })
                else:
                    operations.append({
                        "operation": "purge_legacy_markers",
                        "kind": "legacy_instructions",
                        "path": str(paths.instruction),
                    })
            if paths.patch:
                operations.append({"operation": "merge", "kind": "dsh_web_tui_patch", "path": str(paths.patch)})
            if paths.hook:
                operations.append({"operation": "write", "kind": "optional_hook", "path": str(paths.hook)})
            plans.append({
                "harness": name,
                "paths": paths.as_dict(include_instruction=purge),
                "operations": operations,
            })
        return {
            "schema_version": SCHEMA_VERSION,
            "operation": "attach",
            "endpoint": self.endpoint,
            "url": self.url,
            "token_env": self.token_env,
            "auth_mode": self.auth_mode,
            "hooks": not self.no_hooks,
            "purge_legacy_instruction_markers": purge,
            "instruction_skipped_symlink": skipped_symlink,
            "plans": plans,
        }

    def apply(
        self,
        harness: str | None = None,
        *,
        dry_run: bool = False,
        no_hooks: bool | None = None,
        purge_legacy_instruction_markers: bool | None = None,
    ) -> dict[str, Any]:
        """Apply an MCP pipe attachment with idempotent, atomic updates."""
        if no_hooks is not None:
            self.no_hooks = bool(no_hooks)
        purge = self.purge_legacy_instruction_markers if purge_legacy_instruction_markers is None else bool(purge_legacy_instruction_markers)
        plan = self.plan(harness, purge_legacy_instruction_markers=purge)
        if dry_run:
            return {**plan, "status": "dry_run", "changed": [], "backups": []}
        inline_token = self._resolve_inline_token()
        changed: list[str] = []
        backups: list[str] = []
        skipped_symlink = False
        for item in plan["plans"]:
            name = item["harness"]
            paths = self.paths(name)
            if self._update_config(name, paths, backups=backups, inline_token=inline_token):
                changed.append(str(paths.config))
            if purge:
                purged, was_symlink = self._purge_legacy_instruction(paths, backups=backups)
                if was_symlink:
                    skipped_symlink = True
                if purged:
                    changed.append(str(paths.instruction))
            if self._update_patch(paths, backups=backups):
                changed.append(str(paths.patch))
            if self._update_hook(name, paths, backups=backups):
                changed.append(str(paths.hook))
        return {
            **plan,
            "status": "applied",
            "changed": changed,
            "backups": backups,
            "idempotent": not bool(changed),
            "instruction_skipped_symlink": skipped_symlink,
        }

    def detach(
        self,
        harness: str | None = None,
        *,
        dry_run: bool = False,
        purge_legacy_instruction_markers: bool | None = None,
    ) -> dict[str, Any]:
        """Remove this adapter's MCP entries, patch, and optional hook."""
        purge = self.purge_legacy_instruction_markers if purge_legacy_instruction_markers is None else bool(purge_legacy_instruction_markers)
        names = [canonical_harness(harness)] if harness else list(CANONICAL_HARNESSES)
        if dry_run:
            plans = []
            skipped_symlink = False
            for name in names:
                paths = self.paths(name)
                operations = [{"operation": "remove", "kind": "mcp", "path": str(paths.config)}]
                if purge:
                    if os.path.islink(paths.instruction) or paths.instruction.is_symlink():
                        skipped_symlink = True
                        operations.append({
                            "operation": "skip_symlink",
                            "kind": "legacy_instructions",
                            "path": str(paths.instruction),
                        })
                    else:
                        operations.append({
                            "operation": "purge_legacy_markers",
                            "kind": "legacy_instructions",
                            "path": str(paths.instruction),
                        })
                if paths.patch:
                    operations.append({"operation": "remove", "kind": "dsh_web_tui_patch", "path": str(paths.patch)})
                if paths.hook:
                    operations.append({"operation": "remove", "kind": "optional_hook", "path": str(paths.hook)})
                plans.append({
                    "harness": name,
                    "paths": paths.as_dict(include_instruction=purge),
                    "operations": operations,
                })
            return {
                "schema_version": SCHEMA_VERSION,
                "operation": "detach",
                "status": "dry_run",
                "endpoint": self.endpoint,
                "url": self.url,
                "token_env": self.token_env,
                "auth_mode": self.auth_mode,
                "purge_legacy_instruction_markers": purge,
                "instruction_skipped_symlink": skipped_symlink,
                "plans": plans,
            }
        changed: list[str] = []
        backups: list[str] = []
        skipped_symlink = False
        for name in names:
            paths = self.paths(name)
            if self._update_config(name, paths, backups=backups, detach=True):
                changed.append(str(paths.config))
            if purge:
                purged, was_symlink = self._purge_legacy_instruction(paths, backups=backups)
                if was_symlink:
                    skipped_symlink = True
                if purged:
                    changed.append(str(paths.instruction))
            if self._update_patch(paths, backups=backups, detach=True):
                changed.append(str(paths.patch))
            if self._update_hook(name, paths, backups=backups, detach=True):
                changed.append(str(paths.hook))
        return {
            "schema_version": SCHEMA_VERSION,
            "operation": "detach",
            "status": "detached",
            "harnesses": names,
            "changed": changed,
            "backups": backups,
            "idempotent": not bool(changed),
            "purge_legacy_instruction_markers": purge,
            "instruction_skipped_symlink": skipped_symlink,
        }

    uninstall = detach
    attach = apply
    install = apply

    def doctor(self, harness: str | None = None) -> dict[str, Any]:
        """Inspect local MCP attachment files without touching instruction Markdown files."""
        names = [canonical_harness(harness)] if harness else list(CANONICAL_HARNESSES)
        reports = []
        for name in names:
            paths = self.paths(name)
            checks: list[dict[str, Any]] = []
            errors: list[str] = []
            entry = None
            if not paths.config.exists():
                errors.append("mcp_config_missing")
                checks.append({"name": "mcp_config", "status": "missing", "path": str(paths.config)})
            else:
                try:
                    if name == "codex":
                        raw = tomllib.loads(paths.config.read_text(encoding="utf-8"))
                        entry = raw.get("mcp_servers", {}).get(MCP_SERVER_NAME)
                    else:
                        raw = _read_json(paths.config)
                        registry = raw.get("mcp" if name == "opencode" else "mcpServers", {})
                        entry = registry.get(MCP_SERVER_NAME) if isinstance(registry, dict) else None
                    if not isinstance(entry, dict):
                        errors.append("mcp_entry_missing")
                    else:
                        if (entry.get("url") or entry.get("serverUrl")) != self.url:
                            errors.append("endpoint_mismatch")
                        if name == "codex":
                            headers = entry.get("http_headers", {})
                            auth_header = headers.get("Authorization") if isinstance(headers, dict) else None
                            static_bearer = _is_static_bearer(auth_header)
                            env_ok = entry.get("bearer_token_env_var") == self.token_env
                        else:
                            headers = entry.get("headers", {})
                            auth_header = headers.get("Authorization") if isinstance(headers, dict) else None
                            static_bearer = _is_static_bearer(auth_header)
                            env_ok = auth_header == _token_reference(self.token_env)
                        if self.auth_mode == "inline-loopback":
                            if not static_bearer:
                                errors.append("token_not_inline_bearer")
                            if (paths.config.stat().st_mode & 0o777) != 0o600:
                                errors.append("config_permissions_not_0600")
                        else:
                            if not env_ok and not static_bearer:
                                errors.append("token_not_env_reference")
                    checks.append({"name": "mcp_config", "status": "ok" if not errors else "error", "path": str(paths.config)})
                except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
                    errors.append("mcp_config_invalid")
                    checks.append({"name": "mcp_config", "status": "error", "path": str(paths.config), "detail": str(exc)})
            if paths.patch:
                patch_ok = paths.patch.exists() and self.url in paths.patch.read_text(encoding="utf-8")
                if not patch_ok:
                    errors.append("dsh_patch_missing")
                checks.append({"name": "web_tui_patch", "status": "ok" if patch_ok else "missing", "path": str(paths.patch)})
            if paths.hook:
                hook_ok = paths.hook.exists()
                if not hook_ok:
                    errors.append("optional_hook_missing")
                checks.append({"name": "optional_hook", "status": "ok" if hook_ok else "missing", "path": str(paths.hook)})
            reports.append({
                "harness": name,
                "status": "passed" if not errors else "issues",
                "errors": errors,
                "checks": checks,
                "paths": paths.as_dict(include_instruction=False),
            })
        all_errors = [f"{item['harness']}:{error}" for item in reports for error in item["errors"]]
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "passed" if not all_errors else "issues",
            "errors": all_errors,
            "reports": reports,
            "endpoint": self.endpoint,
            "url": self.url,
            "auth_mode": self.auth_mode,
        }


# Friendly functional aliases for callers that do not need to retain options.
def plan_harness(harness: str | None = None, **kwargs: Any) -> dict[str, Any]:
    return HarnessAttachment(**kwargs).plan(harness)


def apply_harness(harness: str | None = None, *, dry_run: bool = False, **kwargs: Any) -> dict[str, Any]:
    return HarnessAttachment(**kwargs).apply(harness, dry_run=dry_run)


def doctor_harness(harness: str | None = None, **kwargs: Any) -> dict[str, Any]:
    return HarnessAttachment(**kwargs).doctor(harness)


def detach_harness(harness: str | None = None, *, dry_run: bool = False, **kwargs: Any) -> dict[str, Any]:
    return HarnessAttachment(**kwargs).detach(harness, dry_run=dry_run)


def uninstall_harness(harness: str | None = None, **kwargs: Any) -> dict[str, Any]:
    return detach_harness(harness, **kwargs)


# Compatibility names for callers that describe this object as an adapter or
# manager.  They intentionally share the same implementation and state model.
HarnessAdapter = HarnessAttachment
HarnessManager = HarnessAttachment
attach_harness = apply_harness


__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_BASE_URL",
    "DEFAULT_TOKEN_ENV",
    "DEFAULT_ENDPOINT",
    "DEFAULT_AUTH_MODE",
    "AUTH_MODES",
    "LOOPBACK_HOSTS",
    "MCP_SERVER_NAME",
    "LEGACY_MCP_SERVER_NAMES",
    "MARKER_BEGIN",
    "MARKER_END",
    "HARNESS_NAMES",
    "CANONICAL_HARNESSES",
    "HarnessAttachError",
    "HarnessAdapter",
    "HarnessAttachment",
    "HarnessManager",
    "HarnessPaths",
    "available_harnesses",
    "canonical_harness",
    "context_sha256",
    "detach_harness",
    "doctor_harness",
    "instruction_block",
    "list_harnesses",
    "normalize_endpoint",
    "plan_harness",
    "apply_harness",
    "attach_harness",
    "uninstall_harness",
]
