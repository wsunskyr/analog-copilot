"""Managed headless Virtuoso lifecycle and OA workspace publication."""

from __future__ import annotations

import errno
import socket

# Each split module receives the transport namespace as its compatibility base.
# The facade synchronises monkeypatched attributes across all split modules.
from . import transport as _transport

for _name in dir(_transport):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_transport, _name)
del _name

# Managed requests use the slot's lane and receipt instead of the GUI lock.
# The worker process uses the bridge checkout that owns the running supervisor.
_MANAGED_OPERATIONS = {"query", "context", "draw", "schematic_patch", "vxl", "maestro", "pv", "receipt", "checked_cdf_patch",
                       "session_ensure",
                       *_OPTIONAL_TOOLS}
_MANAGED_MCP_TOOLS = {"list_libraries", "list_cells", "read_waveform"}
_COLD_MANAGED_READS = {"query", "context"}
_COLD_MANAGED_OPERATIONS = _COLD_MANAGED_READS | {"session_ensure", "draw", "schematic_patch", "symbol_generate",
                                                "maestro", "vxl", "pv"}
_MANAGED_READERS = {"query": "query", "context": "context", "waveform_plot": "waveform"}
_MANAGED_PRESTART_REJECTIONS = {
    "ValueError: Provide a private work/cds.lib under VB_HEADLESS_ROOT",
    "ValueError: Managed cds.lib must be owned by the current user and protected from writes",
    "RuntimeError: Prior generation still has managed processes; stop it before reconnecting",
    "RuntimeError: Prior managed scope still has live processes",
}


def lazy_gui_handoff(ctx: ToolContext, request: dict, directory: Path) -> dict:
    """Opt-in desktop handoff for a managed headless profile.

    Managed generations stay ``-nograph``.  This helper only discovers the
    user desktop and delegates to the attached GUI seam after an explicit
    handoff request, so ordinary managed reads and writes cannot accidentally
    acquire a desktop or a second Virtuoso instance.
    """
    from . import gui_attached

    runner = getattr(ctx.settings, "gui_handoff_runner", None)
    tunnel = None
    bridge_setup = None
    gui_client = None
    if runner is None:
        profile, _config = _managed_profile(ctx, request.get("profile"))
        gui_attached._load_environment(profile)
        from virtuoso_bridge.transport.tunnel import SSHClient

        tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
        runner = runner_for_client(tunnel, settings=ctx.settings)
        bridge_setup = getattr(tunnel, "setup_path", None) or tunnel.existing_setup_path()
        if not bridge_setup:
            default_state = SSHClient.read_state(None) or {}
            bridge_setup = default_state.get("setup_path")
    try:
        if runner is None:
            runner = runner_for_client(None, settings=ctx.settings)
        session = gui_attached.active_gui_session(
            ctx.settings.data_dir,
            cell={"lib": request["lib"], "cell": request["cell"], "view": request.get("view", "schematic")},
            profile=request.get("profile"),
        )
        if session is not None:
            try:
                gui_client, _ = gui_attached._existing_client(
                    request.get("profile"), request["timeout_seconds"], gui_session=session,
                )
            except Exception:
                gui_client = None
        return gui_attached.gui_handoff(
            runner=runner, lib=request["lib"], cell=request["cell"], view=request.get("view", "schematic"),
            workspace=request.get("workspace"), action=request.get("action", "handoff"),
            profile=request.get("profile"), data_dir=ctx.settings.data_dir,
            decision=request.get("decision"), prompt_id=request.get("prompt_id"),
            side_by_side_path=request.get("side_by_side_path"), cds_lib=request.get("cds_lib"),
            bridge_setup=bridge_setup, client=gui_client,
            context_snapshot_sha256=request.get("context_snapshot_sha256"),
        )
    finally:
        if gui_client is not None:
            gui_client.close()
        if tunnel is not None:
            tunnel.close()
_MANAGED_PRIVATE_DIR_REJECTION = "ValueError: Managed directories must be private, owned and free of symlinks: "


def _reader_release_key(journal):
    for reader in _MANAGED_READERS.values():
        key = f"{reader}_release_pending"
        if key in journal:
            return key
    return None


_SIBLING_COEXISTENCE_MIN_MIB = 8192
_SIBLING_RECLAIM_PREFIX = "Managed sibling RAM reclaim required:"


def _pdk_alias_maps() -> tuple[dict[str, str], dict[str, str]]:
    """Return casefolded maps: pdk_id -> canonical pdk_id, and oa_tech_lib -> pdk_id."""
    id_map: dict[str, str] = {}
    tech_map: dict[str, str] = {}
    try:
        from ..pdk_registry import load_pdk_registry

        registry = load_pdk_registry()
    except (OSError, ValueError):
        registry = {}
    for pdk_id, cfg in registry.items():
        id_map[pdk_id.casefold()] = pdk_id
        for key in ("oa_tech_lib", "oa_library"):
            tech = cfg.get(key)
            if isinstance(tech, str) and tech:
                tech_map[tech.casefold()] = pdk_id
    return id_map, tech_map


def _normalize_pdk_name(pdk: str | None) -> str | None:
    if pdk is None:
        return None
    if not isinstance(pdk, str):
        return pdk
    raw = pdk.strip()
    if not raw:
        return None
    id_map, tech_map = _pdk_alias_maps()
    key = raw.casefold()
    if key in id_map:
        return id_map[key]
    if key in tech_map:
        return tech_map[key]
    return raw


def _pdk_for_tech_library(lib: str | None) -> str | None:
    if not isinstance(lib, str) or not lib.strip():
        return None
    _, tech_map = _pdk_alias_maps()
    return tech_map.get(lib.strip().casefold())


def _managed_library_map_path(ctx: ToolContext) -> Path:
    return Path(ctx.settings.data_dir) / "managed_library_pdk.json"


def _find_library_binding(mapping: dict, lib: str) -> tuple[str, dict] | None:
    if lib in mapping and isinstance(mapping[lib], dict):
        return lib, mapping[lib]
    folded = lib.casefold()
    for key, value in mapping.items():
        if isinstance(key, str) and key.casefold() == folded and isinstance(value, dict):
            return key, value
    return None


def _read_managed_library_map(ctx: ToolContext) -> dict[str, dict]:
    path = _managed_library_map_path(ctx)
    if not path.is_file():
        return {}
    try:
        with _journal_lock(path):
            if not path.is_file():
                return {}
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _lookup_managed_library(ctx: ToolContext, lib: str | None) -> dict | None:
    if not isinstance(lib, str) or not lib:
        return None
    mapping = _read_managed_library_map(ctx)
    found = _find_library_binding(mapping, lib)
    return found[1] if found is not None else None


def _check_managed_library_collision(ctx: ToolContext, lib: str | None, pdk: str | None) -> None:
    if not isinstance(lib, str) or not lib or not isinstance(pdk, str) or not pdk:
        return
    norm_pdk = _normalize_pdk_name(pdk)
    existing = _lookup_managed_library(ctx, lib)
    if existing is None:
        return
    bound_pdk = existing.get("pdk")
    if bound_pdk and bound_pdk != norm_pdk:
        raise NotConfigured(
            f"Library '{lib}' is already bound to PDK '{bound_pdk}'; use a separate library for PDK '{norm_pdk}'"
        )


def _record_managed_library_pdk(ctx: ToolContext, lib: str, profile: str, pdk: str) -> None:
    if not isinstance(lib, str) or not lib or not isinstance(profile, str) or not isinstance(pdk, str) or not pdk:
        return
    norm_pdk = _normalize_pdk_name(pdk) or pdk
    path = _managed_library_map_path(ctx)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _journal_lock(path):
        mapping: dict = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    mapping = loaded
            except (OSError, ValueError):
                mapping = {}
        found = _find_library_binding(mapping, lib)
        if found is not None:
            existing_key, existing_val = found
            bound_pdk = existing_val.get("pdk")
            if bound_pdk and bound_pdk != norm_pdk:
                raise NotConfigured(
                    f"Library '{lib}' is already bound to PDK '{bound_pdk}'; use a separate library for PDK '{norm_pdk}'"
                )
            if existing_key == lib and existing_val == {"profile": profile, "pdk": norm_pdk}:
                return
            if existing_key != lib:
                mapping.pop(existing_key, None)
        mapping[lib] = {"profile": profile, "pdk": norm_pdk}
        _write(path, mapping, durable=True)


def _required_pdk_paths(pdk_id: str) -> list[str]:
    """Return required target-host OA library and Spectre model paths for a PDK."""
    from ..pdk_profile import load_pdk_profile
    from ..pdk_registry import get_pdk_config

    paths: list[str] = []
    try:
        prof = load_pdk_profile(pdk_id)
        if prof.oa_library_path:
            paths.append(prof.oa_library_path)
    except (FileNotFoundError, ValueError):
        pass
    try:
        cfg = get_pdk_config(pdk_id)
        spectre = cfg.get("spectre") or {}
        model_file = spectre.get("model_file")
        if isinstance(model_file, str) and model_file:
            paths.append(model_file)
        for entry in spectre.get("nominal_model_files") or ():
            mf = entry.get("model_file") if isinstance(entry, dict) else None
            if isinstance(mf, str) and mf:
                paths.append(mf)
    except (FileNotFoundError, ValueError, KeyError):
        pass
    return list(dict.fromkeys(paths))


def _verify_pdk_paths_on_host(pdk_id: str, paths: list[str], runner, remaining) -> None:
    if not paths:
        return
    if runner is None:
        missing = [p for p in paths if not Path(p).exists()]
    else:
        probe = (
            "import json, os, sys; "
            "paths = json.loads(sys.argv[1]); "
            "print(json.dumps([p for p in paths if not os.path.exists(p)]))"
        )
        command = ["/usr/bin/python3", "-c", probe, json.dumps(paths)]
        result = runner.run_command(shlex.join(command), timeout=min(15, remaining()))
        if result.returncode:
            raise NotConfigured(f"Could not verify PDK '{pdk_id}' paths on target host")
        try:
            missing = json.loads(result.stdout)
        except ValueError as exc:
            raise NotConfigured(f"Could not parse PDK '{pdk_id}' path verification result") from exc
        if not isinstance(missing, list):
            missing = []
    if missing:
        raise NotConfigured(
            f"PDK '{pdk_id}' is missing required OA library or Spectre model path on target host: "
            + ", ".join(str(p) for p in missing)
        )


def _sibling_managed_profiles(ctx: ToolContext, active_profile: str, active_config: dict) -> list[tuple[str, dict, Path]]:
    configs = getattr(ctx.settings, "virtuoso_managed_profiles", {}) or {}
    host = active_config.get("host_alias")
    siblings: list[tuple[str, dict, Path]] = []
    for name, cfg in configs.items():
        if name == active_profile or cfg.get("host_alias") != host:
            continue
        scope = _managed_scope(ctx, name, cfg)
        if not scope.is_dir():
            continue
        if not (scope / "binding.json").is_file():
            continue
        siblings.append((name, cfg, scope))
    return siblings


def _has_idle_sibling_candidate(ctx: ToolContext, active_profile: str, active_config: dict) -> bool:
    for _name, _cfg, scope in _sibling_managed_profiles(ctx, active_profile, active_config):
        if (scope / "startup.json").is_file() or (scope / "pending.json").is_file():
            continue
        lock_path = scope / "lane.lock"
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            continue
        finally:
            os.close(fd)
        if not (scope / "startup.json").is_file() and not (scope / "pending.json").is_file():
            return True
    return False


def _retire_idle_sibling_daemons(ctx: ToolContext, active_profile: str, active_config: dict) -> list[str]:
    """Cleanly stop idle sibling managed Virtuoso daemons on the same host without disturbing busy lanes."""
    retired: list[str] = []
    for sib_name, sib_cfg, scope in _sibling_managed_profiles(ctx, active_profile, active_config):
        lock_path = scope / "lane.lock"
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if (scope / "startup.json").is_file() or (scope / "pending.json").is_file():
                continue
            stop_req = {
                "operation": "managed_stop",
                "profile": sib_name,
                "managed_profile": sib_cfg,
                "timeout_seconds": 45,
            }
            response = _side_launch(
                stop_req,
                ctx.work_dir / f"managed-retire-{sib_name}-{uuid.uuid4().hex[:8]}",
                ctx,
            )
            if (isinstance(response, dict) and response.get("execution_status") == "succeeded"
                    and (response.get("data") or {}).get("descriptor", {}).get("stopped") is True):
                retired.append(sib_name)
        finally:
            os.close(fd)
    return retired


def _is_memory_reclaimable_failure(summary: str | None) -> bool:
    if not isinstance(summary, str):
        return False
    lower = summary.lower()
    return (
        _SIBLING_RECLAIM_PREFIX.lower() in lower
        or "admission failed" in lower
        or "available memory" in lower
    )


def _managed_profile(
    ctx: ToolContext,
    profile: str | None,
    *,
    pdk: str | None = None,
    lib: str | None = None,
    recovery: bool = False,
):
    default = getattr(ctx.settings, "virtuoso_bridge_profile", None)
    configs = getattr(ctx.settings, "virtuoso_managed_profiles", {}) or {}
    norm_pdk = _normalize_pdk_name(pdk)
    if profile is not None:
        selected = profile
    elif norm_pdk is not None and configs:
        matched = None
        if default in configs and configs[default].get("pdk") == norm_pdk:
            matched = default
        else:
            for name, cfg in configs.items():
                if cfg.get("pdk") == norm_pdk:
                    matched = name
                    break
        if matched is None:
            available = ", ".join(sorted({str(cfg.get("pdk")) for cfg in configs.values() if cfg.get("pdk")}))
            raise NotConfigured(f"PDK {pdk!r} is not configured in managed profiles (available: {available})")
        selected = matched
    elif lib is not None and configs:
        binding = _lookup_managed_library(ctx, lib)
        if binding and binding.get("profile") in configs:
            selected = binding["profile"]
        else:
            selected = default
    else:
        selected = default
    if configs and getattr(ctx.settings, "strict_managed_profile", False):
        auto_sibling = (
            getattr(ctx.settings, "managed_bridge_dir", None) is not None
            and isinstance(default, str)
            and selected in configs
            and selected.startswith(f"{default}_")
        )
        if selected not in configs or (selected != default and not recovery and not auto_sibling):
            raise NotConfigured("Select the configured isolated managed Virtuoso profile")
    return selected, configs.get(selected)


def _resolve_managed_profile(
    ctx: ToolContext,
    profile: str | None,
    *,
    pdk: str | None = None,
    lib: str | None = None,
    recovery: bool = False,
):
    if pdk is None and lib is None and not recovery:
        return _managed_profile(ctx, profile)
    try:
        return _managed_profile(ctx, profile, pdk=pdk, lib=lib, recovery=recovery)
    except TypeError as exc:
        if "unexpected keyword argument" in str(exc):
            return _managed_profile(ctx, profile)
        raise


def _managed_scope(ctx: ToolContext, profile: str, config: dict) -> Path:
    from ..native_contracts import canonical_hash
    from ..settings import ensure_private_data_dir

    data_dir = ensure_private_data_dir(ctx.settings.data_dir)
    slot = canonical_hash([config["host_alias"], config["uid"], profile, "headless"])
    return data_dir / "managed" / config["host_alias"] / slot


def _can_start_archived_waveform_reader(ctx, request, profile, config):
    """Only auto-start a reader for history in the producer's managed home."""
    from ..native_contracts import validate

    instance = validate("lifecycle", "InstanceRef", request["_waveform_released_instance"])
    path = Path(request["_waveform_source"]["path"])
    generation = next((parent.parent.name for parent in reversed(path.parents)
                       if parent.name == "home" and parent.parent.parent.name == "generations"
                       and re.fullmatch(r"[a-f0-9]{32}", parent.parent.name)), None)
    if (instance["host_id"] != config["host_alias"] or instance["slot"] != _managed_scope(ctx, profile, config).name
            or generation not in {None, instance["launch_id"]}):
        raise NotConfigured("Archived waveform source is outside its original managed profile")
    return generation == instance["launch_id"] and path.is_relative_to(config["trusted_base"])


class _ManagedStartupPending(RuntimeError):
    def __init__(self, summary, startup):
        super().__init__(summary)
        self.startup = startup


def _known_startup_rejection(reason, root):
    if (reason in _MANAGED_PRESTART_REJECTIONS
            or reason.startswith("RuntimeError: Managed resource admission failed: ")
            or re.fullmatch(r"RuntimeError: Managed scope requires more than \d+ MiB of available memory", reason)):
        return True
    if not isinstance(root, str):
        return False
    path = Path(root)
    return any(reason == _MANAGED_PRIVATE_DIR_REJECTION + str(directory)
               for directory in (path, path / "work", path / "generations"))


def _startup_rejected(directory, start_token):
    path = directory / "startup-rejected.json"
    if not path.is_file() or (directory / "startup-native.json").is_file():
        return False
    try:
        proof = json.loads(path.read_text())
        submitted = json.loads((directory / "startup-submitted.json").read_text())
    except (OSError, ValueError):
        return False
    return (isinstance(proof, dict) and proof.get("start_token") == start_token
            and isinstance(submitted, dict) and isinstance(proof.get("reason"), str)
            and _known_startup_rejection(proof["reason"], submitted.get("root")))


_TUNNEL_READY_TIMEOUT_SECONDS = 15.0


def _is_connection_refused(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ECONNREFUSED:
        return True
    text = str(exc).lower()
    return "errno 111" in text or "connection refused" in text


def _tunnel_runner(tunnel):
    return getattr(tunnel, "ssh_runner", None) or getattr(tunnel, "_ssh_runner", None)


def _tunnel_proc(tunnel):
    proc = getattr(tunnel, "proc", None)
    if proc is not None:
        return proc
    runner = _tunnel_runner(tunnel)
    return getattr(runner, "_tunnel_proc", None) if runner is not None else None


def _terminate_owned_tunnel_proc(tunnel) -> None:
    """Terminate an SSH forward spawned by this client so orphan ssh -N -L processes do not leak."""
    if tunnel is None:
        return
    runner = _tunnel_runner(tunnel)
    if runner is not None and getattr(runner, "_tunnel_using_external", False):
        return
    proc = _tunnel_proc(tunnel)
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)
        except (OSError, ValueError):
            pass
    if runner is not None:
        for method_name in ("stop_port_forward", "detach_port_forward"):
            method = getattr(runner, method_name, None)
            if callable(method):
                try:
                    method()
                except Exception:
                    pass
                break
    if hasattr(tunnel, "_tunnel_endpoint"):
        try:
            tunnel._tunnel_endpoint = None
        except Exception:
            pass


