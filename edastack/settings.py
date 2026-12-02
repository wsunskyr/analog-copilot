"""Project-local settings. Credentials are references, never exported in API metadata."""
import json
import os
import re
import secrets
import stat
from collections import UserDict
from dataclasses import dataclass, field
import ipaddress
import sys
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

DEFAULT_REMOTE_ROOT = "/var/tmp/analog-copilot"
DEFAULT_READONLY_PREFIXES: tuple[str, ...] = ("/opt/eda", "/opt/pdk")
_WORKSPACE_PUBLISH_UNSET = object()
_EXECUTION_BACKEND_UNSET = object()


def configured_readonly_prefixes(settings=None) -> tuple[str, ...]:
    """Return normalized absolute read-only EDA/PDK path prefixes."""
    prefixes: list[str] = list(DEFAULT_READONLY_PREFIXES)
    raw_env = os.environ.get("ANALOG_COPILOT_READONLY_PREFIXES") or os.environ.get("EDASTACK_READONLY_PREFIXES") or ""
    for item in raw_env.split(":"):
        cleaned = item.strip().rstrip("/")
        if cleaned.startswith("/") and cleaned not in prefixes:
            prefixes.append(cleaned)
    if settings is not None:
        for item in getattr(settings, "readonly_prefixes", ()) or ():
            cleaned = str(item).strip().rstrip("/")
            if cleaned.startswith("/") and cleaned not in prefixes:
                prefixes.append(cleaned)
    return tuple(prefixes)


def _private_endpoint(endpoint: str) -> bool:
    parsed = urlsplit(str(endpoint))
    host = (parsed.hostname or "").strip("[]").lower()
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    private_networks = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
        ipaddress.ip_network("fc00::/7"),
    )
    return address.is_loopback or any(address in network for network in private_networks)


def bash_guard(
    command: str,
    *,
    security_profile: str = "personal",
    readonly_prefixes: list[str] | tuple[str, ...] | None = None,
) -> dict[str, object]:
    """Apply the intentionally narrow local/remote shell safety policy.

    The personal profile keeps ordinary filesystem and shell workflows usable.
    It blocks only destructive host operations and raw remote mutations that
    could bypass the EDA AgentStack receipt path or touch the protected OA/PDK
    tree.  Enterprise callers additionally use their endpoint/path allowlists.
    """

    if not isinstance(command, str) or not command.strip():
        return {"allowed": False, "reason": "A non-empty shell command is required"}
    if security_profile not in {"personal", "enterprise"}:
        return {"allowed": False, "reason": "Unknown security profile"}
    text = command.strip()
    lowered = text.lower()
    destructive = (
        r"\brm\s+(?:-[a-z]*[rf][a-z]*\s+)+/(?:\s|$)",
        r"\brm\s+(?:-[a-z]*[rf][a-z]*\s+)+(?:~|\$home|/home/[a-z0-9_.-]+)(?:/|\s|$)",
        r"\bmkfs(?:\.[a-z0-9]+)?(?:\s|$)",
        r"\bdd\s+[^\n]*\b(?:if|of)=",
        r"\bswapoff(?:\s|$)",
    )
    for pattern in destructive:
        if re.search(pattern, lowered):
            return {"allowed": False, "reason": "Destructive shell command blocked by the EDA safety guard"}

    remote = re.search(r"(?:^|\s)(ssh|scp|rsync)(?:\s|$)", lowered)
    if remote:
        # Any raw remote transfer into a configured protected OA/PDK root is denied.
        prefixes = tuple(readonly_prefixes) if readonly_prefixes is not None else configured_readonly_prefixes()
        for prefix in prefixes:
            norm = str(prefix).strip().rstrip("/").lower()
            if not norm.startswith("/"):
                continue
            escaped = re.escape(norm)
            if re.search(rf"(?:^|[\s:'\"])(?:{escaped}|[^\s:'\"]*:{escaped})(?:[/\s:'\"]|$)", lowered):
                return {"allowed": False, "reason": f"Raw remote access to {prefix} is blocked; use EDA receipts"}
        mutating = re.search(r"\b(?:rm|mv|cp|mkdir|touch|chmod|chown|ln|tee|sed\s+-i)\b|(?:>|>>)", lowered)
        if mutating and "edastack" not in lowered and "analog-copilot" not in lowered:
            return {"allowed": False, "reason": "Raw remote mutation bypassing analog-copilot is blocked"}
    return {"allowed": True}


