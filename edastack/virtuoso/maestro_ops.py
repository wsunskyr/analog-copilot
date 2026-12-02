"""Native Maestro setup, execution and PSF/OCEAN result adapters."""

from __future__ import annotations

# Each split module receives the transport namespace as its compatibility base.
# The facade synchronises monkeypatched attributes across all split modules.
from . import transport as _transport

for _name in dir(_transport):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_transport, _name)
del _name


def summarize_waveform_observation(waveform, *, signal=None, analysis=None):
    """Expose the Rule B context contract at the native Maestro seam."""
    from ..maestro_waveform import summarize_waveform_for_context

    return summarize_waveform_for_context(waveform, signal=signal, analysis=analysis)


def slice_waveform_observation(waveform, start=None, stop=None, **bounds):
    """Return a bounded raw window only for an explicit caller request."""
    from ..maestro_waveform import slice_waveform_window

    return slice_waveform_window(waveform, start, stop, **bounds)

def _maestro_session(client, request, directory, remaining):
    from ..maestro_setup import find_session_skill

    instance = request.get("_instance")
    action = request["action"]
    mode = ("r" if action in {"run", "results"} else "a") if instance else None
    # Only stage recovery probes require the original still-open session handle;
    # normal action="results" cleanly reopens the saved OA Maestro view read-only.
    existing_only = bool(mode == "r" and action == "results" and request.get("_stage_probe"))
    find = find_session_skill(request["lib"], request["cell"], not existing_only, private_mode=mode)
    if mode is None:
        return _skill_record(client, f"list({find})", remaining, directory, "session")[0]
    session, read_only = _skill_record(client, f"let((s) s={find} list(s when(s axlIsSessionReadOnly(s))))",
                                       remaining, directory, "session")
    if session and bool(read_only) != (mode == "r"):
        raise NotConfigured("The private Maestro session has unsaved changes or could not switch access mode")
    return session


def _record_maestro_history_report(request: dict, history: str, report: Path) -> None:
    meta_path = request.get("_maestro_meta_path")
    if not meta_path or not history:
        return
    p = Path(meta_path)
    try:
        meta = json.loads(p.read_text()) if p.is_file() else {}
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    history_reports = dict(meta.get("history_reports") or {})
    history_reports[history] = str(report)
    if history.endswith(".RO"):
        history_reports.setdefault(history[:-3], str(report))
    meta["last_history"] = history
    meta["last_results_path"] = str(report)
    meta["history_reports"] = history_reports
    _write(p, meta)


