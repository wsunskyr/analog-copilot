"""Virtuoso tool definitions and dispatch wiring."""

from __future__ import annotations

# Each split module receives the transport namespace as its compatibility base.
# The facade synchronises monkeypatched attributes across all split modules.
from . import transport as _transport

for _name in dir(_transport):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_transport, _name)
del _name

def invoke(operation: str, args: dict, ctx: ToolContext) -> Observation:
    observation = _invoke(operation, args, ctx)
    if operation == "vxl":
        from ..virtuoso_vxl_pv import route_summary

        summary = observation.data.setdefault("route_summary", route_summary())
        if observation.execution_status != "succeeded" and summary["route_status"] == "verified":
            summary["route_status"] = "partial"
    return observation


def _invoke(operation: str, args: dict, ctx: ToolContext) -> Observation:
    if operation == "gui_handoff":
        from ..interaction_mode import normalize_interaction_mode
        from . import gui_attached

        directory = ctx.work_dir / ("virtuoso-gui-handoff-" + uuid.uuid4().hex[:12])
        directory.mkdir(parents=True, mode=0o700)
        try:
            interaction_mode = args.get("interaction_mode")
            if interaction_mode is not None:
                interaction_mode = normalize_interaction_mode(interaction_mode)
            clean_args = {key: value for key, value in args.items() if key != "interaction_mode"}
            request = _validate(operation, clean_args)
        except (KeyError, OSError, ValueError, TypeError, NotConfigured) as exc:
            return Observation(execution_status="not_run", verification_status="not_evaluated",
                               summary=str(exc), data={"request_sent": False},
                               evidence_level="administrative")
        runner = getattr(ctx.settings, "gui_handoff_runner", None)
        tunnel = None
        bridge_setup = None
        gui_client = None
        handoff_action = request.get("action", "handoff")
        raw_workspace = request.get("workspace")
        raw_cds_lib = request.get("cds_lib")
        local_workspace = None
        if raw_workspace and Path(str(raw_workspace)).expanduser().exists():
            local_workspace = Path(str(raw_workspace)).expanduser()
        elif raw_cds_lib and Path(str(raw_cds_lib)).expanduser().exists():
            cds_p = Path(str(raw_cds_lib)).expanduser()
            local_workspace = cds_p.parent if cds_p.is_file() else cds_p
        use_local_gate_directly = (
            runner is None
            and handoff_action in {"preflight", "resolve", "resume"}
            and local_workspace is not None
        )
        if runner is None and not use_local_gate_directly:
            profile = request.get("profile") or getattr(ctx.settings, "virtuoso_bridge_profile", None)
            try:
                gui_attached._load_environment(profile)
                from virtuoso_bridge.transport.tunnel import SSHClient

                tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
                runner = tunnel.ssh_runner
                bridge_setup = getattr(tunnel, "setup_path", None) or tunnel.existing_setup_path()
                if not bridge_setup:
                    default_state = SSHClient.read_state(None) or {}
                    bridge_setup = default_state.get("setup_path")
                if runner is None:
                    raise gui_attached.NotConfigured("GUI handoff requires a remote SSH runner")
            except Exception as exc:
                if tunnel is not None:
                    tunnel.close()
                return Observation(execution_status="not_run", verification_status="not_evaluated",
                                   summary=str(exc), data={"request_sent": False},
                                   evidence_level="administrative")
        try:
            session = gui_attached.active_gui_session(
                ctx.settings.data_dir, cell={"lib": request["lib"], "cell": request["cell"],
                                             "view": request.get("view", "schematic")},
                profile=request.get("profile"),
            )
            if session is not None:
                try:
                    gui_client, _ = gui_attached._existing_client(
                        request.get("profile"), request["timeout_seconds"], gui_session=session,
                    )
                except Exception:
                    gui_client = None
            result = gui_attached.gui_handoff(
                runner=runner, lib=request["lib"], cell=request["cell"], view=request.get("view", "schematic"),
                workspace=request.get("workspace"), action=request.get("action", "handoff"),
                profile=request.get("profile"), data_dir=ctx.settings.data_dir,
                decision=request.get("decision"), prompt_id=request.get("prompt_id"),
                side_by_side_path=request.get("side_by_side_path"), cds_lib=request.get("cds_lib"),
                bridge_setup=bridge_setup, client=gui_client,
                context_snapshot_sha256=request.get("context_snapshot_sha256"),
                interaction_mode=interaction_mode,
                run_id=ctx.run_id,
                settings=ctx.settings,
            )
            _write(directory / "gui_handoff.json", result, durable=True)
            status = result.get("status")
            execution = "succeeded" if status in {"ready", "action_required", "resolved"} else "failed"
            return Observation(execution_status=execution, verification_status="not_evaluated",
                               summary=("Virtuoso GUI handoff is awaiting a live decision" if status == "action_required"
                                        else "Virtuoso GUI handoff autonomously created a side-by-side draft"
                                        if status == "resolved" and result.get("autonomous_decision")
                                        else "Virtuoso GUI handoff completed" if execution == "succeeded"
                                        else str(result.get("summary") or result.get("reason") or status)),
                               data=result, evidence_level="native" if execution == "succeeded" else "administrative",
                               artifacts=[{"path": str(directory), "kind": "virtuoso_gui_handoff"}])
        finally:
            if gui_client is not None:
                gui_client.close()
            if tunnel is not None:
                tunnel.close()
    if operation == "animate" and args.get("action") == "managed_session":
        try:
            _managed_profile(ctx, args.get("profile"))
        except NotConfigured as exc:
            return Observation(execution_status="not_run", summary=str(exc), data={"request_sent": False},
                               evidence_level="administrative")
        return animate_session(ctx, args.get("plan"), profile=args.get("profile"))
    directory = ctx.work_dir / ("virtuoso-" + uuid.uuid4().hex[:12])
    directory.mkdir(parents=True, mode=0o700)
    session_action = "ensure"
    reconcile_job_id = None
    reconcile_cancel_remote = False
    try:
        if operation == "session_ensure":
            session_action = args.get("action", "ensure")
            if session_action not in {"ensure", "status", "stop", "reconcile"}:
                raise ValueError("action must be ensure, status, stop or reconcile")
            reconcile_job_id = args.get("job_id")
            if reconcile_job_id is not None and (not isinstance(reconcile_job_id, str) or not reconcile_job_id.strip()):
                raise ValueError("job_id must be a non-empty string")
            reconcile_cancel_remote = args.get("cancel_remote", False)
            if type(reconcile_cancel_remote) is not bool:
                raise ValueError("cancel_remote must be true or false")
            clean_args = {key: value for key, value in args.items()
                          if key not in {"action", "job_id", "cancel_remote"}}
            request = _validate(operation, clean_args)
        elif operation == "draw" and "pdk" in args:
            raw_pdk = args["pdk"]
            if (not isinstance(raw_pdk, str) or not 1 <= len(raw_pdk) <= 64
                    or not raw_pdk.strip() or raw_pdk != raw_pdk.strip()):
                raise ValueError("pdk must be a non-empty string")
            clean_args = {key: value for key, value in args.items() if key != "pdk"}
            request = _validate(operation, clean_args)
            request["pdk"] = _normalize_pdk_name(raw_pdk)
        elif operation == "vxl" and "pdk" in args:
            raw_pdk = args["pdk"]
            if (not isinstance(raw_pdk, str) or not 1 <= len(raw_pdk) <= 64
                    or not raw_pdk.strip() or raw_pdk != raw_pdk.strip()):
                raise ValueError("pdk must be a non-empty string")
            norm_pdk = _normalize_pdk_name(raw_pdk)
            request = _validate(operation, {**args, "pdk": norm_pdk})
        else:
            request = _validate(operation, args)
        if operation == "waveform_plot":
            waveform = _optional_module(operation)
            bind = getattr(waveform, "bind_waveform_plot", None)
            if bind is not None:
                request = bind({key: value for key, value in request.items() if key != "operation"}, ctx)
                request["operation"] = operation
        if operation == "query" or is_gui_profile(request.get("profile")):
            from . import gui_attached

            requested_profile = request.get("profile")
            gui_profile = is_gui_profile(requested_profile)
            session = gui_attached.active_gui_session(
                ctx.settings.data_dir,
                cell=request.get("expected_cell") if isinstance(request.get("expected_cell"), dict) else None,
                profile=requested_profile,
            )
            if gui_profile and session is None:
                raise NotConfigured("Requested GUI profile has no active bound GUI session")
            if session is not None and (gui_profile or requested_profile is None):
                request["_gui_session"] = session
                request["profile"] = session.get("profile") or requested_profile
        explicit_pdk = (
            request.get("pdk")
            if "pdk" in args and isinstance(request.get("pdk"), str)
            else (args.get("pdk") if isinstance(args.get("pdk"), str) else None)
        )
        effective_lib = request.get("lib")
        if effective_lib is None and isinstance(request.get("expected_cell"), dict):
            effective_lib = request["expected_cell"].get("lib")
        if effective_lib is None and isinstance(request.get("plan"), dict):
            target = request["plan"].get("target")
            if isinstance(target, dict):
                effective_lib = target.get("lib")
        route_pdk = explicit_pdk
        configured_pdks = {
            cfg.get("pdk")
            for cfg in (getattr(ctx.settings, "virtuoso_managed_profiles", {}) or {}).values()
            if isinstance(cfg, dict) and cfg.get("pdk")
        }
        if (route_pdk is None and operation == "query" and request.get("query") == "inspect_pdk_devices"
                and isinstance(effective_lib, str)):
            hint = _pdk_for_tech_library(effective_lib)
            if hint in configured_pdks:
                route_pdk = hint
        if (route_pdk is None and operation == "draw" and request.get("profile") is None
                and _lookup_managed_library(ctx, effective_lib) is None):
            device_pdks = {
                hint
                for dev in (request.get("devices") or ())
                if isinstance(dev, dict) and isinstance(dev.get("master"), str) and "/" in dev["master"]
                if (hint := _pdk_for_tech_library(dev["master"].split("/", 1)[0])) is not None
            }
            if len(device_pdks) == 1:
                only_pdk = next(iter(device_pdks))
                if only_pdk in configured_pdks:
                    route_pdk = only_pdk
        profile, managed_config = _resolve_managed_profile(
            ctx,
            request.get("profile"),
            pdk=route_pdk,
            lib=effective_lib,
        )
        if request.get("_gui_session") is not None:
            # A bound GUI listener is a separate endpoint from the managed
            # headless generation, even when both share the same bridge profile.
            managed_config = None
        if profile is not None:
            request["profile"] = profile
        if managed_config is not None and explicit_pdk is not None:
            managed_pdk = managed_config.get("pdk")
            if managed_pdk and _normalize_pdk_name(explicit_pdk) != managed_pdk:
                raise NotConfigured(f"The managed profile is configured for PDK {managed_pdk}")
        if managed_config is not None and effective_lib is not None:
            _check_managed_library_collision(ctx, effective_lib, managed_config.get("pdk"))
        if operation == "session_ensure":
            if managed_config is None:
                raise NotConfigured("virtuoso_session_ensure requires a managed headless profile")
            if session_action == "status":
                return managed_status(ctx, profile=profile)
            if session_action == "stop":
                return managed_stop(ctx, profile=profile)
            if session_action == "reconcile":
                return reconcile_managed_session(ctx, profile=profile, job_id=reconcile_job_id,
                                                 cancel_remote=reconcile_cancel_remote)
            if explicit_pdk is not None:
                request["pdk"] = _normalize_pdk_name(explicit_pdk)
            else:
                request["pdk"] = managed_config["pdk"]
            if request["pdk"] != managed_config["pdk"]:
                raise NotConfigured(f"The managed profile is configured for PDK {managed_config['pdk']}")
            from ..pdk_registry import get_pdk_config

            request["_managed_tech_library"] = get_pdk_config(request["pdk"])["oa_tech_lib"]
        if (managed_config is not None and getattr(ctx.settings, "managed_bridge_dir", None) is not None
                and operation in {"session_ensure", "draw", "symbol_generate"} and "lib" in request):
            from ..managed_workspace import TECH_LIBRARY, library_name
            from ..pdk_registry import get_pdk_config

            managed_pdk = managed_config.get("pdk")
            library_name(request["lib"], pdk=managed_pdk)
            request["_library_workspace"] = managed_config
            if managed_pdk:
                try:
                    tech_lib = get_pdk_config(managed_pdk)["oa_tech_lib"]
                except (KeyError, ValueError, FileNotFoundError):
                    tech_lib = TECH_LIBRARY
            else:
                tech_lib = TECH_LIBRARY
            request["_managed_tech_library"] = tech_lib
        if managed_config is not None and operation in _COLD_MANAGED_READS:
            if operation == "context":
                from .. import virtuoso_context

                path, params = virtuoso_context.validate(request["path"], request["additionalContext"])
                virtuoso_context.require_headless_context(path, params)
            _write(ctx.work_dir / f"{_MANAGED_READERS[operation]}-reader-profile.json",
                   {"run_id": ctx.run_id, "job_id": ctx.job_id, "profile": profile}, durable=True)
        if managed_config and operation == "draw" and request.get("open_window"):
            raise NotConfigured("Opening a schematic window requires an attached GUI profile")
        if operation == "animate" and request["action"] == "start":
            request["_animate_start_job"] = ctx.job_id
        if operation == "waveform_plot":
            if request.get("_local_psf"):
                return waveform.perform_waveform_plot(None, request, ctx, directory, request["timeout_seconds"])
            if (managed_config and "_waveform_released_instance" in request
                    and _can_start_archived_waveform_reader(ctx, request, profile, managed_config)):
                _write(ctx.work_dir / "waveform-reader-profile.json",
                       {"run_id": ctx.run_id, "job_id": ctx.job_id, "profile": profile}, durable=True)
                request["_managed_stage"] = True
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
            bridge_root = getattr(ctx.settings, "bridge_root", None)
            request["_waveform_context"] = {
                "run_id": ctx.run_id, "job_id": ctx.job_id, "work_dir": str(ctx.work_dir),
                "bridge_root": str(bridge_root) if bridge_root is not None else None,
                "bridge_src": str(bridge_src) if bridge_src is not None else None,
                "bridge_python": str(bridge_python) if bridge_python is not None else None,
                "data_dir": str(ctx.settings.data_dir),
            }
        if operation == "maestro":
            request["_maestro_meta_path"] = str(ctx.settings.data_dir / f"maestro_meta_{request['lib']}__{request['cell']}.json")
            refs = ctx.stage_inputs or {}
            if request["action"] == "setup" and "schematic_rev" in refs and "tb_snapshot" not in refs:
                request["_stage_maestro_setup"] = True
        if operation in {"vxl", "maestro"}:
            _stage_oa_request(operation, request, ctx)
        if operation == "vxl" and request["action"] == "export_gds" and "_stage_layout_ports" not in request:
            raise NotConfigured("GDS export requires a layout stage grant with schematic and pin artifacts")
        if operation == "draw" and ctx.stage_inputs and "schematic_intent" in ctx.stage_inputs:
            request["_stage_schematic"] = True
        if operation == "symbol_generate" and managed_config is None and ctx.stage_inputs and "schematic_rev" in ctx.stage_inputs:
            request["_reuse_existing"] = True
        if operation == "dialog" and ctx.dialog_recovery is not None:
            request["_stage_dialog"] = ctx.dialog_recovery
        if operation == "dialog" and "save_job_id" in request:
            original = State(ctx.settings.data_dir).job(request["save_job_id"])
            observation = original["observation"] or {}
            data = observation.get("data", {})
            pending = data.get("animate_save_pending")
            pending_save = observation.get("execution_status") == "unknown" and data.get("request_may_have_been_sent") is True
            pending_dialog = pending_save and data.get("animate_save_dialog")
            saved_unsealed = (observation.get("execution_status") == "succeeded"
                              and pending and data.get("saved_view") == pending.get("saved_view")
                              and pending.get("saved_view") and not data.get("animate_source"))
            recoverable = (pending_save or saved_unsealed) if request["action"] == "inspect" else (
                pending_dialog and data["animate_save_dialog"] == request["window"])
            if (original["run_id"] != ctx.run_id or original["tool"] != "virtuoso_animate"
                    or original["arguments"].get("action") != "save"
                    or original["arguments"].get("profile") != args.get("profile")
                    or original["arguments"].get("expected_endpoint") != request["expected_endpoint"]
                    or not recoverable or not pending or not pending.get("placement_sha256")):
                raise NotConfigured("Could not bind this dialog to the original Animate save")
            request["_animate_save_pending"] = pending
    except (KeyError, OSError, ValueError, TypeError, NotConfigured) as exc:
        extra_data = dict(getattr(exc, "data", None) or {})
        if isinstance(exc, NotConfigured):
            extra_data["request_sent"] = False
        _write(directory / "validation_error.json", {"error": str(exc), **extra_data})
        return Observation(execution_status="not_run", summary=str(exc), errors=[str(exc)],
                           data=extra_data,
                           evidence_level=_evidence_level(operation, "not_run"),
                           artifacts=[{"path": str(directory), "kind": "virtuoso_evidence"}])
    if operation == "pv" and ctx.stage_inputs is not None and request["action"] in {"drc", "lvs"}:
        from ..virtuoso_vxl_pv import perform_stage_pv
        return perform_stage_pv(args, request, ctx)
    if operation == "pv" and request.get("open_rve") is True and request.get("results_db"):
        from .. import pv_calibre
        from . import gui_attached

        runner = getattr(ctx.settings, "gui_handoff_runner", None)
        tunnel = None
        if runner is None:
            try:
                gui_attached._load_environment(request.get("profile"))
                from virtuoso_bridge.transport.tunnel import SSHClient

                tunnel = SSHClient.from_env(keep_remote_files=True, profile=request.get("profile"), read_selection=False)
                runner = tunnel.ssh_runner
                if runner is None:
                    raise NotConfigured("Opening Calibre RVE requires a remote SSH runner")
            except Exception as exc:
                if tunnel is not None:
                    tunnel.close()
                return Observation(execution_status="not_run", verification_status="not_evaluated",
                                   summary=str(exc), data={"request_sent": False},
                                   evidence_level="administrative")
        try:
            deadline = time.monotonic() + max(30.0, float(request.get("timeout_seconds", 60)))
            result = pv_calibre.perform_rve_open(runner, request, directory, lambda: max(1.0, deadline - time.monotonic()))
            _write(directory / "result.json", result, durable=True)
            result.setdefault("artifacts", []).append({"path": str(directory), "kind": "virtuoso_evidence"})
            result.setdefault("evidence_level", "native" if result.get("execution_status") == "succeeded" else "administrative")
            return Observation(**result)
        finally:
            if tunnel is not None:
                tunnel.close()
    artifacts = [{"path": str(directory), "kind": "virtuoso_evidence"}]
    if managed_config is not None:
        if operation == "animate" or operation == "capture" and request.get("animate"):
            unavailable = _animate_unavailable("assistant_unavailable", {"prototype_views": [], "mode": "managed_headless"})
            return Observation(**{**unavailable, "execution_status": "not_run", "evidence_level": "administrative"})
        if operation not in _MANAGED_OPERATIONS:
            summary = "Tool is unavailable in managed headless mode"
            if operation in {"read_file", "grep_file"}:
                summary += ". " + _HEADLESS_FILE_HINT
            return Observation(execution_status="not_run", evidence_level="administrative", summary=summary,
                               data={"reason": "gui_or_unbound_operation"})
        if ctx.stage_inputs is not None and operation in {"draw", "symbol_generate", "maestro", "vxl"}:
            request["_managed_stage"] = True
        if operation == "receipt":
            if "request_handle" not in request:
                return Observation(execution_status="not_run", evidence_level="administrative",
                                   summary=f"Managed headless receipts require request_handle. {_RECEIPT_HANDLE_HINT}")
            profile, config = _managed_profile(ctx, request.get("profile"))
            pending = _managed_scope(ctx, profile, config) / "pending.json"
            with _gui_lock(pending.parent / "lane.lock", request["timeout_seconds"], ctx.cancelled):
                if pending.is_file():
                    previous = json.loads(pending.read_text())
                    if previous["pending"]["handle"] == request["request_handle"]:
                        return _reconcile_managed_file(ctx, pending, previous)
            return Observation(execution_status="not_run", evidence_level="administrative",
                               summary="No managed pending request matches this handle. Check job_status with the original "
                                       "EDA job_id, or use virtuoso_session_ensure(action='reconcile', job_id=...) / job_reconcile with that job_id if execution is unconfirmed.")
        def dispatch(bound):
            sealed = bound.get("_managed_maestro", {}).get("terminal") or bound.get("_managed_stage_terminal", {}).get("terminal")
            if not sealed:
                bound = _prepare_request_journal(ctx, bound, directory)
            if operation == "maestro":
                checksum = hashlib.sha256(json.dumps(bound, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                _write(directory / "input_identity.json", {"sha256": checksum, "run_id": ctx.run_id, "job_id": ctx.job_id})
                ctx.emit("virtuoso_request", {"operation": operation, "input_sha256": checksum,
                                              "evidence_dir": str(directory)})
            if sealed:
                from ..maestro_stage import restore_terminal

                _write(directory / "request.json", bound)
                try:
                    result = restore_terminal(ctx, directory, bound, sealed)
                    if operation == "vxl" and "layout_export_evidence" in sealed:
                        _restore_stage_layout_export(ctx, directory, sealed)
                except (KeyError, OSError, ValueError, TypeError) as exc:
                    return Observation(execution_status="unknown", summary=str(exc), evidence_level="administrative",
                                       data={key: bound[key] for key in ("history", "marker") if key in bound})
            else:
                result = _side_launch(bound, directory, ctx)
            if operation == "vxl" and request.get("action") == "gen_from_source":
                from .managed_lifecycle import _persist_vxl_placement_binding

                _persist_vxl_placement_binding(ctx, bound, directory, result)
            if operation in {"draw", "symbol_generate", "maestro", "vxl", *_MANAGED_READERS}:
                result = _finish_managed_stage(ctx, bound, directory, result)
            if result["execution_status"] != "unknown":
                _publish_stage_oa(ctx, result, bound, args, directory)
            _attach_route_evidence(ctx, result, bound, directory)
            result.setdefault("artifacts", []).extend(artifacts)
            result.setdefault("evidence_level", _evidence_level(operation, result["execution_status"]))
            return Observation(**result)
        observation = _managed_call(ctx, request, dispatch)
        if (observation.execution_status == "succeeded"
                and operation in {"session_ensure", "draw", "symbol_generate"}
                and isinstance(request.get("lib"), str) and request["lib"]
                and managed_config.get("pdk")):
            _record_managed_library_pdk(ctx, request["lib"], profile, managed_config["pdk"])
        return observation
    lineage = None
    if request.get("prior_job_id") is not None and operation != "waveform_plot":
        try:
            lineage = _prior_job_lineage(request["prior_job_id"], ctx)
        except ValueError as exc:
            _write(directory / "validation_error.json", {"error": str(exc), "prior_job_id": request["prior_job_id"]})
            return Observation(execution_status="failed", verification_status="not_evaluated", summary=str(exc),
                               errors=[str(exc)], evidence_level="administrative", artifacts=artifacts)
        lineage_path = directory / "lineage.json"
        _write(lineage_path, lineage)
        artifacts.append({"path": str(lineage_path), "kind": "lineage"})
    if operation in _JOURNALED_OPERATIONS or operation == "shortcut":
        request["dialog_guard"] = getattr(ctx.settings, "virtuoso_dialog_guard", "strict")
    if operation == "pv":
        from ..onboarding import calibre_admission
        from ..pdk_registry import config_digest, get_pdk_config

        try:
            config_dir = request["pdk_config_dir"]
            config = get_pdk_config(request["pdk"], config_dir)
            if config["config_sha256"] != request["config_sha256"]:
                raise ValueError("input_drift")
            admission = calibre_admission(config, request["action"], config_dir, settings=ctx.settings)
            if admission is not None:
                profile = request.get("profile")
                bridge = ctx.settings.onboarding_bridge_profiles.get(profile, {})
                if profile != ctx.settings.virtuoso_bridge_profile or bridge.get("mode") != "attached":
                    raise ValueError("input_drift")
                request["_site_pv_admission_sha256"] = config_digest(admission)
        except (OSError, ValueError) as exc:
            return Observation(execution_status="not_run", verification_status="not_evaluated",
                               summary=str(exc), evidence_level="administrative",
                               data={"reason": str(exc), "request_sent": False}, artifacts=artifacts)
        from ..settings import DEFAULT_REMOTE_ROOT

        request["remote_root"] = getattr(ctx.settings, "remote_root", DEFAULT_REMOTE_ROOT)
    digest = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    _write(directory / "request.json", request)
    _write(directory / "input_identity.json", {"sha256": digest, "run_id": ctx.run_id, "job_id": ctx.job_id})
    pending = ctx.settings.data_dir / "virtuoso.pending.json"
    try:
        with _gui_lock(ctx.settings.data_dir / "virtuoso.gui.lock", request["timeout_seconds"], ctx.cancelled):
            resume_history = pending.exists() and _matches_attached_history(pending, request, directory, ctx)
            if pending.exists() and operation not in ("receipt", "dialog") and not resume_history:
                _resolve_pending(pending, directory / "pending_receipt", ctx)
            if pending.exists() and operation not in ("receipt", "dialog") and not resume_history:
                result = {"execution_status": "not_run",
                          "summary": "The earlier Virtuoso request requires reconciliation. Check its job or run virtuoso_dialog inspect.",
                          "data": {"request_sent": False, "pending_evidence": json.loads(pending.read_text())}}
            elif ctx.cancelled():
                result = {"execution_status": "not_run", "summary": "Cancelled before worker launch; no request sent"}
            else:
                request = _prepare_request_journal(ctx, request, directory)
                if resume_history:
                    request["_resume_identity"] = resume_history
                if resume_history or request.get("_request_journal"):
                    digest = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                    _write(directory / "request.json", request)
                    _write(directory / "input_identity.json", {"sha256": digest, "run_id": ctx.run_id, "job_id": ctx.job_id})
                if request.get("_request_journal"):
                    _write(pending, {"input_sha256": digest, "evidence_dir": str(directory),
                                     "journal": request["_request_journal"], "profile": request.get("profile"),
                                     "run_id": ctx.run_id, "job_id": ctx.job_id}, durable=True)
                ctx.emit("virtuoso_request", {"operation": operation, "input_sha256": digest, "evidence_dir": str(directory)})
                result = _launch(request, directory, ctx)
                raw = result.get("data", {}).get("bridge_result", {})
                metadata = raw.get("metadata", {})
                if request.get("_request_journal"):
                    _retain_attached_fence(request, result, pending, directory, ctx)
                elif resume_history and result.get("data", {}).get("state") == "completed":
                    pending.unlink()
                elif operation == "shortcut" and result["execution_status"] == "unknown":
                    _write(pending, {"input_sha256": digest, "evidence_dir": str(directory),
                                     "request_handle": metadata.get("request_handle"), "run_id": ctx.run_id, "job_id": ctx.job_id})
                    # Name the dialog that holds the CIW so the model can answer it at once.
                    seen = _side_launch(_validate("dialog", {}), directory / "dialogs", ctx)
                    if seen.get("data", {}).get("dialogs"):
                        result["summary"] += (". The request is waiting on a dialog: " + _dialog_lines(seen["data"])
                                              + ". Answer it with virtuoso_dialog press; do not resend this request.")
                        result.setdefault("data", {})["dialogs"] = seen["data"]["dialogs"]
                elif operation == "dialog" and pending.exists():
                    _resolve_pending(pending, directory / "pending_receipt", ctx)
                elif operation == "receipt" and pending.exists() and metadata.get("request_state") == "completed":
                    previous = json.loads(pending.read_text())
                    if (not previous.get("mcp_submission") and previous.get("request_handle")
                            and previous["request_handle"] == request.get("request_handle")):
                        _write(directory / "resolved_pending.json", previous)
                        pending.unlink()
    except (InterruptedError, TimeoutError) as exc:
        result = {"execution_status": "not_run", "summary": str(exc), "errors": [str(exc)]}
    data = result.setdefault("data", {})
    data.update(input_sha256=digest, evidence_dir=str(directory))
    if lineage is not None:
        data["lineage"] = lineage
    result.setdefault("artifacts", []).extend(artifacts)
    _publish_stage_oa(ctx, result, request, args, directory)
    _attach_route_evidence(ctx, result, request, directory)
    native_check_completed = operation == "pv" and any(stage["completed"] for stage in data.get("stages", {}).values())
    result.setdefault("evidence_level", _evidence_level(operation, result["execution_status"],
                                                        native_check_completed=native_check_completed))
    _write(directory / "result.json", result)
    return Observation(**result)


class _RawSkillTool(ToolDefinition):
    def schema(self) -> dict:
        value = super().schema()
        # An arbitrary user script can delete or modify objects; MCP hints must
        # not inherit the generic tool's non-destructive default.
        value["annotations"]["destructiveHint"] = True
        value["_meta"]["edastack"]["skill_execution"] = "arbitrary"
        return value


_REMOVED_C4_TOOLS = frozenset({
    "virtuoso_read_file",
    "virtuoso_write_file",
    "virtuoso_grep_file",
    "virtuoso_animate",
    "virtuoso_capture",
})

_PUBLIC_VIRTUOSO_TOOLS = frozenset({
    "virtuoso_session_ensure",
    "virtuoso_gui_handoff",
    "virtuoso_schematic_draw",
    "virtuoso_maestro",
    "virtuoso_vxl",
    "virtuoso_pv",
})


def build_tools(settings) -> list[ToolDefinition]:
    from .. import schematic_draw

    cell = {"type": "object", "properties": {k: {"type": "string", "minLength": 1} for k in ("lib", "cell", "view")},
            "required": ["lib", "cell", "view"], "additionalProperties": False}
    common = {"profile": {"type": "string"}, "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 300, "default": 30}}
    handle = {"type": "object", "properties": {"request_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
              "daemon_instance": {"type": "string", "pattern": "^[0-9a-f]{32}$"}, "virtuoso_pid": {"type": "integer", "minimum": 1}},
              "required": ["request_id", "daemon_instance", "virtuoso_pid"], "additionalProperties": False}
    definitions = [
        ("virtuoso_query", "Read version, libraries, open GUI cellviews or an exact saved cellview. "
         "dbIsIdModified reports the live GUI edit flag without mutating it. cell_summary reads OA counts. "
         "inspect_cell adds base CDF definitions. inspect_pdk_devices reads the requested exact cells and defaults to their symbols.",
         "query", "read", {"query": {"enum": list(_QUERIES)}, "expected_cell": cell,
                           "lib": {"type": "string", "minLength": 1, "maxLength": 256},
                           "cells": {"type": "array", "minItems": 1, "maxItems": 16, "uniqueItems": True,
                                     "items": {"type": "string", "minLength": 1, "maxLength": 256}},
                           "view": {"type": "string", "minLength": 1, "maxLength": 256, "default": "symbol"}}, ["query"]),
        ("virtuoso_session_ensure",
         "Ensure the isolated managed Virtuoso generation is running (default action='ensure' idempotently starts a session if idle or reuses a healthy session in one call — call action='ensure' directly instead of polling action='status' first). "
         "Optionally ensure a private OA library and verify its PDK technology binding. "
         "Use action='reconcile' (with optional job_id) to settle an unconfirmed managed startup or pending request.",
         "session_ensure", "run",
         {"action": {"enum": ["ensure", "status", "stop", "reconcile"], "default": "ensure",
                     "description": "Lifecycle action: 'ensure' (default) idempotently starts a session if idle or reuses a running healthy session in one call; 'status' inspects without starting; 'stop' shuts down; 'reconcile' settles an unconfirmed startup or pending request."},
          "lib": {"type": "string", "pattern": r"^[A-Za-z_][A-Za-z0-9_]{0,79}$"},
          "pdk": {"type": "string",
                  "description": "Target PDK identifier (e.g., 'foundry_example'). Omit to inherit the active managed profile's configured PDK."},
          "job_id": {"type": "string", "minLength": 1, "maxLength": 128},
          "cancel_remote": {"type": "boolean", "default": False},
          "profile": common["profile"]}, []),
        ("virtuoso_skill", "Execute explicitly supplied SKILL after an exact-cell precondition, with recoverable transport. Arbitrary script effects are the caller's responsibility; no engineering pass is inferred.", "skill", "write",
         {"script": {"type": "string", "minLength": 1, "maxLength": 100000}, "expected_cell": cell,
          "require_current": {"type": "boolean", "default": True}, "expected_virtuoso_pid": {"type": "integer", "minimum": 1}}, ["script", "expected_cell"]),
        ("virtuoso_skill_interpreter", "Evaluate SKILL in the existing Virtuoso session, as named by imported ViraStack skills. Same dialog guard, recoverable transport and unknown-outcome quarantine as virtuoso_skill, but no exact-cell precondition: prefer virtuoso_skill when editing a known cell. Look up unfamiliar functions with virtuoso_smartsearch first; no engineering pass is inferred.", "interpret", "write",
         {"code": {"type": "string", "minLength": 1, "maxLength": 100000}, "expected_virtuoso_pid": {"type": "integer", "minimum": 1}}, ["code"]),
        ("virtuoso_context_query", "Read Virtuoso state by context path, as named by imported ViraStack skills: windows (hi.window.*), "
         "open cellviews (cellviews.*), schematic and layout contents (vse.schematic.cellview.*, layout.cellview.*, vfp.layout.cellview.*), "
         "Maestro sessions and setup (maestro.sessions, maestro.setup.*). Fixed read-only SKILL; never opens a view. List paths and their "
         "additionalContext parameters with virtuoso_context_schema, and copy cvId/sessionName/w_windowId values from earlier results.", "context", "read",
         {"path": {"type": "string", "minLength": 1, "maxLength": 200}, "additionalContext": {"type": ["object", "string"]}}, ["path"]),
        ("virtuoso_dialog", "Answer a modal Virtuoso dialog that holds the CIW (a request came back unknown or a tool says a "
         "dialog is open). action inspect lists the open dialogs of the connected Virtuoso with title, text and buttons read "
         "from the screen, and an image; it sends no SKILL, so it works while the CIW is blocked. action press clicks one "
         "button (window and label from inspect) and checks that the dialog closed; the earlier request's receipt is then "
         "queried and cleared when it completed. Choose the button that carries out what your request was doing, e.g. "
         "'Update and Run' when you started a Maestro run and it reports views modified since extraction, 'Yes' in Save "
         "Changes for a cellview you meant to keep, 'No' to discard edits you do not want, 'Cancel' to abandon the action.",
         "dialog", "write",
         {"action": {"enum": ["inspect", "press"], "default": "inspect"},
          "window": {"type": "string", "pattern": "^0x[0-9a-fA-F]{1,10}$"},
          "button": {"type": "string", "minLength": 1, "maxLength": 40},
          "expected_endpoint": {"type": "string", "pattern": "^[0-9a-f]{64}$",
                                "description": "Animate endpoint SHA-256 for original save recovery"},
          "save_job_id": {"type": "string", "minLength": 1, "maxLength": 128,
                          "description": "Original Animate save job. Inspect verifies the saved view without pressing again."}}, []),
        ("virtuoso_gui_handoff", "Lazily discover the active GNOME desktop and hand a saved OA cellview to a native GUI Virtuoso. "
         "Batch operations remain headless. Before a mutation, a live .cdslck or unsaved cellview returns a non-blocking "
         "three-choice action_required card with save_and_continue, create_side_by_side_draft and abort in interactive mode, "
         "or automatically isolates work into a side-by-side draft in autonomous mode. A resolve call "
         "re-probes the lock and modified state before applying the decision.", "gui_handoff", "write",
         {"action": {"enum": ["handoff", "preflight", "resolve", "resume"], "default": "handoff"},
          "lib": {"type": "string", "minLength": 1}, "cell": {"type": "string", "minLength": 1},
          "view": {"type": "string", "default": "schematic"}, "pdk": {"type": "string"},
          "workspace": {"type": "string", "description": "Optional absolute OA workspace to inspect for .cdslck files."},
          "decision": {"enum": ["save_and_continue", "create_side_by_side_draft", "abort"]},
          "prompt_id": {"type": "string", "pattern": "^prm_[0-9a-f]{24}$"},
          "context_snapshot_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
          "side_by_side_path": {"type": "string"}, "cds_lib": {"type": "string"},
          "interaction_mode": {"enum": ["interactive", "autonomous"]}}, ["action", "lib", "cell"]),
        ("virtuoso_schematic_draw", "Create a readable transistor-level schematic and optional symbol. Give each device "
         "its name, master (lib/cell), CDF params, and a terminal-to-net connections map (nets is also accepted). "
         "Omit row and col for automatic placement and wiring. For per-finger MOS PDKs, use per-finger w, l, fingers "
         "and wf = w x fingers. For wide PMOS, start with a conservative channel length and honor the native CDF minimum. "
         "For explicit placement, "
         "row 0 is the top (PMOS loads and supply side), larger rows go down to the tail and ground; col counts from the "
         "left in steps of 0.5. Put matched pairs on one row, symmetric about the middle, the right one with orient MY. "
         "Stack series devices (load, cascode, input, tail) in one column so their drains and sources meet in straight "
         "lines. The tool draws short orthogonal wires, VDD and VSS rails, input pins left and output pins right, and "
         "net labels where a wire would be long or cross a device; it checks, saves, and verifies every terminal's net. "
         "symbol: shape comparator or amplifier (triangle, + and - inputs, clock wedge) or box, with no side lists: "
         "inputs go left, outputs right, supplies top and bottom, clocks and bias at the bottom; pass left/right/top/bottom "
         "only when the user asked for a pin placement. Use open_window to display the saved views in an attached GUI. "
         "Pass replace true when the user requests a redraw.",
         "draw", "write",
         {"lib": {"type": "string"}, "cell": {"type": "string"}, "replace": {"type": "boolean", "default": False},
          "pdk": {"type": "string", "minLength": 1, "maxLength": 64},
          "open_window": {"type": "boolean", "default": False},
          **schematic_draw.GROUND_REFERENCE_PROPERTIES,
          **getattr(schematic_draw, "DRAW_PROPERTIES", {}),
          "devices": {"type": "array", "minItems": 1, "maxItems": 120, "items": {
              "type": "object", "additionalProperties": False, "required": ["name", "master"],
              "anyOf": [{"required": ["nets"]}, {"required": ["connections"]}],
              "dependentRequired": {"row": ["col"], "col": ["row"]},
              "properties": {"name": {"type": "string"}, "master": {"type": "string", "description": "lib/cell, e.g. my_pdk/nmos_core"},
                             "row": {"type": "integer", "minimum": 0, "maximum": 40},
                             "col": {"type": "number", "minimum": 0, "maximum": 60, "multipleOf": 0.5},
                             "orient": {"enum": list(schematic_draw.ORIENTS), "default": "R0"},
                             "rotation": {"enum": list(schematic_draw.ORIENTS),
                                          "description": "Optional alias for orient (R0, R90, R180, R270, MX, MY, MXR90, MYR90)."},
                             "params": {"type": "object", "additionalProperties": {"type": ["string", "number"]}},
                             "connections": {"type": "object", "additionalProperties": {"type": "string"}},
                             "nets": {"type": "object", "additionalProperties": {"type": "string"},
                                      "description": "terminal -> net, e.g. {\"D\": \"X\", \"G\": \"VINP\", \"S\": \"TAIL\", \"B\": \"VSS\"}"}}}},
          "pins": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["name"],
                                              "properties": {"name": {"type": "string"},
                                                             "direction": {"enum": ["input", "output", "inputOutput"]}}}},
          "symbol": {"type": "object", "additionalProperties": False,
                     "properties": {"enabled": {"type": "boolean"},
                                    "shape": {"enum": ["comparator", "amplifier", "box"]},
                                    **{side: {"type": "array", "items": {"type": "string"}}
                                       for side in ("left", "right", "top", "bottom")}}}}, ["lib", "cell", "devices", "pins"]),
        ("virtuoso_maestro", "Set up, update, run and read the Maestro simulation of one testbench, one call each; use it instead "
         "of mae*/axl* SKILL calls. action setup builds lib/cell/maestro: tests (usually one) with analyses, e.g. "
         "{\"tran\": {\"stop\": \"20n\"}}, outputs (name and a calculator expression written plainly, e.g. "
         "ymax(VT(\"/OUTP\")); quoting is done here, optional output_type and spec) and oppoint_devices/oppoint_params; "
         "global vars serve as defaults and tests[].vars override the same names at setup. "
         "Corners (name, model section such as ss_lib, temperature, vars); sweeps, run_mode and mc_options. "
         "action update incrementally updates variables, outputs, specs, corners, sweeps or run_mode without deleting the "
         "maestro cellview. Use a registered pdk preset for setup or update. Put process corners and stimulus variants "
         "in corners of one test. Action run uses the saved Maestro setup. Redundant view and pdk arguments are "
         "checked against that setup. Set allow_floating_ground only for an intentionally floating testbench. "
         "When Spectre is still running, pass history and marker to results or status.",
         "maestro", "write",
         {"action": {"enum": ["setup", "update", "run", "results", "status"]}, "lib": {"type": "string"}, "cell": {"type": "string",
          "description": "the testbench cell"}, "view": {"type": "string", "default": "schematic"},
          "pdk": {"type": "string"},
          "tests": {
              "type": "array", "minItems": 1, "maxItems": 8,
              "description": "Test definitions for setup/update. For run/results, strings or objects with name supply additional expected tests.",
              "items": {"anyOf": [
                  {"type": "string", "minLength": 1},
                  {"type": "object", "additionalProperties": False, "required": ["name"], "properties": {
                      "name": {"type": "string", "minLength": 1},
                      "analyses": {"type": "object", "additionalProperties": {"type": "object"},
                                   "description": "analysis -> options, e.g. {\"tran\": {\"stop\": \"20n\"}, \"ac\": {\"start\": \"1\", \"stop\": \"10G\"}}"},
                      "outputs": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                             "required": ["name", "expr"],
                                                             "properties": {"name": {"type": "string"}, "expr": {"type": "string"},
                                                                            "output_type": {"enum": ["point", "wave"], "default": "point"},
                                                                            "spec": {"type": "object"}}}},
                      "oppoint_devices": {"type": "array", "items": {"type": "string"}},
                      "oppoint_params": {"type": "array", "items": {"type": "string"}},
                      "vars": {"type": "object", "additionalProperties": {"type": ["string", "number"]}},
                      "variables": {"type": "object", "additionalProperties": {"type": ["string", "number"]}},
                  }},
              ]},
          },
          "vars": {"type": "object", "additionalProperties": {"type": ["string", "number"]}, "description": "global design variables"},
          "variables": {"type": "object", "additionalProperties": {"type": ["string", "number"]},
                        "description": "Alias for vars"},
          "corners": {"type": "array", "maxItems": 32, "items": {
              "anyOf": [
                  {"type": "string", "minLength": 1},
                  {"type": "object", "additionalProperties": False, "required": ["name"],
                   "properties": {"name": {"type": "string"}, "section": {"type": "string"},
                                  "temperature": {"type": ["string", "number"]},
                                  "vars": {"type": "object", "additionalProperties": {"type": ["string", "number"]}}}},
              ]}},
          "model_file": {"type": "string"}, "section": {"type": "string", "description": "nominal model section"},
          "nominal": {"type": "boolean"}, "replace": {"type": "boolean", "default": False},
          "sweeps": {"type": "object", "additionalProperties": {"type": "string"}},
          "run_mode": {"type": "string"},
          "mc_options": {"type": "object"},
          "waitSeconds": {"type": "integer", "minimum": 0, "maximum": 240},
          "allow_floating_ground": {"type": "boolean"},
          "history": {"type": "string"}, "marker": {"type": "string"}}, ["action", "lib", "cell"]),
        ("virtuoso_close", "Close Virtuoso windows when the work is done; the CIW stays. Without lib/cell it closes every "
         "design window, Layout Explorer (with its schematic), waveform windows and Maestro sessions (setup saved first); "
         "with lib and/or cell only that design's cellview windows. Cellviews with unsaved edits follow unsaved: refuse "
         "(default; lists them and closes nothing), save (dbSave first) or discard (answers Save Changes with No). Use "
         "discard for edits you do not want kept, such as constraints Layout Explorer leaves in the schematic; save what "
         "the user asked you to create should already be saved. Do not close windows with hiCloseWindow in SKILL.",
         "close", "write",
         {"unsaved": {"enum": ["refuse", "save", "discard"], "default": "refuse"},
          "lib": {"type": "string", "minLength": 1}, "cell": {"type": "string", "minLength": 1}}, []),
        ("maestro_receipt", "Read a single existing receipt. Pass the original request_handle, or, for an attached Maestro manifest, "
         "pass maestro_run_id with its absolute local_root. If a managed job's handle is unavailable use job_reconcile with its job_id.", "receipt", "read",
         {"request_handle": handle, "maestro_run_id": {"type": "string"}, "local_root": {"type": "string"},
          "remote_root": {"type": "string"}}, []),
    ]
    from .. import virtuoso_vxl_pv
    definitions.extend(
        spec for spec in virtuoso_vxl_pv.build_tool_specs()
        if spec[0] not in _REMOVED_C4_TOOLS
    )
    lineage_schema = {"type": ["string", "null"],
                      "description": "Prior backend job ID for lineage. Reconcile interrupted or unknown jobs before continuing."}
    tools = []
    managed_only = getattr(settings, "strict_managed_profile", False) and getattr(settings, "virtuoso_managed_profiles", {})
    for name, description, operation, mutability, props, required in definitions:
        if name in _REMOVED_C4_TOOLS:
            continue
        if managed_only and operation in {"skill", "interpret", "shortcut", "dialog"}:
            continue
        properties = dict(props) if operation == "session_ensure" else {**common, **props}
        if operation == "vxl":
            properties["pdk"] = {
                **properties.get("pdk", {}),
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
            }
            if "export_gds" not in props["action"]["enum"]:
                properties["action"] = {"enum": [*props["action"]["enum"], "export_gds"]}
                description += " export_gds requires a layout stage grant."
        if operation in _LINEAGE_OPERATIONS:
            properties["prior_job_id"] = lineage_schema
        schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
        if operation == "maestro":
            base_fields = set(common) | {"action", "lib", "cell", "view", "pdk", "tests", "waitSeconds", "prior_job_id"}
            schema["allOf"] = []
            for actions, required_fields, fields in (
                (["run"], [], {"allow_floating_ground"}),
                (["results"], [], {"history", "marker"}),
                (["status"], ["history"], {"history", "marker"}),
            ):
                schema["allOf"].append({
                    "if": {"properties": {"action": {"enum": actions}}},
                    "then": {"required": required_fields,
                             "properties": {key: False for key in properties if key not in base_fields | fields}},
                })
        definition = _RawSkillTool if operation in ("skill", "interpret", "shortcut") else ToolDefinition
        tools.append(definition(name, description, schema, lambda args, ctx, op=operation: invoke(op, args, ctx),
                                mutability=mutability, timeout_seconds=330,
                                public=(name in _PUBLIC_VIRTUOSO_TOOLS)))
    for operation, (_, schema_name, description, mutability) in _OPTIONAL_TOOLS.items():
        if module := _optional_module(operation):
            tools.append(ToolDefinition(f"virtuoso_{operation}", description, getattr(module, schema_name),
                                        lambda args, ctx, op=operation: invoke(op, args, ctx),
                                        mutability=mutability, timeout_seconds=330, public=False))
    from ..virtuoso_capture_xvfb import VIEW_SCHEMA, perform_capture
    tools.append(ToolDefinition("virtuoso_view_capture", "Capture saved schematic, symbol and layout views on a "
                                "private, temporary display, with hash-bound geometry previews when available.",
                                VIEW_SCHEMA, perform_capture, mutability="read", timeout_seconds=330, public=False))
    from ..sizing import sizing_tool
    tools.append(sizing_tool(settings))
    return tools


def _run_worker_cli(evidence_arg: str) -> None:
    evidence = Path(evidence_arg)
    request = json.loads((evidence / "request.json").read_text())
    if request["operation"] == "managed_describe" and request.get("start_token"):
        with _journal_lock(evidence / "startup-observer"):
            if (evidence / "startup-abandoned.json").is_file():
                result = {"execution_status": "not_run", "summary": "Managed launch was abandoned before observation"}
            else:
                result = _perform(request, evidence)
            _write(evidence / "worker_result.json", result)
    else:
        _write(evidence / "worker_result.json", _perform(request, evidence))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Use the registered tools, or --worker EVIDENCE_DIRECTORY")
    _run_worker_cli(sys.argv[2])