def is_safe_bash_command(command: str, *, security_profile: str = "personal") -> bool:
    return bool(bash_guard(command, security_profile=security_profile)["allowed"])


# Aliases used by integrations that call the helper by its policy-oriented name.
validate_bash_command = bash_guard


def ensure_private_data_dir(path: Path | str) -> Path:
    """Create and harden the service-owned state directory and its ancestors."""
    target = Path(path).expanduser().resolve()
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = target.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError(f"State directory must be a service-owned directory: {target}")
    os.chmod(target, 0o700)
    for ancestor in target.parents:
        metadata = ancestor.stat()
        if (metadata.st_uid == os.geteuid() and not metadata.st_mode & stat.S_ISVTX
                and metadata.st_mode & 0o022):
            os.chmod(ancestor, stat.S_IMODE(metadata.st_mode) & ~0o022)
        if metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX:
            break
    return target


class _SiteAdmissions(UserDict):
    """Keep configured legacy entries and resolve onboarded entries before native use."""

    def __init__(self, settings, kind, configured):
        super().__init__(configured.data if isinstance(configured, _SiteAdmissions) else configured)
        self.settings = settings
        self.kind = kind

    def __getitem__(self, key):
        from .onboarding import native_admission
        admitted = native_admission(self.settings, self.kind, key)
        return self.data[key] if admitted is None else admitted

    def __iter__(self):
        from .onboarding import native_admission_keys
        return iter(dict.fromkeys([*self.data, *native_admission_keys(self.kind)]))

    def __len__(self):
        return sum(1 for _ in self)

    def __contains__(self, key):
        from .onboarding import native_admission_keys
        return key in self.data or key in native_admission_keys(self.kind, key=key)

    def setdefault(self, key, default=None):
        # The service registers historical fallback defaults at startup.
        return self.data.setdefault(key, default)


