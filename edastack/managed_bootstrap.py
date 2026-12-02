"""Offline local defaults and the transport for lazy workspace provisioning."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import socket
import subprocess
import tempfile

from .managed_workspace import launcher_script, private_dir, source_cds_lib, write_private
from .native_resources import GUEST_MEMORY_GUARD, GUEST_MEMORY_SOURCE, minimum_available_mib
from .settings import DEFAULT_REMOTE_ROOT


LOCAL_PROFILE = "local_managed"
DEFAULT_MANAGED_PDK = os.environ.get("ANALOG_COPILOT_DEFAULT_PDK") or os.environ.get("EDASTACK_MANAGED_PDK") or ""
_ENV_DEFAULTS = {}


def service_identity(settings):
    return hashlib.sha256(f"{socket.gethostname()}\n{settings.data_dir}".encode()).hexdigest()


def _is_local_deployment(settings) -> bool:
    return getattr(settings, "resolved_deployment_mode", "ssh") == "local"


def _build_managed_profile(host_alias: str, uid: int, base: str, pdk_id: str) -> dict:
    from .native_contracts import validate
    from .pdk_profile import load_pdk_profile

    bridge = f"{base}/bridge"
    pdk_profile = load_pdk_profile(pdk_id)
    read_roots = [bridge]
    if pdk_profile.oa_library_path and pdk_profile.oa_library_path != bridge:
        read_roots.append(pdk_profile.oa_library_path)
    return validate("lifecycle", "ManagedProfile", {
        "host_alias": host_alias,
        "uid": uid,
        "trusted_base": base,
        "launcher": f"{bridge}/private-launch",
        "pdk": pdk_id,
        "source_cds_lib": f"{bridge}/work/cds.lib",
        "read_roots": read_roots,
        "init_bundle_sha256": hashlib.sha256(source_cds_lib(bridge, pdk_id).encode()).hexdigest(),
        "window_manager": None,
    })


def bridge_environment(settings):
    local = getattr(settings, "managed_bridge_dir", None)
    if local is None:
        return {}
    profiles = getattr(settings, "virtuoso_managed_profiles", None) or {}
    if not profiles:
        return {}
    env = {f"VB_{name.upper()}_DIR": str(local / name) for name in ("state", "config", "cache")}
    has_remote = False
    for profile_name, config in profiles.items():
        suffix = "_" + profile_name
        env.update({
            "VB_VIRTUOSO_MODE" + suffix: "headless",
            "VB_VIRTUOSO_LIFECYCLE" + suffix: "managed",
            "VB_HEADLESS_ROOT" + suffix: config["trusted_base"] + "/bridge",
            "VB_VIRTUOSO_BIN" + suffix: config["launcher"],
            "VB_HEADLESS_SCOPE_TIMEOUT_SEC" + suffix: "1800",
            "VB_HEADLESS_STARTUP_TIMEOUT_SEC" + suffix: "60",
            "VB_HEADLESS_IDLE_TIMEOUT_SEC" + suffix: "900",
        })
        if not (_is_local_deployment(settings) or config.get("host_alias") == "local"):
            has_remote = True
            remote_user = (
                getattr(settings, "remote_user", "")
                or os.environ.get("ANALOG_COPILOT_REMOTE_USER")
                or os.environ.get("EDASTACK_REMOTE_USER")
                or os.environ.get("USER")
                or "eda"
            )
            env.update({
                "VB_REMOTE_HOST" + suffix: config["host_alias"],
                "VB_REMOTE_USER" + suffix: remote_user,
                "VB_SSH_BACKEND" + suffix: "openssh",
            })
    if has_remote:
        env.update({
            "VB_SSH_CMD": "/usr/bin/ssh",
            "VB_SCP_CMD": "/usr/bin/scp",
            "VB_DISABLE_CONTROL_MASTER": "1",
        })
    return env


def worker_environment(settings):
    # Avoid passing another app's generated bridge defaults to attach or to a
    # site-configured profile in the same embedding process.
    env = {key: value for key, value in os.environ.items() if _ENV_DEFAULTS.get(key) != value}
    return {**env, **bridge_environment(settings)}


def configure_managed_defaults(settings):
    mode = os.environ.get("EDASTACK_VIRTUOSO_MODE", "headless")
    if mode == "attach":
        settings.workspace_publish_enabled = False
        if settings.virtuoso_bridge_profile in settings.virtuoso_managed_profiles:
            settings.virtuoso_bridge_profile = None
        settings.virtuoso_managed_profiles = {}
        settings.managed_bridge_dir = None
        return
    if mode != "headless" or os.environ.get("EDASTACK_VIRTUOSO_LIFECYCLE", "managed") != "managed":
        raise ValueError("Local Virtuoso defaults require headless/managed or explicit attach")
    if os.environ.get("EDASTACK_WORKSPACE_PUBLISH") == "0" or os.environ.get("EDASTACK_NO_PUBLISH") == "1":
        settings.workspace_publish_enabled = False
    elif (not _is_local_deployment(settings)
          and getattr(settings, "workspace_publish_project_dir", "")
          and getattr(settings, "workspace_publish_cds_lib", "")
          and not settings._workspace_publish_configured):
        settings.workspace_publish_enabled = True
    settings.virtuoso_bridge_mcp = os.environ.get("EDASTACK_VIRTUOSO_BRIDGE_MCP") == "1"
    managed_pdk = (
        getattr(settings, "default_pdk", "")
        or os.environ.get("ANALOG_COPILOT_DEFAULT_PDK")
        or os.environ.get("EDASTACK_MANAGED_PDK")
        or DEFAULT_MANAGED_PDK
    )
    if settings.virtuoso_managed_profiles:
        return
    from .pdk_registry import list_pdks

    try:
        all_pdks = list_pdks()
    except ValueError:
        all_pdks = []
    if not managed_pdk:
        managed_pdk = all_pdks[0] if all_pdks else ""
    if not managed_pdk:
        settings.virtuoso_managed_profiles = {}
        settings.virtuoso_bridge_profile = None
        settings.managed_bridge_dir = None
        return

    if _is_local_deployment(settings):
        base = str(Path(settings.data_dir) / "managed" / LOCAL_PROFILE)
        host_alias = "local"
        uid = os.getuid()
    else:
        remote_root = settings.remote_root.rstrip("/")
        if (not re.fullmatch(r"/[A-Za-z0-9_.\-/]+", remote_root) or ".." in PurePosixPath(remote_root).parts
                or str(PurePosixPath(remote_root)) != remote_root):
            raise ValueError("EDASTACK_REMOTE_ROOT must be a canonical absolute private directory")
        if remote_root == DEFAULT_REMOTE_ROOT and not os.environ.get("EDASTACK_REMOTE_ROOT"):
            remote_root += "/services/" + service_identity(settings)[:24]
        base = f"{remote_root}/managed/{LOCAL_PROFILE}"
        host_alias = settings.ssh_alias
        uid = int(os.environ.get("EDASTACK_REMOTE_UID", "1000"))

    profiles = {LOCAL_PROFILE: _build_managed_profile(host_alias, uid, base, managed_pdk)}
    for pdk_id in all_pdks:
        if pdk_id == managed_pdk:
            continue
        profile_key = f"{LOCAL_PROFILE}_{pdk_id}"
        sibling_base = f"{base}_{pdk_id}"
        try:
            profiles[profile_key] = _build_managed_profile(host_alias, uid, sibling_base, pdk_id)
        except (FileNotFoundError, ValueError):
            continue
    settings.virtuoso_managed_profiles = profiles
    settings.virtuoso_bridge_profile = LOCAL_PROFILE
    settings.strict_managed_profile = True
    settings.managed_bridge_dir = settings.data_dir / "managed-bridge"


def materialize_managed_bridge(settings):
    """Write the bridge runtime while the caller holds this data directory's service lock."""
    if (local := settings.managed_bridge_dir) is None:
        return
    private_dir(local, create=True)
    for name in ("state", "config", "cache"):
        private_dir(local / name, create=True)
    bridge_root = getattr(settings, "bridge_root", None)
    bridge_src = (
        settings.resolved_bridge_src()
        if hasattr(settings, "resolved_bridge_src")
        else getattr(settings, "bridge_src", None)
    )
    bridge_python = (
        settings.resolved_bridge_python()
        if hasattr(settings, "resolved_bridge_python")
        else getattr(settings, "bridge_python", None)
    )
    venv_target: Path | None = None
    if bridge_root is not None and (Path(bridge_root) / ".venv").is_dir():
        venv_target = Path(bridge_root) / ".venv"
    elif bridge_python is not None:
        candidate = Path(bridge_python).parent.parent
        if candidate.is_dir() and (candidate / "pyvenv.cfg").is_file():
            venv_target = candidate
    link_targets = {
        ".venv": venv_target,
        "bridge_src": Path(bridge_src) if bridge_src is not None and Path(bridge_src).is_dir() else None,
    }
    for name, target in link_targets.items():
        link = local / name
        if link.exists() and not link.is_symlink():
            raise ValueError(f"Unexpected managed bridge runtime path: {link}")
        if target is None or not target.is_dir():
            if link.is_symlink():
                link.unlink()
            continue
        if not link.is_symlink() or link.readlink() != target:
            with tempfile.TemporaryDirectory(dir=local, prefix=".bridge-link-") as pending:
                replacement = Path(pending) / name
                replacement.symlink_to(target, target_is_directory=True)
                os.replace(replacement, link)
    env = bridge_environment(settings)
    write_private(local / ".env", "".join(f"{key}={json.dumps(value, ensure_ascii=False)}\n"
                                           for key, value in env.items()))
    for key, value in env.items():
        if key not in os.environ:
            os.environ[key] = value
            _ENV_DEFAULTS[key] = value


