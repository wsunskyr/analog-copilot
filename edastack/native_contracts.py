"""Native EDA schema, receipt and artifact identity."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import uuid
from typing import TypedDict

from jsonschema import Draft202012Validator



COMMON_DEFS = json.loads(r'''{
  "Id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$"},
  "Sha": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
  "Name": {"type": "string", "pattern": "^[A-Za-z0-9_.-]{1,200}$"},
  "Rel": {"type": "string", "minLength": 1, "maxLength": 1024, "pattern": "^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$"},
  "Pdk": {"type": "string", "pattern": "^[a-z][a-z0-9_-]*$"},
  "ArtifactRef": {"type": "object", "additionalProperties": false,
    "required": ["artifact_id", "kind", "host_id", "run_id", "job_id", "path", "sha256", "bytes"],
    "properties": {
      "artifact_id": {"$ref": "#/$defs/Id"},
      "kind": {"$ref": "#/$defs/Id"},
      "host_id": {"$ref": "#/$defs/Id"},
      "run_id": {"$ref": "#/$defs/Id"},
      "job_id": {"$ref": "#/$defs/Id"},
      "path": {"$ref": "#/$defs/Rel"},
      "sha256": {"$ref": "#/$defs/Sha"},
      "bytes": {"type": "integer", "minimum": 1}}},
  "DesignRev": {"type": "object", "additionalProperties": false,
    "required": ["lib", "cell", "view", "pdk", "stack", "revision_sha256", "interface_sha256"],
    "properties": {
      "lib": {"$ref": "#/$defs/Name"},
      "cell": {"$ref": "#/$defs/Name"},
      "view": {"$ref": "#/$defs/Name"},
      "pdk": {"$ref": "#/$defs/Pdk"},
      "stack": {"$ref": "#/$defs/Name"},
      "revision_sha256": {"$ref": "#/$defs/Sha"},
      "interface_sha256": {"$ref": "#/$defs/Sha"}}},
  "ExecRef": {"type": "object", "additionalProperties": false,
    "required": ["backend", "host_id", "run_id", "job_id", "operation_id", "request_sha256", "native_id"],
    "properties": {
      "backend": {"enum": ["local_ssh", "bridge"]},
      "host_id": {"$ref": "#/$defs/Id"},
      "run_id": {"$ref": "#/$defs/Id"},
      "job_id": {"$ref": "#/$defs/Id"},
      "operation_id": {"$ref": "#/$defs/Id"},
      "request_sha256": {"$ref": "#/$defs/Sha"},
      "native_id": {"type": ["string", "null"], "maxLength": 240}}},
  "Gate": {"type": "object", "additionalProperties": false,
    "required": ["status", "required", "evaluated", "failed", "reason_codes", "evidence"],
    "properties": {
      "status": {"enum": ["passed", "failed", "partial", "not_evaluated"]},
    "required": {"type": "integer", "minimum": 0},
      "evaluated": {"type": "integer", "minimum": 0},
      "failed": {"type": "integer", "minimum": 0},
      "reason_codes": {"type": "array", "uniqueItems": true, "items": {"$ref": "#/$defs/Id"}},
      "evidence": {"type": "array", "items": {"$ref": "#/$defs/ArtifactRef"}}}},
  "PointKey": {"type": "object", "additionalProperties": false,
    "required": ["test", "corner", "analysis", "conditions_sha256", "coordinates"],
    "properties": {
      "test": {"$ref": "#/$defs/Name"},
      "corner": {"$ref": "#/$defs/Name"},
      "analysis": {"$ref": "#/$defs/Name"},
      "conditions_sha256": {"$ref": "#/$defs/Sha"},
      "coordinates": {"type": "object", "additionalProperties": {"type": "string", "pattern": "^-?(0|[1-9][0-9]*)(\\.[0-9]*[1-9])?$"}}}},
  "Limit": {"type": "object", "additionalProperties": false,
    "required": ["lower", "upper", "lower_closed", "upper_closed"],
    "properties": {
      "lower": {"type": ["number", "null"]},
      "upper": {"type": ["number", "null"]},
      "lower_closed": {"type": "boolean"},
      "upper_closed": {"type": "boolean"}}},
  "MetricSpec": {"type": "object", "additionalProperties": false,
    "required": ["id", "point", "definition_sha256", "unit", "limit", "epsilon", "weight"],
    "properties": {
      "id": {"$ref": "#/$defs/Id"},
      "point": {"$ref": "#/$defs/PointKey"},
      "definition_sha256": {"$ref": "#/$defs/Sha"},
      "unit": {"type": "string", "minLength": 1, "maxLength": 24},
      "limit": {"$ref": "#/$defs/Limit"},
      "epsilon": {"type": "number", "exclusiveMinimum": 0},
      "weight": {"type": "number", "exclusiveMinimum": 0}}},
  "Measurement": {"type": "object", "additionalProperties": false,
    "required": ["status", "value", "unit", "pass", "margin", "analysis_file", "signals", "reason"],
    "properties": {
      "status": {"enum": ["measured", "missing", "unsupported", "invalid"]},
      "value": {"type": ["number", "null"]},
      "unit": {"type": "string", "minLength": 1},
      "pass": {"type": ["boolean", "null"]},
      "margin": {"type": ["number", "null"]},
      "analysis_file": {"anyOf": [{"$ref": "#/$defs/ArtifactRef"}, {"type": "null"}]},
      "signals": {"type": "array", "items": {"type": "string", "minLength": 1}},
      "reason": {"type": ["string", "null"], "maxLength": 200}}}
}''')


LIFECYCLE_DEFS = json.loads(r'''{
  "Id": {"$ref": "urn:edastack:m2:common:v1#/$defs/Id"},
  "Sha": {"$ref": "urn:edastack:m2:common:v1#/$defs/Sha"},
  "InstanceSpec": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "host_id", "profile", "scope_id", "mode", "profile_sha256"],
    "properties": {
      "schema_version": {"const": 1},
      "host_id": {"$ref": "#/$defs/Id"},
      "profile": {"$ref": "#/$defs/Id"},
      "scope_id": {"$ref": "#/$defs/Id"},
      "mode": {"enum": ["headless", "animate"]},
      "profile_sha256": {"$ref": "#/$defs/Sha"}}},
  "ManagedProfile": {"type": "object", "additionalProperties": false,
    "required": ["host_alias", "uid", "trusted_base", "launcher", "pdk", "source_cds_lib", "read_roots", "init_bundle_sha256", "window_manager"],
    "properties": {
      "host_alias": {"$ref": "#/$defs/Id"},
      "uid": {"type": "integer", "minimum": 1},
      "trusted_base": {"type": "string", "pattern": "^/"},
      "launcher": {"type": "string", "pattern": "^/"},
      "pdk": {"$ref": "urn:edastack:m2:common:v1#/$defs/Pdk"},
      "source_cds_lib": {"type": "string", "pattern": "^/"},
      "read_roots": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"type": "string", "pattern": "^/"}},
      "init_bundle_sha256": {"$ref": "#/$defs/Sha"},
      "window_manager": {"type": ["string", "null"], "pattern": "^/"},
      "startup_s": {"type": "integer", "minimum": 10, "maximum": 600, "default": 120},
      "idle_s": {"type": "integer", "minimum": 0, "maximum": 3600, "default": 900},
      "stop_grace_s": {"type": "integer", "minimum": 5, "maximum": 60, "default": 30},
      "animate_wall_s": {"type": "integer", "minimum": 30, "maximum": 1800, "default": 900}}},
  "InstanceRef": {"type": "object", "additionalProperties": false,
    "required": ["host_id", "slot", "generation", "launch_id"],
    "properties": {
      "host_id": {"$ref": "#/$defs/Id"},
      "slot": {"$ref": "#/$defs/Sha"},
      "generation": {"type": "integer", "minimum": 1},
      "launch_id": {"$ref": "#/$defs/Id"}}},
  "ProcessIdentity": {"type": "object", "additionalProperties": false,
    "required": ["pid", "uid", "boot_id", "start_ticks"],
    "properties": {
      "pid": {"type": "integer", "minimum": 2},
      "uid": {"type": "integer", "minimum": 1},
      "boot_id": {"$ref": "#/$defs/Id"},
      "start_ticks": {"type": "integer", "minimum": 1}}},
  "InstanceRecord": {"type": "object", "additionalProperties": false,
    "required": ["spec", "ref", "state", "root", "unit", "invocation_id", "cgroup", "virtuoso", "daemon", "daemon_uuid", "remote_port", "display_number", "cds_lib_sha256", "build", "capabilities"],
    "properties": {
      "spec": {"$ref": "#/$defs/InstanceSpec"},
      "ref": {"$ref": "#/$defs/InstanceRef"},
      "state": {"enum": ["starting", "probing", "ready", "busy", "disconnected", "reconciling", "draining", "stopped", "crashed", "quarantined"]},
      "root": {"type": "string", "pattern": "^/"},
      "unit": {"type": "string", "pattern": "^edastack-virt-[a-f0-9]+-[0-9]+\\.service$"},
      "invocation_id": {"type": ["string", "null"]},
      "cgroup": {"type": ["string", "null"]},
      "virtuoso": {"anyOf": [{"$ref": "#/$defs/ProcessIdentity"}, {"type": "null"}]},
      "daemon": {"anyOf": [{"$ref": "#/$defs/ProcessIdentity"}, {"type": "null"}]},
      "daemon_uuid": {"type": ["string", "null"]},
      "remote_port": {"type": ["integer", "null"], "minimum": 1, "maximum": 65535},
      "display_number": {"type": ["integer", "null"], "minimum": 90, "maximum": 199},
      "cds_lib_sha256": {"$ref": "#/$defs/Sha"},
      "build": {"type": ["string", "null"]},
      "capabilities": {"type": "array", "uniqueItems": true, "items": {"enum": ["bound_skill", "oa_read", "oa_write", "maestro", "animate", "artist"]}}}},
  "Lease": {"type": "object", "additionalProperties": false,
    "required": ["id", "instance", "job_id", "purpose", "expires_boottime"],
    "properties": {
      "id": {"$ref": "#/$defs/Id"},
      "instance": {"$ref": "#/$defs/InstanceRef"},
      "job_id": {"$ref": "#/$defs/Id"},
      "purpose": {"enum": ["rpc", "maestro", "animate"]},
      "expires_boottime": {"type": "number", "minimum": 0}}},
  "ProbeReceipt": {"type": "object", "additionalProperties": false,
    "required": ["ref", "status", "process", "registry", "transport", "auth", "skill", "checked_at", "reason"],
    "properties": {
      "ref": {"$ref": "#/$defs/InstanceRef"},
      "status": {"enum": ["ok", "starting", "busy", "unavailable", "identity_mismatch", "unknown", "dead"]},
      "process": {"type": "boolean"},
      "registry": {"type": "boolean"},
      "transport": {"type": "boolean"},
      "auth": {"type": "boolean"},
      "skill": {"enum": ["ok", "busy", "not_checked", "timeout", "invalid"]},
      "checked_at": {"type": "string", "format": "date-time"},
      "reason": {"type": ["string", "null"]}}},
  "RequestHandle": {"type": "object", "additionalProperties": false,
    "required": ["request_id", "daemon_instance", "virtuoso_pid"],
    "properties": {
      "request_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
      "daemon_instance": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
      "virtuoso_pid": {"type": "integer", "minimum": 2}}},
  "PendingRequest": {"type": "object", "additionalProperties": false,
    "required": ["instance", "job_id", "request_sha256", "state", "handle", "native_ref"],
    "properties": {
      "instance": {"$ref": "#/$defs/InstanceRef"},
      "job_id": {"$ref": "#/$defs/Id"},
      "request_sha256": {"$ref": "#/$defs/Sha"},
      "state": {"enum": ["planned", "sending", "running", "returned", "unknown"]},
      "handle": {"anyOf": [{"$ref": "#/$defs/RequestHandle"}, {"type": "null"}]},
      "native_ref": {"anyOf": [{"$ref": "urn:edastack:m2:common:v1#/$defs/ExecRef"}, {"type": "null"}]}}},
  "CleanupReceipt": {"type": "object", "additionalProperties": false,
    "required": ["ref", "termination_verified", "surviving_pids", "forward_closed", "display_released", "disposition", "evidence"],
    "properties": {
      "ref": {"$ref": "#/$defs/InstanceRef"},
      "termination_verified": {"type": "boolean"},
      "surviving_pids": {"type": "array", "uniqueItems": true, "items": {"type": "integer", "minimum": 2}},
      "forward_closed": {"type": "boolean"},
      "display_released": {"type": ["boolean", "null"]},
      "disposition": {"enum": ["clean", "quarantined", "unknown"]},
      "evidence": {"type": "array", "items": {"$ref": "urn:edastack:m2:common:v1#/$defs/ArtifactRef"}}}},
  "AnimatePlan": {"type": "object", "additionalProperties": false,
    "required": ["source", "output_view", "constraints", "prototype_index", "capture"],
    "properties": {
      "source": {"$ref": "urn:edastack:m2:common:v1#/$defs/DesignRev"},
      "output_view": {"$ref": "urn:edastack:m2:common:v1#/$defs/Name"},
      "constraints": {"$ref": "urn:edastack:m2:common:v1#/$defs/ArtifactRef"},
      "prototype_index": {"type": "integer", "minimum": 0},
      "capture": {"type": "boolean"}}}
}''')


STAGE_DEFS = json.loads(r'''{
  "Id": {"$ref": "urn:edastack:m2:common:v1#/$defs/Id"},
  "S": {"$ref": "urn:edastack:m2:common:v1#/$defs/Sha"},
  "A": {"$ref": "urn:edastack:m2:common:v1#/$defs/ArtifactRef"},
  "StageId": {"enum": ["schematic", "pre_sim", "layout", "drc", "lvs", "pex", "post_sim"]},
  "ArtifactRole": {"enum": ["schematic_intent", "schematic_rev", "pin_contract", "cdl", "tb_snapshot", "test_plan", "pre_baseline", "layout_intent", "layout_rev", "gds", "drc_policy", "drc_receipt", "lvs_policy", "lvs_receipt", "pex_policy", "pex_manifest", "post_policy", "post_report"]},
  "RoleMap": {"type": "object", "propertyNames": {"$ref": "#/$defs/ArtifactRole"},
      "additionalProperties": {"$ref": "#/$defs/A"}},
  "NativeStageReceipt": {"type": "object", "additionalProperties": false,
    "required": ["stage", "input_sha256", "execution_phase", "job_ids", "evidence", "outputs"],
    "properties": {
      "stage": {"$ref": "#/$defs/StageId"},
      "input_sha256": {"$ref": "#/$defs/S"},
      "execution_phase": {"enum": ["running", "completed", "failed", "cancelled", "unknown"]},
      "job_ids": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/Id"}},
      "evidence": {"type": "array", "items": {"$ref": "#/$defs/A"}},
      "outputs": {"$ref": "#/$defs/RoleMap"}}}
}''')


# Each published schema carries only the definitions reachable from its root.
# Imported definitions receive a namespace so aliases can safely share a name.
_SCHEMA_URL = "https://json-schema.org/draft/2020-12/schema"
_DOCUMENTS = {"common": COMMON_DEFS, "lifecycle": LIFECYCLE_DEFS, "stage": STAGE_DEFS}
MAX_ARTIFACT_BYTES = 128 * 1024 * 1024


def published_schema(document: str, name: str, **domains: dict) -> dict:
    documents = {**_DOCUMENTS, **domains}
    definitions = {}

    def inline(current, value):
        if isinstance(value, list):
            return [inline(current, item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {key: inline(current, item) for key, item in value.items() if key != "$ref"}
        if "$ref" in value:
            namespace, reference = value["$ref"].split("#/$defs/", 1)
            target = namespace.split(":")[-2] if namespace else current
            key = reference if target == document else f"{target}_{reference}"
            if key not in definitions:
                definitions[key] = None
                definitions[key] = inline(target, documents[target][reference])
            result["$ref"] = "#/$defs/" + key
        return result

    root = inline(document, documents[document][name])
    return {"$schema": _SCHEMA_URL, **root, "$defs": definitions}


def validate(document: str, name: str, value, **domains: dict):
    canonical_hash(value)  # Also rejects NaN/Inf, including in unconstrained fields.
    error = next(Draft202012Validator(published_schema(document, name, **domains)).iter_errors(value), None)
    if error is not None:
        raise ValueError(f"{name} {error.json_path}: {error.message}")
    return value


def canonical_hash(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ExecRef(TypedDict):
    backend: str
    host_id: str
    run_id: str
    job_id: str
    operation_id: str
    request_sha256: str
    native_id: str | None


class ArtifactRef(TypedDict):
    artifact_id: str
    kind: str
    host_id: str
    run_id: str
    job_id: str
    path: str
    sha256: str
    bytes: int


class InstanceRef(TypedDict):
    host_id: str
    slot: str
    generation: int
    launch_id: str


class Gate(TypedDict):
    status: str
    required: int
    evaluated: int
    failed: int
    reason_codes: list[str]
    evidence: list[ArtifactRef]


class NativeStageReceipt(TypedDict):
    stage: str
    input_sha256: str
    execution_phase: str
    job_ids: list[str]
    evidence: list[ArtifactRef]
    outputs: dict[str, ArtifactRef]


def emit_stage_receipt(stage: str, inputs: dict, phase: str, job_ids: list[str],
                       evidence: list[ArtifactRef], outputs: dict[str, ArtifactRef]) -> NativeStageReceipt:
    for ref in (*evidence, *outputs.values()):
        validate_artifact_ref(ref)
    return validate("stage", "NativeStageReceipt", NativeStageReceipt(
        stage=stage, input_sha256=canonical_hash(inputs), execution_phase=phase,
        job_ids=job_ids, evidence=evidence, outputs=outputs))


def make_gate(required: int, evaluated: int, failed: int, *, reasons=(), evidence=()) -> Gate:
    if not 0 <= failed <= evaluated <= required:
        raise ValueError("Invalid count of assertions in gate")
    status = ("failed" if failed else "passed" if required and evaluated == required
              else "partial" if evaluated else "not_evaluated")
    return validate("common", "Gate", Gate(status=status, required=required, evaluated=evaluated,
                    failed=failed, reason_codes=sorted(set(reasons)), evidence=list(evidence)))


def validate_limit(limit: dict) -> None:
    validate("common", "Limit", limit)
    lo, hi = limit["lower"], limit["upper"]
    if lo is None and hi is None:
        raise ValueError("A limit needs at least one bound")
    if lo is not None and hi is not None and (
        lo > hi or (lo == hi and not (limit["lower_closed"] and limit["upper_closed"]))
    ):
        raise ValueError("Invalid limit interval")


def measure_limit(value: float, limit: dict) -> tuple[bool, float]:
    validate_limit(limit)
    if not math.isfinite(value):
        raise ValueError("Measurement must be finite")
    distances = [(value - limit["lower"], limit["lower_closed"])] if limit["lower"] is not None else []
    if limit["upper"] is not None:
        distances.append((limit["upper"] - value, limit["upper_closed"]))
    margin = min(distance for distance, _ in distances)
    if not math.isfinite(margin):
        raise ValueError("Measurement margin exceeds numeric range")
    return all(distance > 0 or (closed and distance == 0) for distance, closed in distances), margin


def relative_parts(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", path):
        raise ValueError("Invalid producer-relative path")
    parts = tuple(path.split("/"))
    if len(path) > 1024 or set(parts) & {".", ".."}:
        raise ValueError("Invalid producer-relative path")
    return parts


def validate_artifact_ref(ref: ArtifactRef) -> ArtifactRef:
    validate("common", "ArtifactRef", ref)
    relative_parts(ref["path"])
    return ref


@contextmanager
def _owned_parent(root: Path, relative: str, *, create: bool = False):
    parts = relative_parts(relative)
    root = Path(root).absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as opened:
        directory = os.open(root.anchor, flags)
        opened.callback(os.close, directory)
        for component in root.parts[1:]:
            if component == "..":
                raise ValueError("Invalid artifact root")
            directory = os.open(component, flags, dir_fd=directory)
            opened.callback(os.close, directory)
        for component in parts[:-1]:
            if create:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            directory = os.open(component, flags, dir_fd=directory)
            opened.callback(os.close, directory)
        yield directory, parts[-1]


@contextmanager
def open_owned(root: Path, relative: str):
    # O_NONBLOCK prevents a named pipe from blocking the type check.
    with _owned_parent(root, relative) as (directory, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Artifact must be a private regular file")
            yield stream, info.st_size


def _stream_hash(stream, size: int) -> str:
    if not 1 <= size <= MAX_ARTIFACT_BYTES:
        raise ValueError("Artifact size exceeds the collection bound or is empty")
    hasher = hashlib.sha256()
    remaining = size
    while remaining:
        block = stream.read(min(1024 * 1024, remaining))
        if not block:
            raise ValueError("Artifact changed while reading")
        remaining -= len(block)
        hasher.update(block)
    if stream.read(1):
        raise ValueError("Artifact changed while reading")
    return hasher.hexdigest()


def artifact_ref(ctx, path: Path, kind: str) -> ArtifactRef:
    relative = path.relative_to(ctx.work_dir).as_posix()
    with open_owned(ctx.work_dir, relative) as (stream, size):
        checksum = _stream_hash(stream, size)
    return validate_artifact_ref(ArtifactRef(
        artifact_id=canonical_hash([ctx.job_id, relative, checksum]), kind=kind,
        host_id=getattr(ctx.settings, "effective_host_id", None) or ctx.settings.ssh_alias or "local",
        run_id=ctx.run_id, job_id=ctx.job_id,
        path=relative, sha256=checksum, bytes=size))


def publish_json(ctx, relative: str, kind: str, value) -> ArtifactRef:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode("utf-8") + b"\n"
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise ValueError("JSON artifact exceeds the publication budget")
    with _owned_parent(ctx.work_dir, relative, create=True) as (directory, name):
        temporary = f".{name}.{uuid.uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
    return artifact_ref(ctx, Path(ctx.work_dir) / relative, kind)


def collected_artifact_root(settings, ref: ArtifactRef, *, lookup=None) -> Path:
    validate_artifact_ref(ref)
    if ref["host_id"] not in {"local", settings.ssh_alias}:
        raise ValueError("Artifact belongs to another host")
    root = Path(settings.data_dir) / "runs" / ref["run_id"] / ref["job_id"]
    if lookup is not None:
        job = lookup(ref["job_id"])
        if job["run_id"] != ref["run_id"] or job["status"] in {"queued", "running", "cancel_requested"}:
            raise ValueError("Artifact producer does not match a settled job")
        with open_owned(root, "manifest.json") as (stream, size):
            if size > 8 * 1024 * 1024:
                raise ValueError("Job evidence manifest exceeds the input byte budget")
            manifest = json.load(stream, object_pairs_hook=_unique_keys)
        path = (root / ref["path"]).relative_to(settings.data_dir).as_posix()
        entry = {"path": path, "sha256": ref["sha256"], "bytes": ref["bytes"]}
        if manifest["input_hash"] != job["input_hash"] or entry not in manifest["files"]:
            raise ValueError("Artifact is absent from its producer's job evidence")
    return root


def artifact_root(ctx, ref: ArtifactRef) -> Path:
    root = collected_artifact_root(ctx.settings, ref)
    if (ref["run_id"], ref["job_id"]) == (ctx.run_id, ctx.job_id):
        return Path(ctx.work_dir)
    lookup = getattr(ctx, "artifact_job", None)
    if lookup is not None:
        return collected_artifact_root(ctx.settings, ref, lookup=lookup)
    if ref["run_id"] != ctx.run_id:
        raise ValueError("Cross-run artifact requires a verified producer job")
    return root


@contextmanager
def verified_artifact(root: Path, ref: ArtifactRef):
    validate_artifact_ref(ref)
    with open_owned(root, ref["path"]) as (stream, size):
        if size != ref["bytes"] or _stream_hash(stream, size) != ref["sha256"]:
            raise ValueError("Artifact size or SHA-256 mismatch")
        stream.seek(0)
        yield stream


def read_artifact(ctx, ref: ArtifactRef, *, limit: int = MAX_ARTIFACT_BYTES) -> bytes:
    root = artifact_root(ctx, ref)
    if ref["bytes"] > limit:
        raise ValueError("Artifact exceeds the input byte budget")
    with open_owned(root, ref["path"]) as (stream, size):
        if size != ref["bytes"]:
            raise ValueError("Artifact size differs from its reference")
        data = stream.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise ValueError("Artifact bytes do not match the supplied identity")
    return data


def read_json_artifact(ctx, ref: ArtifactRef, *, limit: int = 8 * 1024 * 1024) -> dict:
    obj = json.loads(read_artifact(ctx, ref, limit=limit), object_pairs_hook=_unique_keys)
    if not isinstance(obj, dict):
        raise ValueError("Expected an artifact containing a JSON object")
    canonical_hash(obj)
    return obj


def _unique_keys(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON member in native artifact")
    return value