def _site_profiles(hosts, bridges, selected):
    """Validate administrator-owned paths without accessing the selected hosts.

    Qualifications map pdk/stack to JSON evidence on the host. Each tool record
    binds a build and executable digest to separate checkout and run receipts.
    The onboarding preview supplies the declaration and input closure digests.
    """
    from .bootstrap_probe import _roots
    from .pdk_registry import _absolute_input

    def name(value):
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value) is not None

    def paths(values):
        if not isinstance(values, (list, tuple)) or not all(isinstance(value, (str, Path)) for value in values):
            raise ValueError("Onboarding roots and dependency lists must contain absolute paths")
        return _roots(values)

    def path_map(values):
        if not isinstance(values, dict) or any(not isinstance(value, (str, Path)) for value in values.values()):
            raise ValueError("Onboarding file maps must contain absolute paths")
        result = {key: str(value) for key, value in values.items()}
        for value in result.values():
            _absolute_input(value)
        return result

    if not isinstance(hosts, dict) or not isinstance(bridges, dict):
        raise ValueError("Onboarding host and bridge profiles must be objects")
    normalized = {}
    tools = {"virtuoso", "spectre", "calibre", "spfchecker", "Xvfb", "dbus-run-session", "bsub"}
    file_fields = {"cds_lib", "output_root"}
    for profile, entry in hosts.items():
        allowed = {"kind", "ssh_alias", "scan_roots", "pdk_roots", "read_roots", "max_depth",
                   "tool_paths", "tool_dependencies", "qualifications", *file_fields}
        if not name(profile) or not isinstance(entry, dict) or entry.keys() - allowed:
            raise ValueError("Invalid onboarding host profile")
        kind, alias = entry.get("kind"), entry.get("ssh_alias")
        if not (kind == "local" and alias is None or kind == "ssh" and name(alias)):
            raise ValueError(f"Onboarding host {profile} requires kind=local or a configured SSH alias")
        depth = entry.get("max_depth", 8)
        if type(depth) is not int or not 1 <= depth <= 12:
            raise ValueError(f"Onboarding host {profile} max_depth must be between 1 and 12")
        scan_roots, pdk_roots = paths(entry.get("scan_roots", [])), paths(entry.get("pdk_roots", []))
        read_roots = paths(entry.get("read_roots", scan_roots + pdk_roots))
        if not read_roots:
            raise ValueError(f"Onboarding host {profile} needs approved read_roots")
        tool_paths = path_map(entry.get("tool_paths", {}))
        dependencies = entry.get("tool_dependencies", {})
        if not isinstance(dependencies, dict) or (tool_paths.keys() | dependencies.keys()) - tools:
            raise ValueError(f"Onboarding host {profile} lists an unknown native tool")
        normalized[profile] = {"kind": kind, "ssh_alias": alias, "max_depth": depth,
                               "scan_roots": scan_roots, "pdk_roots": pdk_roots, "read_roots": read_roots,
                               "tool_paths": tool_paths, "tool_dependencies": {key: paths(value) for key, value in dependencies.items()},
                               "qualifications": path_map(entry.get("qualifications", {})),
                               **path_map({key: entry[key] for key in file_fields if key in entry})}
    for profile, entry in bridges.items():
        if (not name(profile) or not isinstance(entry, dict) or not {"host_profile", "mode"} <= entry.keys()
                or entry.keys() - {"host_profile", "mode", "target"}
                or not isinstance(entry["host_profile"], str) or entry["host_profile"] not in normalized
                or entry["mode"] not in ("attached", "managed")):
            raise ValueError("Onboarding bridges require a registered host_profile and attached or managed mode")
        if entry["mode"] == "attached" and (not isinstance(entry.get("target"), str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:\[\]-]{0,254}", entry["target"])):
            raise ValueError("Attached onboarding bridges require a registered daemon target")
    if selected is not None and (not name(selected) or selected not in normalized):
        raise ValueError("onboarding_host_profile must identify a registered host")
    return normalized


@dataclass(frozen=True)
class LsfSettings:
    submit_user: str
    queue: str | None = None
    submit_ssh_alias: str | None = None
    queue_timeout_seconds: int = 300
    shared_root: Path | str | None = None
    artifact_ssh_alias: str | None = None

    def __post_init__(self):
        for name in ("submit_user", "queue", "submit_ssh_alias", "artifact_ssh_alias"):
            value = getattr(self, name)
            if value is None and name != "submit_user":
                continue
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value):
                raise ValueError(f"lsf.{name} must be a plain name")
        if type(self.queue_timeout_seconds) is not int or self.queue_timeout_seconds < 1:
            raise ValueError("lsf.queue_timeout_seconds must be a positive integer")
        if (self.shared_root is None) == (self.artifact_ssh_alias is None):
            raise ValueError("lsf requires exactly one of shared_root and artifact_ssh_alias")
        if self.shared_root is not None:
            if not isinstance(self.shared_root, (str, Path)) or "\x00" in str(self.shared_root):
                raise ValueError("lsf.shared_root must be a path")
            root = Path(self.shared_root)
            if not root.is_absolute() or root == Path("/") or ".." in root.parts:
                raise ValueError("lsf.shared_root must be a dedicated absolute path")
            object.__setattr__(self, "shared_root", root)