def run_workspace_operation(runner, config, root, action, remaining, lib=None, *, owner=None, require_owner=False):
    base = config["trusted_base"]
    if (root != f"{base}/bridge" or config["source_cds_lib"] != f"{root}/work/cds.lib"
            or config["launcher"] != f"{root}/private-launch"):
        raise ValueError("Managed bootstrap paths differ from the private workspace contract")
    source = Path(__file__).with_name("managed_workspace.py").read_text(encoding="utf-8")
    pdk = config.get("pdk")
    bootstrap = source_cds_lib(root, pdk).removesuffix(f'SOFTINCLUDE "{root}/project_libs.cds.lib"\n')
    command = ["/usr/bin/python3", "-c", source, action, base, str(config["uid"]), config["init_bundle_sha256"],
               owner or "", pdk or "", bootstrap]
    if action == "provision":
        guard = ["/usr/bin/python3", "-c", GUEST_MEMORY_GUARD, str(minimum_available_mib(cold=True))]
        command.append(launcher_script(root, guard))
    elif action == "verify_owner":
        command.append("required" if require_owner else "")
    else:
        command.append(lib)
    if runner is None:
        result = subprocess.run(command, capture_output=True, text=True, timeout=remaining())
    else:
        result = runner.run_command(shlex.join(command), timeout=remaining())
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise ValueError("Private managed workspace: " + (lines[-1] if lines else f"exit {result.returncode}"))


