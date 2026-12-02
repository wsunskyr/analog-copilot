"""Inspectable receipts and bounded result reads independent of occupied EDA workers."""
from contextlib import ExitStack
import hashlib
from heapq import nsmallest
import json
import os
import stat
import subprocess
from pathlib import Path

from jsonschema import ValidationError

from .contracts import Observation, ToolDefinition
from .execution_backend import ExecutionRef, execution_backend, index_reconciliation, ref_from_request, remote_root
from .native_contracts import MAX_ARTIFACT_BYTES, collected_artifact_root, open_owned, relative_parts, verified_artifact
from .stage_contracts import DEFINITIONS, validate_contract
from .state import TERMINAL, atomic_json, digest


_EXEC_FIELDS = set(DEFINITIONS["ExecRef"]["required"])
_REMOTE_TERMINAL = {"completed", "failed", "cancelled", "timed_out", "not_run"}
_RECEIPT_ERRORS = (OSError, TypeError, ValueError, RuntimeError, KeyError, ValidationError,
                   subprocess.TimeoutExpired)
_ARTIFACT_PATH_HINT = ("Copy an artifact path or ArtifactRef from job_status(job_id=...). "
                       "Find a producer with eda_job_list or a saved design with design_list.")


def _read_receipt(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Execution receipt exceeds its read limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Execution receipt must be an object")
    return value, hashlib.sha256(raw).hexdigest()


def _execution_ref(directory, settings, job):
    legacy_file = directory / "execution.json"
    exec_file = directory / "exec-ref.json"
    native = None
    if exec_file.exists() or exec_file.is_symlink():
        native, _ = _read_receipt(exec_file)
    if legacy_file.exists() or legacy_file.is_symlink():
        saved, _ = _read_receipt(legacy_file)
        if _EXEC_FIELDS <= set(saved):
            if native is not None and native != saved:
                raise ValueError("Conflicting execution references")
            native = saved
            legacy_file = None
    local = None
    if legacy_file is not None and (native is None or legacy_file.exists()):
        local = ref_from_request(directory, settings, job["run_id"], job["id"])
    if native is not None:
        validate_contract("ExecRef", native)
        if (native["run_id"], native["job_id"], native["host_id"], native["operation_id"]) != (
                job["run_id"], job["id"], settings.ssh_alias, directory.name):
            raise ValueError("Execution reference disagrees with its owned job and host")
        request, checksum = _read_receipt(directory / "request.json")
        if ((request.get("run_id"), request.get("job_id"), checksum)
                != (native["run_id"], native["job_id"], native["request_sha256"])):
            raise ValueError("Execution reference disagrees with the original request")
        if local is not None:
            if local.backend != native["backend"]:
                raise ValueError("Execution references disagree on the backend")
        elif native["backend"] == "local_ssh":
            target = {"remote_root": remote_root(settings.remote_root), "ssh_alias": settings.ssh_alias}
            local = ExecutionRef(directory, "local_ssh", target, job["run_id"], job["id"],
                                 request["remote_dir"], checksum)
    return local, native


def _executions(settings, engine, job):
    work_dir = engine.state.work_dir(job)
    for path, subdirs, files in os.walk(work_dir):
        subdirs[:] = sorted(name for name in subdirs if not (Path(path) / name).is_symlink())
        directory = Path(path)
        if directory == work_dir and not {"execution.json", "exec-ref.json"}.intersection(files):
            continue
        if not {"request.json", "execution.json", "exec-ref.json"}.intersection(files):
            continue
        try:
            local, native = _execution_ref(directory, settings, job)
            if local is not None or native is not None:
                subdirs.clear()  # Staged inputs and evidence can also contain request.json.
                yield directory, local, native, None
        except _RECEIPT_ERRORS as exc:
            subdirs.clear()
            yield directory, None, None, str(exc)


def _saved_execution(directory, local, native, error):
    remote = local.remote_dir if local else None
    receipt = {"remote_dir": remote, "exec_ref": native, "state": "unknown", "termination_verified": False}
    if error:
        return {**receipt, "error": error}
    try:
        path = directory / "state.json"
        if path.is_file():
            saved, _ = _read_receipt(path)
            expected = native or {key: getattr(local, key) for key in ("run_id", "job_id", "request_sha256")}
            if any(key in saved and saved[key] != expected[key] for key in ("run_id", "job_id", "request_sha256")):
                raise ValueError("Saved state disagrees with the execution reference")
            if local is None and saved.get("ref") != native:
                raise ValueError("Saved state has no verified native execution identity")
            receipt.update(saved, remote_dir=remote, exec_ref=native)
    except _RECEIPT_ERRORS as exc:
        receipt["error"] = str(exc)
    return receipt


def _artifact_excerpt(stream, path, offset, limit, size):
    stream.seek(offset)
    raw = stream.read(limit)
    return Observation(summary="Bounded artifact excerpt", data={"path": path, "offset": offset,
        "bytes": len(raw), "total_bytes": size, "text": raw.decode(errors="replace")},
        evidence_level="administrative")


def _artifact_choices(ref, root, prefix, manifest):
    paths = []
    for entry in manifest["files"]:
        path = entry["path"]
        if not path.startswith(prefix) or not 1 <= entry["bytes"] <= MAX_ARTIFACT_BYTES:
            continue
        relative = path[len(prefix):]
        try:
            relative_parts(relative)
        except ValueError:
            continue
        paths.append(relative)
    requested = ref["path"]
    data_path = requested.removeprefix(".runtime/")
    if data_path == prefix.removesuffix("/"):
        requested = ""
    elif data_path.startswith(prefix):
        requested = data_path[len(prefix):]
    try:
        target = (root / requested).resolve()
        is_directory = target.is_relative_to(root) and target.is_dir()
    except (OSError, RuntimeError):
        is_directory = False
    # The tool's manifest does not index itself or directories as files.
    next_args = {"path": (prefix + (requested if is_directory else "manifest.json")).removesuffix("/")}
    if is_directory and requested:
        paths = [path for path in paths if path.startswith(requested + "/")]
    paths.sort()
    message = ("Artifact path is absent from its producer's job evidence. "
               f"Retry artifact_read({json.dumps(next_args)}) with path alone.")
    return Observation(execution_status="failed", summary=message, errors=[message], evidence_level="administrative",
        data={"next_arguments": next_args, "run_id": ref["run_id"], "job_id": ref["job_id"],
              "available_paths": paths[:20], "paths_omitted": max(0, len(paths) - 20)})


def _read_artifact_reference(settings, lookup, ref, offset, limit):
    if set(ref) == {"run_id", "job_id", "path"}:
        job = lookup(ref["job_id"])
        if job["run_id"] != ref["run_id"] or job["status"] not in TERMINAL:
            raise ValueError("Artifact producer does not match a settled job")
        root = settings.data_dir / "runs" / ref["run_id"] / ref["job_id"]
        relative_parts(ref["path"])
        with open_owned(root, "manifest.json") as (stream, size):
            if size > 8 * 1024 * 1024:
                raise ValueError("Job evidence manifest exceeds the input byte budget")
            manifest = json.load(stream)
        if manifest["input_hash"] != job["input_hash"]:
            raise ValueError("Artifact producer does not match its job manifest")
        prefix = root.relative_to(settings.data_dir).as_posix() + "/"
        entry = next((item for item in manifest["files"] if item["path"] == prefix + ref["path"]), None)
        if entry is None:
            return _artifact_choices(ref, root, prefix, manifest)
        ref = {**ref, "artifact_id": digest([job["id"], ref["path"], entry["sha256"]]),
               "kind": "artifact", "host_id": "local", "sha256": entry["sha256"], "bytes": entry["bytes"]}
    root = collected_artifact_root(settings, ref, lookup=lookup)
    with verified_artifact(root, ref) as stream:
        path = (root / ref["path"]).relative_to(settings.data_dir).as_posix()
        return _artifact_excerpt(stream, path, offset, limit, ref["bytes"])


def _artifact_directory(fd, relative, requested):
    count = 0

    def files_in_directory():
        nonlocal count
        for directory, _, files, parent_fd in os.fwalk(".", dir_fd=fd, follow_symlinks=False):
            for name in files:
                try:
                    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    count += 1
                    yield (relative / directory / name).as_posix()

    def serialized_bytes(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    candidates = nsmallest(200, files_in_directory())
    files = []
    data = {"path": requested if len(requested) <= 4096 else relative.as_posix(),
            "files": files, "files_omitted": count}
    # The DSH client preserves explicit read data up to 32,000 serialized bytes.
    size = serialized_bytes(data)
    for path in candidates:
        omitted = data["files_omitted"] - 1
        size += serialized_bytes(path) + int(bool(files))
        size += len(str(omitted)) - len(str(data["files_omitted"]))
        if size > 32_000:
            break
        files.append(path)
        data["files_omitted"] = omitted
    summary = f"Artifact directory with {count} files."
    if files:
        summary += " Copy a file from data.files into artifact_read(path=...)."
    return Observation(summary=summary, data=data, evidence_level="administrative")


def _read_artifact_path(data_dir, requested, offset, limit):
    supplied = Path(requested)
    if supplied.parts[:2] in {(".runtime", "runs"), (".runtime", "designs")}:
        supplied = Path(*supplied.parts[1:])
    path = data_dir / supplied
    scopes = (data_dir / "runs", data_dir / "designs")
    outside = "Artifact path must be inside this data root's runs/ or designs/. " + _ARTIFACT_PATH_HINT
    if ".." in supplied.parts:
        raise ValueError(outside)
    path = path.resolve()
    if not any(path.is_relative_to(scope) for scope in scopes):
        raise ValueError(outside)
    relative = path.relative_to(data_dir)
    # Walk with open directory descriptors so a replaced parent or leaf symlink
    # cannot redirect a previously checked path outside the data directory.
    dir_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as opened:
            parent = os.open(path.anchor, dir_flags)
            opened.callback(os.close, parent)
            for part in path.parts[1:-1]:
                parent = os.open(part, dir_flags, dir_fd=parent)
                opened.callback(os.close, parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            opened.callback(os.close, fd)
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                return _artifact_directory(fd, relative, requested)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Artifact must be a private regular file. " + _ARTIFACT_PATH_HINT)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                return _artifact_excerpt(stream, requested, offset, limit, info.st_size)
    except FileNotFoundError:
        if relative == Path("designs"):
            raise ValueError("The saved-design directory is absent. Use design_list to check for saved revisions.") from None
        raise ValueError("Artifact path was not found. " + _ARTIFACT_PATH_HINT) from None


def build_tools(settings, engine):
    def status(args, ctx):
        job = engine.state.job(args["job_id"])
        executions = [_saved_execution(*entry) for entry in _executions(settings, engine, job)]
        data = {"job": job}
        if executions:
            data["executions"] = executions
        return Observation(summary="Durable job state", data=data, evidence_level="administrative")

    def cancel(args, ctx):
        job = engine.state.cancel(args["job_id"])
        executions = []
        for entry in _executions(settings, engine, job):
            _, local, _, _ = entry
            state = _saved_execution(*entry)
            if (local is not None and job["status"] in {"cancel_requested", "interrupted"}
                    and not (state["state"] in _REMOTE_TERMINAL and state["termination_verified"] is True)):
                try:
                    execution_backend(settings, local.backend).cancel(local)
                    state["cancellation_requested"] = True
                except _RECEIPT_ERRORS as exc:
                    state["cancel_error"] = str(exc)
            executions.append(state)
        data = {"job": job}
        if executions:
            data["executions"] = executions
        return Observation(summary="Cancellation requested; inspect job and remote receipt for termination",
                           data=data, evidence_level="administrative")

    def artifact(args, ctx):
        offset, limit = args.get("offset", 0), args.get("limit", 16000)
        ref = args.get("ref")
        if "run_id" in args:
            ref = {key: args[key] for key in DEFINITIONS["ArtifactRef"]["properties"] if key in args}
        if ref is not None:
            return _read_artifact_reference(settings, engine.state.job, ref, offset, limit)
        return _read_artifact_path(settings.data_dir, args["path"], offset, limit)

    def reconcile(args, ctx):
        job = engine.state.job(args["job_id"])
        receipts = []
        confirmed = []
        if job["tool"] in {"virtuoso_schematic_draw", "virtuoso_schematic_patch", "virtuoso_maestro", "virtuoso_vxl",
                           "virtuoso_symbol_generate", "virtuoso_export_stage_artifacts", "virtuoso_waveform_plot",
                           "virtuoso_query", "virtuoso_context_query", "virtuoso_session_ensure"}:
            from .virtuoso_adapter import reconcile_managed_stage

            try:
                managed = reconcile_managed_stage(ctx, job, engine.state.work_dir(job),
                                                  cancel_remote=args.get("cancel_remote", False))
                if managed is not None:
                    receipts.append(managed)
            except _RECEIPT_ERRORS as exc:
                receipts.append({"state": "unknown", "termination_verified": False, "error": str(exc)})
        if job["tool"].startswith("mcp_"):
            from .virtuoso_adapter import reconcile_attached_mcp

            try:
                receipt = reconcile_attached_mcp(ctx, job)
                if receipt is not None:
                    receipts.append(receipt)
            except _RECEIPT_ERRORS as exc:
                receipts.append({"state": "unknown", "termination_verified": False, "error": str(exc)})
        for directory, ref, native, error in _executions(settings, engine, job):
            try:
                if ref is None:
                    saved = _saved_execution(directory, ref, native, error)
                    if args.get("cancel_remote"):
                        saved["cancel_error"] = "No installed adapter can cancel this execution reference"
                    receipts.append(saved)
                else:
                    backend = execution_backend(settings, ref.backend)
                    receipt = backend.reconcile(ref, cancel_remote=args.get("cancel_remote", False))
                    if native is not None:
                        receipt = {**receipt, "exec_ref": native}
                    receipts.append(receipt)
                    if ref.backend == "lsf" and receipt.get("termination_verified") is True:
                        confirmed.append((ref, receipt))
            except _RECEIPT_ERRORS as exc:
                failed = {"remote_dir": ref.remote_dir if ref else None, "state": "unknown",
                          "termination_verified": False, "error": str(exc)}
                receipts.append({**failed, "exec_ref": native} if native is not None else failed)
        def terminal(receipt):
            return receipt.get("termination_verified") is True and (
                receipt.get("state") in _REMOTE_TERMINAL or receipt.get("generation_replaced") is True
                or receipt.get("reason") == "virtuoso_instance_replaced_or_exited"
            )

        active = job["status"] in {"queued", "running", "cancel_requested"}
        terminated = not active and bool(receipts) and all(map(terminal, receipts))
        replaced = terminated and any(r.get("generation_replaced") is True
            or r.get("reason") == "virtuoso_instance_replaced_or_exited" for r in receipts)
        receipt_path = ctx.work_dir / "reconciliation.json"
        result = {"job_id": job["id"], "receipts": receipts, "all_terminated": terminated,
                  "generation_replaced": replaced}
        atomic_json(receipt_path, result)
        errors = []
        for ref, receipt in confirmed:
            try:
                index_reconciliation(settings.data_dir, ref, receipt, receipt_path)
            except OSError as exc:
                errors.append(f"Could not index verified LSF receipt for {ref.remote_dir}: {exc}")
        return Observation(summary="Remote receipts reconciled without replay", verification_status="passed" if terminated else "not_evaluated",
                           data={**result, "idempotency_key": job.get("idempotency_key"), "tool": job["tool"]},
                           errors=errors, evidence_level="administrative")

    job_schema = {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"], "additionalProperties": False}
    read_options = {"offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 64000}}
    pointer_fields = {key: DEFINITIONS["ArtifactRef"]["properties"][key] for key in ("run_id", "job_id", "path")}
    pointer = {"type": "object", "properties": pointer_fields, "required": list(pointer_fields),
               "additionalProperties": False}
    reference = {"oneOf": [pointer, {"$ref": "#/$defs/ArtifactRef"}]}
    flat_fields = {**DEFINITIONS["ArtifactRef"]["properties"], "path": {"type": "string"}, "ref": reference}
    artifact_read_schema = {"$defs": {key: DEFINITIONS[key] for key in ("ArtifactRef", "Id", "Rel", "Sha")},
        "type": "object", "properties": {**flat_fields, **read_options}, "additionalProperties": False, "oneOf": [
            {"required": shape["required"],
             "properties": {**shape["properties"],
                            **dict.fromkeys((key for key in flat_fields if key not in shape["properties"]), False)}}
            for shape in (
                {"properties": {"path": {"type": "string"}}, "required": ["path"]},
                pointer, DEFINITIONS["ArtifactRef"],
                {"properties": {"ref": reference}, "required": ["ref"]},
            )
        ]}
    def listing(args, ctx):
        jobs = engine.state.jobs(args.get("run_id"), limit=30)
        return Observation(summary="Recent job identities (inputs omitted)", data={"jobs": [
            {key: job[key] for key in ("id", "run_id", "tool", "status", "input_hash")} for job in jobs]}, evidence_level="administrative")
    return [ToolDefinition("eda_job_list", "List recent EDA job IDs before recovering a task; optionally filter exact run_id",
                {"type": "object", "properties": {"run_id": {"type": "string"}}, "additionalProperties": False}, listing, public=True),
            ToolDefinition("job_status", "Read a full job result after a compact tool reply", job_schema, status, public=True),
            ToolDefinition("job_cancel", "Request cancellation; only an executor receipt confirms remote termination", job_schema, cancel, "control", public=False),
            ToolDefinition("artifact_read", "Read a bounded artifact excerpt. For a directory or job manifest.json pass only "
                "path, copied from artifacts (runs/<run_id>/<job_id>/... or designs/..., also accepts their local absolute paths). "
                "For a verified file copy the full ArtifactRef, or supply run_id, job_id and a path relative to that job. "
                "Limit <=16000 for complete DSH text.", artifact_read_schema, artifact, public=False),
            ToolDefinition("job_reconcile", "Read the original remote supervisor receipts after interruption; optionally request cancellation of that same owned job",
                {"type": "object", "properties": {"job_id": {"type": "string"}, "cancel_remote": {"type": "boolean"}}, "required": ["job_id"], "additionalProperties": False}, reconcile, "control", public=False)]