@dataclass
class Settings:
    root: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    data_dir: Path | None = None
    bridge_root: Path | str | None = None
    bridge_src: Path | str | None = None
    bridge_python: Path | str | None = None
    bridge_mcp_server: Path | str | None = None
    ssh_alias: str = ""
    remote_root: str = DEFAULT_REMOTE_ROOT
    host: str = "127.0.0.1"
    port: int = 18440
    base_url: str | None = None
    upstream_base_url: str = "https://api.deepseek.com/v1"
    upstream_key_env: str = "DEEPSEEK_API_KEY"
    upstream_key_file: Path = field(default_factory=lambda: Path.home() / ".config" / "analog-copilot" / "upstream.env")
    upstream_ca_file: str | None = None
    upstream_local_address: str | None = None
    upstream_connect_ip: str | None = None
    model: str = "deepseek-flash"
    model_alias: str = "eda-default"
    security_profile: Literal["personal", "enterprise"] = "personal"
    private_path_allowlist: list[str] = field(default_factory=list)
    private_endpoint_allowlist: list[str] = field(default_factory=list)
    # ``endpoint_allowlist`` is the v1.4 public name.  Keep the historical
    # ``private_endpoint_allowlist`` input above as a compatibility alias.
    endpoint_allowlist: list[str] | None = None
    audit_receipts: bool = False
    api_token: str = ""
    token_budget: int = 200000000
    max_parallel_jobs: int = 2
    max_output_bytes: int = 1000000
    gateway_max_output_bytes: int = 16777216
    gateway_timeout_seconds: float = 600
    embedding_backend: str | None = None
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_threads: int = 1
    embedding_allow_download: bool = True
    reranker_backend: str | None = None
    reranker_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"
    reranker_threads: int = 1
    reranker_allow_download: bool = False
    model_routes: list[dict] = field(default_factory=list)
    model_route_aliases: dict[str, list[str]] = field(default_factory=dict)
    plugins: list[dict] = field(default_factory=list)
    external_mcp: list[dict] = field(default_factory=list)
    # Expose optional external virtuoso-bridge MCP tools as mcp_vb__* behind the CIW gate.
    virtuoso_bridge_mcp: bool = True
    virtuoso_managed_profiles: dict[str, dict] = field(default_factory=dict)
    virtuoso_bridge_profile: str | None = None
    strict_managed_profile: bool = True
    managed_bridge_dir: Path | None = field(default=None, init=False)
    workspace_publish_enabled: bool = field(default=cast(bool, _WORKSPACE_PUBLISH_UNSET))
    workspace_publish_project_dir: str = ""
    workspace_publish_cds_lib: str = ""
    _workspace_publish_configured: bool = field(default=False, init=False, repr=False)
    default_pdk: str = ""
    readonly_prefixes: list[str] = field(default_factory=lambda: list(DEFAULT_READONLY_PREFIXES))
    remote_user: str = ""
    site_ic_install_dir: str = ""
    site_virtuoso_bin: str = ""
    site_spectre_bin: str = ""
    site_trusted_model_roots: list[str] = field(default_factory=lambda: ["/opt/pdk", "/opt/eda/cadence"])
    site_mc_include_expansions: dict[str, dict] = field(default_factory=dict)
    native_animate_admissions: dict[str, dict] = field(default_factory=dict)
    native_pex_admissions: dict[str, dict] = field(default_factory=dict)
    native_spectre_admissions: dict[str, dict] = field(default_factory=dict)
    native_sizing_admissions: dict[str, dict] = field(default_factory=dict)
    # Site administrators own input roots, launcher paths and native qualification receipts.
    onboarding_host_profiles: dict[str, dict] = field(default_factory=dict)
    onboarding_bridge_profiles: dict[str, dict] = field(default_factory=dict)
    onboarding_host_profile: str | None = None
    open_eda_bin_dir: str | None = None
    # strict: refuse SKILL unless the dialog guard proves the CIW clear.
    # relaxed: also send when the guard cannot decide (e.g. GNOME/Xwayland); a seen dialog still blocks.
    virtuoso_dialog_guard: str = "relaxed"
    interaction_mode: Literal["interactive", "autonomous"] = "interactive"
    deployment_mode: Literal["auto", "local", "ssh"] = "auto"
    execution_backend: Literal["local", "local_ssh", "lsf"] = field(
        default=cast(Literal["local", "local_ssh", "lsf"], _EXECUTION_BACKEND_UNSET)
    )
    _execution_backend_configured: bool = field(default=False, init=False, repr=False)
    lsf: LsfSettings | dict | None = None

    def __post_init__(self):
        self.root = Path(self.root).resolve()
        self.data_dir = ensure_private_data_dir(self.data_dir or self.root / ".runtime")
        bridge_root_val = self.bridge_root or os.environ.get("ANALOG_COPILOT_BRIDGE_ROOT") or os.environ.get("EDASTACK_BRIDGE_ROOT")
        self.bridge_root = Path(bridge_root_val).expanduser().resolve() if bridge_root_val else None
        bridge_src_val = self.bridge_src or os.environ.get("ANALOG_COPILOT_BRIDGE_SRC") or os.environ.get("EDASTACK_BRIDGE_SRC")
        self.bridge_src = Path(bridge_src_val).expanduser().resolve() if bridge_src_val else None
        bridge_py_val = self.bridge_python or os.environ.get("ANALOG_COPILOT_BRIDGE_PYTHON") or os.environ.get("EDASTACK_BRIDGE_PYTHON")
        self.bridge_python = Path(bridge_py_val).expanduser().resolve() if bridge_py_val else None
        bridge_mcp_val = self.bridge_mcp_server or os.environ.get("ANALOG_COPILOT_BRIDGE_MCP_SERVER")
        self.bridge_mcp_server = Path(bridge_mcp_val).expanduser().resolve() if bridge_mcp_val else None
        self.readonly_prefixes = list(configured_readonly_prefixes(self))
        if self.security_profile not in ("personal", "enterprise"):
            raise ValueError("security_profile must be personal or enterprise")
        if not isinstance(self.private_path_allowlist, (list, tuple)):
            raise ValueError("private_path_allowlist must be a list of paths")
        if not isinstance(self.private_endpoint_allowlist, (list, tuple)):
            raise ValueError("private_endpoint_allowlist must be a list of endpoints")
        self.private_path_allowlist = [str(Path(item).expanduser().resolve()) for item in self.private_path_allowlist]
        configured_endpoints = self.endpoint_allowlist
        if configured_endpoints is not None:
            if not isinstance(configured_endpoints, (list, tuple)):
                raise ValueError("endpoint_allowlist must be a list of endpoints")
            # The explicit v1.4 name wins when supplied, while the old field
            # remains accepted by existing config files.
            self.private_endpoint_allowlist = [str(item) for item in configured_endpoints]
        else:
            self.private_endpoint_allowlist = [str(item) for item in self.private_endpoint_allowlist]
        self.endpoint_allowlist = list(self.private_endpoint_allowlist)
        if type(self.audit_receipts) is not bool:
            raise ValueError("audit_receipts must be a boolean")
        if self.security_profile == "enterprise":
            # Full audit receipts are an enterprise invariant even when a
            # config file omitted the explicit convenience flag.
            self.audit_receipts = True
        if self.onboarding_host_profiles or self.onboarding_bridge_profiles or self.onboarding_host_profile is not None:
            self.onboarding_host_profiles = _site_profiles(self.onboarding_host_profiles, self.onboarding_bridge_profiles,
                                                          self.onboarding_host_profile)
        if self.onboarding_host_profiles or os.environ.get("EDASTACK_PDK_CONFIG_DIR"):
            self.native_spectre_admissions = _SiteAdmissions(self, "spectre", self.native_spectre_admissions)
            self.native_pex_admissions = _SiteAdmissions(self, "pex", self.native_pex_admissions)
        if self.virtuoso_managed_profiles:
            from .native_contracts import validate
            for name, profile in self.virtuoso_managed_profiles.items():
                validate("common", "Id", name)
                validate("lifecycle", "ManagedProfile", profile)
        if type(self.strict_managed_profile) is not bool:
            raise ValueError("strict_managed_profile must be a boolean")
        if self.workspace_publish_enabled is _WORKSPACE_PUBLISH_UNSET:
            self.workspace_publish_enabled = False
        elif type(self.workspace_publish_enabled) is not bool:
            raise ValueError("workspace_publish_enabled must be a boolean")
        else:
            self._workspace_publish_configured = True
        if self.deployment_mode not in ("auto", "local", "ssh"):
            raise ValueError("deployment_mode must be auto, local, or ssh")
        if self.execution_backend is _EXECUTION_BACKEND_UNSET:
            self.execution_backend = "local" if self.resolved_deployment_mode == "local" else "local_ssh"
        else:
            self._execution_backend_configured = True
        if self.strict_managed_profile and self.virtuoso_managed_profiles:
            selected = self.virtuoso_managed_profiles.get(self.virtuoso_bridge_profile)
            if selected is None or selected["host_alias"] != self.effective_host_id:
                raise ValueError("Strict managed Virtuoso requires a configured default profile on the EDA host")
        if self.virtuoso_dialog_guard not in ("strict", "relaxed"):
            raise ValueError("virtuoso_dialog_guard must be strict or relaxed")
        if self.interaction_mode not in ("interactive", "autonomous"):
            raise ValueError("interaction_mode must be interactive or autonomous")
        if self.execution_backend not in ("local", "local_ssh", "lsf"):
            raise ValueError("execution_backend must be local, local_ssh or lsf")
        if isinstance(self.lsf, dict):
            self.lsf = LsfSettings(**self.lsf)
        elif self.lsf is not None and not isinstance(self.lsf, LsfSettings):
            raise ValueError("lsf must be an object")
        if self.execution_backend == "lsf" and self.lsf is None:
            raise ValueError("lsf settings are required for the lsf execution backend")
        self.upstream_key_file = Path(self.upstream_key_file).expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.api_token:
            token_path = self.data_dir / "api-token"
            if not token_path.exists():
                fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as stream:
                    stream.write(secrets.token_urlsafe(32))
            self.api_token = token_path.read_text().strip()

    def resolved_bridge_src(self) -> Path | None:
        """Return optional external Virtuoso bridge source directory if configured."""
        if self.bridge_src is not None:
            return Path(self.bridge_src)
        if self.bridge_root is not None:
            candidate = Path(self.bridge_root) / "src"
            if candidate.is_dir():
                return candidate
        return None

    def resolved_bridge_python(self) -> Path:
        """Return the Python interpreter for optional external bridge helpers."""
        if self.bridge_python is not None and Path(self.bridge_python).is_file():
            return Path(self.bridge_python)
        if self.bridge_root is not None:
            candidate = Path(self.bridge_root) / ".venv" / "bin" / "python"
            if candidate.is_file():
                return candidate
        return Path(sys.executable)

    def resolved_bridge_mcp_server(self) -> Path | None:
        """Return optional external Virtuoso bridge MCP entrypoint if configured."""
        if self.bridge_mcp_server is not None:
            return Path(self.bridge_mcp_server)
        if self.bridge_src is not None:
            candidate = Path(self.bridge_src).parent / "mcp_server.py"
            if candidate.is_file():
                return candidate
        if self.bridge_root is not None:
            candidate = Path(self.bridge_root) / "mcp_server.py"
            if candidate.is_file():
                return candidate
        return None

    @property
    def resolved_deployment_mode(self) -> Literal["local", "ssh"]:
        if self.deployment_mode == "local":
            return "local"
        if self.deployment_mode == "ssh":
            return "ssh"
        if self.onboarding_host_profile and self.onboarding_host_profile in self.onboarding_host_profiles:
            kind = self.onboarding_host_profiles[self.onboarding_host_profile].get("kind")
            if kind == "local":
                return "local"
            if kind == "ssh":
                return "ssh"
        alias = str(self.ssh_alias or "").strip()
        if alias in {"", "local"}:
            return "local"
        if os.environ.get("EDASTACK_SSH_ALIAS") or os.environ.get("ANALOG_COPILOT_SSH_ALIAS"):
            return "ssh"
        # Explicit non-local ssh_alias configurations default to SSH mode.
        return "ssh"

    @property
    def effective_host_id(self) -> str:
        return "local" if self.resolved_deployment_mode == "local" else self.ssh_alias

    @property
    def effective_execution_root(self) -> str:
        if self.resolved_deployment_mode == "local" and self.remote_root == DEFAULT_REMOTE_ROOT:
            return str(Path(self.data_dir) / "native_exec")
        return self.remote_root

    def host_target(self):
        from .host_target import LocalHostTarget, SshHostTarget

        if self.resolved_deployment_mode == "local":
            return LocalHostTarget()
        return SshHostTarget(self.ssh_alias)

    @property
    def allow_web_search(self) -> bool:
        return self.security_profile == "personal"

    @property
    def allow_web_fetch(self) -> bool:
        return self.security_profile == "personal"

    @property
    def allow_network_search(self) -> bool:
        return self.allow_web_search

    @property
    def allow_network_fetch(self) -> bool:
        return self.allow_web_fetch

    @property
    def full_audit_receipts(self) -> bool:
        return self.audit_receipts

    @property
    def filesystem_allowlist(self) -> tuple[str, ...]:
        return tuple(self.private_path_allowlist)

    @property
    def tool_fs_enabled(self) -> bool:
        return True

    @property
    def tool_fs_search_enabled(self) -> bool:
        return True

    @property
    def tool_bash_enabled(self) -> bool:
        return self.security_profile == "personal"

    @property
    def allow_tool_bash(self) -> bool:
        return self.tool_bash_enabled

    def allows_private_path(self, path: str | Path) -> bool:
        if self.security_profile == "personal" and not self.private_path_allowlist:
            return True
        target = Path(path).expanduser().resolve()
        return any(target == root or root in target.parents for root in self.private_path_allowlist)

    def allows_private_endpoint(self, endpoint: str) -> bool:
        if self.security_profile == "personal" and not self.private_endpoint_allowlist:
            return True
        if self.security_profile == "enterprise" and _private_endpoint(endpoint):
            return True
        parsed_host = (urlsplit(str(endpoint)).hostname or "").strip("[]").lower()
        return any(
            ("://" not in allowed and allowed.casefold() == parsed_host)
            or endpoint == allowed
            or endpoint.startswith(allowed.rstrip("/") + "/")
            for allowed in self.private_endpoint_allowlist
        )

    def bash_policy(self, command: str) -> dict[str, object]:
        return bash_guard(
            command,
            security_profile=self.security_profile,
            readonly_prefixes=self.readonly_prefixes,
        )

    @property
    def service_url(self) -> str:
        if self.base_url:
            return str(self.base_url).rstrip("/")
        host = (self.host or "127.0.0.1").strip()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    @classmethod
    def load(cls):
        root = Path(os.environ.get("ANALOG_COPILOT_ROOT") or os.environ.get("EDASTACK_ROOT") or Path(__file__).resolve().parent.parent)
        explicit_cfg = os.environ.get("ANALOG_COPILOT_CONFIG") or os.environ.get("EDASTACK_CONFIG")
        raw: dict = {}
        if explicit_cfg:
            cfg_path = Path(explicit_cfg).expanduser()
            if cfg_path.exists():
                raw.update(json.loads(cfg_path.read_text()))
        else:
            user_home = Path(os.environ.get("ANALOG_COPILOT_HOME") or (Path.home() / ".analog-copilot")).expanduser()
            for candidate in (root / "config.local.json", user_home / "config.json", root / ".analog-copilot" / "config.json"):
                if candidate.is_file():
                    raw.update(json.loads(candidate.read_text()))
        raw["root"] = root
        if data_env := (os.environ.get("ANALOG_COPILOT_DATA") or os.environ.get("EDASTACK_DATA")):
            raw["data_dir"] = data_env
        if token_env := (os.environ.get("ANALOG_COPILOT_API_TOKEN") or os.environ.get("EDASTACK_API_TOKEN")):
            raw["api_token"] = token_env
        if host_env := (os.environ.get("ANALOG_COPILOT_HOST") or os.environ.get("EDASTACK_HOST")):
            raw["host"] = host_env.strip()
        if port_env := (os.environ.get("ANALOG_COPILOT_PORT") or os.environ.get("EDASTACK_PORT")):
            raw["port"] = int(port_env)
        if url_env := (os.environ.get("ANALOG_COPILOT_URL") or os.environ.get("EDASTACK_URL")):
            cleaned_url = url_env.strip()
            parsed_url = urlsplit(cleaned_url)
            if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
                raise ValueError(f"Invalid ANALOG_COPILOT_URL/EDASTACK_URL: {url_env!r}")
            raw["host"] = parsed_url.hostname
            if parsed_url.port is not None:
                raw["port"] = int(parsed_url.port)
            else:
                raw["port"] = 443 if parsed_url.scheme == "https" else 80
            path = parsed_url.path.rstrip("/")
            raw["base_url"] = f"{parsed_url.scheme}://{parsed_url.netloc}{path}"
        if remote_env := (os.environ.get("ANALOG_COPILOT_REMOTE_ROOT") or os.environ.get("EDASTACK_REMOTE_ROOT")):
            raw["remote_root"] = remote_env
        if deploy_env := (os.environ.get("ANALOG_COPILOT_DEPLOYMENT_MODE") or os.environ.get("EDASTACK_DEPLOYMENT_MODE")):
            raw["deployment_mode"] = deploy_env.strip().lower()
        ssh_env = os.environ.get("ANALOG_COPILOT_SSH_ALIAS") if os.environ.get("ANALOG_COPILOT_SSH_ALIAS") is not None else os.environ.get("EDASTACK_SSH_ALIAS")
        if ssh_env is not None and ssh_env != "":
            raw["ssh_alias"] = ssh_env.strip()
        if exec_env := (os.environ.get("ANALOG_COPILOT_EXECUTION_BACKEND") or os.environ.get("EDASTACK_EXECUTION_BACKEND")):
            raw["execution_backend"] = exec_env.strip().lower()
        if mode_env := os.environ.get("ANALOG_COPILOT_INTERACTION_MODE"):
            raw["interaction_mode"] = mode_env.strip().lower()
        profile = os.environ.get("ANALOG_COPILOT_SECURITY_PROFILE") or os.environ.get("EDASTACK_SECURITY_PROFILE") or os.environ.get("EDA_SECURITY_PROFILE")
        if profile:
            raw["security_profile"] = profile.strip().lower()
        if path_allow := (os.environ.get("ANALOG_COPILOT_PRIVATE_PATH_ALLOWLIST") or os.environ.get("EDASTACK_PRIVATE_PATH_ALLOWLIST")):
            raw["private_path_allowlist"] = [item for item in path_allow.split(":") if item]
        endpoint_allowlist = (os.environ.get("ANALOG_COPILOT_ENDPOINT_ALLOWLIST")
                              or os.environ.get("EDASTACK_PRIVATE_ENDPOINT_ALLOWLIST")
                              or os.environ.get("EDASTACK_ENDPOINT_ALLOWLIST"))
        if endpoint_allowlist:
            raw["endpoint_allowlist"] = [item for item in endpoint_allowlist.split(":") if item]
        if (publish := (os.environ.get("ANALOG_COPILOT_WORKSPACE_PUBLISH") or os.environ.get("EDASTACK_WORKSPACE_PUBLISH"))) in {"0", "1"}:
            raw["workspace_publish_enabled"] = publish == "1"
        for field_name in (
            "workspace_publish_project_dir",
            "workspace_publish_cds_lib",
            "remote_user",
            "site_ic_install_dir",
            "site_virtuoso_bin",
            "site_spectre_bin",
        ):
            if value := (os.environ.get("ANALOG_COPILOT_" + field_name.upper()) or os.environ.get("EDASTACK_" + field_name.upper())):
                raw[field_name] = value
        if default_pdk := (os.environ.get("ANALOG_COPILOT_DEFAULT_PDK") or os.environ.get("EDASTACK_MANAGED_PDK")):
            raw["default_pdk"] = default_pdk.strip()
        for bridge_field in ("bridge_root", "bridge_src", "bridge_python", "bridge_mcp_server"):
            env_val = (
                os.environ.get("ANALOG_COPILOT_" + bridge_field.upper())
                or os.environ.get("EDASTACK_" + bridge_field.upper())
            )
            if env_val:
                raw[bridge_field] = env_val
        if ro_env := (os.environ.get("ANALOG_COPILOT_READONLY_PREFIXES") or os.environ.get("EDASTACK_READONLY_PREFIXES")):
            raw["readonly_prefixes"] = [item.strip() for item in ro_env.split(":") if item.strip()]
        return cls(**raw)

    def upstream_key(self) -> str:
        value = os.environ.get(self.upstream_key_env, "")
        if value:
            return value
        if self.upstream_key_file.exists():
            for line in self.upstream_key_file.read_text().splitlines():
                key, sep, value = line.removeprefix("export ").partition("=")
                if sep and key.strip() == self.upstream_key_env:
                    return value.strip().strip("\"'")
        raise RuntimeError(f"Missing model credential: {self.upstream_key_env} (environment or configured file)")