def _cleanup_failed_tunnel(tunnel) -> None:
    if tunnel is None:
        return
    try:
        _terminate_owned_tunnel_proc(tunnel)
    finally:
        close = getattr(tunnel, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def _tcp_port_ready(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=max(0.05, timeout)):
            return True
    except OSError:
        return False


def _wait_for_local_tunnel(tunnel, deadline: float, *, max_wait: float | None = None) -> int | None:
    """Poll until the bound local tunnel port accepts TCP connections or the SSH process exits."""
    port = getattr(tunnel, "port", None)
    if type(port) is not int or not 1 <= port <= 65535:
        return port
    budget = _TUNNEL_READY_TIMEOUT_SECONDS if max_wait is None else max_wait
    wait_until = min(deadline, time.monotonic() + max(0.0, budget))
    delay = 0.05
    while True:
        proc = _tunnel_proc(tunnel)
        if proc is not None and proc.poll() is not None:
            detail = ""
            stderr = getattr(proc, "stderr", None)
            if stderr is not None:
                try:
                    raw = stderr.read()
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", errors="ignore")
                    if raw and raw.strip():
                        detail = ": " + raw.strip().splitlines()[-1]
                except (OSError, ValueError):
                    pass
            raise ConnectionRefusedError(
                errno.ECONNREFUSED,
                f"SSH tunnel process exited (rc={proc.returncode}) before 127.0.0.1:{port} became ready{detail}",
            )
        left = wait_until - time.monotonic()
        if _tcp_port_ready(port, timeout=min(0.25, max(0.05, left))):
            return port
        if left <= 0:
            _terminate_owned_tunnel_proc(tunnel)
            raise ConnectionRefusedError(
                errno.ECONNREFUSED,
                f"SSH tunnel did not become ready on 127.0.0.1:{port}",
            )
        time.sleep(min(delay, left))
        delay = min(delay * 1.5, 0.25)


def _install_tunnel_readiness_guard(tunnel, remaining) -> None:
    """Ensure tunnel.ensure_tunnel() propagates any auto-switched local port and waits for TCP readiness."""
    if tunnel is None or not callable(getattr(tunnel, "ensure_tunnel", None)):
        return
    if _tunnel_runner(tunnel) is None and _tunnel_proc(tunnel) is None:
        return
    if getattr(tunnel, "_edastack_tunnel_guard_installed", False):
        tunnel._edastack_tunnel_remaining = remaining
        return
    original_ensure = tunnel.ensure_tunnel
    tunnel._edastack_tunnel_remaining = remaining

    def guarded_ensure_tunnel(*args, **kwargs):
        max_rebinds = 3
        for attempt in range(max_rebinds):
            result = original_ensure(*args, **kwargs)
            if isinstance(result, int) and 1 <= result <= 65535 and hasattr(tunnel, "_local_port"):
                if tunnel._local_port != result:
                    tunnel._local_port = result
            if _tunnel_runner(tunnel) is None and _tunnel_proc(tunnel) is None:
                return result
            rem_fn = getattr(tunnel, "_edastack_tunnel_remaining", remaining)
            deadline = time.monotonic() + max(0.1, float(rem_fn()))
            try:
                _wait_for_local_tunnel(tunnel, deadline)
                return result
            except ConnectionRefusedError as exc:
                msg = str(exc).lower()
                if attempt + 1 < max_rebinds and ("address already in use" in msg or "cannot listen" in msg):
                    _terminate_owned_tunnel_proc(tunnel)
                    if isinstance(getattr(tunnel, "_local_port", None), int):
                        tunnel._local_port += 1
                    continue
                raise

    tunnel.ensure_tunnel = guarded_ensure_tunnel
    tunnel._edastack_tunnel_guard_installed = True


def _connect_supervisor(supervisor, value, remaining, *, health: bool = True):
    """Connect to the managed supervisor, tolerating transient SSH tunnel startup lag."""
    tunnel = getattr(supervisor, "tunnel", None)
    if tunnel is not None:
        _install_tunnel_readiness_guard(tunnel, remaining)
    retry_until = time.monotonic() + min(_TUNNEL_READY_TIMEOUT_SECONDS, max(0.1, float(remaining())))
    delay = 0.1
    while True:
        deadline = time.monotonic() + remaining()
        try:
            if health:
                return supervisor.connect(value, deadline)
            return supervisor.connect(value, deadline, health=False)
        except Exception as exc:
            if not _is_connection_refused(exc):
                raise
            try:
                budget_left = remaining()
            except TimeoutError:
                budget_left = 0.0
            left = min(retry_until - time.monotonic(), budget_left)
            if left <= 0:
                if tunnel is not None:
                    _terminate_owned_tunnel_proc(tunnel)
                raise
            if tunnel is not None:
                proc = _tunnel_proc(tunnel)
                if proc is not None and proc.poll() is not None:
                    _terminate_owned_tunnel_proc(tunnel)
            time.sleep(min(delay, left))
            delay = min(delay * 1.5, 0.5)


def _start_stage_generation(supervisor, request, directory, remaining):
    config = supervisor.config
    if request.get("provision_workspace"):
        from ..managed_bootstrap import run_workspace_operation

        run_workspace_operation(supervisor.tunnel.ssh_runner, request["managed_profile"], config.root,
                                "provision", remaining, owner=request.get("workspace_owner"))
    files = supervisor._bundle()
    launch_config = {"executable": config.executable, "idle_timeout": config.idle_timeout,
                     "scope_timeout": config.scope_timeout, "startup_timeout": config.startup_timeout}
    minimum = request.get("min_available_mib")
    if minimum is not None:
        from ..managed_bootstrap import calibrated_supervisor, invoke_calibrated_ensure

        files["ramic_headless.py"] = calibrated_supervisor(files["ramic_headless.py"])
        launch_config["min_available_mib"] = minimum
    files["edastack_start_" + request["start_token"]] = ""
    if (directory / "startup-abandoned.json").exists():
        raise NotConfigured("Managed launch was cancelled before the supervisor request")
    timeout = min(config.startup_timeout, remaining())
    _write(directory / "startup-submitted.json", {"root": config.root}, durable=True)
    try:
        if minimum is None:
            value = supervisor._invoke("ensure", timeout, config=launch_config, files=files)
        else:
            value = invoke_calibrated_ensure(supervisor, timeout, launch_config, files)
    except RuntimeError as exc:
        # The bridge exposes the supervisor's final stderr line. Only these known
        # ensure preconditions prove the supervisor rejected the launch before spawning.
        if not _known_startup_rejection(str(exc), config.root):
            raise
        _write(directory / "startup-rejected.json", {"start_token": request["start_token"], "reason": str(exc)}, durable=True)
        raise NotConfigured(str(exc)) from exc
    started, generation = value.get("launched", False), value["generation"]
    native = {"generation": generation, "launched": started}
    if started and "launcher" in value:
        native["launcher"] = value["launcher"]
    _write(directory / "startup-native.json", native, durable=True)
    while value["status"] == "starting":
        time.sleep(min(0.25, remaining()))
        value = supervisor.inspect(remaining())
        if value.get("generation") != generation:
            raise RuntimeError("Managed generation changed during stage startup")
    if value["status"] not in {"probing", "ready"}:
        raise RuntimeError("Managed Virtuoso exited during stage startup")
    health = _connect_supervisor(supervisor, value, remaining, health=True)
    value = supervisor.inspect(remaining())
    if value["status"] != "ready" or value["generation"] != generation:
        raise RuntimeError("Managed generation changed after startup health check")
    return value, started, health


def _confirm_managed_generation_exit(tunnel, root, generation, uid, remaining, *, binding=None, startup=None):
    from ..eda import virtuoso_process_lineage

    if not re.fullmatch(r"[a-f0-9]{32}", generation):
        raise NotConfigured("Invalid original managed generation")
    runner = tunnel.ssh_runner
    archive = Path(root) / "generations" / generation

    def probe(argv):
        if runner is not None:
            return runner.run_command(shlex.join(argv), timeout=remaining())
        return subprocess.run(argv, capture_output=True, text=True, timeout=remaining())

    scope = probe(["/usr/bin/head", "-c", "4096", "--", str(archive / "scope.json")])
    early_exit = None
    launcher = None
    if scope.returncode == 0:
        cgroup = "/" + Path(json.loads(scope.stdout)["cgroup"]).relative_to("/sys/fs/cgroup").as_posix()
    elif binding is None:
        # The supervisor can exit before recording the scope or starting Virtuoso.
        stopped = probe(["/usr/bin/head", "-c", "4096", "--", str(archive / "exit.json")])
        exit_record = json.loads(stopped.stdout) if stopped.returncode == 0 else {}
        early_exit = {}
        if (isinstance(exit_record, dict) and exit_record.get("reason") == "launch_failed"
                and exit_record.get("returncode", "missing") is None
                and isinstance(exit_record.get("finished_at"), (int, float))):
            early_exit["exit"] = exit_record
        elif startup is None or "started_launcher" not in startup:
            raise NotConfigured("The original managed startup has no exit receipt or recorded launcher")
        if startup is not None and "started_launcher" in startup:
            launcher = startup["started_launcher"]
            if launcher is not None and (not isinstance(launcher, dict)
                    or any(type(launcher.get(key)) is not int or launcher[key] <= 0 for key in ("pid", "startticks"))):
                raise NotConfigured("The original managed launcher birth identity is invalid")
            early_exit["startup_launcher"] = launcher
        unit = f"vb-headless-{generation}.scope"
        status = probe(["/usr/bin/systemctl", "--user", "--all", "--no-pager", "show",
                        "--property=Id,LoadState,ActiveState,ControlGroup", "--", unit])
        properties = dict(line.split("=", 1) for line in status.stdout.splitlines() if "=" in line)
        if (status.returncode not in {0, 1} or properties.get("Id") != unit
                or properties.get("LoadState") not in {"loaded", "not-found"}
                or properties.get("ActiveState") != "inactive" or "ControlGroup" not in properties):
            raise NotConfigured("The original startup scope is not confirmed inactive")
        cgroup = properties["ControlGroup"]
        early_exit.update(scope_unit=unit, scope_load_state=properties["LoadState"])
    else:
        raise NotConfigured("The original managed scope is unavailable")
    target = {"generation": generation, "virtuoso_pid": None, "processes": {"scope": cgroup} if cgroup else {}}
    if binding:
        target.update(virtuoso_pid=binding["virtuoso_pid"], startticks=int(binding["virtuoso_startticks"]))
    elif launcher:
        target.update(virtuoso_pid=launcher["pid"], startticks=launcher["startticks"])
    proof = virtuoso_process_lineage(target, runner, remaining())
    if (proof["uid"] != uid or proof["original"] is not None or proof["children"]
            or cgroup and proof.get("scope_populated") is not False):
        raise NotConfigured("The original managed process or scope has not confirmed exit")
    return {"generation": generation, "state": "exited", "root": root, "scope": proof["scope"], **(early_exit or {})}


def _has_startup_marker(tunnel, root, generation, token, remaining):
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        return False
    marker = Path(root) / "generations" / generation / ("edastack_start_" + token)
    if tunnel.ssh_runner is None:
        return marker.is_file()
    check = tunnel.ssh_runner.run_command(shlex.join(["/usr/bin/test", "-f", str(marker)]), timeout=remaining())
    return check.returncode == 0


def _inspect_remote_startup_generation(tunnel, root, generation, remaining, *, launcher=None, endpoint=None):
    """Inspect a failed startup's remote generation directory (exit.json, ready.json, PID liveness)."""
    runner = tunnel.ssh_runner

    def probe(argv):
        if runner is not None:
            return runner.run_command(shlex.join(argv), timeout=remaining())
        return subprocess.run(argv, capture_output=True, text=True, timeout=remaining())

    def read_json_file(path: Path):
        res = probe(["/usr/bin/head", "-c", "4096", "--", str(path)])
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            parsed = json.loads(res.stdout)
            return parsed if isinstance(parsed, dict) else {"raw": parsed}
        except ValueError:
            return {"raw": res.stdout.strip()[:200]}

    archive_exists = False
    exit_record = None
    ready_record = None
    if isinstance(generation, str) and re.fullmatch(r"[a-f0-9]{32}", generation):
        archive = Path(root) / "generations" / generation
        if runner is None:
            archive_exists = archive.is_dir()
        else:
            archive_exists = probe(["/usr/bin/test", "-d", str(archive)]).returncode == 0
        if archive_exists:
            exit_record = read_json_file(archive / "exit.json")
            ready_record = read_json_file(archive / "ready.json")

    candidate_pids: set[int] = set()
    if isinstance(launcher, dict):
        pid = launcher.get("pid")
        if type(pid) is int and pid > 1:
            candidate_pids.add(pid)
    if isinstance(ready_record, dict):
        for key in ("pid", "virtuoso_pid", "daemon_pid", "supervisor_pid"):
            pid = ready_record.get(key)
            if type(pid) is int and pid > 1:
                candidate_pids.add(pid)
        rec = ready_record.get("record")
        if isinstance(rec, dict) and type(rec.get("pid")) is int and rec["pid"] > 1:
            candidate_pids.add(rec["pid"])
    if isinstance(endpoint, dict):
        rec = endpoint.get("record")
        if isinstance(rec, dict) and type(rec.get("pid")) is int and rec["pid"] > 1:
            candidate_pids.add(rec["pid"])
        dpid = endpoint.get("daemon_pid")
        if type(dpid) is int and dpid > 1:
            candidate_pids.add(dpid)

    alive_pids: set[int] = set()
    if candidate_pids:
        if runner is None:
            for pid in sorted(candidate_pids):
                try:
                    os.kill(pid, 0)
                    alive_pids.add(pid)
                except PermissionError:
                    alive_pids.add(pid)
                except ProcessLookupError:
                    pass
                except OSError:
                    pass
        else:
            pid_list = " ".join(str(p) for p in sorted(candidate_pids))
            res = runner.run_command(
                f"for p in {pid_list}; do kill -0 \"$p\" 2>/dev/null && echo \"$p\"; done; true",
                timeout=remaining(),
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    text = line.strip()
                    if text.isdigit():
                        val = int(text)
                        if val in candidate_pids:
                            alive_pids.add(val)

    return {
        "generation": generation,
        "archive_exists": archive_exists,
        "exit": exit_record,
        "ready": ready_record,
        "pids_checked": sorted(candidate_pids),
        "alive_pids": sorted(alive_pids),
        "any_pid_alive": bool(alive_pids),
    }


def _probe_dead_binding_exit(tunnel, supervisor, root, value, binding, request, remaining):
    """Verify (and optionally retire when cancel_remote=True) a bound managed Virtuoso instance."""
    from ..eda import virtuoso_process_lineage

    ref = binding.get("ref") if isinstance(binding.get("ref"), dict) else {}
    target_gen = ref.get("launch_id")
    vpid = binding.get("virtuoso_pid")
    if (not isinstance(target_gen, str) or not re.fullmatch(r"[a-f0-9]{32}", target_gen)
            or type(vpid) is not int or vpid <= 0):
        raise NotConfigured("The original managed binding has no verifiable generation or PID")
    raw_start = binding.get("virtuoso_startticks")
    vstart = None
    if raw_start is not None:
        try:
            vstart = int(raw_start)
        except (TypeError, ValueError) as exc:
            raise NotConfigured("The original managed binding has invalid virtuoso_startticks") from exc
    uid = request["managed_profile"]["uid"]

    generation = value.get("generation", "")
    same_gen_active = generation == target_gen and value.get("status") not in {"absent", "exited"}
    if request.get("cancel_remote") is True and same_gen_active:
        final = supervisor._invoke("stop", min(28, remaining()), generation=target_gen)
        tunnel._close_headless_forward(value)
        if isinstance(final, dict) and final.get("generation") == target_gen:
            value = final
        else:
            value = supervisor.inspect(remaining())
        generation = value.get("generation", "")
        same_gen_active = generation == target_gen and value.get("status") not in {"absent", "exited"}

    if same_gen_active:
        raise NotConfigured("The original managed generation supervisor is still active")

    runner = tunnel.ssh_runner
    archive = Path(root) / "generations" / target_gen

    def probe(argv):
        if runner is not None:
            return runner.run_command(shlex.join(argv), timeout=remaining())
        return subprocess.run(argv, capture_output=True, text=True, timeout=remaining())

    exit_record = None
    exit_res = probe(["/usr/bin/head", "-c", "4096", "--", str(archive / "exit.json")])
    if exit_res.returncode == 0 and exit_res.stdout.strip():
        try:
            parsed = json.loads(exit_res.stdout)
            exit_record = parsed if isinstance(parsed, dict) else {"raw": parsed}
        except ValueError:
            exit_record = {"raw": exit_res.stdout.strip()[:200]}

    cgroup = None
    scope_res = probe(["/usr/bin/head", "-c", "4096", "--", str(archive / "scope.json")])
    if scope_res.returncode == 0 and scope_res.stdout.strip():
        try:
            scope_data = json.loads(scope_res.stdout)
            if isinstance(scope_data, dict) and isinstance(scope_data.get("cgroup"), str):
                cgroup = "/" + Path(scope_data["cgroup"]).relative_to("/sys/fs/cgroup").as_posix()
        except (ValueError, TypeError):
            cgroup = None

    target = {
        "generation": target_gen,
        "virtuoso_pid": vpid,
        **({"startticks": vstart} if vstart is not None else {}),
        "processes": {"scope": cgroup} if cgroup else {},
    }
    proof = virtuoso_process_lineage(target, runner, remaining())
    if (proof["uid"] != uid
            or proof["original"] is not None
            or proof["children"]
            or (cgroup and proof.get("scope_populated") is not False)):
        raise NotConfigured("The original managed Virtuoso process or scope has not confirmed exit")

    if generation == target_gen:
        tunnel._close_headless_forward(value)
    return {
        "generation": target_gen,
        "state": "exited",
        "root": root,
        "reason": "exit_json_present" if exit_record is not None else "remote_instance_exited",
        "exit": exit_record,
        "remote_status": value.get("status"),
        "virtuoso_pid": vpid,
        "scope": proof.get("scope"),
    }


def _settle_stage_generation(tunnel, request, remaining):
    supervisor = tunnel._headless
    root = supervisor.config.root
    if root != request["started_root"]:
        raise NotConfigured("The original managed startup root changed")
    value = supervisor.inspect(remaining())
    generation = value.get("generation", "")
    binding = request.get("confirmed_binding")
    if request.get("dead_instance_probe") is True and isinstance(binding, dict):
        return _probe_dead_binding_exit(tunnel, supervisor, root, value, binding, request, remaining)
    reader = binding and (request.get("managed_reader") or request.get("waveform_reader"))
    expected = binding["ref"]["launch_id"] if reader else request.get("started_generation")
    if request.get("auto_settle") is True and binding is None:
        target_gen = expected or (generation if re.fullmatch(r"[a-f0-9]{32}", generation) else None)
        inspection = _inspect_remote_startup_generation(
            tunnel, root, target_gen, remaining,
            launcher=request.get("started_launcher"),
            endpoint=value.get("endpoint") if target_gen and generation == target_gen else None,
        )
        if inspection["exit"] is not None:
            tunnel._close_headless_forward(value)
            return {
                "generation": target_gen, "state": "exited", "root": root,
                "auto_settled": True, "reason": "exit_json_present",
                "exit": inspection["exit"], "ready": inspection["ready"],
                "alive_pids": inspection["alive_pids"],
            }
        if value.get("status") in {"absent", "exited", "unhealthy"} and not inspection["any_pid_alive"]:
            tunnel._close_headless_forward(value)
            return {
                "generation": target_gen, "state": "exited", "root": root,
                "auto_settled": True, "reason": "remote_generation_dead_or_absent",
                "remote_status": value.get("status"), "ready": inspection["ready"],
                "alive_pids": inspection["alive_pids"],
            }
        if target_gen is not None and inspection["pids_checked"] and not inspection["any_pid_alive"]:
            if generation == target_gen and value.get("status") not in {"absent", "exited"}:
                try:
                    supervisor._invoke("stop", min(15, remaining()), generation=target_gen)
                except Exception:
                    pass
            tunnel._close_headless_forward(value)
            return {
                "generation": target_gen, "state": "exited", "root": root,
                "auto_settled": True, "reason": "remote_pid_dead",
                "ready": inspection["ready"], "alive_pids": [],
            }
        if (re.fullmatch(r"[a-f0-9]{32}", generation)
                and (expected is None or generation == expected)
                and _has_startup_marker(tunnel, root, generation, request.get("start_token"), remaining)):
            final = supervisor._invoke("stop", min(28, remaining()), generation=generation)
            tunnel._close_headless_forward(value)
            if final.get("generation") == generation and final.get("status") == "exited":
                return {
                    "generation": generation, "state": "exited", "root": root,
                    "auto_settled": True, "reason": "stopped_unconfirmed_startup",
                }
    if expected is not None:
        if (not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{32}", expected)
                or not reader and not _has_startup_marker(tunnel, root, expected, request.get("start_token"), remaining)):
            raise NotConfigured("The original managed generation has no matching startup identity")
        if generation != expected:
            return _confirm_managed_generation_exit(tunnel, root, expected, request["managed_profile"]["uid"],
                                                    remaining, binding=binding, startup=request)
    if not re.fullmatch(r"[a-f0-9]{32}", generation):
        raise NotConfigured("The original managed launch is not visible")
    if binding:
        endpoint = value.get("endpoint") or {}
        owns_generation = (generation == binding["ref"]["launch_id"]
                           and endpoint.get("record", {}).get("pid") == binding["virtuoso_pid"]
                           and str(endpoint.get("virtuoso_startticks")) == binding["virtuoso_startticks"])
    else:
        owns_generation = expected is not None or _has_startup_marker(
            tunnel, root, generation, request.get("start_token"), remaining)
    if not owns_generation:
        raise NotConfigured("Current managed generation does not match the original admission identity")
    final = supervisor._invoke("stop", min(28, remaining()), generation=generation)
    if expected is not None and final.get("generation") != generation:
        recovered = _confirm_managed_generation_exit(tunnel, root, expected, request["managed_profile"]["uid"],
                                                     remaining, binding=binding, startup=request)
        tunnel._close_headless_forward(value)
        return recovered
    if final.get("generation") != generation or final.get("status") != "exited":
        raise RuntimeError("The original managed stage scope did not confirm termination")
    tunnel._close_headless_forward(value)
    return {"generation": generation, "state": "exited", "root": root}


def _describe_managed(request: dict, directory: Path, remaining) -> dict:
    from virtuoso_bridge.transport.tunnel import SSHClient
    profile = _load_environment(request["profile"])
    tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
    succeeded = False
    try:
        _install_tunnel_readiness_guard(tunnel, remaining)
        config = request["managed_profile"]
        expected_host = config["host_alias"]
        host_ok = (
            tunnel.daemon_host == expected_host
            or (expected_host == "local" and tunnel.ssh_runner is None
                and tunnel.daemon_host in {"local", "localhost", "127.0.0.1"})
        )
        if not tunnel.managed_headless or not host_ok:
            raise NotConfigured("The selected bridge profile does not name the managed host")
        supervisor = tunnel._headless
        root = supervisor.config.root
        if not Path(root).is_relative_to(config["trusted_base"]) or root == config["trusted_base"]:
            raise NotConfigured("The managed root is outside the site profile")
        if supervisor.config.executable != config["launcher"]:
            raise NotConfigured("The managed launcher differs from the site profile")
        value = supervisor.inspect(remaining())
        if workspace_owner := request.get("workspace_owner"):
            from ..managed_bootstrap import run_workspace_operation

            run_workspace_operation(tunnel.ssh_runner, config, root, "verify_owner", remaining, owner=workspace_owner,
                                    require_owner=value["status"] not in {"absent", "exited"})
        if request["operation"] == "managed_start_reconcile":
            result = _settle_stage_generation(tunnel, request, remaining)
            succeeded = True
            return result
        if request["operation"] == "managed_status":
            succeeded = True
            return {"status": value["status"], "launch_id": value.get("generation")}
        if request["operation"] == "managed_stop":
            if value["status"] in {"absent", "exited"}:
                tunnel._close_headless_forward(value)
                succeeded = True
                return {"status": "exited", "launch_id": value.get("generation"), "stopped": False}
            stopped = supervisor.stop()
            succeeded = True
            return {"status": stopped.get("status", "exited"),
                    "launch_id": stopped.get("generation", value.get("generation")), "stopped": True}
        started, health = False, None
        pdk_id = config.get("pdk")
        if pdk_id and (request.get("verify_pdk_paths")
                       or (request.get("start_token") and value["status"] in {"absent", "exited"})):
            pdk_paths = request.get("required_pdk_paths")
            if pdk_paths is None:
                pdk_paths = _required_pdk_paths(pdk_id)
            _verify_pdk_paths_on_host(pdk_id, pdk_paths, tunnel.ssh_runner, remaining)
        if request.get("start_token") and value["status"] in {"absent", "exited"}:
            if not supervisor.config.scope_timeout:
                raise NotConfigured("Automatic managed stages require a bounded Virtuoso scope")
            from ..native_resources import GUEST_MEMORY_PROBE, minimum_available_mib

            bootstrap = request.get("provision_workspace") is True
            minimum = minimum_available_mib(cold=True) if bootstrap else 6144
            command = ["/usr/bin/python3", "-c", GUEST_MEMORY_PROBE, str(minimum)]
            if tunnel.ssh_runner is None:
                memory = subprocess.run(command, capture_output=True, text=True, timeout=remaining())
            else:
                memory = tunnel.ssh_runner.run_command(shlex.join(command), timeout=remaining())
            if memory.returncode:
                raise NotConfigured("Automatic Virtuoso stage admission could not inspect guest resources")
            memory_report = json.loads(memory.stdout)
            if reasons := memory_report["admission_reasons"]:
                raise NotConfigured("Automatic Virtuoso stage admission failed: " + ", ".join(reasons))
            mem_avail = memory_report.get("mem_available_mib")
            if (request.get("has_idle_siblings") is True
                    and isinstance(mem_avail, (int, float))
                    and mem_avail < _SIBLING_COEXISTENCE_MIN_MIB):
                raise NotConfigured(
                    f"{_SIBLING_RECLAIM_PREFIX} available memory {int(mem_avail)} MiB "
                    f"< {_SIBLING_COEXISTENCE_MIN_MIB} MiB coexistence threshold"
                )
            previous = value
            launch_request = {**request, "min_available_mib": minimum} if bootstrap else request
            value, started, health = _start_stage_generation(supervisor, launch_request, directory, remaining)
            if previous.get("generation") and previous["generation"] != value["generation"]:
                tunnel._close_headless_forward(previous)
        elif request.get("verify_workspace") and value["status"] == "ready":
            from ..managed_bootstrap import run_workspace_operation

            run_workspace_operation(tunnel.ssh_runner, config, root, "provision", remaining,
                                    owner=request.get("workspace_owner"))
        if value["status"] != "ready" or value["endpoint"]["record"]["uid"] != config["uid"]:
            raise NotConfigured("The managed profile has no verified ready generation")
        endpoint = value["endpoint"]
        build = request.get("known_build")
        probe_budget = lambda: min(25.0, remaining())

        def _probe_existing(val, *, need_health: bool):
            local_caps = _connect_supervisor(supervisor, val, probe_budget, health=False)
            local_health = None
            if need_health:
                local_health = _connect_supervisor(supervisor, val, probe_budget, health=True)
                if local_health["daemon_instance"] != local_caps["daemon_instance"]:
                    raise NotConfigured("Daemon changed during the managed health check")
            return local_caps, local_health

        need_health = health is None and (not build or request.get("known_launch_id") != value["generation"])
        if health is not None:
            caps = health
        else:
            try:
                caps, health = _probe_existing(value, need_health=need_health)
            except Exception as exc:
                recoverable_probe = (
                    isinstance(exc, (TimeoutError, socket.timeout, subprocess.TimeoutExpired, ConnectionError))
                    or is_bridge_auth_or_receipt_error(exc)
                )
                can_recover = bool(request.get("start_token")) and recoverable_probe
                if not can_recover:
                    raise
                # First try reconnecting on a fresh SSH forward and reloaded ready.json token.
                close_fwd = getattr(tunnel, "_close_headless_forward", None)
                if callable(close_fwd):
                    try:
                        close_fwd(value)
                    except Exception:
                        pass
                _terminate_owned_tunnel_proc(tunnel)
                refreshed = supervisor.inspect(probe_budget())
                recovered = False
                if refreshed.get("status") == "ready" and refreshed.get("endpoint", {}).get("record", {}).get("uid") == config["uid"]:
                    try:
                        value = refreshed
                        endpoint = value["endpoint"]
                        caps, health = _probe_existing(value, need_health=True)
                        recovered = True
                    except Exception:
                        recovered = False
                if not recovered:
                    # The existing managed generation is wedged or failing token auth; retire it and start fresh.
                    gen_id = value.get("generation")
                    invoke_fn = getattr(supervisor, "_invoke", None)
                    if callable(invoke_fn) and isinstance(gen_id, str) and gen_id and value.get("status") not in {"absent", "exited"}:
                        try:
                            invoke_fn("stop", min(25.0, remaining()), generation=gen_id)
                        except Exception:
                            pass
                    if callable(close_fwd):
                        try:
                            close_fwd(value)
                        except Exception:
                            pass
                    _terminate_owned_tunnel_proc(tunnel)
                    bootstrap = request.get("provision_workspace") is True
                    if bootstrap:
                        from ..native_resources import minimum_available_mib
                        launch_request = {**request, "min_available_mib": minimum_available_mib(cold=True)}
                    else:
                        launch_request = request
                    value, started, health = _start_stage_generation(supervisor, launch_request, directory, remaining)
                    if value["status"] != "ready" or value["endpoint"]["record"]["uid"] != config["uid"]:
                        raise NotConfigured("Fresh managed generation did not become ready after retiring wedged instance")
                    endpoint = value["endpoint"]
                    caps = health
        if health is not None:
            build = health["version"]
        bound_port = getattr(tunnel, "port", None)
        descriptor = {"launch_id": value["generation"], "daemon_uuid": caps["daemon_instance"], "root": root,
                      "virtuoso_pid": endpoint["record"]["pid"],
                      "virtuoso_startticks": str(endpoint["virtuoso_startticks"]), "build": build,
                      "stage_started_generation": started, "remote_port": endpoint["record"]["port"],
                      "scope": value.get("scope")}
        if type(bound_port) is int and 1 <= bound_port <= 65535:
            descriptor["local_port"] = bound_port
        succeeded = True
        return descriptor
    finally:
        if not succeeded:
            _terminate_owned_tunnel_proc(tunnel)
        tunnel.close()


def resolve_instance(ctx: ToolContext, operation: str, request: dict) -> dict | None:
    profile, config = _resolve_managed_profile(
        ctx, request.get("profile"), pdk=request.get("pdk"), lib=request.get("lib"),
    )
    if config is None:
        return None
    scope = _managed_scope(ctx, profile, config)
    scope.mkdir(mode=0o700, parents=True, exist_ok=True)
    slot_state = scope / "binding.json"
    previous = json.loads(slot_state.read_text()) if slot_state.is_file() else None
    allow_start = request.get("action") != "results" and (
        operation in _COLD_MANAGED_OPERATIONS or request.get("_managed_stage") is True)
    bootstrap = getattr(ctx.settings, "managed_bridge_dir", None) is not None
    pdk_id = config.get("pdk")
    required_pdk_paths = _required_pdk_paths(pdk_id) if (pdk_id and (operation == "session_ensure" or allow_start)) else None
    if required_pdk_paths and config.get("host_alias") == "local":
        _verify_pdk_paths_on_host(pdk_id, required_pdk_paths, None, lambda: 15.0)
    timeout = request.get("timeout_seconds", 30)
    directory = ctx.work_dir / ("managed-describe-" + uuid.uuid4().hex[:8])
    launch_path = scope / "startup.json"
    launch_request = {"operation": "managed_describe", "profile": profile, "managed_profile": config,
                      "timeout_seconds": min(max(timeout, 90 if bootstrap and allow_start else 1),
                                             120 if allow_start else 30),
                      "known_build": previous["build"] if previous else None,
                      "known_launch_id": previous["ref"]["launch_id"] if previous else None}
    if operation == "session_ensure" and required_pdk_paths is not None:
        launch_request["verify_pdk_paths"] = True
        launch_request["required_pdk_paths"] = required_pdk_paths
    if allow_start:
        startup = {"job_id": ctx.job_id, "run_id": ctx.run_id, "directory": str(directory),
                   "profile": profile, "start_token": uuid.uuid4().hex}
        _write(launch_path, startup, durable=True)
        launch_request["start_token"] = startup["start_token"]
        if required_pdk_paths is not None:
            launch_request.setdefault("required_pdk_paths", required_pdk_paths)
        if bootstrap:
            launch_request["provision_workspace"] = True
            launch_request["verify_workspace"] = operation == "session_ensure"
        if _has_idle_sibling_candidate(ctx, profile, config):
            launch_request["has_idle_siblings"] = True
    response = _side_launch(launch_request, directory, ctx)
    if (allow_start and response["execution_status"] not in {"succeeded", "unknown"}
            and _is_memory_reclaimable_failure(response.get("summary"))):
        soft_reclaim = _SIBLING_RECLAIM_PREFIX in str(response.get("summary") or "")
        retired = _retire_idle_sibling_daemons(ctx, profile, config)
        if retired or soft_reclaim:
            retry_dir = ctx.work_dir / ("managed-describe-" + uuid.uuid4().hex[:8])
            startup = {"job_id": ctx.job_id, "run_id": ctx.run_id, "directory": str(retry_dir),
                       "profile": profile, "start_token": uuid.uuid4().hex}
            _write(launch_path, startup, durable=True)
            retry_request = {k: v for k, v in launch_request.items() if k != "has_idle_siblings"}
            retry_request["start_token"] = startup["start_token"]
            response = _side_launch(retry_request, retry_dir, ctx)
    if allow_start:
        if response["execution_status"] == "unknown" or (response["execution_status"] == "succeeded" and ctx.cancelled()):
            raise _ManagedStartupPending(response["summary"], startup)
        if response["execution_status"] != "succeeded":
            launch_path.unlink()
    if response["execution_status"] != "succeeded":
        raise NotConfigured(response["summary"])
    descriptor = response["data"]["descriptor"]
    if operation in _MANAGED_READERS and allow_start and not descriptor["stage_started_generation"]:
        # An already-ready generation was borrowed, so this read has no startup to retire.
        launch_path.unlink()
    launch = descriptor["launch_id"]
    found = {key: descriptor[key] for key in ("daemon_uuid", "root", "virtuoso_pid", "virtuoso_startticks", "build")}
    generation = previous["ref"]["generation"] if previous else 0
    if not previous or previous["ref"]["launch_id"] != launch:
        generation += 1
    elif previous["daemon_uuid"] != found["daemon_uuid"]:
        raise NotConfigured("Daemon changed within the same managed generation")
    from ..native_contracts import validate
    ref = validate("lifecycle", "InstanceRef",
                   {"host_id": config["host_alias"], "slot": scope.name, "generation": generation, "launch_id": launch})
    record = {"ref": ref, "profile": profile, **found}
    _write(slot_state, record, durable=True)
    return record


def managed_status(ctx: ToolContext, *, profile: str | None = None, pdk: str | None = None) -> Observation | None:
    profile, config = _resolve_managed_profile(ctx, profile, pdk=pdk)
    if config is None:
        return None
    scope = _managed_scope(ctx, profile, config)
    data = {"mode": "headless", "lifecycle": "managed", "profile": profile, "pdk": config["pdk"],
            "next_tools": ["virtuoso_session_ensure", "workflow_stage"]}
    request = {"operation": "managed_status", "profile": profile, "managed_profile": config, "timeout_seconds": 20}
    response = _side_launch(request, ctx.work_dir / ("managed-status-" + uuid.uuid4().hex[:8]), ctx)
    if response["execution_status"] != "succeeded":
        return Observation(execution_status=response["execution_status"], summary=response["summary"],
                           data={**data, "generation_status": "unavailable"}, evidence_level="administrative")
    descriptor = response["data"]["descriptor"]
    observed = descriptor["status"]
    data.update(generation_status={"absent": "idle", "exited": "idle", "ready": "active"}.get(observed, observed),
                generation=None)
    if observed == "ready":
        try:
            binding = json.loads((scope / "binding.json").read_text())
        except FileNotFoundError:
            binding = None
        if binding and binding["ref"]["launch_id"] == descriptor["launch_id"]:
            data["generation"] = binding["ref"]["generation"]
            data["launch_id"] = descriptor["launch_id"]
        else:
            data["generation_status"] = "unbound"
    if data["generation_status"] == "idle":
        data["recommended_call"] = (
            f"virtuoso_session_ensure(action='ensure', lib='<your_lib>', pdk={config['pdk']!r})"
        )
        summary = (
            "Managed headless Virtuoso is idle. "
            "Call virtuoso_session_ensure(action='ensure', lib=...) directly in one step to start and bind the session "
            "(no separate status poll needed), or use workflow_stage to start a design."
        )
    else:
        summary = (
            f"Managed headless Virtuoso is {data['generation_status']}. "
            "Use virtuoso_session_ensure for readiness or workflow_stage to start a design."
        )
    return Observation(summary=summary, data=data, evidence_level="administrative")


def bind_virtuoso_request(ctx: ToolContext, instance: dict, request: dict, *, maestro=None, stage_terminal=None,
                         startup=None) -> dict:
    from ..native_contracts import canonical_hash, validate
    ref = instance["ref"]
    validate("lifecycle", "InstanceRef", ref)
    scope = Path(ctx.settings.data_dir) / "managed" / ref["host_id"] / ref["slot"]
    lane = scope / ("generation-" + str(ref["generation"]))
    lane.mkdir(mode=0o700, parents=True, exist_ok=True)
    lease = {"id": uuid.uuid4().hex, "instance": ref, "job_id": ctx.job_id,
             "purpose": "rpc", "expires_boottime": time.clock_gettime(time.CLOCK_BOOTTIME)
             + request.get("timeout_seconds", 30) + 15}
    validate("lifecycle", "Lease", lease)
    _write(lane / "lease.json", lease)
    pending = {"instance": ref, "job_id": ctx.job_id, "request_sha256": canonical_hash(request),
               "state": "planned", "handle": None, "native_ref": None}
    validate("lifecycle", "PendingRequest", pending)
    path = scope / "pending.json"
    reader = _MANAGED_READERS.get(request["operation"]) if startup else None
    with _journal_lock(path):
        journal = {"pending": pending, "binding": instance, "locking": "posix_flock"}
        if maestro:
            journal["maestro"] = maestro
        if stage_terminal:
            journal["stage_terminal"] = stage_terminal
        if startup:
            journal["startup"] = startup
        if reader:
            journal[f"{reader}_release_pending"] = "unknown"
        _write(path, journal, durable=bool(reader))
    return {**request, "profile": instance["profile"], "_instance": instance,
            "_pending_path": str(path), "_lease": lease, "_original_request_sha256": pending["request_sha256"],
            **({f"_owned_{reader}_reader": True} if reader else {}),
            **({"_managed_maestro": maestro} if maestro else {}),
            **({"_managed_stage_terminal": stage_terminal} if stage_terminal else {})}


def _prepare_request_journal(ctx, request, directory):
    """Commit the job identity before the observer is launched."""
    operation = request["operation"]
    reader = _MANAGED_READERS.get(operation)
    if ((operation not in _JOURNALED_OPERATIONS and not (reader and request.get(f"_owned_{reader}_reader")))
            or operation == "maestro" and request.get("action") == "results"
            or operation == "vxl" and request.get("action") == "check_binding"
            and "_stage_layout_ports" not in request):
        return request
    path = ctx.work_dir / "request_journal.json"
    default_view = {"draw": "schematic", "symbol_generate": "symbol", "maestro": "maestro"}
    target = request.get("expected_cell") or {
        "lib": request.get("lib"), "cell": request.get("cell"),
        "view": request.get("layout_view") or request.get("symbol_view") or request.get("view") or default_view.get(operation),
    }
    with _journal_lock(path):
        _write(path, {"job_id": ctx.job_id, "run_id": ctx.run_id, "operation": operation,
                      "action": request.get("action"), "target": target, "requests": [],
                      "profile": request.get("profile"), "evidence_dir": directory.name,
                      "binding": request.get("_instance")}, durable=True)
    return {**request, "_request_journal": str(path)}


def _attach_operation_journal(client, endpoint, request, directory, remaining):
    from ..eda import virtuoso_process_lineage

    path = Path(request["_request_journal"])
    instance = request.get("_instance")
    tunnel = client._tunnel
    lineage = client.requests.endpoint_identity(timeout=min(5, remaining()))
    if instance and (lineage["daemon_instance"] != instance["daemon_uuid"]
                     or lineage["virtuoso_pid"] != instance["virtuoso_pid"]
                     or lineage["virtuoso_mode"] != "headless"
                     or lineage["virtuoso_startticks"] not in (None, int(instance["virtuoso_startticks"]))):
        raise NotConfigured("Signed Virtuoso identity differs from the admitted managed generation")
    if type(lineage["virtuoso_pid"]) is not int or not lineage["daemon_instance"]:
        raise NotConfigured("Virtuoso cannot authenticate a recoverable request identity")
    startticks = lineage.pop("virtuoso_startticks")
    lineage.update(
        profile=endpoint["profile"], host=tunnel.daemon_host, local=tunnel.ssh_runner is None,
        generation=instance["ref"]["launch_id"] if instance else None,
        startticks=int(instance["virtuoso_startticks"]) if instance else startticks,
    )
    try:
        processes = virtuoso_process_lineage(lineage, tunnel.ssh_runner, min(6, remaining()))
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        lineage["process_probe_error"] = str(exc)[:300]
    else:
        original = processes.get("original")
        if (original and original.get("uid", processes["uid"]) == processes["uid"]
                and (not lineage["boot_id"] or processes["boot_id"] == lineage["boot_id"])):
            lineage.update(boot_id=processes["boot_id"], startticks=original["startticks"], processes=processes)
    if not instance and request["operation"] not in {"skill", "interpret"}:
        guard = client.dialogs.enable_guard(pid=lineage["virtuoso_pid"], timeout=min(15, remaining()),
                                            protect_inflight=True, local_gui=lineage["local"])
        _write(directory / "guard_inspection.json", guard.model_dump(mode="json"))
    client.requests.allow_indeterminate_dialogs = request.get("dialog_guard") == "relaxed"

    before_managed, after_managed = client.requests.before_submit, client.requests.after_return

    def before(handle, skill):
        identity = handle.model_dump(mode="json")
        if any(identity[key] != lineage[key] for key in ("daemon_instance", "virtuoso_pid")):
            raise NotConfigured("Virtuoso instance changed before request submission")
        with _journal_lock(path):
            if path.with_name(_REQUEST_SUBMISSION_FENCE).is_file():
                raise NotConfigured("Reconciliation cancelled this Virtuoso request before submission")
            journal = json.loads(path.read_text())
            if any(entry["state"] == "sending" or entry["state"] == "unknown" for entry in journal["requests"]):
                raise NotConfigured("The preceding Virtuoso request requires reconciliation")
            if before_managed is not None:
                before_managed(handle, skill)
            journal["requests"].append({
                **lineage, **identity, "handle": identity, "state": "sending",
                "skill_sha256": hashlib.sha256(skill.encode("utf-8")).hexdigest(),
            })
            _write(path, journal, durable=True)

    def after(handle, result):
        if after_managed is not None:
            after_managed(handle, result)
        metadata = result.metadata or {}
        settled = metadata.get("request_state") == "completed" or metadata.get("request_sent") is False
        later = None
        if not settled and lineage.get("processes"):
            try:
                later = virtuoso_process_lineage(lineage, tunnel.ssh_runner, min(4, remaining()))
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                pass
        with _journal_lock(path):
            journal = json.loads(path.read_text())
            entry = journal["requests"][-1]
            if entry["handle"] != handle.model_dump(mode="json"):
                raise RuntimeError("Virtuoso request journal changed during execution")
            entry.update(
                state="returned" if settled else "unknown",
                result_status=getattr(result.status, "value", result.status),
                receipt={key: metadata[key] for key in
                         ("request_state", "request_sent", "outcome", "lane_state", "phase", "dialog_guard")
                         if key in metadata},
            )
            if later is not None:
                before = entry["processes"]
                if all(later.get(key) == before.get(key) for key in ("boot_id", "uid", "pid_namespace")):
                    children = {(row["pid"], row["startticks"]): row for row in before["children"] + later["children"]}
                    before["children"] = list(children.values())
            _write(path, journal, durable=True)

    client.requests.before_submit = before
    client.requests.after_return = after


def _attach_request_journal(client, path: Path, lease: dict) -> None:
    def before(handle, skill):
        from ..native_contracts import canonical_hash
        with _journal_lock(path):
            value = json.loads(path.read_text())
            pending = value["pending"]
            if (pending["instance"] != lease["instance"] or pending["job_id"] != lease["job_id"]
                    or time.clock_gettime(time.CLOCK_BOOTTIME) >= lease["expires_boottime"]
                    or pending["state"] not in ("planned", "returned") or value.get("admission_cleanup_pending")):
                raise RuntimeError("Managed request has no active lease or an earlier call needs reconciliation")
            pending.update(state="sending", handle=handle.model_dump(mode="json"),
                           request_sha256=canonical_hash(skill))
            _write(path, value, durable=True)

    def after(handle, result):
        with _journal_lock(path):
            try:
                value = json.loads(path.read_text())
            except FileNotFoundError:
                return
            pending = value["pending"]
            if (pending["instance"] != lease["instance"] or pending["job_id"] != lease["job_id"]
                    or pending["handle"] != handle.model_dump(mode="json") or pending["state"] != "sending"):
                return
            metadata = result.metadata or {}
            pending["state"] = ("returned" if metadata.get("request_state") == "completed"
                                 or metadata.get("request_sent") is False
                                 or metadata.get("outcome") == "not_started" else "unknown")
            _write(path, value, durable=bool(_reader_release_key(value)))

    client.requests.before_submit = before
    client.requests.after_return = after


def reconcile_instance_request(ctx: ToolContext, pending: dict) -> Observation:
    from ..native_contracts import validate
    request, binding = pending["pending"], pending["binding"]
    validate("lifecycle", "PendingRequest", request)
    handle = request["handle"]
    if (request["instance"] != binding["ref"] or not handle
            or handle["daemon_instance"] != binding["daemon_uuid"]
            or handle["virtuoso_pid"] != binding["virtuoso_pid"]):
        return Observation(execution_status="unknown", summary="Original managed request has no verified handle",
                           data={"pending": request}, evidence_level="administrative")

    def _query_receipt():
        return _side_launch(
            {"operation": "receipt", "request_handle": handle, "profile": binding["profile"],
             "_instance": binding, "timeout_seconds": 20},
            ctx.work_dir / ("managed-reconcile-" + uuid.uuid4().hex[:8]), ctx,
        )

    result = _query_receipt()
    data = result.get("data", {})
    metadata = data.get("bridge_result", {}).get("metadata", {})
    terminal = (metadata.get("request_handle") == handle
                and (metadata.get("request_state") == "completed" or metadata.get("request_sent") is False))
    err_items = [result.get("summary", ""), *(result.get("errors") or ()),
                 *((data.get("bridge_result") or {}).get("errors") or ())]
    auth_or_receipt_err = not terminal and is_bridge_auth_or_receipt_error(err_items)
    if auth_or_receipt_err:
        # Retry receipt lookup once on a fresh worker/tunnel in case a stale local forward
        # or transient daemon token read caused an empty/unauthenticated response.
        retry_res = _query_receipt()
        retry_data = retry_res.get("data", {})
        retry_meta = retry_data.get("bridge_result", {}).get("metadata", {})
        retry_terminal = (retry_meta.get("request_handle") == handle
                          and (retry_meta.get("request_state") == "completed"
                               or retry_meta.get("request_sent") is False))
        if retry_terminal or retry_res.get("execution_status") == "succeeded":
            result, data, metadata, terminal = retry_res, retry_data, retry_meta, retry_terminal
            auth_or_receipt_err = False
    extra = {}
    if auth_or_receipt_err:
        extra["auth_error"] = True
        extra["stalled_generation"] = True
    return Observation(execution_status=result["execution_status"] if terminal else "unknown",
                       summary=result["summary"], evidence_level="administrative", errors=result.get("errors", []),
                       data={**data, "pending": request, "terminal": terminal, **extra})


def _reconcile_managed_file(ctx, path, prior):
    observation = reconcile_instance_request(ctx, prior)
    if observation.data.get("terminal"):
        _write(ctx.work_dir / ("managed-resolved-" + uuid.uuid4().hex[:8] + ".json"),
               {"prior": prior, "observation": observation.model_dump(mode="json")})
        with _journal_lock(path):
            if path.is_file():
                current = json.loads(path.read_text())
                pending = current["pending"]
                if all(pending[key] == prior["pending"][key] for key in ("instance", "job_id", "handle")):
                    if maestro := current.get("maestro"):
                        owner = maestro.get("owner_job_id", pending["job_id"])
                        if not maestro["history"] and pending["handle"] == maestro["start_handle"]:
                            raw = observation.data.get("bridge_result", {})
                            output = raw.get("output") or ""
                            metadata = raw.get("metadata") or {}
                            rejected = metadata.get("request_sent") is False or metadata.get("outcome") == "not_started"
                            if rejected or (observation.execution_status == "succeeded"
                                            and re.fullmatch(r"\s*\(\s*nil\s*\)\s*", output)):
                                path.unlink()
                                return observation.model_copy(update={"data": {**observation.data,
                                    "maestro_run": {"state": "not_started", "job_id": owner}}})
                            if observation.execution_status == "succeeded":
                                history = re.fullmatch(r'\s*\(\s*"([A-Za-z0-9_.-]{1,80})"\s*\)\s*', output)
                                if history is not None:
                                    maestro["history"] = history[1]
                        if maestro["history"]:
                            observation = observation.model_copy(update={"data": {**observation.data, "maestro_run": {
                                "state": "started", "job_id": owner, "history": maestro["history"],
                                "marker": maestro.get("marker"),
                            }}})
                        pending["state"] = "returned"
                        _write(path, current)
                    elif _reader_release_key(current):
                        pending["state"] = "returned"
                        _write(path, current, durable=True)
                    elif current.get("stage_callback_pending"):
                        current["stage_callback_terminal"] = True
                        pending["state"] = "returned"
                        _write(path, current)
                    else:
                        path.unlink()
    return observation


def _record_startup_reconciliation(ctx: ToolContext, old_job_id: str | None, receipt: dict) -> None:
    """Update the original startup job receipt in State when accessible."""
    if not old_job_id or old_job_id == ctx.job_id:
        return
    try:
        state = State(ctx.settings.data_dir)
        old_job = state.job(old_job_id)
    except (KeyError, OSError, ValueError):
        return
    try:
        state.event(old_job_id, "managed_startup_reconciled", {
            "reconciled_by_job_id": ctx.job_id,
            "receipt": receipt,
        })
        observation = old_job.get("observation")
        if isinstance(observation, dict) and observation.get("execution_status") == "unknown":
            updated_data = dict(observation.get("data") or {})
            updated_data["startup_reconciled"] = {
                "reconciled_by_job_id": ctx.job_id,
                "state": receipt.get("state", "not_run"),
                "termination_verified": bool(receipt.get("termination_verified", True)),
                "identity": receipt.get("identity"),
            }
            updated_obs = {
                **observation,
                "execution_status": "not_run" if receipt.get("state") == "not_run" else observation["execution_status"],
                "summary": str(observation.get("summary") or "Managed startup unconfirmed")
                           + " (reconciled: startup settled)",
                "data": updated_data,
            }
            new_status = "failed" if old_job.get("status") == "interrupted" else old_job.get("status", "failed")
            state.update(old_job_id, new_status, updated_obs)
    except (KeyError, OSError, ValueError):
        pass


def _auto_settle_pending_startup(ctx: ToolContext, scope: Path, profile: str, config: dict,
                                 startup_path: Path, startup_record: dict) -> dict | None:
    """Auto-settle a dead/failed managed startup record (no user SKILL request was dispatched)."""
    if not isinstance(startup_record, dict):
        return None
    old_job_id = startup_record.get("job_id")
    start_token = startup_record.get("start_token")
    directory_raw = startup_record.get("directory")
    if not isinstance(directory_raw, str) or not directory_raw:
        return None
    # Never clear a startup belonging to an actively running job.
    if old_job_id and old_job_id != ctx.job_id:
        try:
            old_job = State(ctx.settings.data_dir).job(old_job_id)
        except (KeyError, OSError, ValueError):
            old_job = None
        if old_job is not None and old_job.get("status") in {"queued", "running", "cancel_requested"}:
            return None
    directory = Path(directory_raw)
    if directory.is_dir():
        try:
            with _journal_lock(directory / "startup-observer", blocking=False):
                submitted = directory / "startup-submitted.json"
                if not submitted.is_file():
                    _write(directory / "startup-abandoned.json",
                           {"reason": "Auto-reconciled dead startup before supervisor submission"})
        except BlockingIOError:
            return None
        except OSError:
            return None
    submitted = directory / "startup-submitted.json"
    native = directory / "startup-native.json"
    try:
        native_start = json.loads(native.read_text()) if native.is_file() else None
    except (OSError, ValueError):
        native_start = None
    owned = native_start is None or native_start.get("launched") is True
    rejected = directory.is_dir() and _startup_rejected(directory, start_token)
    stop_args = None
    if submitted.is_file() and owned and not rejected:
        try:
            started_root = json.loads(submitted.read_text())["root"]
        except (OSError, ValueError, KeyError):
            return None
        stop_args = {"started_root": started_root, "start_token": start_token, "auto_settle": True}
        if native_start is not None:
            if "generation" in native_start:
                stop_args["started_generation"] = native_start["generation"]
            if "launcher" in native_start:
                stop_args["started_launcher"] = native_start["launcher"]

    identity = {"state": "not_started", "auto_settled": True}
    if stop_args is not None:
        stopped = _side_launch(
            {"operation": "managed_start_reconcile", "timeout_seconds": 45,
             "profile": profile, "managed_profile": config, **stop_args},
            ctx.work_dir / ("managed-auto-reconcile-" + uuid.uuid4().hex[:8]),
            ctx,
        )
        if stopped["execution_status"] != "succeeded":
            return None
        identity = stopped["data"]["descriptor"]

    receipt = {
        "state": "not_run",
        "termination_verified": True,
        "managed_admission": True,
        "auto_settled": True,
        "identity": identity,
    }
    if directory.parent.is_dir():
        try:
            _write(directory.parent / "managed-admission-terminal.json", receipt, durable=True)
        except OSError:
            pass
    startup_path.unlink(missing_ok=True)
    pending_path = scope / "pending.json"
    if pending_path.is_file():
        try:
            with _journal_lock(pending_path):
                if pending_path.is_file():
                    prior = json.loads(pending_path.read_text())
                    if prior.get("startup") == startup_record and prior.get("pending", {}).get("state") == "planned":
                        pending_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    return receipt


def _pending_job_has_request_journal(ctx: ToolContext, job_id: str | None) -> bool:
    """Return True if the original job persisted a request_journal.json in its work_dir."""
    if not job_id:
        return False
    try:
        state = State(ctx.settings.data_dir)
        old_job = state.job(job_id)
        old_work_dir = state.work_dir(old_job)
    except (KeyError, OSError, ValueError):
        return False
    return (old_work_dir / "request_journal.json").is_file()


def _settle_dead_instance_pending(
    ctx: ToolContext,
    scope: Path,
    profile: str,
    config: dict,
    pending_path: Path,
    latest_pending: dict,
    *,
    cancel_remote: bool = False,
) -> dict | None:
    """Settle a stale pending.json when its exact bound Virtuoso instance is verified exited."""
    if not isinstance(latest_pending, dict):
        return None
    pending = latest_pending.get("pending")
    binding = latest_pending.get("binding")
    if not isinstance(pending, dict) or not isinstance(binding, dict):
        return None
    # Background detached Maestro runs, saved stage terminals, callback waits, and owned readers
    # must go through their dedicated reconciliation paths unless explicitly cancelling remote.
    if not cancel_remote and (
        latest_pending.get("maestro")
        or latest_pending.get("stage_terminal")
        or latest_pending.get("stage_callback_pending")
        or _reader_release_key(latest_pending)
    ):
        return None
    old_job_id = pending.get("job_id")
    if old_job_id:
        try:
            old_job = State(ctx.settings.data_dir).job(old_job_id)
        except (KeyError, OSError, ValueError):
            old_job = None
        if old_job is not None and old_job.get("status") in {"queued", "running", "cancel_requested"}:
            return None
    root = binding.get("root")
    ref = binding.get("ref") if isinstance(binding.get("ref"), dict) else {}
    launch_id = ref.get("launch_id")
    virtuoso_pid = binding.get("virtuoso_pid")
    if (not isinstance(root, str) or not root
            or not isinstance(launch_id, str) or not re.fullmatch(r"[a-f0-9]{32}", launch_id)
            or type(virtuoso_pid) is not int or virtuoso_pid <= 0):
        return None

    probe_request = {
        "operation": "managed_start_reconcile",
        "timeout_seconds": 45,
        "profile": profile,
        "managed_profile": config,
        "started_root": root,
        "confirmed_binding": binding,
        "dead_instance_probe": True,
        "cancel_remote": bool(cancel_remote),
    }
    probed = _side_launch(
        probe_request,
        ctx.work_dir / ("managed-dead-pending-" + uuid.uuid4().hex[:8]),
        ctx,
    )
    if not isinstance(probed, dict) or probed.get("execution_status") != "succeeded":
        return None
    descriptor = (probed.get("data") or {}).get("descriptor")
    if not isinstance(descriptor, dict) or descriptor.get("state") != "exited":
        return None
    if descriptor.get("generation") not in (None, launch_id):
        return None

    removed = False
    try:
        with _journal_lock(pending_path):
            if pending_path.is_file():
                current = json.loads(pending_path.read_text())
                cur_pending = current.get("pending") or {}
                if (cur_pending.get("job_id") == pending.get("job_id")
                        and cur_pending.get("handle") == pending.get("handle")
                        and cur_pending.get("instance") == pending.get("instance")):
                    pending_path.unlink()
                    removed = True
            else:
                removed = True
    except (OSError, ValueError):
        return None
    if not removed:
        return None
    return {
        "state": "cancelled" if cancel_remote else "failed",
        "termination_verified": True,
        "reason": "virtuoso_instance_replaced_or_exited",
        "job_id": pending.get("job_id"),
        "instance": pending.get("instance"),
        "identity": descriptor,
    }


def _retire_wedged_generation(
    ctx: ToolContext,
    scope: Path,
    profile: str,
    config: dict,
    *,
    pending_path: Path,
    startup_path: Path,
    binding_path: Path,
) -> dict | None:
    """Stop any active/wedged managed Virtuoso generation and clear pending/startup/binding state."""
    stop_req = {
        "operation": "managed_stop",
        "profile": profile,
        "managed_profile": config,
        "timeout_seconds": 45,
    }
    response = _side_launch(stop_req, ctx.work_dir / ("managed-stop-reconcile-" + uuid.uuid4().hex[:8]), ctx)
    if not isinstance(response, dict) or response.get("execution_status") != "succeeded":
        return None
    descriptor = (response.get("data") or {}).get("descriptor") or {}
    for target in (pending_path, startup_path, binding_path):
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "state": "cancelled",
        "termination_verified": True,
        "reason": "managed_generation_retired",
        "generation_retired": True,
        "stopped": bool(descriptor.get("stopped")),
        "launch_id": descriptor.get("launch_id"),
        "identity": descriptor,
    }


def managed_stop(ctx: ToolContext, *, profile: str | None = None, pdk: str | None = None) -> Observation:
    selected_profile, config = _resolve_managed_profile(ctx, profile, pdk=pdk)
    if config is None:
        return Observation(execution_status="not_run",
                           summary="virtuoso_session_ensure requires a managed headless profile",
                           data={"request_sent": False}, evidence_level="administrative")
    request = {"operation": "managed_stop", "profile": selected_profile,
               "managed_profile": config, "timeout_seconds": 45}
    response = _side_launch(request, ctx.work_dir / ("managed-stop-" + uuid.uuid4().hex[:8]), ctx)
    if response["execution_status"] != "succeeded":
        return Observation(execution_status=response["execution_status"], summary=response["summary"],
                           data={"action": "stop", "profile": selected_profile, "pdk": config.get("pdk")},
                           evidence_level="administrative")
    descriptor = response["data"]["descriptor"]
    scope = _managed_scope(ctx, selected_profile, config)
    try:
        (scope / "binding.json").unlink(missing_ok=True)
    except OSError:
        pass
    return Observation(
        execution_status="succeeded",
        verification_status="passed",
        summary=("Stopped managed headless Virtuoso generation" if descriptor.get("stopped")
                 else "Managed headless Virtuoso generation was already idle"),
        data={"action": "stop", "mode": "headless", "lifecycle": "managed",
              "profile": selected_profile, "pdk": config.get("pdk"), **descriptor},
        evidence_level="administrative",
    )


def reconcile_managed_session(ctx: ToolContext, *, profile: str | None = None, pdk: str | None = None,
                              job_id: str | None = None, cancel_remote: bool = False) -> Observation:
    """Public reconciliation entry point exposed via virtuoso_session_ensure(action='reconcile')."""
    selected_profile, config = _resolve_managed_profile(ctx, profile, pdk=pdk, recovery=True)
    if config is None:
        return Observation(execution_status="not_run",
                           summary="virtuoso_session_ensure requires a managed headless profile",
                           data={"request_sent": False}, evidence_level="administrative")
    scope = _managed_scope(ctx, selected_profile, config)
    startup_path = scope / "startup.json"
    pending_path = scope / "pending.json"
    binding_path = scope / "binding.json"
    startup_record = None
    prior_pending = None
    if startup_path.is_file():
        try:
            startup_record = json.loads(startup_path.read_text())
        except (OSError, ValueError):
            startup_record = None
    if pending_path.is_file():
        try:
            prior_pending = json.loads(pending_path.read_text())
        except (OSError, ValueError):
            prior_pending = None

    target_job_id = job_id
    if target_job_id is None:
        if startup_record and startup_record.get("job_id"):
            target_job_id = startup_record["job_id"]
        elif prior_pending:
            target_job_id = (prior_pending.get("maestro", {}).get("owner_job_id")
                             or prior_pending.get("pending", {}).get("job_id"))
        elif cancel_remote:
            # Explicit cancel_remote=True with no pending/startup still retires any wedged
            # remote generation and clears stale binding.json so the next call starts fresh.
            retired = None
            try:
                scope.mkdir(mode=0o700, parents=True, exist_ok=True)
                with _gui_lock(scope / "lane.lock", 45, ctx.cancelled):
                    retired = _retire_wedged_generation(
                        ctx, scope, selected_profile, config,
                        pending_path=pending_path, startup_path=startup_path, binding_path=binding_path,
                    )
            except (InterruptedError, TimeoutError, OSError, ValueError):
                retired = None
            if retired is not None:
                return Observation(
                    execution_status="succeeded",
                    verification_status="passed",
                    summary="Retired managed headless Virtuoso generation and cleared binding state; managed lane is clear",
                    data={"action": "reconcile", "profile": selected_profile, "reconciled": True,
                          "all_terminated": True, "generation_retired": True,
                          "receipt": retired, "receipts": [retired]},
                    evidence_level="administrative",
                )
            return Observation(
                execution_status="unknown",
                verification_status="not_evaluated",
                summary="Could not confirm remote managed Virtuoso generation retirement",
                data={"action": "reconcile", "profile": selected_profile, "reconciled": False,
                      "all_terminated": False, "generation_retired": False},
                evidence_level="administrative",
            )
        else:
            return Observation(
                execution_status="succeeded",
                verification_status="passed",
                summary="No pending managed startup or request to reconcile",
                data={"action": "reconcile", "profile": selected_profile, "reconciled": True,
                      "all_terminated": True, "nothing_pending": True},
                evidence_level="administrative",
            )

    job = None
    work_dir = None
    try:
        state = State(ctx.settings.data_dir)
        job = state.job(target_job_id)
        work_dir = state.work_dir(job)
    except (KeyError, OSError, ValueError):
        job = None

    if job is None:
        if startup_record and startup_record.get("job_id") == target_job_id:
            directory_raw = startup_record.get("directory")
            work_dir = Path(directory_raw).parent if isinstance(directory_raw, str) and directory_raw else ctx.work_dir
            job = {
                "id": target_job_id,
                "run_id": startup_record.get("run_id", ctx.run_id),
                "tool": "virtuoso_session_ensure",
                "status": "interrupted",
                "arguments": {"profile": startup_record.get("profile") or selected_profile},
                "observation": {"execution_status": "unknown", "data": {"managed_startup": startup_record}},
            }
        elif (prior_pending and target_job_id in {
                prior_pending.get("pending", {}).get("job_id"),
                prior_pending.get("maestro", {}).get("owner_job_id")}):
            work_dir = ctx.work_dir
            job = {
                "id": target_job_id,
                "run_id": ctx.run_id,
                "tool": "virtuoso_session_ensure",
                "status": "interrupted",
                "arguments": {"profile": selected_profile},
                "observation": {"execution_status": "unknown", "data": {"pending": prior_pending.get("pending")}},
            }
        else:
            return Observation(
                execution_status="not_run",
                summary=f"Unknown job_id {target_job_id!r} and no matching pending managed record",
                data={"action": "reconcile", "profile": selected_profile, "job_id": target_job_id,
                      "reconciled": False, "all_terminated": False},
                evidence_level="administrative",
            )

    receipt = reconcile_managed_stage(ctx, job, work_dir, cancel_remote=cancel_remote)

    # If standard stage reconciliation couldn't confirm a dead startup (e.g. exit.json with
    # non-launch_failed reason or dead remote PID), attempt dead-startup auto-settlement.
    if (receipt is None or receipt.get("termination_verified") is not True) and startup_path.is_file():
        try:
            with _gui_lock(scope / "lane.lock", 45, ctx.cancelled):
                if startup_path.is_file():
                    latest_startup = json.loads(startup_path.read_text())
                    if latest_startup.get("job_id") == target_job_id:
                        settled = _auto_settle_pending_startup(
                            ctx, scope, selected_profile, config, startup_path, latest_startup,
                        )
                        if settled is not None:
                            receipt = settled
        except (InterruptedError, TimeoutError, OSError, ValueError):
            pass

    # If a pending RPC handle exists on pending.json, try settling its receipt directly,
    # falling back to verified dead-instance settlement when its Virtuoso daemon already exited.
    if (receipt is None or receipt.get("termination_verified") is not True) and pending_path.is_file():
        try:
            with _gui_lock(scope / "lane.lock", 45, ctx.cancelled):
                if pending_path.is_file():
                    latest_pending = json.loads(pending_path.read_text())
                    if (latest_pending.get("pending", {}).get("job_id") == target_job_id
                            and latest_pending.get("pending", {}).get("handle")):
                        obs = _reconcile_managed_file(ctx, pending_path, latest_pending)
                        if obs.data.get("terminal"):
                            receipt = {
                                "state": "completed" if obs.execution_status == "succeeded" else obs.execution_status,
                                "termination_verified": True,
                                "receipt": obs.data,
                            }
                if (receipt is None or receipt.get("termination_verified") is not True) and pending_path.is_file():
                    latest_pending = json.loads(pending_path.read_text())
                    pending_owner = latest_pending.get("maestro", {}).get("owner_job_id")
                    if target_job_id in {latest_pending.get("pending", {}).get("job_id"), pending_owner}:
                        settled = _settle_dead_instance_pending(
                            ctx, scope, selected_profile, config, pending_path, latest_pending,
                            cancel_remote=cancel_remote,
                        )
                        if settled is not None:
                            receipt = settled
        except (InterruptedError, TimeoutError, OSError, ValueError):
            pass

    # When cancel_remote=True, always ensure the wedged managed generation is stopped and
    # pending.json / startup.json / binding.json are cleared so the next call starts fresh.
    if cancel_remote and (
        receipt is None
        or receipt.get("termination_verified") is not True
        or pending_path.is_file()
        or startup_path.is_file()
        or binding_path.is_file()
    ):
        try:
            scope.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _gui_lock(scope / "lane.lock", 45, ctx.cancelled):
                retired = _retire_wedged_generation(
                    ctx, scope, selected_profile, config,
                    pending_path=pending_path, startup_path=startup_path, binding_path=binding_path,
                )
                if retired is not None:
                    if isinstance(receipt, dict) and receipt.get("termination_verified") is True:
                        receipt = {**receipt, "generation_retired": True, "retired": retired}
                    else:
                        receipt = retired
        except (InterruptedError, TimeoutError, OSError, ValueError):
            pass

    terminated = bool(receipt and receipt.get("termination_verified") is True)
    if terminated:
        if cancel_remote:
            try:
                binding_path.unlink(missing_ok=True)
            except OSError:
                pass
        _record_startup_reconciliation(ctx, target_job_id, receipt)
        return Observation(
            execution_status="succeeded",
            verification_status="passed",
            summary=f"Reconciled managed job {target_job_id} ({receipt.get('state')}); managed lane is clear",
            data={"action": "reconcile", "profile": selected_profile, "job_id": target_job_id,
                  "receipt": receipt, "receipts": [receipt], "all_terminated": True, "reconciled": True,
                  **({"generation_retired": True} if receipt.get("generation_retired") else {})},
            evidence_level="administrative",
        )
    detail = ""
    if isinstance(receipt, dict):
        reason = receipt.get("summary") or receipt.get("reason")
        if reason:
            detail = f": {reason}"
    return Observation(
        execution_status="unknown",
        verification_status="not_evaluated",
        summary=f"Managed job {target_job_id} could not yet be confirmed terminated{detail}",
        data={"action": "reconcile", "profile": selected_profile, "job_id": target_job_id,
              "receipt": receipt, "receipts": [receipt] if receipt else [],
              "all_terminated": False, "reconciled": False},
        evidence_level="administrative",
    )


def _managed_call(ctx: ToolContext, request: dict, dispatch) -> Observation:
    from ..native_contracts import canonical_hash

    profile, config = _resolve_managed_profile(
        ctx, request.get("profile"), pdk=request.get("pdk"), lib=request.get("lib"),
    )
    scope = _managed_scope(ctx, profile, config)
    pending = scope / "pending.json"

    def blocked(prior, summary, **data):
        entry = prior["pending"]
        original = entry["job_id"] == ctx.job_id
        return Observation(execution_status="unknown" if original else "not_run", summary=summary,
                           evidence_level="administrative", data={"pending": entry, **data,
                           **({} if original else {"request_sent": False})})

    try:
        with _gui_lock(scope / "lane.lock", request.get("timeout_seconds", 30), ctx.cancelled):
            startup = scope / "startup.json"
            if startup.is_file():
                startup_record = json.loads(startup.read_text())
                if (request["operation"] == "session_ensure"
                        or request.get("_auto_reconcile_startup") is True
                        or startup_record.get("job_id") != ctx.job_id):
                    settled = _auto_settle_pending_startup(ctx, scope, profile, config, startup, startup_record)
                    if settled is not None:
                        _record_startup_reconciliation(ctx, startup_record.get("job_id"), settled)
                if startup.is_file():
                    job_hint = startup_record.get("job_id", "")
                    raise _ManagedStartupPending(
                        "Reconcile the original managed startup before another operation "
                        f"(call virtuoso_session_ensure(action='reconcile', job_id='{job_hint}') or job_reconcile)",
                        startup_record,
                    )
            with _journal_lock(pending):
                prior = json.loads(pending.read_text()) if pending.is_file() else None
                if prior and (prior.get("stage_terminal") or prior.get("maestro", {}).get("terminal")):
                    try:
                        completed = State(ctx.settings.data_dir).job(prior["pending"]["job_id"])
                    except KeyError:
                        completed = {}
                    result = completed.get("observation") or {}
                    if (result.get("execution_status") not in {"unknown", None}
                            and result.get("data", {}).get("managed_generation_released") is True):
                        pending.unlink()
                        prior = None
                if (prior and not (prior.get("maestro") or prior.get("stage_terminal") or prior.get("startup"))
                        and prior["pending"]["state"] == "planned"):
                    pending.unlink()
                    prior = None
            if prior and prior.get("stage_callback_pending"):
                return blocked(prior, "Reconcile the original managed stage callback before another operation "
                               f"(use virtuoso_session_ensure(action='reconcile', job_id='{prior['pending']['job_id']}') or job_reconcile)")
            if prior and _reader_release_key(prior):
                return blocked(prior, "Use virtuoso_session_ensure(action='reconcile', "
                               f"job_id='{prior['pending']['job_id']}') or job_reconcile for the original managed reader before another operation")
            if prior and prior.get("startup") and (
                    prior["pending"]["state"] == "planned" and not prior.get("stage_terminal")
                    or prior.get("admission_cleanup_pending")):
                raise _ManagedStartupPending(
                    "Reconcile the original managed stage admission before another operation "
                    f"(call virtuoso_session_ensure(action='reconcile', job_id='{prior['startup'].get('job_id', '')}') or job_reconcile)",
                    prior["startup"],
                )
            maestro = prior.get("maestro") if prior else None
            stage_terminal = prior.get("stage_terminal") if prior else None
            if maestro and prior["pending"]["state"] in {"sending", "running", "unknown"}:
                receipt = _reconcile_managed_file(ctx, pending, prior)
                if not receipt.data.get("terminal"):
                    return blocked(prior, receipt.summary, receipt=receipt.data)
                prior = json.loads(pending.read_text()) if pending.is_file() else None
                maestro = prior.get("maestro") if prior else None
            if maestro:
                keys = ("lib", "cell", "history", "marker")
                if (request["operation"] != "maestro" or request["action"] != "results" or not maestro["history"]
                        or any(request.get(key) != maestro[key] for key in keys)):
                    return blocked(prior, "A managed Maestro history requires reconciliation before another operation",
                                   maestro=maestro)
            elif stage_terminal:
                if (not request.get("_managed_stage") or stage_terminal["run_id"] != ctx.run_id
                        or stage_terminal["request_sha256"] != canonical_hash(request)):
                    return blocked(prior, "The original native stage has a saved result awaiting cleanup")
            elif prior:
                observation = _reconcile_managed_file(ctx, pending, prior)
                if not observation.data.get("terminal"):
                    settled_dead = None
                    if (request["operation"] == "session_ensure"
                            and prior["pending"].get("job_id") != ctx.job_id
                            and not _pending_job_has_request_journal(ctx, prior["pending"].get("job_id"))):
                        settled_dead = _settle_dead_instance_pending(
                            ctx, scope, profile, config, pending, prior, cancel_remote=False,
                        )
                        if settled_dead is not None:
                            _record_startup_reconciliation(ctx, prior["pending"].get("job_id"), settled_dead)
                    if settled_dead is None:
                        return blocked(prior, "Original managed request: " + observation.summary, receipt=observation.data)
                else:
                    # Only a distinct read-only or session_ensure job can proceed after retiring the original fence.
                    if ((request["operation"] not in _COLD_MANAGED_READS and request["operation"] != "session_ensure")
                            or prior["pending"]["job_id"] == ctx.job_id or pending.is_file()):
                        return observation.model_copy(update={
                            "summary": "Original managed request: " + observation.summary,
                            "execution_status": "not_run", "data": {**observation.data, "request_sent": False},
                        })
            if ctx.cancelled():
                raise InterruptedError("Cancelled before managed request")
            if (request["operation"] == "maestro" and request["action"] == "results"
                    and (capture := request.get("_stage_capture")) is not None):
                from ..maestro_stage import bind_builtin_site_models

                try:
                    request["_stage_capture"] = bind_builtin_site_models(
                        capture, ctx, request["_stage_design"], submission=maestro)
                except (KeyError, OSError, TypeError, ValueError) as exc:
                    if maestro:
                        return blocked(prior, str(exc), maestro=maestro)
                    raise NotConfigured(str(exc)) from exc
            instance = prior["binding"] if maestro or stage_terminal else resolve_instance(ctx, request["operation"], request)
            if (request["operation"] == "waveform_plot" and "_waveform_released_instance" in request
                    and not request.get("_managed_stage")):
                source = Path(request["_waveform_source"]["path"])
                allowed = [Path(instance["root"]) / "project", *config["read_roots"]]
                if not any(source.is_relative_to(root) for root in allowed):
                    raise NotConfigured("Archived waveform source is outside its original managed profile")
            admission = json.loads(startup.read_text()) if startup.is_file() else None
            bound = bind_virtuoso_request(ctx, instance, request, maestro=maestro, stage_terminal=stage_terminal,
                                          startup=admission)
            if admission:
                startup.unlink()
                if ctx.cancelled():
                    raise _ManagedStartupPending("Cancelled after managed admission and before the stage request", admission)
            try:
                result = dispatch(bound)
            except (InterruptedError, TimeoutError) as exc:
                result = Observation(execution_status="unknown", summary=str(exc), errors=[str(exc)],
                                     evidence_level="administrative")
            with _journal_lock(pending):
                journal = json.loads(pending.read_text())
                state = journal["pending"]["state"]
                reader_pending = _reader_release_key(journal)
                read = request["operation"] in _COLD_MANAGED_READS
                if (request["operation"] == "query" and not reader_pending and state == "planned"
                        and result.execution_status == "unknown"):
                    result = result.model_copy(update={"execution_status": "not_run",
                                                       "data": {**result.data, "request_sent": False}})
                if (result.data.get("state") == "callback_unconfirmed" and result.data.get("stage_owned")
                        and state in {"sending", "running", "unknown"}):
                    journal["stage_callback_pending"] = True
                    _write(pending, journal)
                if state in {"sending", "running", "unknown"} and result.execution_status != "unknown":
                    result = result.model_copy(update={"execution_status": "unknown", "verification_status": "not_evaluated",
                                                       "evidence_level": "administrative"})
                native_terminal = result.data.get("state") in {"completed", "not_started"}
                settled = (result.execution_status != "unknown" and state in {"planned", "returned"}
                           and (not journal.get("maestro") or native_terminal))
                read_slot_releasable = read and (
                    state == "returned" or state == "planned" and journal["pending"]["handle"] is None
                    and not journal.get("startup"))
                _write(ctx.work_dir / ("managed-receipt-" + uuid.uuid4().hex[:8] + ".json"), journal,
                       durable=read_slot_releasable and result.execution_status == "unknown")
                if not (journal.get("stage_terminal") or journal.get("maestro", {}).get("terminal")) and (
                        result.data.get("managed_generation_released") is True
                        or not reader_pending and (settled or read_slot_releasable)):
                    pending.unlink()
            if (result.execution_status == "succeeded"
                    and request.get("operation") in {"session_ensure", "draw", "symbol_generate"}
                    and isinstance(request.get("lib"), str) and request["lib"]
                    and config.get("pdk")):
                _record_managed_library_pdk(ctx, request["lib"], profile, config["pdk"])
            return result.model_copy(update={"data": {**result.data, "instance": instance["ref"],
                                                      "pending": journal["pending"]}})
    except _ManagedStartupPending as exc:
        if exc.startup["job_id"] != ctx.job_id:
            return Observation(execution_status="not_run", summary=str(exc), evidence_level="administrative",
                               data={"managed_startup": exc.startup, "request_sent": False})
        return Observation(execution_status="unknown", summary=str(exc), evidence_level="administrative",
                           data={"managed_startup": exc.startup})
    except (NotConfigured, InterruptedError, TimeoutError) as exc:
        return Observation(execution_status="not_run", summary=str(exc), evidence_level="administrative")


def managed_stage_result_pending(ctx, job):
    args = job.get("arguments", {})
    profile, config = _resolve_managed_profile(ctx, args.get("profile"), pdk=args.get("pdk"), lib=args.get("lib"))
    if config is None:
        return False
    path = _managed_scope(ctx, profile, config) / "pending.json"
    try:
        journal = json.loads(path.read_text())
    except FileNotFoundError:
        return False
    terminal = journal.get("stage_terminal")
    if not (terminal and terminal["run_id"] == job["run_id"] and journal["pending"]["job_id"] == job["id"]):
        return False
    if job.get("arguments", {}).get("action") == "export_gds":
        # Once a standalone exporter owns the operation, job_reconcile must
        # settle its original ExecRef. The OA readback alone cannot replay it.
        work = State(ctx.settings.data_dir).work_dir(job)
        if any((path / "execution.json").is_file() or (path / "exec-ref.json").is_file()
               for path in work.glob("layout-streamout-*")):
            return False
    return True


def _saved_reader_state(work_dir, job, binding, operation):
    """Read the original owned reader's worker outcome."""
    try:
        journal = json.loads((work_dir / "request_journal.json").read_text())
        folder = journal["evidence_dir"]
        if (journal["job_id"] != job["id"] or journal["run_id"] != job["run_id"]
                or journal["operation"] != operation or journal["binding"] != binding
                or not re.fullmatch(r"virtuoso-[a-f0-9]{12}", folder)):
            return "unknown"
        directory = work_dir / folder
        if directory.resolve() != directory:
            return "unknown"
        request = json.loads((directory / "request.json").read_text())
        reader = _MANAGED_READERS[operation]
        if (request.get("operation") != operation or request.get("_instance") != binding
                or not request.get(f"_owned_{reader}_reader")
                or request.get("_lease", {}).get("job_id") != job["id"]
                or operation == "waveform_plot" and request.get("_waveform_context", {}).get("run_id") != job["run_id"]):
            return "unknown"
        with (directory / "worker_result.json").open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            return "unknown"
        status = Observation.model_validate_json(raw).execution_status
    except (OSError, ValueError, TypeError, KeyError):
        return "unknown"
    return "completed" if status == "succeeded" else status


def _reconcile_managed_stage(ctx, job, work_dir, *, cancel_remote=False):
    """Settle an interrupted admission or explicitly retire the bound native stage."""
    terminal = work_dir / "managed-admission-terminal.json"
    arguments = job.get("arguments", {})
    requested_profile = arguments.get("profile")
    operation = job.get("tool", "").removeprefix("virtuoso_")
    if operation == "context_query":
        operation = "context"
    archived_profile = False
    if reader := _MANAGED_READERS.get(operation):
        bound_profile = work_dir / f"{reader}-reader-profile.json"
        if bound_profile.is_file():
            record = json.loads(bound_profile.read_text())
            if (record["run_id"], record["job_id"]) != (job["run_id"], job["id"]):
                raise ValueError("Managed reader profile record belongs to another job")
            requested_profile = record["profile"]
            archived_profile = True
        elif (operation == "waveform_plot" and not requested_profile and ctx.artifact_job is not None
              and (source_id := arguments.get("prior_job_id"))):
            try:
                source = ctx.artifact_job(source_id)
            except KeyError:
                pass
            else:
                if source.get("tool") == "virtuoso_maestro":
                    requested_profile = source.get("arguments", {}).get("profile")
    profile, config = _resolve_managed_profile(
        ctx,
        requested_profile,
        pdk=arguments.get("pdk"),
        lib=arguments.get("lib"),
        recovery=archived_profile,
    )
    if config is None:
        return json.loads(terminal.read_text()) if terminal.is_file() else None
    scope = _managed_scope(ctx, profile, config)
    startup_path = path = scope / "startup.json"
    pending_path = scope / "pending.json"
    data = (job.get("observation") or {}).get("data", {})
    original = data.get("managed_startup")
    if original and original["job_id"] != job["id"]:
        return {"state": "not_run", "termination_verified": True, "managed_admission": True,
                "identity": {"state": "blocked_by_prior_startup", "job_id": original["job_id"]}}
    callback = data.get("state") == "callback_unconfirmed" and data.get("stage_owned") is True
    if not (original or callback or startup_path.is_file() or pending_path.is_file()
            or terminal.is_file() or cancel_remote):
        return None
    unknown = {"state": "unknown", "termination_verified": False, "managed_admission": True}
    try:
        with _gui_lock(scope / "lane.lock", 45, ctx.cancelled):
            terminal_state = "not_run"
            if terminal.is_file():
                recovered = json.loads(terminal.read_text())
                if path.is_file() and json.loads(path.read_text())["job_id"] == job["id"]:
                    path.unlink()
                if pending_path.is_file():
                    pending = json.loads(pending_path.read_text())
                    owner = pending.get("maestro", {}).get("owner_job_id", pending["pending"]["job_id"])
                    same_cancelled_generation = (recovered["state"] == "cancelled"
                                                 and recovered["identity"]["generation"] == pending["binding"]["ref"]["launch_id"])
                    if job["id"] in {owner, pending["pending"]["job_id"]} and (
                            pending.get("stage_callback_pending") or pending.get("admission_cleanup_pending")
                            or _reader_release_key(pending) or same_cancelled_generation):
                        pending_path.unlink()
                return recovered
            prior = json.loads(pending_path.read_text()) if pending_path.is_file() else None
            release_key = _reader_release_key(prior) if prior else None
            owns_pending = prior and prior["pending"]["job_id"] == job["id"]
            if owns_pending and not prior.get("maestro"):
                early_rpc = (prior.get("startup") and job.get("arguments", {}).get("action") == "run"
                             and prior["pending"]["state"] in {"sending", "running", "returned", "unknown"})
                callback = callback or bool(prior.get("stage_callback_pending") or early_rpc)
            owned_reader = reader and owns_pending and prior.get("startup", {}).get("run_id") == job["run_id"]
            startup = json.loads(startup_path.read_text()) if startup_path.is_file() else None
            if (startup is None and prior and prior.get("startup") and not (owned_reader or release_key)
                    and (prior["pending"]["state"] == "planned" or prior.get("admission_cleanup_pending") == "startup")):
                startup, path = prior["startup"], pending_path
            if startup:
                if startup["job_id"] != job["id"] or startup["run_id"] != job["run_id"]:
                    return unknown if original else None
                directory = Path(startup["directory"])
                if (directory.parent != work_dir or not re.fullmatch(r"managed-describe-[a-f0-9]{8}", directory.name)
                        or not re.fullmatch(r"[a-f0-9]{32}", startup["start_token"])):
                    return unknown
                directory.mkdir(mode=0o700, exist_ok=True)
                if directory.resolve() != directory:
                    return unknown
                submitted = directory / "startup-submitted.json"
                try:
                    with _journal_lock(directory / "startup-observer", blocking=False):
                        if not submitted.is_file():
                            _write(directory / "startup-abandoned.json", {"reason": "Reconciled before supervisor submission"})
                except BlockingIOError:
                    return unknown
                if prior and prior.get("startup") == startup:
                    with _journal_lock(pending_path):
                        current = json.loads(pending_path.read_text())
                        if current["pending"]["state"] != "planned" or current["startup"] != startup:
                            return unknown
                        current["admission_cleanup_pending"] = "startup"
                        _write(pending_path, current)
                native = directory / "startup-native.json"
                native_start = json.loads(native.read_text()) if native.is_file() else None
                owned = native_start is None or native_start["launched"] is True
                rejected = _startup_rejected(directory, startup["start_token"])
                stop_args = {"started_root": json.loads(submitted.read_text())["root"],
                             "start_token": startup["start_token"]} if submitted.is_file() and owned and not rejected else None
                if stop_args and native_start is not None:
                    stop_args["started_generation"] = native_start["generation"]
                    if "launcher" in native_start:
                        stop_args["started_launcher"] = native_start["launcher"]
            elif owns_pending and (owned_reader or release_key):
                path = pending_path
                if not owned_reader:
                    return unknown
                release_key = f"{reader}_release_pending"
                with _journal_lock(path):
                    prior = json.loads(path.read_text())
                    if (prior["pending"]["job_id"] != job["id"]
                            or prior.get("startup", {}).get("run_id") != job["run_id"]
                            or _reader_release_key(prior) not in {None, release_key}):
                        return unknown
                    prior["admission_cleanup_pending"] = reader
                    terminal_state = prior.setdefault(release_key, "unknown")
                    _write(path, prior, durable=True)
                if terminal_state == "unknown":
                    rpc_state = prior["pending"]["state"]
                    if rpc_state == "planned":
                        terminal_state = "not_run"
                    elif rpc_state == "returned":
                        terminal_state = _saved_reader_state(work_dir, job, prior["binding"], operation)
                    else:
                        receipt = reconcile_instance_request(ctx, prior)
                        if receipt.data.get("terminal"):
                            rpc_state = "returned"
                            terminal_state = _saved_reader_state(work_dir, job, prior["binding"], operation)
                        elif cancel_remote:
                            terminal_state = "cancelled"
                        else:
                            return {**unknown, "summary": receipt.summary + " "
                                    "Use virtuoso_session_ensure(action='reconcile', cancel_remote=true) or "
                                    "job_reconcile with cancel_remote=true to retire its isolated reader."}
                    with _journal_lock(path):
                        latest = json.loads(path.read_text())
                        latest["pending"]["state"] = rpc_state
                        latest[release_key] = terminal_state
                        _write(path, latest, durable=True)
                stop_args = {"started_root": prior["binding"]["root"], "confirmed_binding": prior["binding"],
                             "managed_reader": True}
            elif callback:
                path = pending_path
                with _journal_lock(path):
                    prior = json.loads(path.read_text()) if path.is_file() else None
                    if not prior or prior.get("maestro") or prior["pending"]["job_id"] != job["id"]:
                        return unknown
                    prior["admission_cleanup_pending"] = "callback"
                    _write(path, prior)
                if not prior.get("stage_callback_terminal") and prior["pending"]["state"] != "returned":
                    receipt = reconcile_instance_request(ctx, prior)
                    if not receipt.data.get("terminal"):
                        return unknown
                    prior["stage_callback_terminal"] = True
                    _write(path, prior)
                stop_args = {"started_root": prior["binding"]["root"], "confirmed_binding": prior["binding"]}
            elif cancel_remote:
                path = pending_path
                with _journal_lock(path):
                    prior = json.loads(path.read_text()) if path.is_file() else None
                    if prior is None:
                        return None
                    maestro = prior.get("maestro")
                    terminal_stage = prior.get("stage_terminal")
                    admitted = prior.get("startup")
                    owner = (maestro or {}).get("owner_job_id", prior["pending"]["job_id"])
                    if (not (maestro or terminal_stage or admitted)
                            or job["id"] not in {owner, prior["pending"]["job_id"]}):
                        return None
                    prior["admission_cleanup_pending"] = "cancel"
                    _write(path, prior)
                terminal_state = "cancelled"
                stop_args = {"started_root": prior["binding"]["root"], "confirmed_binding": prior["binding"]}
            else:
                return unknown if original else None
            identity = {"state": "not_started"}
            if stop_args is not None:
                stopped = _side_launch({"operation": "managed_start_reconcile", "timeout_seconds": 45,
                                        "profile": profile, "managed_profile": config, **stop_args},
                                       ctx.work_dir / ("managed-start-reconcile-" + uuid.uuid4().hex[:8]), ctx)
                if stopped["execution_status"] != "succeeded":
                    return {**unknown, "summary": stopped["summary"]}
                identity = stopped["data"]["descriptor"]
            result = {"state": terminal_state, "termination_verified": True, "managed_admission": terminal_state == "not_run",
                      "identity": identity}
            if terminal_state == "unknown":
                result["reason"] = "virtuoso_instance_replaced_or_exited"
            _write(terminal, result, durable=True)
            path.unlink()
            if startup and path == startup_path and prior and prior.get("startup") == startup:
                pending_path.unlink()
            return result
    except (InterruptedError, TimeoutError):
        return unknown


def _request_process_probe(request, remaining):
    from ..eda import virtuoso_process_lineage
    from virtuoso_bridge.transport.tunnel import SSHClient

    profile = _load_environment(request["profile"])
    original = request["original"]
    tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
    try:
        binding = request.get("binding")
        if (profile != original["profile"] or tunnel.daemon_host != original["host"]
                or (tunnel.ssh_runner is None) != original["local"]
                or (binding is not None and (not tunnel.managed_headless or tunnel._headless.config.root != binding["root"]))):
            raise NotConfigured("The original Virtuoso host and profile could not be verified")
        return virtuoso_process_lineage(original, tunnel.ssh_runner, remaining())
    finally:
        tunnel.close()


def _mcp_maestro_completed(profile, marker, endpoint, remaining):
    """Read the bridge's original callback marker without using the CIW."""
    from virtuoso_bridge.transport.tunnel import SSHClient

    if not isinstance(marker, str) or not _MCP_MAESTRO_MARKER.fullmatch(marker):
        raise NotConfigured("Invalid attached MCP Maestro callback marker")
    profile = _load_environment(profile)
    tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
    try:
        if endpoint is not None:
            host = _mcp_endpoint(profile, tunnel)
            if any(endpoint.get(key) != value for key, value in host.items()):
                raise NotConfigured("The original MCP Maestro endpoint could not be verified")
        runner = tunnel.ssh_runner
        if runner is None:
            try:
                with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                    return stream.read(16) in {b"done", b"done\n"}
            except FileNotFoundError:
                return False
        path = shlex.quote(marker)
        result = runner.run_command(f"[ -f {path} ] && [ ! -L {path} ] && /usr/bin/head -c 16 -- {path}",
                                    timeout=remaining())
        return result.returncode == 0 and result.stdout in {"done", "done\n"}
    finally:
        tunnel.close()


def _request_termination(original, proof):
    """A changed endpoint alone cannot prove the original process stopped."""
    previous = original.get("processes") or {}
    if not proof or not original.get("startticks") or not original.get("boot_id") or not previous.get("original"):
        return False
    if proof["uid"] != previous["uid"] or proof["children"]:
        return False
    if proof["boot_id"] != original["boot_id"]:
        machine = previous.get("machine_id_sha256")
        return bool(machine and proof.get("machine_id_sha256") == machine)
    if previous.get("pid_namespace") != proof.get("pid_namespace"):
        return False
    if proof["original"] is not None:
        return False
    if previous.get("scope"):
        return proof.get("scope_populated") is False
    count = proof.get("unattributed_processes")
    return type(count) is int and count == 0


def reconcile_virtuoso_requests(ctx, job, work_dir, *, attached_lane_held=False):
    """Reconcile the original job's durable Virtuoso request without resubmission."""
    path = work_dir / "request_journal.json"
    if not path.is_file():
        return None
    unknown = {"state": "unknown", "termination_verified": False}
    if job.get("status") in {"queued", "running", "cancel_requested"}:
        return {**unknown, "reason": "original_job_is_active"}
    try:
        with _journal_lock(path.with_name("request_observer"), blocking=False), _journal_lock(path):
            journal = json.loads(path.read_text())
            if (journal["job_id"], journal["run_id"]) != (job["id"], job["run_id"]):
                raise ValueError("Virtuoso request journal belongs to a different job")
            requests = journal["requests"]
            fence = work_dir / _REQUEST_SUBMISSION_FENCE
            if not requests and not fence.is_file():
                _write(fence, {"job_id": job["id"], "run_id": job["run_id"]}, durable=True)
    except BlockingIOError:
        return {**unknown, "reason": "original_request_observer_running"}
    if not requests:
        if journal["binding"]:
            profile, config = _managed_profile(ctx, journal["profile"], recovery=journal["operation"] in _MANAGED_READERS)
            if config is None:
                return {**unknown, "reason": "original_managed_lane_unavailable"}
            lane = _managed_scope(ctx, profile, config) / "lane.lock"
        else:
            lane = None if attached_lane_held else ctx.settings.data_dir / "virtuoso.gui.lock"
        if lane is not None:
            # A runner can own the lane while waiting to enter the observer lock.
            # Release the observer lock before testing the lane so it can see the fence and exit.
            try:
                with _gui_lock(lane, 1, ctx.cancelled):
                    pass
            except (InterruptedError, TimeoutError):
                return {**unknown, "reason": "original_virtuoso_lane_unavailable"}
        return {"state": "not_run", "termination_verified": True, "reason": "submission_fenced_before_send"}
    entry = requests[-1]
    handle = entry["handle"]
    identity = {"request_handle": handle, "profile": entry["profile"], "target": journal["target"]}
    unknown.update(identity)
    directory = ctx.work_dir / ("virtuoso-reconcile-" + uuid.uuid4().hex[:8])
    active = None
    saved = entry.get("receipt", {})
    evidence = work_dir / journal["evidence_dir"]
    registration = evidence / "library-registration.json"
    if registration.is_file() and json.loads(registration.read_text()).get("state") != "completed":
        return {**unknown, "reason": "private_library_registration_unconfirmed"}
    start_path = evidence / "maestro_start.json"
    maestro_start = journal["operation"] == "maestro" and journal["action"] == "run" and start_path.is_file()
    start_handle = None
    if maestro_start:
        try:
            start_handle = json.loads(start_path.read_text())["data"]["request_handle"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        else:
            maestro_start = not any(row["handle"] == start_handle and row.get("receipt", {}).get("request_sent") is False
                                    for row in requests)
    background = maestro_start or (journal["operation"] == "vxl"
                                   and (evidence / "streamout-start.json").is_file()
                                   and not (evidence / "streamout-completed.json").is_file())
    # An owned reader needs proof its scope exited, beyond an RPC receipt.
    reader = journal["operation"] in _MANAGED_READERS
    if not reader and entry["state"] != "returned":
        observation = _side_launch({"operation": "receipt", "profile": entry["profile"],
                                    "request_handle": handle, "timeout_seconds": 10,
                                    **({"_instance": journal["binding"]} if journal["binding"] else {})},
                                   directory / "receipt", ctx)
        response = observation.get("data", {}).get("bridge_result", {})
        metadata = response.get("metadata", {})
        if metadata.get("request_handle") == handle:
            active = metadata.get("active_instance")
            saved = metadata
            if handle == start_handle and saved.get("request_sent") is False:
                background = False
        if saved.get("request_sent") is False and not background:
            return {**identity, "state": "not_run", "termination_verified": True,
                    "reason": "authenticated_pre_dispatch_rejection"}
        if saved.get("request_state") == "completed" and not background:
            return {**identity, "state": "completed" if classify_bridge(response) == "succeeded" else "failed",
                    "termination_verified": True, "reason": "original_request_receipt"}
    elif not (background or reader):
        state = ("not_run" if saved.get("request_sent") is False and (len(requests) == 1 or handle == start_handle) else
                 "completed" if entry.get("result_status") == "success" else "failed")
        return {**identity, "state": state, "termination_verified": True, "reason": "saved_original_request_receipt"}

    observed = _side_launch({"operation": "request_process_probe", "profile": entry["profile"],
                             "original": entry, "binding": journal["binding"], "timeout_seconds": 12},
                            directory / "process", ctx)
    proof = observed.get("data", {}).get("processes")
    if _request_termination(entry, proof):
        state = "failed"
        if reader and journal["binding"]:
            identity["instance"] = journal["binding"]["ref"]
            state = _saved_reader_state(work_dir, job, journal["binding"], journal["operation"])
        return {**identity, "state": state, "termination_verified": True,
                "reason": "virtuoso_instance_replaced_or_exited", "active_instance": active, "processes": proof}
    return {**unknown, "reason": "original_virtuoso_termination_unverified",
            "active_instance": active, "processes": proof}


def reconcile_managed_stage(ctx, job, work_dir, *, cancel_remote=False):
    lifecycle = _reconcile_managed_stage(ctx, job, work_dir, cancel_remote=cancel_remote)
    if lifecycle and lifecycle.get("termination_verified") is True:
        return lifecycle
    request = reconcile_virtuoso_requests(ctx, job, work_dir)
    if request and request.get("termination_verified") is True:
        pending = ctx.settings.data_dir / "virtuoso.pending.json"
        if pending.is_file():
            try:
                with _gui_lock(ctx.settings.data_dir / "virtuoso.gui.lock", 1, ctx.cancelled):
                    if pending.is_file():
                        original = json.loads(pending.read_text())
                        if (original.get("job_id"), original.get("run_id"), original.get("journal")) == (
                                job["id"], job["run_id"], str(work_dir / "request_journal.json")):
                            pending.unlink()
            except (InterruptedError, TimeoutError):
                pass
    if request and request.get("reason") == "virtuoso_instance_replaced_or_exited":
        job_args = job.get("arguments", {})
        profile, config = _resolve_managed_profile(
            ctx,
            request.get("profile") or job_args.get("profile"),
            pdk=job_args.get("pdk"),
            lib=job_args.get("lib"),
            recovery="instance" in request,
        )
        if config is not None:
            pending = _managed_scope(ctx, profile, config) / "pending.json"
            if pending.is_file():
                with _journal_lock(pending):
                    if pending.is_file():
                        value = json.loads(pending.read_text())
                        original = value["pending"]
                        same_reader = _reader_release_key(value) and original["instance"] == request.get("instance")
                        if original["job_id"] == job["id"] and (same_reader or original["handle"] == request["request_handle"]):
                            pending.unlink()
        return request
    if lifecycle or request:
        return lifecycle or request
    if job.get("status") == "interrupted" or (job.get("observation") or {}).get("execution_status") == "unknown":
        job_args = job.get("arguments", {})
        try:
            profile, config = _resolve_managed_profile(
                ctx, job_args.get("profile"), pdk=job_args.get("pdk"), lib=job_args.get("lib"), recovery=True,
            )
        except NotConfigured:
            profile, config = None, None
        if config is not None:
            scope = _managed_scope(ctx, profile, config)
            pending_path = scope / "pending.json"
            if pending_path.is_file():
                try:
                    with _gui_lock(scope / "lane.lock", 45, ctx.cancelled):
                        if pending_path.is_file():
                            latest_pending = json.loads(pending_path.read_text())
                            pending_owner = latest_pending.get("maestro", {}).get("owner_job_id")
                            if job["id"] in {latest_pending.get("pending", {}).get("job_id"), pending_owner}:
                                settled = _settle_dead_instance_pending(
                                    ctx, scope, profile, config, pending_path, latest_pending,
                                    cancel_remote=cancel_remote,
                                )
                                if settled is not None:
                                    return settled
                except (InterruptedError, TimeoutError, OSError, ValueError):
                    pass
        return {"state": "unknown", "termination_verified": False,
                "reason": "original_virtuoso_request_has_no_verified_lineage"}
    return None


def _managed_oa_target(client, binding: dict, lib: str, directory: Path, remaining) -> None:
    paths = _skill_record(client, f"list(when(ddGetObj({_quote(lib)}) ddGetObj({_quote(lib)})->readPath))",
                          remaining, directory, "managed_library")
    if len(paths) != 1 or not isinstance(paths[0], str) or not paths[0].startswith("/"):
        raise NotConfigured("Managed writes require an existing private OA work library")
    runner = client._tunnel.ssh_runner
    private = Path(binding["root"]) / "project"
    if runner is None:
        path = Path(paths[0]).resolve(strict=True)
    else:
        result = runner.run_command(shlex.join(["/usr/bin/realpath", "-e", "--", paths[0]]), timeout=remaining())
        path = Path(result.stdout.strip()) if result.returncode == 0 else Path("/")
    if path == private or not path.is_relative_to(private):
        raise NotConfigured("The target OA library is outside the managed project root")


def _ensure_managed_library(client, request, directory, remaining, mark_submitted):
    from ..managed_bootstrap import run_workspace_operation

    lib, tech = request["lib"], request["_managed_tech_library"]
    instance = request["_instance"]
    root = instance["root"]
    path = f"{root}/project/{lib}"
    quoted_lib, quoted_path, quoted_tech = map(_quote, (lib, path, tech))
    config = request.get("_library_workspace")
    if config:
        runner = client._tunnel.ssh_runner
        run_workspace_operation(runner, config, root, "check_library", remaining, lib)
        mark_submitted(library_target={"lib": lib, "path": path, "technology": tech})
        skill = f'''
let((sb currentTech)
  unless(ddGetObj({quoted_tech}) error("Managed PDK library is unavailable"))
  sb=ddGetObj({quoted_lib})
  unless(sb sb=ddCreateLib({quoted_lib} {quoted_path}))
  when(sb && sb~>readPath == {quoted_path}
    currentTech=techGetTechLibName(sb)
    when(null(currentTech) || (currentTech == {quoted_lib} && null(techGetTechFile(sb)))
      techBindTechFile(sb {quoted_tech})))
  list(when(sb sb~>readPath) when(sb techGetTechLibName(sb))))
'''
        values = _skill_record(client, skill, remaining, directory, "library_create")
        if values != [path, tech]:
            raise RuntimeError(f"Could not confirm provisioning of {lib} with technology {tech}")
        receipt = directory / "library-registration.json"
        _write(receipt, {"state": "submitted", "library": lib, "path": path}, durable=True)
        run_workspace_operation(runner, config, root, "register_library", remaining, lib)
        _write(receipt, {"state": "completed", "library": lib, "path": path}, durable=True)
        refresh = "ddUpdateLibList() "
    else:
        _managed_oa_target(client, instance, lib, directory, remaining)
        refresh = ""
    values = _skill_record(client,
        f'let((sb) {refresh}sb=ddGetObj({quoted_lib}) list(when(sb sb~>readPath) when(sb techGetTechLibName(sb))))',
        remaining, directory, "library_readback")
    if values != [path, tech]:
        message = f"Could not read back private OA library {lib} bound to {tech}"
        if config:
            raise RuntimeError(message)
        raise NotConfigured(message)
    return {"ensured_library": lib, "library_path": path, "tech_library": tech}


def _evidence_level(operation: str, execution_status: str, *, native_check_completed: bool = False) -> str:
    if execution_status == "not_run" or (operation == "pv" and not native_check_completed):
        return "administrative"
    if operation in _GUI_EVIDENCE_OPERATIONS:
        return "behavioral"
    if (execution_status == "unknown" and not native_check_completed) or operation in {"receipt", "read_file", "grep_file"}:
        return "administrative"
    return "native"


def _stage_oa_request(operation, request, ctx):
    from ..native_contracts import COMMON_DEFS, read_json_artifact, validate
    from ..stages import _lcv

    refs = ctx.stage_inputs
    if operation == "vxl" and getattr(ctx.settings, "ssh_alias", None) == "offline":
        request["_allow_unmeasured_matching"] = True
    if operation == "vxl" and refs and (ref := ctx.stage_inputs.get("design_matching_contract")):
        contract = read_json_artifact(ctx, ref)
        if (contract.get("schema_version") != 1 or (contract.get("lib"), contract.get("cell")) !=
                (request["lib"], request["cell"]) or (request.get("pdk") is not None
                and contract.get("pdk") != request.get("pdk"))
                or not re.fullmatch(r"[0-9a-f]{64}", str(contract.get("schematic_sha256", "")))):
            raise ValueError("Matching contract differs from the requested OA design")
        if refs.get("schematic_rev"):
            source = read_json_artifact(ctx, refs["schematic_rev"])
            if source.get("design", source)["revision_sha256"] != contract["schematic_sha256"]:
                raise ValueError("Matching contract differs from frozen schematic revision")
        request["_matching_contract"] = contract
    expected = ctx.expected_layout_revision if operation == "vxl" else None
    if not refs or "schematic_rev" not in refs:
        if expected is not None:
            raise ValueError("Layout continuation requires a frozen schematic revision")
        return
    maestro = operation == "maestro" and request["action"] in {"run", "results"}
    existing_layout = {"layout_rev", "gds"} <= refs.keys()
    edits_layout = operation == "vxl" and request["action"] in {"route", "place_pins"}
    layout = operation == "vxl" and (
        request["action"] in {"check_binding", "export_gds"}
        or edits_layout and (existing_layout or expected is not None)
    )
    if expected is not None:
        request["_stage_expected_layout_rev"] = expected
    if layout and request["action"] == "check_binding" and not existing_layout:
        from .. import virtuoso_vxl_pv

        if callable(getattr(virtuoso_vxl_pv, "publish_stage_layout", None)):
            return
    if layout and not (existing_layout or edits_layout) and not {"pin_contract", "layout_intent"} <= refs.keys():
        return
    if not (maestro or layout):
        return
    fields = COMMON_DEFS["DesignRev"]["required"]
    source = read_json_artifact(ctx, refs["schematic_rev"])
    source = source.get("design", source)
    design = validate("common", "DesignRev", {key: source[key] for key in fields})
    cells = {"schematic_rev": _lcv(design)}
    revisions = {"schematic_rev": design["revision_sha256"]}
    if maestro:
        bench_doc = read_json_artifact(ctx, refs["tb_snapshot"])
        bench = validate("common", "DesignRev", bench_doc["tb"])
        setup = validate("common", "Sha", bench_doc["maestro_setup_sha256"])
        dut = bench_doc["dut"]
        if bench_doc.get("bind_from_schematic_stage") is True:
            if refs["schematic_rev"]["run_id"] != ctx.run_id:
                raise ValueError("Deferred Maestro DUT must come from this run")
            expected = {key: value for key, value in design.items() if key != "revision_sha256"}
        else:
            expected = design
        if (dut != expected or bench["view"] != "schematic"
                or (bench["lib"], bench["cell"]) != (request["lib"], request["cell"])):
            raise ValueError("Maestro testbench differs from the frozen DUT revision")
        cells.update(tb_snapshot=_lcv(bench), maestro_setup={**_lcv(bench), "view": "maestro"})
        revisions.update(tb_snapshot=bench["revision_sha256"], maestro_setup=setup)
        request["_stage_probe"] = {"targets": cells, "revisions": revisions,
                                   "maestro": {"tb": _lcv(bench), "dut": _lcv(design)}}
        if plan := refs.get("test_plan"):
            from .. import maestro_stage

            plan_doc = read_json_artifact(ctx, plan)
            # Keep the frozen Stage metric specs beside the capture contract.
            # The native Maestro output table is not guaranteed to contain
            # calculator scalars in a headless session, so the worker uses
            # these definitions to evaluate the collected PSF analyses.
            request["_stage_metric_specs"] = plan_doc.get("specs", [])
            bridge_src = (
                ctx.settings.resolved_bridge_src()
                if hasattr(ctx.settings, "resolved_bridge_src")
                else getattr(ctx.settings, "bridge_src", None)
            )
            bridge_python = (
                ctx.settings.resolved_bridge_python()
                if hasattr(ctx.settings, "resolved_bridge_python")
                else getattr(ctx.settings, "bridge_python", None)
            )
            request["_stage_parser_root"] = str(bridge_src) if bridge_src is not None else ""
            request["_stage_parser_python"] = str(bridge_python) if bridge_python is not None else ""
            prepare_capture = getattr(maestro_stage, "capture_for_test_plan", None)
            if prepare_capture is not None:
                request["_stage_capture"] = prepare_capture(plan_doc, ctx, design["pdk"])
            elif (capture := plan_doc.get("maestro_capture")) is not None:
                request["_stage_capture"] = maestro_stage.validate_capture(capture, ctx, design["pdk"])
            if request["action"] != "results" and (capture := request.get("_stage_capture")) is not None:
                request["_stage_capture"] = maestro_stage.bind_builtin_site_models(capture, ctx, design)
    elif existing_layout:
        layout_doc = read_json_artifact(ctx, refs["layout_rev"])
        target = layout_doc.get("layout", layout_doc.get("design", layout_doc))
        target = validate("common", "DesignRev", {key: target[key] for key in fields})
        if (layout_doc.get("gds") != refs["gds"]
                or _lcv(target) != {"lib": request["lib"], "cell": request["cell"], "view": request["layout_view"]}):
            raise ValueError("Frozen layout export is not bound to the VXL target")
        cells["layout_rev"] = _lcv(target)
        revisions["layout_rev"] = target["revision_sha256"]
        if request["action"] == "route":
            request["_stage_expected_layout_rev"] = target["revision_sha256"]
        request["_stage_probe"] = {"targets": cells, "revisions": revisions}
    else:
        if _lcv(design) != {"lib": request["lib"], "cell": request["cell"], "view": request["sch_view"]}:
            raise ValueError("VXL export source differs from the frozen schematic")
        if request.get("pdk") not in {None, design["pdk"]}:
            raise ValueError("VXL export PDK differs from the frozen schematic")
        cells["layout_rev"] = {"lib": request["lib"], "cell": request["cell"], "view": request["layout_view"]}
        if edits_layout:
            revisions["layout_rev"] = expected
        else:
            pins = read_json_artifact(ctx, refs["pin_contract"])
            ports = pins.get("ordered_pins")
            if (pins.get("design") != design or not isinstance(ports, list) or not ports
                    or any(not isinstance(port, str) or not port for port in ports)
                    or len(set(ports)) != len(ports)):
                raise ValueError("Layout export requires the frozen schematic port contract")
            request["_stage_layout_ports"] = ports
            if request["action"] == "export_gds":
                request["_managed_stage"] = True  # read back OA before the standalone streamout publisher runs
        request["_stage_probe"] = {"targets": cells, "revisions": revisions}
    request["_stage_design"] = design


def _publish_stage_oa(ctx, result, request, args, directory):
    from ..native_contracts import artifact_ref, emit_stage_receipt, make_gate, publish_json

    data = result.get("data", {})
    if request["operation"] == "draw" and request.get("_stage_schematic"):
        if (result["execution_status"] == "succeeded"
                and (not request.get("_instance") or data.get("managed_generation_released") is True)
                and (proof := data.get("stage_schematic"))):
            from ..virtuoso_vxl_pv import publish_stage_schematic

            try:
                data["native_receipt"] = publish_stage_schematic(ctx, args, directory, proof)
            except (KeyError, OSError, ValueError) as exc:
                data["stage_export_error"] = str(exc)[:300]
            except RuntimeError as exc:
                data["stage_export_error"] = str(exc)[:300]
                result["execution_status"] = "unknown"
        return
    if request["operation"] == "vxl" and data.get("stage_layout") and ctx.stage_inputs:
        if (result["execution_status"] == "succeeded"
                and (not request.get("_instance") or data.get("managed_generation_released") is True)):
            from .. import virtuoso_vxl_pv

            if publish_layout := getattr(virtuoso_vxl_pv, "publish_stage_layout", None):
                try:
                    data["native_receipt"] = publish_layout(ctx, args, directory, data["stage_layout"])
                except (KeyError, OSError, ValueError) as exc:
                    data["stage_export_error"] = str(exc)[:300]
                    result["verification_status"] = "partial"
                except RuntimeError as exc:
                    data["stage_export_error"] = str(exc)[:300]
                    result.update(execution_status="unknown", verification_status="not_evaluated")
        return
    if data.get("stage_oa_verified") is not True:
        return
    if request["operation"] == "maestro" and data.get("state") == "completed":
        from ..maestro_setup import has_no_quantitative_specs

        if (result["execution_status"] != "succeeded" or
                not (result.get("verification_status") == "passed" or has_no_quantitative_specs(data))):
            return
        before_proof = artifact_ref(ctx, directory / "before/stage-oa.json", "maestro_admission")
        proof = artifact_ref(ctx, directory / "after/stage-oa.json", "maestro_readback")
        report = artifact_ref(ctx, directory / "maestro_results.json", "maestro_results")
        design = request["_stage_design"]
        probe = request["_stage_probe"]
        outputs = {}
        snapshots = []
        if request.get("_stage_capture"):
            from ..maestro_stage import publish_history

            try:
                snapshots = publish_history(ctx, directory, request, data)
            except (KeyError, OSError, ValueError, TypeError) as exc:
                data["stage_export_error"] = str(exc)[:300]
                return
            outputs["tb_snapshot"] = publish_json(ctx, "maestro-testbench.json", "tb_snapshot", {
                "design": design, "dut": design, "snapshots": snapshots,
            })
        baseline = publish_json(ctx, "maestro-baseline.json", "pre_baseline",
                                {"design": design, "history": data["history"], "report": report,
                                 "metrics": result["metrics"], "source": "virtuoso_maestro",
                                 "session_lcv": [probe["targets"]["maestro_setup"][key] for key in ("lib", "cell", "view")],
                                 "setup_sha256": probe["revisions"]["maestro_setup"], "snapshots": snapshots})
        outputs["pre_baseline"] = baseline
        data["design"] = design
        evidence = [before_proof, proof, report, *snapshots]
        release = directory / "maestro-instance-release.json"
        if release.is_file():
            evidence.append(artifact_ref(ctx, release, "managed_instance_release"))
        data["native_receipt"] = emit_stage_receipt("pre_sim", args, "completed", [ctx.job_id],
                                                    evidence, outputs)
    elif (request["operation"] == "vxl" and result["execution_status"] == "succeeded"
          and result.get("verification_status") == "passed"):
        proof = artifact_ref(ctx, directory / "vxl-stage/stage-oa.json", "layout_readback")
        report = artifact_ref(ctx, directory / "vxl.json", "vxl_readback")
        evidence = [proof, report]
        if "_stage_layout_ports" in request:
            if request.get("_instance") and data.get("managed_generation_released") is not True:
                return
            gds = artifact_ref(ctx, directory / "vxl-stage/layout.gds", "gds")
            streamout = artifact_ref(ctx, directory / "vxl-stage/streamout.json", "streamout")
            evidence.extend([streamout, artifact_ref(ctx, directory / "vxl-stage/xstream.log", "xstream_log")])
            release = directory / "layout-instance-release.json"
            if release.is_file():
                evidence.append(artifact_ref(ctx, release, "managed_instance_release"))
            layout = publish_json(ctx, "layout-revision.json", "layout_rev", {
                "layout": data["layout"], "schematic": request["_stage_design"], "gds": gds,
                "pin_contract": ctx.stage_inputs["pin_contract"], "streamout": streamout, "readback": proof,
            })
            outputs = {"layout_rev": layout, "gds": gds}
        else:
            outputs = {role: ctx.stage_inputs[role] for role in ("layout_rev", "gds")}
        fields = ("missing_instances", "missing_pins", "missing_pin_labels", "missing_nets")
        evaluated = [data[key] for key in fields if isinstance(data.get(key), list)]
        data["gate2"] = make_gate(len(fields), len(evaluated), sum(bool(rows) for rows in evaluated), evidence=[report])
        data["native_receipt"] = emit_stage_receipt("layout", args, "completed", [ctx.job_id], evidence, outputs)


_LAYOUT_EXPORT_FILES = ("vxl-stage/layout.gds", "vxl-stage/xstream.log", "vxl-stage/streamout.json")


def _restore_stage_layout_export(ctx, directory, terminal):
    from ..native_contracts import collected_artifact_root, verified_artifact

    refs = terminal["layout_export_evidence"]
    if [ref["path"] for ref in refs] != [f"{terminal['folder']}/{name}" for name in _LAYOUT_EXPORT_FILES]:
        raise ValueError("Recovered GDS evidence has unexpected paths")
    for name, ref in zip(_LAYOUT_EXPORT_FILES, refs):
        if (ref["run_id"], ref["job_id"]) != (ctx.run_id, terminal["job_id"]):
            raise ValueError("Recovered GDS evidence belongs to a different producer")
        root = collected_artifact_root(ctx.settings, ref)
        with verified_artifact(root, ref) as source, (directory / name).open("xb") as target:
            shutil.copyfileobj(source, target)


def _finish_managed_stage(ctx, request, directory, result):
    from ..maestro_stage import seal_terminal
    from ..native_contracts import artifact_ref

    operation = request["operation"]
    reader = _MANAGED_READERS.get(operation)
    release_name = {"draw": "schematic", "symbol_generate": "symbol", "maestro": "maestro", "vxl": "layout",
                    **_MANAGED_READERS}[operation]
    if reader:
        if not request.get(f"_owned_{reader}_reader"):
            return result
    elif (not request.get("_managed_stage") or operation == "maestro" and request["action"] not in {"run", "results"}
          or operation == "vxl" and request["action"] not in {"check_binding", "export_gds"}):
        return result
    path = Path(request["_pending_path"])
    journal = json.loads(path.read_text())
    if result["execution_status"] == "unknown" or journal["pending"]["state"] not in {"planned", "returned"}:
        return result
    data = result.setdefault("data", {})
    history = journal.get("maestro")
    if history and data.get("state") not in {"completed", "not_started"}:
        return {**result, "execution_status": "unknown", "verification_status": "not_evaluated",
                "data": {**data, **{key: history[key] for key in ("history", "marker", "session")}}}
    try:
        if history and data.get("state") == "completed" and not history.get("terminal"):
            if any(data.get(key) != history.get(key) for key in ("session", "history", "marker")):
                raise ValueError("Managed Maestro terminal result does not match the original history")
            _record_managed_maestro(request, {"terminal": seal_terminal(ctx, directory, request)})
        elif ((operation in {"draw", "vxl"}
               and (data.get("stage_schematic") or data.get("stage_layout") or data.get("stage_oa_verified"))
               or operation == "symbol_generate" and result["execution_status"] == "succeeded" and data.get("saved") is True)
              and not journal.get("stage_terminal")):
            terminal = seal_terminal(ctx, directory, request)
            if operation == "vxl" and "_stage_layout_ports" in request and not data.get("stage_layout"):
                terminal["layout_export_evidence"] = [
                    artifact_ref(ctx, directory / name, "layout_export") for name in _LAYOUT_EXPORT_FILES
                ]
            journal["stage_terminal"] = {"run_id": ctx.run_id, "request_sha256": request["_original_request_sha256"],
                                         "terminal": terminal}
            _write(path, journal)
    except (OSError, ValueError) as exc:
        return {**result, "execution_status": "unknown", "verification_status": "not_evaluated",
                "summary": f"Native terminal evidence could not be sealed: {exc}"}
    if reader:
        with _journal_lock(path):
            execution = result["execution_status"]
            release_key = f"{reader}_release_pending"
            journal[release_key] = "completed" if execution == "succeeded" else execution
            _write(path, journal, durable=True)
    instance = request["_instance"]
    profile, config = _managed_profile(ctx, request["profile"])
    stopped = _side_launch({"operation": "managed_start_reconcile", "timeout_seconds": 45, "profile": profile,
                            "managed_profile": config, "started_root": instance["root"],
                            "confirmed_binding": instance, **({"managed_reader": True} if reader else {})},
                           directory / "managed-release", ctx)
    if stopped["execution_status"] != "succeeded":
        return {**result, "execution_status": "unknown", "verification_status": "not_evaluated",
                "summary": "Managed generation termination was not confirmed: " + stopped["summary"]}
    _write(directory / f"{release_name}-instance-release.json", {
        **stopped["data"]["descriptor"], "instance": instance["ref"], "virtuoso_pid": instance["virtuoso_pid"],
        "virtuoso_startticks": instance["virtuoso_startticks"],
    })
    if reader:
        state = journal[release_key]
        _write(ctx.work_dir / "managed-admission-terminal.json",
               {"state": state, "termination_verified": True, "managed_admission": state == "not_run",
                "identity": stopped["data"]["descriptor"]}, durable=True)
    data["managed_generation_released"] = True
    return result


def _attach_route_evidence(ctx, result, request, directory):
    if request["operation"] != "vxl":
        return
    from ..native_contracts import artifact_ref
    from ..virtuoso_vxl_pv import route_summary

    data = result.setdefault("data", {})
    summary = data.setdefault("route_summary", route_summary())
    evidence = directory / "route_evidence.json"
    if evidence.is_file():
        try:
            summary["evidence_ref"] = artifact_ref(ctx, evidence, "vxl_route_readback")
        except (ValueError, OSError) as exc:
            data["route_evidence_error"] = str(exc)
            if summary["route_status"] == "verified":
                summary["route_status"] = "partial"
                result["verification_status"] = "partial"


def _persist_vxl_placement_binding(ctx, request, directory, result):
    """Keep source placement and binding evidence in the managed state lane."""
    if request.get("operation") != "vxl" or request.get("action") != "gen_from_source":
        return
    source = directory / "vxl-placement-binding.json"
    if not source.is_file():
        return
    try:
        receipt = json.loads(source.read_text())
        if not isinstance(receipt, dict) or receipt.get("schema_version") != 1:
            return
        value = {**receipt, "run_id": ctx.run_id, "job_id": ctx.job_id,
                 "managed_generation": request.get("_instance", {}).get("ref", {}).get("launch_id")}
        destinations = [Path(ctx.settings.data_dir) / "managed-vxl" / f"{request['lib']}__{request['cell']}"
                        ]
        managed_root = request.get("_instance", {}).get("root")
        if managed_root and Path(managed_root).is_dir():
            destinations.append(Path(managed_root) / "state" / "vxl" / f"{request['lib']}__{request['cell']}")
        for state in destinations:
            state.mkdir(mode=0o700, exist_ok=True, parents=True)
            _write(state / "placement-binding.json", value, durable=True)
        result.setdefault("data", {})["placement_binding_receipt"] = str(destinations[0] / "placement-binding.json")
    except (OSError, TypeError, ValueError):
        result.setdefault("data", {})["placement_binding_receipt_error"] = "managed state receipt could not be persisted"