def _load_disk_maestro_results(request: dict, directory: Path, history: str | None = None) -> dict | None:
    """Gracefully fall back to a saved maestro_results.json on disk for read-only history readback."""
    from .. import maestro_setup as ms

    lib, cell = request["lib"], request["cell"]
    candidates: list[Path] = []
    meta_path = request.get("_maestro_meta_path")
    if meta_path and Path(meta_path).is_file():
        try:
            disk_meta = json.loads(Path(meta_path).read_text())
        except (OSError, ValueError):
            disk_meta = {}
        if isinstance(disk_meta, dict):
            reports = disk_meta.get("history_reports") or {}
            if history:
                for key in (history, f"{history}.RO" if not history.endswith(".RO") else history[:-3]):
                    if isinstance(reports.get(key), str):
                        candidates.append(Path(reports[key]))
            elif isinstance(disk_meta.get("last_results_path"), str):
                candidates.append(Path(disk_meta["last_results_path"]))
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            saved = json.loads(cand.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(saved, dict) or "results" not in saved:
            continue
        saved_hist = saved.get("history") or history or "unknown"
        if history and saved_hist not in {history, f"{history}.RO", history[:-3] if history.endswith(".RO") else history}:
            continue
        data = {**saved, "source": "disk_fallback", "fallback_report_path": str(cand)}
        spec_summary = data.get("spec_summary") or {"checked_count": 0, "failed_specs": []}
        ver_status = data.get("engineering_result") or ("failed" if not data.get("all_ok") else "not_evaluated")
        has_bad = (
            not data.get("all_points_ok", False)
            or bool(data.get("eval_errors"))
            or bool(data.get("corner_section_errors"))
            or bool(data.get("mc_errors"))
        )
        errors: list[str] = []
        errors.extend(data.get("corner_section_errors") or [])
        errors.extend(data.get("mc_errors") or [])
        errors.extend(
            e.get("message") or f"Output {e['test']}.{e['output']} evaluated to {e['observed']!r} ({e['corner']})"
            for e in data.get("eval_errors") or []
        )
        errors.extend(
            f"{s['test']}.{s['output']} ({s['corner']}): {s['reason']}"
            for s in [*(spec_summary.get("failed_specs") or []), *(spec_summary.get("unevaluated_specs") or [])]
        )
        return {
            "execution_status": "failed" if has_bad else "succeeded",
            "verification_status": ver_status,
            "metrics": ms.result_metrics(data) if "spec_summary" in data else {},
            "artifacts": [{"path": str(cand), "kind": "maestro_results"}],
            "errors": errors,
            "data": data,
            "summary": f"Maestro {lib}/{cell} history {saved_hist} (saved disk evidence): " + ms.results_text(data),
        }
    return None


def _maestro(client, request: dict, directory: Path, remaining, mark_submitted, *, session=None) -> dict:
    """Set up, update, run or read the Maestro setup of one testbench (lib/cell/maestro); see maestro_setup."""
    from .. import maestro_setup as ms
    lib, cell, action = request["lib"], request["cell"], request["action"]
    instance = request.get("_instance")
    blocking = _blocking_dialogs(client, directory, remaining) if not instance else None
    if blocking:
        return {"execution_status": "not_run", "data": {"dialogs": blocking},
                "summary": "Maestro: nothing sent, a Virtuoso dialog holds the CIW: " + _dialog_lines(blocking)
                           + ". Answer it with virtuoso_dialog press, then call again."}
    staged_setup = getattr(ms, "perform_staged_setup", None)
    if staged_setup is not None and action in {"setup", "update"}:
        result = staged_setup(client, request, directory, remaining,
                              keep_session=bool(request.get("_stage_maestro_setup") or request.get("_managed_stage")))
        if result["execution_status"] == "succeeded":
            data = result["data"]
            if "test_variable_defaults" in data:
                request = {**request, "test_variable_defaults": data["test_variable_defaults"]}
            _save_maestro_meta(request, merge=action == "update", readback_tests=data["tests"])
        return result
    if action == "setup":
        return _maestro_setup(client, request, directory, remaining)
    if action == "update":
        return _maestro_update(client, request, directory, remaining)
    session = session or _maestro_session(client, request, directory, remaining)
    if not session:
        if action == "results":
            fallback = _load_disk_maestro_results(request, directory, history=request.get("history"))
            if fallback is not None:
                return fallback
        return {"execution_status": "failed", "summary": f"No Maestro setup {lib}/{cell}/maestro could be opened; "
                                                         "create it with virtuoso_maestro action setup."}
    if action == "run":
        is_gui = (
            (isinstance(instance, dict) and instance.get("mode") == "gui")
            or is_gui_profile(request.get("profile"))
            or (isinstance(instance, dict) and is_gui_profile(instance.get("profile")))
        )
        refreshed = _skill_record(client, ms.refresh_skill(session, read_only=is_gui),
                                  remaining, directory, "refresh")
        unsaved = [r for r in refreshed if r[4] is not True]
        if unsaved:
            return {"execution_status": "not_run", "data": {"refresh": refreshed},
                    "summary": "Not run: these testbench schematics changed after their last check and could not be checked "
                               "and saved here: " + ", ".join("/".join(map(str, r[:3])) + f" ({r[3]})" for r in unsaved)
                               + ". Close the window that edits them or save them, then run again."}
    elif request.get("_stage_probe") and request.get("_managed_maestro") and request["_managed_maestro"]["session"] != session:
        raise ValueError("The original managed Maestro session is no longer open")
    preflight = getattr(ms, "maestro_preflight", None)
    # Only normalized tool calls carry a wait budget. Legacy internal
    # lifecycle requests can reach the callback recovery path without one.
    admission = (preflight(client, request, session, directory, remaining)
                 if preflight and "waitSeconds" in request else {"data": {}})
    if admission.get("execution_status") == "not_run":
        return admission
    if action == "results":
        history = request.get("history")
        if not history:
            latest_fn = getattr(ms, "latest_history_skill", None)
            if latest_fn is not None:
                history = _skill_record(client, f"list({latest_fn(lib, cell, session)})",
                                        remaining, directory, "latest-history")[0]
            if not history:
                meta = _load_maestro_meta(request)
                history = meta.get("last_history")
            if not history:
                fallback = _load_disk_maestro_results(request, directory)
                if fallback is not None:
                    return fallback
                return {"execution_status": "failed",
                        "summary": f"No completed Maestro history found for {lib}/{cell}/maestro; run it first with action run."}
        mark_submitted(session=session, history=history, marker=request.get("marker"))
        result = _maestro_wait_and_read(client, request, session, history, request.get("marker"),
                                        request["waitSeconds"], directory, remaining)
    else:
        result = _maestro_submit(client, request, directory, remaining, mark_submitted, session, refreshed)
    result.setdefault("data", {}).update(admission["data"])
    return result


def _maestro_submit(client, request, directory, remaining, mark_submitted, session, refreshed):
    from .. import maestro_setup as ms
    from ..native_contracts import canonical_hash

    lib, cell = request["lib"], request["cell"]
    instance = request.get("_instance")
    site_models_before = None
    capture = request.get("_stage_capture") or {}
    site_model_binding = capture.get("site_model_binding")
    if capture.get("site_model_pins"):
        from ..maestro_stage import read_site_model_fingerprints

        try:
            if not instance:
                raise ValueError("Spectre model capture requires a private managed Maestro instance")
            site_models_before = read_site_model_fingerprints(client, request, remaining)
        except ValueError as exc:
            return {"execution_status": "not_run", "summary": str(exc), "errors": [str(exc)],
                    "data": {"state": "not_started"}}
        request["_site_models_before"] = site_models_before
    nonce = uuid.uuid4().hex[:8]
    marker = f"/tmp/eda_mae_{nonce}"
    native_marker = _maestro_scratch_path(request, marker)
    callback = client.execute_skill(ms.callback_skill(nonce, native_marker),
                                    timeout=min(30, remaining()), retry_connect=False)
    stage_run = request.get("_stage_probe") is not None or instance is not None or bool(request.get("_request_journal"))
    if stage_run:
        raw = callback.model_dump(mode="json")
        _write(directory / "callback.json", raw)
        callback_status = classify_bridge(raw)
        if callback_status != "succeeded":
            return {"execution_status": "unknown" if callback_status == "unknown" else "not_run",
                    "summary": "Maestro completion callback was not confirmed; no simulation submitted",
                    "data": {"bridge_result": raw, "state": "callback_unconfirmed",
                             "stage_owned": request.get("_managed_stage") is True}}

        def remember_start(handle, _skill):
            if previous_hook:
                previous_hook(handle, _skill)
            _write(directory / "maestro_start.json", {"data": {"marker": marker, "request_handle": handle.model_dump()}})
            if instance:
                _record_managed_maestro(request, {"lib": lib, "cell": cell, "session": session,
                    "marker": marker, "history": None, "start_handle": handle.model_dump(mode="json"),
                    "owner_job_id": request["_lease"]["job_id"],
                    "stage_admission": request.get("_maestro_stage_admission"),
                    **({"site_models_before": site_models_before} if site_models_before is not None else {}),
                    **({"site_model_binding_sha256": canonical_hash(site_model_binding)} if site_model_binding else {})})
            mark_submitted(session=session, marker=marker)

        previous_hook = client.requests.before_submit
        client.requests.before_submit = remember_start
    try:
        if not stage_run:
            mark_submitted(session=session, marker=marker)
        start = ms.start_skill(session, nonce, save_setup=not instance)
        history = _skill_record(client, f"list({start})", remaining, directory, "start")[0]
    except Exception as exc:  # a modal dialog can hold the start request
        found = _blocking_dialogs(client, directory, remaining) if not instance else None
        data = {"session": session, "marker": marker, "dialogs": found, "error": str(exc)[:300],
                "request_may_have_been_sent": True}
        if isinstance(exc, _SkillRecordError):
            data["bridge_result"] = exc.result
            if stage_run and exc.execution_status == "not_run":
                data["request_may_have_been_sent"] = False
                data["state"] = "not_started"
                return {"execution_status": "not_run", "data": data, "summary": str(exc)}
        return {"execution_status": "unknown", "data": data,
                "summary": "The Maestro run start was not confirmed" + (": a dialog holds it: " + _dialog_lines(found)
                           + ". Answer it with virtuoso_dialog press (Update and Run carries the run on)" if found else
                           f" ({str(exc)[:200]})") + ". Do not start another run before checking the history."}
    finally:
        if stage_run:
            client.requests.before_submit = previous_hook
    if not history:
        return {"execution_status": "failed", "data": {"session": session, "state": "not_started"},
                "summary": "maeRunSimulation returned no history; nothing was run. Check the setup with "
                           "virtuoso_context_query maestro.setup."}
    mark_submitted(history=history)
    if request.get("_request_journal"):
        _write(directory / "maestro-started.json", {"history": history, "marker": marker}, durable=True)
    if instance:
        _record_managed_maestro(request, {"history": history})
    return _maestro_wait_and_read(client, request, session, history, marker, request["waitSeconds"],
                                  directory, remaining, refreshed=refreshed)


def _maestro_test_names(value: Any) -> list[str]:
    if isinstance(value, list) and all(isinstance(name, str) and name.strip() for name in value):
        return value
    return []


def _save_maestro_meta(request: dict, *, merge: bool = False, readback_tests: list[str] | None = None) -> None:
    from .. import maestro_setup as ms
    meta_path = request.get("_maestro_meta_path")
    if not meta_path:
        return
    p = Path(meta_path)
    new_meta = ms.extract_meta(request)
    tests = [test["name"] for test in request.get("tests") or []]
    readback_tests = _maestro_test_names(readback_tests)
    tests_verified = bool(readback_tests) or (not merge and bool(_maestro_test_names(tests)))
    corners = [corner["name"] for corner in request.get("corners") or []]
    if request.get("nominal") is True:
        corners.insert(0, "Nominal")
    if merge and p.is_file():
        old = json.loads(p.read_text())
        spec_by_key = {(s["test"], s["output"]): s for s in old.get("specs") or []}
        for s in new_meta.get("specs") or []:
            spec_by_key[(s["test"], s["output"])] = s
        op_map = dict(old.get("oppoint_map") or {})
        for tname, mapping in (new_meta.get("oppoint_map") or {}).items():
            op_map.setdefault(tname, {}).update(mapping)
        expr_map = {tname: dict(mapping) for tname, mapping in (old.get("output_expressions") or {}).items()
                    if isinstance(mapping, dict)}
        for tname, mapping in (new_meta.get("output_expressions") or {}).items():
            if isinstance(mapping, dict):
                expr_map.setdefault(tname, {}).update(mapping)
        new_meta.update(specs=list(spec_by_key.values()), oppoint_map=op_map)
        merged_corner_sections = dict(old.get("corner_sections") or {})
        merged_corner_sections.update(new_meta.get("corner_sections") or {})
        if merged_corner_sections:
            new_meta["corner_sections"] = merged_corner_sections
        if expr_map:
            new_meta["output_expressions"] = expr_map
        for keep_key in ("last_history", "last_results_path", "history_reports"):
            if keep_key in old and keep_key not in new_meta:
                new_meta[keep_key] = old[keep_key]
        corners = list(dict.fromkeys([*(old.get("corners") or []), *corners]))
        previous_tests = _maestro_test_names(old.get("tests"))
        tests_verified = tests_verified or (bool(previous_tests) and old.get("tests_verified") is True)
        if previous_tests or readback_tests:
            tests = [*previous_tests, *tests]
        else:
            # An update without a test readback cannot establish the legacy file's complete test list.
            tests = None
    if request.get("nominal") is False and "Nominal" in corners:
        corners.remove("Nominal")
    new_meta["corners"] = corners
    if tests is not None:
        new_meta["tests"] = list(dict.fromkeys([*tests, *readback_tests]))
    new_meta["tests_verified"] = tests_verified
    _write(p, new_meta)


def _load_maestro_meta(request: dict) -> dict:
    from .. import maestro_setup as ms

    meta_path = request.get("_maestro_meta_path")
    meta = {"specs": [], "oppoint_map": {}, "corners": [], "tests": [], "legacy_tests_missing": False}
    request_tests = request.get("tests")
    names = []
    if isinstance(request_tests, list):
        names = _maestro_test_names([test.get("name") if isinstance(test, dict) else test for test in request_tests])
    if meta_path and Path(meta_path).is_file():
        disk_meta = json.loads(Path(meta_path).read_text())
        meta.update(disk_meta)
        disk_tests = _maestro_test_names(disk_meta.get("tests"))
        # Stored names contribute to coverage independently of the completeness check.
        meta["tests"] = disk_tests
        meta["legacy_tests_missing"] = not names and (
            disk_meta.get("tests_verified") is not True or not disk_tests
            or any(test not in disk_tests for test, _, _ in ms._normalize_specs(disk_meta.get("specs")))
        )
    if request.get("specs"):
        meta["specs"] = request["specs"]
    if request.get("oppoint_map"):
        meta["oppoint_map"] = request["oppoint_map"]
    if names:
        meta["tests"] = list(dict.fromkeys([*meta["tests"], *names]))
    return meta


def _maestro_setup(client, request: dict, directory: Path, remaining) -> dict:
    from .. import maestro_setup as ms
    lib, cell = request["lib"], request["cell"]
    exists = _skill_record(client, f'list(if(ddGetObj({_quote(lib)} {_quote(cell)} "maestro") "yes" "no") '
                                   f'if(ddGetObj({_quote(lib)} {_quote(cell)} {_quote(request["view"])}) "yes" "no"))',
                           remaining, directory, "exists")
    if exists[1] != "yes":
        return {"execution_status": "failed", "summary": f"{lib}/{cell}/{request['view']} does not exist; draw the testbench first."}
    data = {}
    if exists[0] == "yes":
        if not request["replace"]:
            return {"execution_status": "not_run", "summary": f"{lib}/{cell}/maestro already exists; nothing changed. Pass "
                    "replace true to rebuild it from this request (its tests, variables, outputs and corners are replaced), "
                    "or update it incrementally with action update / run it with action run."}
        data["reset"] = _skill_record(client, ms.reset_skill(lib, cell), remaining, directory, "reset")
    session = _maestro_session(client, request, directory, remaining)
    if not session:
        return {"execution_status": "failed", "data": data, "summary": f"maeOpenSetup could not open {lib}/{cell}/maestro."}
    steps = []
    for number, skill in enumerate(ms.setup_skills(request, session)):
        steps += _skill_record(client, skill, remaining, directory, f"setup-{number}")
    failed = [label for label, result in steps if result is None]
    tests = [t["name"] for t in request["tests"]]
    tests_now, corners_now, per_test = _skill_record(client, ms.readback_skill(session, tests), remaining, directory, "readback")
    data.update(session=session, steps=steps, failed=failed, tests=tests_now, corners=corners_now, per_test=per_test)
    _write(directory / "maestro_setup.json", data)
    missing = [t for t in tests if t not in (tests_now or [])] + [c["name"] for c in request["corners"] if c["name"] not in (corners_now or [])]
    ok = not failed and not missing
    if ok:
        _save_maestro_meta(request, merge=False, readback_tests=tests_now)
    outputs = sum(len(t["outputs"]) for t in request["tests"])
    return {"execution_status": "succeeded" if ok else "failed", "data": data,
            "summary": f"Maestro {lib}/{cell}/maestro (session {session}): tests {tests_now}, corners {corners_now} "
                       f"(Nominal {'on' if request['nominal'] else 'off'}), {outputs} outputs, model {request['model_file']} "
                       f"section {request['section']}; setup saved"
                       + (f". FAILED steps: {failed}" if failed else "") + (f". Missing after setup: {missing}" if missing else "")
                       + (". Run it with virtuoso_maestro action run." if ok else "")}


def _maestro_update(client, request: dict, directory: Path, remaining) -> dict:
    from .. import maestro_setup as ms
    lib, cell = request["lib"], request["cell"]
    exists = _skill_record(client, f'list(if(ddGetObj({_quote(lib)} {_quote(cell)} "maestro") "yes" "no"))',
                           remaining, directory, "exists")
    if exists[0] != "yes":
        return {"execution_status": "failed", "summary": f"{lib}/{cell}/maestro does not exist; create it with action setup first."}
    session = _maestro_session(client, request, directory, remaining)
    if not session:
        return {"execution_status": "failed", "summary": f"maeOpenSetup could not open {lib}/{cell}/maestro."}
    steps = []
    for number, skill in enumerate(ms.update_skills(request, session)):
        steps += _skill_record(client, skill, remaining, directory, f"update-{number}")
    failed = [label for label, result in steps if result is None]
    tests = [t["name"] for t in request.get("tests") or []]
    tests_now, corners_now, per_test = _skill_record(client, ms.readback_skill(session, tests), remaining, directory, "readback")
    data = {"session": session, "steps": steps, "failed": failed, "tests": tests_now,
            "corners": corners_now, "per_test": per_test, "incremental_update": True}
    _write(directory / "maestro_update.json", data)
    missing = [t for t in tests if t not in (tests_now or [])] + [c["name"] for c in request.get("corners") or [] if c["name"] not in (corners_now or [])]
    ok = not failed and not missing
    if ok:
        _save_maestro_meta(request, merge=True, readback_tests=tests_now)
    return {"execution_status": "succeeded" if ok else "failed", "data": data,
            "summary": f"Maestro {lib}/{cell}/maestro incrementally updated (session {session}): tests {tests_now}, "
                       f"corners {corners_now}"
                       + (f", run_mode {request['run_mode']}" if request.get("run_mode") else "")
                       + (f". FAILED steps: {failed}" if failed else "") + (f". Missing after update: {missing}" if missing else "")}


def _maestro_scratch_path(request, marker):
    instance = request.get("_instance")
    if marker is None or instance is None:
        return marker
    return str(Path(instance["root"]) / "generations" / instance["ref"]["launch_id"] / "tmp" / Path(marker).name)


def _record_managed_maestro(request, identity):
    path = Path(request["_pending_path"])
    with _journal_lock(path):
        journal = json.loads(path.read_text())
        pending = journal["pending"]
        if (pending["job_id"] != request["_lease"]["job_id"] or pending["instance"] != request["_instance"]["ref"]
                or journal.get("admission_cleanup_pending")):
            raise RuntimeError("Managed Maestro history has lost its request lease")
        journal["maestro"] = {**journal.get("maestro", {}), **identity}
        _write(path, journal)


def _maestro_wait_and_read(client, request: dict, session: str, history: str, marker: str | None, wait: int,
                           directory: Path, remaining, refreshed=None) -> dict:
    from .. import maestro_setup as ms
    lib, cell = request["lib"], request["cell"]
    poll_data = {"session": session, "history": history, "marker": marker, "refreshed": refreshed,
                 "request_may_have_been_sent": True}
    deadline = time.monotonic() + min(wait, max(0, remaining() - 40))
    native_marker = _maestro_scratch_path(request, marker)
    next_dialog = time.monotonic() + DIALOG_POLL_SECONDS
    done = marker is None
    while not done:
        try:
            reply = client.execute_skill(f'isFile({_quote(native_marker)})', timeout=min(15, remaining()), retry_connect=False)
            raw = reply.model_dump(mode="json")
            status = classify_bridge(raw)
            if status != "succeeded":
                raise _SkillRecordError("Maestro completion marker", status, raw)
        except (OSError, subprocess.TimeoutExpired, _SkillRecordError) as exc:
            return {"execution_status": "unknown", "verification_status": "not_evaluated",
                    "data": {**poll_data, "state": "unknown"}, "errors": [str(exc)],
                    "summary": f"Maestro run {history} could not be confirmed. Poll action results with its history and marker."}
        done = (raw.get("output") or "").strip() == "t"
        if done or time.monotonic() >= deadline:
            break
        if not request.get("_instance") and time.monotonic() >= next_dialog:
            next_dialog = time.monotonic() + DIALOG_POLL_SECONDS
            found = _blocking_dialogs(client, directory, remaining)
            if found:
                return {"execution_status": "unknown", "data": {**poll_data, "state": "running", "dialogs": found},
                        "summary": f"Maestro run {history} is waiting on a dialog: " + _dialog_lines(found)
                                   + f". Answer it with virtuoso_dialog press, then call virtuoso_maestro action results "
                                   f"with history {history} and marker {marker}."}
        time.sleep(5)
    if not done:
        return {"execution_status": "unknown", "verification_status": "not_evaluated",
                "data": {**poll_data, "state": "running"},
                "summary": f"Maestro run {history} is still simulating. Call virtuoso_maestro action results with history "
                           f"{history}, marker {marker} and waitSeconds 240 to wait for it and read the results."}
    root = _skill_record(client, f"list({ms.results_dir_skill(lib, cell, history)})", remaining, directory, "root")[0]
    if not root:
        if request.get("action") == "results":
            fallback = _load_disk_maestro_results(request, directory, history=history)
            if fallback is not None:
                return fallback
        data = {**poll_data, **({"state": "completed"} if marker else {})}
        return {"execution_status": "failed", "data": data,
                "summary": f"No results directory for {lib}/{cell} history {history}."}
    resolved_history = Path(root).name if isinstance(root, str) and root else history
    if resolved_history and resolved_history != history:
        history = resolved_history
        poll_data["history"] = history
    csv_path = _maestro_scratch_path(request, f"/tmp/eda_mae_{uuid.uuid4().hex[:8]}.csv")
    record = _skill_record(client, ms.evidence_skill(root, csv_path, session, history),
                           remaining, directory, "evidence")
    if request.get("_instance"):
        from ..maestro_stage import read_shared_circuit_includes

        read_shared_circuit_includes(client, directory, request, root, record[1], remaining)
    meta = _load_maestro_meta(request)
    summary = ms.summarize(record, expected_corners=meta.get("corners"), expected_tests=meta.get("tests"), specs=meta.get("specs"),
                           oppoint_map=meta.get("oppoint_map"), output_expressions=meta.get("output_expressions"),
                           corner_sections=meta.get("corner_sections"))
    spec_summary = summary["spec_summary"]
    missing_tests_error = None
    if meta.get("legacy_tests_missing") and not summary["session_tests"]:
        summary.update(all_ok=False, all_points_ok=False, missing_tests_metadata=True)
        spec_summary["all_specs_passed"] = False
        missing_tests_error = ("Maestro metadata has no verified test list and the session returned no active tests. "
                               "Re-run action setup or update, or pass tests explicitly to run or results.")
    capture_error = None
    if request.get("_stage_capture") and summary["all_points_ok"]:
        from ..maestro_stage import collect_history

        try:
            collect_history(client, directory, request, root, record[1], summary, remaining)
            metric_specs = request.get("_stage_metric_specs") or []
            if metric_specs:
                from ..maestro_stage import evaluate_captured_psf

                capture_points = json.loads((directory / "maestro-capture.json").read_text())
                parser_src = request.get("_stage_parser_root")
                if not parser_src:
                    raise ValueError("PSF parser bridge_src is missing from the Stage request")
                parser_python = request.get("_stage_parser_python") or None
                evaluated = evaluate_captured_psf(
                    SimpleNamespace(
                        bridge_src=Path(parser_src),
                        bridge_python=Path(parser_python) if parser_python else None,
                        bridge_root=Path(parser_src).parent,
                    ),
                    directory, capture_points,
                    request["_stage_capture"].get("measurements", {}), metric_specs,
                    client=client, history_root=root,
                )
                output_results = summary.get("results", {})
                for test, outputs in evaluated["results"].items():
                    output_results.setdefault(test, {}).update(outputs)
                summary["results"] = output_results
                summary["specs"] = metric_specs
                summary["spec_summary"] = evaluated["spec_summary"]
                summary["missing_measurements"] = []
                summary["all_ok"] = (summary["all_points_ok"]
                                      and evaluated["engineering_result"] == "passed")
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            capture_error = str(exc)
    spec_summary = summary["spec_summary"]
    ver_status = "not_evaluated"
    if not summary["all_ok"] or spec_summary["failed_specs"] or spec_summary.get("unevaluated_specs"):
        ver_status = "failed"
    elif spec_summary["checked_count"]:
        ver_status = "passed"
    data = {"session": session, "history": history, "results_dir": root, "refreshed": refreshed, **summary,
            "specs": summary.get("specs", meta.get("specs", [])),
            "maestro_output_specs": meta.get("specs", []), "engineering_result": ver_status}
    if marker:
        data["state"] = "completed"
        data["marker"] = marker
    if capture_error:
        data["stage_capture_error"] = capture_error
    report = directory / "maestro_results.json"
    _write(report, data)
    _record_maestro_history_report(request, history, report)
    if request.get("_instance") and not request.get("_stage_probe"):
        try:
            client.execute_skill(
                f'when(axlIsSessionReadOnly({_quote(session)}) maeCloseSession(?session {_quote(session)} ?forceClose t))',
                timeout=min(15, remaining()),
                retry_connect=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if marker and not request.get("_instance"):
        # Keep the completion marker available if gathering evidence failed before the report was written.
        try:
            client.execute_skill(f'deleteFile({_quote(native_marker)})', timeout=min(15, remaining()), retry_connect=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    errors = [f"Spectre point {p['point']} {p['test']}: {p['spectre']}" for p in summary["points"] if not p["ok"]]
    if missing_tests_error:
        errors.append(missing_tests_error)
    if capture_error:
        errors.append(capture_error)
    if not summary["points"]:
        errors.append("No Spectre point completion records were found")
    errors.extend(f"{p['test']} ({p['corner']}): missing passing Spectre completion record" for p in summary["missing_points"])
    errors.extend(f"{p['test']} ({p['corner']}): missing measurements" for p in summary["missing_measurements"])
    errors.extend(summary.get("corner_section_errors", []))
    errors.extend(summary.get("mc_errors", []))
    errors.extend(
        e.get("message") or f"Output {e['test']}.{e['output']} evaluated to {e['observed']!r} ({e['corner']})"
        for e in summary.get("eval_errors", [])
    )
    errors.extend(f"{s['test']}.{s['output']} ({s['corner']}): {s['reason']}"
                  for s in [*spec_summary["failed_specs"], *spec_summary.get("unevaluated_specs", [])])
    exec_ok = (
        summary["all_points_ok"]
        and not capture_error
        and not summary.get("eval_errors")
        and not summary.get("corner_section_errors")
        and not summary.get("mc_errors")
    )
    return {"execution_status": "succeeded" if exec_ok else "failed",
            "verification_status": "partial" if capture_error else ver_status,
            "metrics": ms.result_metrics(summary),
            "artifacts": [{"path": str(report), "kind": "maestro_results"}],
            "errors": errors,
            "data": data,
            "summary": f"Maestro {lib}/{cell} history {history}: " + ms.results_text(summary)
                       + (f". {missing_tests_error}" if missing_tests_error else "")
                       + (f". Capture failed: {capture_error}" if capture_error else "")
                       + (f". Checked and saved before the run: {[r[:3] for r in refreshed]}" if refreshed else "")
                       + (". Per point: data.points (corner, model section, parameters, spectre.out)."
                          if ver_status != "not_evaluated"
                          else ". Per point: data.points (corner, model section, parameters, spectre.out). Judge each "
                               "specification yourself; a clean run is not a passing design.")}