_LEGACY_SCOPE_ADMISSION = '''    available = next(int(row.split()[1]) for row in Path("/proc/meminfo").read_text().splitlines()
                     if row.startswith("MemAvailable:"))
    if config["scope_timeout"] and available <= 6144 * 1024:
        raise RuntimeError("Managed scope requires more than 6144 MiB of available memory")'''
_SCOPE_ADMISSION = '''    if config["scope_timeout"]:
        memory = guest_memory(config["min_available_mib"])
        if memory["admission_reasons"]:
            raise RuntimeError("Managed resource admission failed: " + ", ".join(memory["admission_reasons"]))'''


def calibrated_supervisor(source):
    """Adapt the installed supervisor's resource policy while retaining its lifecycle logic."""
    for old, new, count in (
        (_LEGACY_SCOPE_ADMISSION, _SCOPE_ADMISSION, 1),
        ("def ensure(root, config, files):", GUEST_MEMORY_SOURCE + "\n\ndef ensure(root, config, files):", 1),
        ("1073741824", "0", 2),
        ("MemorySwapMax=1G", "MemorySwapMax=0", 1),
    ):
        if source.count(old) != count:
            raise ValueError("Installed Virtuoso bridge supervisor has an unsupported resource contract")
        source = source.replace(old, new)
    return source


def invoke_calibrated_ensure(supervisor, timeout, config, files):
    source = files["ramic_headless.py"]
    command = ["/usr/bin/python3", "-c", source, "ensure", supervisor.config.root]
    payload = json.dumps({"config": config, "files": files})
    runner = supervisor.tunnel.ssh_runner
    if runner is None:
        result = subprocess.run(command, input=payload, capture_output=True, text=True, timeout=timeout)
    else:
        shell_command = shlex.join(command) + " <<'EDA_HEADLESS_REQUEST'\n" + payload + "\nEDA_HEADLESS_REQUEST\n"
        result = runner.run_command(shell_command, timeout=timeout)
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"Managed headless ensure failed ({result.returncode})")
    return json.loads(result.stdout)
