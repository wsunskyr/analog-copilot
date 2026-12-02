"""Versioned analog stage plans, entry checks, cards, and atomic publication."""
import base64
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, TypedDict
from xml.etree import ElementTree

from jsonschema import Draft202012Validator, ValidationError

from .. import workspace_publish
from ..contracts import Observation, ToolContext
from ..eda import _relative, _render_netlist, judge_metrics
from ..maestro_setup import (
    design_variables, find_session_skill, has_no_quantitative_specs, resolve_model_section,
    unsupported_arguments as unsupported_maestro_arguments, validate as validate_maestro,
)
from ..matching_contract import (_effective_width, _integer_ratios, build_matching_contract,
                                refresh_matching_contract, validate_matching_contract)
from ..native_contracts import (collected_artifact_root, measure_limit, open_owned, read_json_artifact,
                               validate as validate_native, verified_artifact)
from ..pex_dspf import (clean_lvs_report, dspf_pin_order, matches_source_primary, read_dspf_interface,
                       require_lvs_report_producer, verified_dspf_path)
from ..pdk_registry import get_pdk_config, list_pdks
from ..signoff_bundle import ARTIFACT_NAMES, SignoffBundle, comparison_rows
from ..stage_contracts import (
    DEFAULT_LAYOUT_COMPLETION, ComposeArgs, ControlPrincipal, DecisionCard, StageControl, StageGrant, StageSpec,
    compose_example, schema_for, schema_issues, validate_contract,
)
from ..tool_policy import STAGE_DISCOVERY_TOOLS, raw_skill_read_only
from ..state import atomic_json, canonical, digest, identifier
from ..state_card import ActionRequiredStore, EngineeringStateCard, sha256_json

try:  # Optional import keeps the standalone pipeline seam lightweight.
    from ..circuit_scheduler import CircuitScheduler
except ImportError:  # pragma: no cover - only minimal source bundles omit it
    CircuitScheduler = None

WORKFLOW_NAME = "analog-stages"

# Stage admission is intentionally kept here rather than changing the shared
# scheduler module.  Existing scheduler callers retain their historical
# classification, while pipeline runs can put Pre-Sim in the heavy EDA pool.
LIGHT_POOL = "light_pool"
HEAVY_POOL = "heavy_pool"
LIGHT_STAGE_IDS = frozenset({"schematic", "metadata", "state_card", "doc_check", "docs"})
HEAVY_STAGE_IDS = frozenset({"pre_sim", "drc", "lvs", "pex", "post_sim"})


def stage_pool(stage: str) -> str:
    """Return the dual-pool admission class for a pipeline stage."""
    value = str(stage).strip().casefold()
    if value in HEAVY_STAGE_IDS:
        return HEAVY_POOL
    if value in LIGHT_STAGE_IDS or value in {"symbol", "layout"}:
        # Layout planning and source binding are light. Native routing is
        # submitted as a heavy operation by its physical-verification call.
        return LIGHT_POOL
    return LIGHT_POOL


class SchedulerLease:
    """Small adapter that acquires and releases one optional CircuitScheduler lease."""

    def __init__(self, scheduler, job=None, *, worker_id=None):
        self.scheduler = scheduler
        self.job = job
        self.worker_id = worker_id

    @property
    def acquired(self) -> bool:
        return self.job is not None

    def release(self, *, success=True, error=None):
        if self.job is None or self.scheduler is None:
            return None
        try:
            if success:
                return self.scheduler.complete(self.job, result={"ok": True})
            return self.scheduler.fail(self.job, error or "stage failed")
        finally:
            self.job = None

    def __enter__(self):
        if not self.acquired:
            raise RuntimeError("scheduler lease was not acquired")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release(success=exc_type is None, error=str(exc) if exc else None)
        return False


def acquire_scheduler_lease(scheduler, *, stage: str, run_id: str, circuit_id: str,
                            owner_id: str = "local", project_id: str = "default",
                            pdk_id: str = "unknown", workspace_dir=None,
                            cds_lib_path=None, worker_id=None, metadata=None) -> SchedulerLease:
    """Submit and claim a scheduler job when a scheduler is configured.

    ``None`` is returned as an unacquired lease when the pool is currently
    saturated.  This lets callers persist an ordinary ``entry_pending`` state
    instead of treating contention as an EDA failure.
    """
    if scheduler is None:
        return SchedulerLease(None)
    pool = stage_pool(stage)
    worker_id = worker_id or f"pipeline-{owner_id}-{run_id}"
    try:
        job = scheduler.submit(circuit_id=circuit_id, run_id=run_id, stage=stage,
                               pool=pool, owner_id=owner_id, project_id=project_id,
                               pdk_id=pdk_id, workspace_dir=workspace_dir,
                               cds_lib_path=cds_lib_path, metadata=metadata)
    except TypeError:
        job = scheduler.submit(circuit_id, run_id=run_id, stage=stage,
                               pool=pool, owner_id=owner_id, project_id=project_id)
    try:
        claimed = scheduler.claim_next(worker_id=worker_id, pool=pool,
                                       owner_id=owner_id, project_id=project_id)
    except TypeError:
        claimed = scheduler.claim_next(worker_id=worker_id, pool=pool)
    if claimed is None:
        return SchedulerLease(scheduler)
    return SchedulerLease(scheduler, claimed, worker_id=worker_id)


def scheduler_from_settings(settings, scheduler=None):
    """Resolve an injected scheduler or build the local optional scheduler.

    The default is deliberately opt-in through ``circuit_scheduler_db`` so
    legacy standalone stage tests keep their in-process behaviour.
    """
    if scheduler is not None:
        return scheduler
    configured = getattr(settings, "circuit_scheduler", None)
    if configured is not None:
        return configured
    database = getattr(settings, "circuit_scheduler_db", None)
    if database is None or CircuitScheduler is None:
        return None
    return CircuitScheduler(database,
                            root_dir=getattr(settings, "circuit_scheduler_root", None),
                            light_pool=getattr(settings, "light_pool", 4),
                            heavy_pool=getattr(settings, "heavy_pool", 1))


class ActionRequired(RuntimeError):
    """Signal a stage transition that needs an explicit caller decision."""

    def __init__(self, action: str, payload: Mapping[str, Any] | None = None):
        self.action = action
        self.transition = action
        self.payload = dict(payload or {})
        super().__init__(action)


@dataclass
class ArtifactLedger:
    """Small, serializable ledger for stage artifacts and publications.

    The managed composer keeps its durable ledger in the existing checkpoint
    format.  This value object provides a stable seam for the next pipeline
    iteration and for callers that need to track an in-memory transition.
    """

    artifacts: dict[str, dict[str, Any]] = field(default_factory=dict)
    publications: dict[str, dict[str, Any]] = field(default_factory=dict)

    def record(self, role: str, reference: Mapping[str, Any], *, stage: str | None = None) -> dict[str, Any]:
        if not isinstance(role, str) or not role:
            raise ValueError("artifact role must be a non-empty string")
        value = dict(reference)
        if stage is not None:
            value["stage"] = stage
        self.artifacts[role] = value
        return dict(value)

    def publish(self, stage: str, outputs: Mapping[str, Mapping[str, Any]] | None = None, **artifacts) -> dict[str, Any]:
        if not isinstance(stage, str) or not stage:
            raise ValueError("publication stage must be a non-empty string")
        outputs = dict(outputs or artifacts)
        refs = {role: self.record(role, ref, stage=stage) for role, ref in outputs.items()}
        publication = {"stage": stage, "outputs": refs}
        self.publications[stage] = publication
        return {"stage": stage, "outputs": {role: dict(ref) for role, ref in refs.items()}}

    def get(self, role: str, default: Any = None) -> Any:
        value = self.artifacts.get(role, default)
        return dict(value) if isinstance(value, dict) else value

    def snapshot(self) -> dict[str, Any]:
        return {"artifacts": {key: dict(value) for key, value in self.artifacts.items()},
                "publications": {key: {"stage": value["stage"],
                                         "outputs": {role: dict(ref) for role, ref in value["outputs"].items()}}
                                  for key, value in self.publications.items()}}


@dataclass
class StageCursor:
    """Explicit stage state machine used by the pipeline engine seam.

    ``start_stage`` and ``stop_stage`` are optional bounds so Phase 2 can
    drive a sub-flow without changing the legacy seven-stage API.
    """

    stages: tuple[str, ...] | list[str]
    index: int = 0
    attempt: int = 1
    state: str = "entry_pending"
    start_stage: str | None = None
    stop_stage: str | None = None
    ledger: ArtifactLedger = field(default_factory=ArtifactLedger)
    history: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        self.stages = tuple(self.stages)
        if not self.stages or any(not isinstance(stage, str) or not stage for stage in self.stages):
            raise ValueError("StageCursor requires a non-empty ordered stage sequence")
        if len(set(self.stages)) != len(self.stages):
            raise ValueError("StageCursor stages must be unique")
        if self.start_stage is not None or self.stop_stage is not None:
            self.prepare(self.start_stage, self.stop_stage)

    @property
    def current_stage(self) -> str | None:
        if self.state == "completed":
            return None
        return self.stages[self.index] if self.index < len(self.stages) else None

    @property
    def stage(self) -> str | None:
        return self.current_stage

    @property
    def pool(self) -> str | None:
        return stage_pool(self.current_stage) if self.current_stage else None

    @property
    def position(self) -> int:
        return self.index

    @property
    def artifacts(self) -> dict[str, dict[str, Any]]:
        return self.ledger.artifacts

    @property
    def completed(self) -> bool:
        return self.index >= len(self.stages) or self.state == "completed"

    def prepare(self, start_stage: str | None = None, stop_stage: str | None = None) -> dict[str, Any]:
        if start_stage is not None:
            if start_stage not in self.stages:
                raise ValueError(f"Unknown start stage: {start_stage}")
            self.start_stage = start_stage
            self.index = self.stages.index(start_stage)
        if stop_stage is not None:
            if stop_stage not in self.stages:
                raise ValueError(f"Unknown stop stage: {stop_stage}")
            self.stop_stage = stop_stage
        if self.start_stage and self.stop_stage and self.stages.index(self.start_stage) > self.stages.index(self.stop_stage):
            raise ValueError("start_stage must precede stop_stage")
        if self.state in {"reconcile_required", "action_required"}:
            raise ActionRequired("reconcile", {"stage": self.current_stage, "state": self.state})
        self.state = "ready"
        return self.snapshot()

    def start(self, stage: str) -> dict[str, Any]:
        """Move this cursor to an arbitrary valid stage and make it runnable."""
        return self.prepare(start_stage=stage)

    def stop(self, stage: str | None = None) -> dict[str, Any]:
        """Set a clean inclusive stop bound for the current or named stage."""
        if stage is None:
            stage = self.current_stage
        if stage is None:
            self.state = "completed"
            return self.snapshot()
        return self.prepare(stop_stage=stage)

    def advance(self, stage: str | None = None, *, publication: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if self.state not in {"ready", "entry_pending", "stage_failed"}:
            raise ActionRequired(self.state, {"stage": self.current_stage})
        current = self.current_stage
        if current is None:
            self.state = "completed"
            return self.snapshot()
        if stage is not None and stage != current:
            raise ValueError(f"Cursor is at {current}, cannot advance {stage}")
        self.state = "running"
        if publication is not None:
            self.ledger.publish(current, publication.get("outputs", publication))
        self.history.append({"stage": current, "attempt": self.attempt,
                             "publication": dict(publication) if publication else None})
        self.index += 1
        self.state = "completed" if self.current_stage is None or (self.stop_stage and current == self.stop_stage) else "entry_pending"
        return self.snapshot()

    def retry(self, reason: str | None = None) -> dict[str, Any]:
        if self.state == "running":
            raise ActionRequired("reconcile", {"stage": self.current_stage})
        self.attempt += 1
        self.state = "entry_pending"
        if reason:
            self.history.append({"stage": self.current_stage, "attempt": self.attempt, "retry_reason": reason})
        return self.snapshot()

    def reconcile(self, payload: Mapping[str, Any] | None = None, *, resolved: bool = False) -> dict[str, Any]:
        if payload:
            self.history.append({"stage": self.current_stage, "reconcile": dict(payload)})
        if resolved:
            self.state = "entry_pending" if self.current_stage else "completed"
        else:
            self.state = "reconcile_required"
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        return {"stages": list(self.stages), "index": self.index, "attempt": self.attempt,
                "stage": self.current_stage, "state": self.state, "start_stage": self.start_stage,
                "stop_stage": self.stop_stage, "ledger": self.ledger.snapshot(),
                "history": [dict(item) for item in self.history]}
STAGE_ORDER = ("schematic", "pre_sim", "layout", "drc", "lvs", "pex", "post_sim")
MATCHING_ROLE = "design_matching_contract"
PV_STAGES = {"drc", "lvs", "pex"}
PV_COUNTS = {"drc": "drc_violations", "lvs": "lvs_erc_errors", "pex": "pex_errors"}
PLAN_KEYS = {"stages", "interaction", "stage_inputs", "external_artifacts", "start_stage", "stop_stage"}
COMMON_OPTIONS = {"arguments", "artifacts", "specs", "spec_optional", "reuse_existing_tb", "tb_cell",
                  "owner_id", "project_id", "circuit_id", "pdk_id"}
# v1.5 verification and AMS options are additive.  They are deliberately
# advisory, so a missing local simulator or receipt is reported in the stage
# result without changing the native stage's dispatch contract.
V15_STAGE_OPTIONS = {"pvt", "pvt_matrix", "monte_carlo", "mc", "dc_op", "dcop",
                     "ams", "ams_modeling", "design_review", "export_design_review"}
STAGE_OPTIONS = {"pre_sim": {"expected_points", "operating_regions", *V15_STAGE_OPTIONS},
                 "layout": {"requires_visual_selection", "completion_target"},
                 "drc": {"waive_drc", "allow_drc_waiver"},
                 "pex": {"waive_drc", "allow_drc_waiver"},
                 "post_sim": {"delta_specs", *V15_STAGE_OPTIONS}}
INTENT_TOOLS = {"schematic_intent": "virtuoso_schematic_draw", "layout_intent": "virtuoso_vxl"}
SPECTRE_INPUT_LIMIT = 1_000_000
MAESTRO_CONFIG_LIMIT = 4 * 1024 * 1024
_NATIVE_MAESTRO_HEADER = re.compile(
    rb'<\?xml version="1\.0" encoding="UTF-8"\?><!-- Maestro version IC26\.1-[A-Za-z0-9.]+ -->\r?\n'
    rb'\xca\xde\x0a\xde\x00\x01'
)
DSPF_INCLUDE = re.compile(r'^[ \t]*dspf_include[ \t]+"([A-Za-z0-9_./-]+\.dspf)"[ \t]+port_order=sch[ \t]*\r?$', re.M)
GATES_NOT_EVALUATED = {"gate1_functional": {"status": "not_evaluated"}, "gate2_spec": {"status": "not_evaluated"}}
CELLVIEW_KEYS = ("lib", "cell", "view")
OA_FILES = {"schematic_rev": "sch.oa", "tb_snapshot": "sch.oa",
            "layout_rev": "layout.oa", "maestro_setup": "maestro.sdb"}
SHA256 = re.compile(r"[0-9a-f]{64}")
_POINT_KEY_FIELDS = {"test", "corner", "analysis", "conditions_sha256", "coordinates"}


class StageCard(TypedDict):
    card_id: str
    stage: str
    attempt: int
    input_sha256: str
    planned_tools: list[dict]
    write_targets: list[str]
    gate1_criteria: list[str]
    gate2_criteria: list[str]
    ask_user_question_payload: dict


def _inline_ref(value):
    return {"value": value, "sha256": digest(value)}


def _file_ref(path):
    with path.open("rb") as stream:
        return {"path": str(path), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def _artifact_path(root, name):
    path = (root / name).resolve()
    if not any(path.is_relative_to(root / scope) for scope in ("runs", "designs")):
        raise ValueError("artifact path must be inside runs/ or designs/")
    if not path.is_file():
        raise ValueError("artifact file does not exist")
    return path


def _verify_ref(root, ref):
    if not isinstance(ref, dict) or len(ref.keys() & {"path", "cellview", "value"}) != 1:
        raise ValueError("provide one file, cellview revision, or inline reference")
    if "path" in ref:
        path = _artifact_path(root, ref["path"])
        actual = _file_ref(path)
    elif "cellview" in ref:
        cv = ref["cellview"]
        if (not isinstance(cv, dict) or set(cv) != {*CELLVIEW_KEYS, "revision"}
                or any(not isinstance(v, str) or not v.strip() for v in cv.values())
                or not SHA256.fullmatch(cv["revision"])):
            raise ValueError("cellview identity requires lib, cell, view, and a saved OA file SHA-256 as revision")
        actual = {"cellview": cv, "sha256": digest(cv)}
    else:
        actual = _inline_ref(ref["value"])
    if ("cellview" not in ref or "sha256" in ref) and ref.get("sha256") != actual["sha256"]:
        raise ValueError("artifact SHA-256 mismatch")
    return actual


def entry_check(stage, stage_inputs, upstream_manifest, *, data_dir, verify_job=None):
    """Resolve required roles against passed publications or explicit frozen references."""
    requirements = list(stage["required_artifacts"])
    if stage_inputs.get("delta_specs"):
        requirements.append("pre_baseline")
    external = stage_inputs.get("artifacts", {})
    resolved, missing, invalid = {}, [], {}
    checked_jobs = set()
    for required in requirements:
        roles = [required] if isinstance(required, str) else required
        name = next((role for role in roles if role in upstream_manifest), None)
        name = name or next((role for role in roles if role in external), None)
        if name is None:
            missing.append(" or ".join(roles))
            continue
        publication = upstream_manifest.get(name)
        try:
            ref = _verify_ref(data_dir, publication["ref"] if publication else external[name])
            if publication and name in external and _verify_ref(data_dir, external[name])["sha256"] != ref["sha256"]:
                raise ValueError("explicit artifact differs from the upstream publication")
            if publication and verify_job and publication["job_id"] not in checked_jobs:
                verify_job(publication["job_id"])
                checked_jobs.add(publication["job_id"])
            resolved[name] = ref
        except (OSError, TypeError, ValueError, KeyError) as exc:
            invalid[name] = str(exc)
    return resolved, missing, invalid


def _bind_arguments(arguments, values):
    for name, value in values.items():
        if name in arguments and arguments[name] != value:
            raise ValueError(f"arguments.{name} conflicts with the verified artifact or stage action")
        arguments[name] = value


def _stage_options(state, stage):
    return state.get("stage_options", {}).get(stage, state["plan"]["options"].get(stage, {}))


def _merge_options(original, supplied):
    merged = dict(original)
    for key, value in supplied.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            value = _merge_options(merged[key], value)
        merged[key] = value
    return merged


def _cellview(refs, role):
    if "cellview" not in refs[role]:
        raise ValueError(f"{role} requires a saved cellview revision")
    return refs[role]["cellview"]


def _lcv(cv):
    return {key: cv[key] for key in CELLVIEW_KEYS}


def _layout_input_validation_detail(job):
    """Explain a retryable VXL input mismatch without hiding native evidence."""
    if job.get("tool") != "virtuoso_vxl":
        return None
    observation = job.get("observation") or {}
    data = observation.get("data") or {}
    errors = [str(error) for error in observation.get("errors", [])]
    errors.extend(str(error) for error in data.get("errors", []))
    if data.get("exception_type") != "ValueError" or not any(
            "Mirror ratios disagree with the saved effective widths" in error for error in errors):
        return None
    arguments = job.get("arguments") or {}
    devices = {device.get("name"): device for device in arguments.get("devices", [])
               if isinstance(device, dict) and isinstance(device.get("name"), str)}
    groups = arguments.get("placement_groups", [])
    for group in groups:
        if not isinstance(group, dict) or group.get("kind") != "current_mirror":
            continue
        members = group.get("members", [])
        if not isinstance(members, list) or not members or not all(name in devices for name in members):
            continue
        try:
            widths = [_effective_width(devices[name].get("params", {})) for name in members]
            expected = _integer_ratios(widths) if all(widths) else None
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            expected = None
        if expected is not None:
            return ("Layout input validation failed before native layout write. "
                    f"Current-mirror group {group.get('id', '<unnamed>')} needs ratios {expected} "
                    f"for saved effective widths, but received {group.get('ratios')!r}. "
                    "Correct the placement_groups ratios and retry the layout stage.")
    return ("Layout input validation failed before native layout write. "
            "Correct current-mirror placement_groups ratios to match saved effective widths "
            "(w × fingers × simM), then retry the layout stage.")


def _open_cellview(names):
    lib, cell, view = names
    return (f"car(setof(c dbGetOpenCellViews() c~>libName=={lib} && "
            f"c~>cellName=={cell} && c~>viewName=={view}))")


def _maestro_setup_fingerprint(sdb, active_state):
    """Hash the two configuration files, retaining XML compatibility."""
    files = {"maestro.sdb": sdb, "active.state": active_state}
    if all(isinstance(raw, bytes) and _NATIVE_MAESTRO_HEADER.match(raw) for raw in files.values()):
        return digest({"format": "IC26.1 native", "files": {
            name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()
        }})
    try:
        active = ElementTree.fromstring(sdb).findall("active")
        if not active or not ElementTree.fromstring(active_state).findall("Test"):
            raise ValueError("Missing active Maestro setup or per-test configuration")
        return digest({
            "setup": [ElementTree.canonicalize(ElementTree.tostring(section), strip_text=True) for section in active],
            "tests": ElementTree.canonicalize(active_state, strip_text=True),
        })
    except ElementTree.ParseError as exc:
        raise ValueError("Cannot parse the saved Maestro setup or active.state") from exc


def _native_evidence_worker(request, directory, *, client=None, endpoint=None, timeout=40):
    """Read the saved OA bytes and Maestro test sources from the selected bridge."""
    from .. import virtuoso_adapter as va
    from ..virtuoso_vxl_pv import _run_remote, _ssh_runner

    deadline = time.monotonic() + timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Native stage evidence read timed out")
        return seconds

    owned_client = client is None
    if owned_client:
        binding = {"instance": request["instance"]} if request.get("instance") else {}
        client, endpoint = va._existing_client(request["profile"], min(12, remaining()), **binding)
    local = endpoint["mode"] == "local" or (endpoint["mode"] == "headless" and client._tunnel.ssh_runner is None)

    def configuration_bytes(path):
        limit = MAESTRO_CONFIG_LIMIT + 1
        if local:
            with Path(path).open("rb") as stream:
                raw = stream.read(limit)
        else:
            pipe = shlex.join(["/usr/bin/head", "-c", str(limit), "--", path]) + " | /usr/bin/base64 -w0"
            command = shlex.join(["/bin/bash", "-o", "pipefail", "-c", pipe])
            rc, stdout, _ = _run_remote(_ssh_runner(client), command, remaining())
            if rc != 0:
                raise ValueError(f"Cannot read saved Maestro {Path(path).name}")
            raw = base64.b64decode(stdout.strip(), validate=True)
        if not raw or len(raw) >= limit:
            raise ValueError(f"Saved Maestro {Path(path).name} is empty or exceeds the evidence read limit")
        return raw

    try:
        revisions = {}
        native_maestro = False
        for role, cellview in request["targets"].items():
            cell = va._cell(cellview)
            names = [va._quote(cell[key]) for key in CELLVIEW_KEYS]
            files = " ".join(names + [va._quote(OA_FILES[role])])
            record = va._skill_record(client,
                f"let((f c) f=ddGetObj({files}) c={_open_cellview(names)} "
                "list(when(f f~>readPath) when(c c~>modifiedButNotSaved)))",
                remaining, directory, role)
            path, dirty = record
            if dirty or not isinstance(path, str) or not path.startswith("/") or "\n" in path or "\r" in path:
                raise ValueError(f"{role} is missing or has unsaved edits")
            if role == "maestro_setup":
                saved = configuration_bytes(path)
                active = configuration_bytes(str(Path(path).with_name("active.state")))
                sha256 = _maestro_setup_fingerprint(saved, active)
                native_maestro = bool(_NATIVE_MAESTRO_HEADER.match(saved))
            elif local:
                sha256 = _file_ref(Path(path))["sha256"]
            else:
                rc, stdout, _ = _run_remote(_ssh_runner(client), shlex.join(["/usr/bin/sha256sum", "--", path]), remaining())
                sha256 = stdout.split(maxsplit=1)[0] if stdout.strip() else ""
                if rc != 0 or not SHA256.fullmatch(sha256):
                    raise ValueError(f"Cannot read saved native bytes for {role}")
            revisions[role] = {"sha256": sha256, "path": path}
            if role == "maestro_setup":
                revisions[role]["files"] = {
                    "maestro.sdb": hashlib.sha256(saved).hexdigest(),
                    "active.state": hashlib.sha256(active).hexdigest(),
                }
                if native_maestro:
                    revisions[role]["format"] = "ic26.1-binary"

        binding = None
        if request.get("maestro"):
            tb = va._cell(request["maestro"]["tb"])
            dut = va._cell(request["maestro"]["dut"])
            names = [va._quote(tb[key]) for key in CELLVIEW_KEYS]
            session = find_session_skill(tb["lib"], tb["cell"], open_new=False)
            match = (f'setof(i cv~>instances i~>libName=={va._quote(dut["lib"])} && '
                     f'i~>cellName=={va._quote(dut["cell"])})' if tb != dut else "t")
            # maeGetEnabledAnalysis hydrates the IC26.1 setup and marks it dirty.
            # ASI reads the active test without changing its saved configuration.
            test_options = (' mapcar(lambda((a) asiGetAnalysisName(a)) asiGetEnabledAnalysisList(test)) '
                            'asiGetEnvOptionVal(test "modelFiles")' if native_maestro else
                            ' mapcar(lambda((a) list(a maeGetAnalysis(name a ?session s))) '
                            'maeGetEnabledAnalysis(name ?session s)) '
                            'maeGetEnvOption(name ?option "modelFiles" ?session s)')
            setup_identity = ('' if not native_maestro else
                              ' when(s list(maeGetSetup(?typeName "corners" ?enabled t ?session s) '
                              'maeGetSetup(?typeName "variables" ?session s) '
                              'maeGetSetup(?typeName "parameters" ?session s)))')
            record = va._skill_record(client,
                f"let((s cv opened matched tests) s={session} cv={_open_cellview(names)} "
                f'unless(cv cv=dbOpenCellViewByType({" ".join(names)} nil "r") opened=cv) '
                f"matched=when(cv if({match} then t else nil)) when(opened dbClose(cv)) "
                'when(s tests=mapcar(lambda((name) let((test) test=maeGetTestSession(name ?session s) '
                'list(name asiGetDesignLibName(test) asiGetDesignCellName(test) asiGetDesignViewName(test)'
                + test_options + '))) '
                'maeGetSetup(?typeName "tests" ?enabled t ?session s))) '
                'list(s matched tests when(s maeIsSetupModified(?session s))' + setup_identity + '))',
                remaining, directory, "maestro-binding")
            session_name, dut_present, tests, dirty, *global_setup = record
            tests = sorted(tests or [], key=lambda row: row[0])
            binding = {"session": session_name, "dut_present": dut_present, "dirty": bool(dirty),
                       "tests": [row[:4] for row in tests],
                       "live_configuration_sha256": digest([global_setup, [row[4:] for row in tests]])}
        return {"revisions": revisions, "maestro": binding}
    finally:
        if owned_client:
            client.close()


def _maestro_binding_valid(binding, testbench):
    tests = binding.get("tests") if binding else None
    identity = [testbench[key] for key in CELLVIEW_KEYS]
    return bool(binding and binding.get("session") and not binding.get("dirty") and binding.get("dut_present") is True and tests
                and all(len(test) == 4 and test[1:] == identity for test in tests))


def _read_snapshot(refs, role):
    if "path" not in refs[role]:
        raise ValueError(f"{role} requires a content-addressed file")
    with Path(refs[role]["path"]).open("rb") as stream:
        raw = stream.read(SPECTRE_INPUT_LIMIT + 1)
    if not raw or len(raw) > SPECTRE_INPUT_LIMIT:
        raise ValueError(f"{role} must contain 1 to {SPECTRE_INPUT_LIMIT} bytes for standalone Spectre")
    if hashlib.sha256(raw).hexdigest() != refs[role]["sha256"]:
        raise ValueError(f"{role} changed during entry check")
    return raw.decode()


def _json_artifact(refs, role):
    ref = refs[role]
    value = ref["value"] if "value" in ref else json.loads(_read_snapshot(refs, role))
    if not isinstance(value, dict):
        raise ValueError(f"{role} must contain a JSON object")
    return value


def _dspf_snapshot(refs):
    dspf = _read_snapshot(refs, "pex_manifest")
    definitions = re.findall(r"(?im)^[ \t]*\.subckt[ \t]+(\S+)[ \t]+([^\r\n]+)", dspf)
    if not re.search(r"(?im)^\*\|DSPF\b", dspf) or len(definitions) != 1:
        raise ValueError("pex_manifest must reference a DSPF file with one DUT subcircuit")
    cell, pins = definitions[0]
    return dspf, cell, pins.split()


def _post_inputs(refs, parameters):
    netlist = _render_netlist(_read_snapshot(refs, "tb_snapshot"), parameters)
    if len(netlist.encode()) > SPECTRE_INPUT_LIMIT:
        raise ValueError("Rendered Post-Sim testbench exceeds the standalone Spectre input limit")
    dspf, cell, ports = _dspf_snapshot(refs)
    includes = DSPF_INCLUDE.findall(netlist)
    if (len(includes) != 1 or len(re.findall(r"(?im)^[ \t]*dspf_include\b", netlist)) != 1
            or ".." in Path(includes[0]).parts or Path(includes[0]).is_absolute()):
        raise ValueError("tb_snapshot must contain one relative dspf_include directive with port_order=sch")
    target = re.escape(cell)
    definitions = re.findall(rf"(?m)^[ \t]*subckt[ \t]+{target}[ \t]+([^\r\n]+)", netlist)
    instances = re.findall(rf"(?m)^[ \t]*\S+[ \t]+\(([^)\n]+)\)[ \t]+{target}(?=[ \t\r\n]|$)", netlist)
    if (len(definitions) != 1 or len(instances) != 1 or len(set(ports)) != len(ports)
            or sorted(definitions[0].strip().strip("()").split()) != sorted(ports)
            or len(instances[0].split()) != len(ports)):
        raise ValueError("tb_snapshot requires one matching DUT definition and instance with the DSPF port set")
    return netlist, {_relative(includes[0]): dspf}


def _source_identities(refs):
    return {role: refs[role]["sha256"] for role in ("gds", "layout_rev", "cdl", "schematic_rev") if role in refs}


_VXL_GEN_ONLY_ARGS = frozenset({"channel_spacing_um"})
_VXL_ROUTE_ONLY_ARGS = frozenset({"nets"})


def _filter_vxl_action_args(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Strip VXL action-specific options that are invalid for the selected action."""
    filtered = dict(arguments)
    action = filtered.get("action")
    if action != "gen_from_source":
        for key in _VXL_GEN_ONLY_ARGS:
            filtered.pop(key, None)
    if action != "route":
        for key in _VXL_ROUTE_ONLY_ARGS:
            filtered.pop(key, None)
    return filtered


def _is_confirmed_cancelled(state: Mapping[str, Any]) -> bool:
    """Return True only when a checkpoint is in terminal cancelled state with confirmed termination."""
    control = state.get("control") if isinstance(state, Mapping) else None
    if not isinstance(control, Mapping):
        return False
    if control.get("status") != "cancelled" or control.get("active_job_id") is not None:
        return False
    record = state.get("record")
    if isinstance(record, Mapping):
        if record.get("pending"):
            return False
        recovery = record.get("recovery")
        if isinstance(recovery, Mapping):
            phase = recovery.get("phase")
            if phase not in {"not_dispatched", "terminated"}:
                return False
            if phase == "terminated" and recovery.get("termination_verified") is not True:
                return False
    return True


def _tool_calls(stage, options, refs):
    stage_id = stage["id"]
    tool = stage["planned_tools"][0]
    arguments = dict(options.get("arguments", {}))
    if stage_id in {"schematic", "layout"}:
        role = f"{stage_id}_intent"
        intent = refs[role].get("value")
        if not isinstance(intent, dict):
            raise ValueError(f"{role} must contain an inline object of tool arguments")
        _bind_arguments(arguments, intent)
        if arguments != intent:
            raise ValueError(f"{role} must cover every tool argument")
    if stage_id == "layout":
        cv = _cellview(refs, "schematic_rev")
        _bind_arguments(arguments, {"lib": cv["lib"], "cell": cv["cell"], "sch_view": cv["view"]})
        arguments.setdefault("action", "check_binding")
        if tool == "virtuoso_vxl":
            arguments = _filter_vxl_action_args(arguments)
        if arguments["action"] not in {"check_binding", "gen_from_source", "promote_pulsic", "route"}:
            raise ValueError("Layout requires check_binding, gen_from_source, promote_pulsic, or route")
        if arguments["action"] != "check_binding":
            readback = {k: arguments[k] for k in ("lib", "cell", "sch_view", "layout_view", "profile", "timeout_seconds")
                        if k in arguments}
            return [(tool, arguments), (tool, {**readback, "action": "check_binding"})]
    elif stage_id == "pre_sim":
        dut = _cellview(refs, "schematic_rev")
        tb = _cellview(refs, "tb_snapshot")
        if tb["view"] != "schematic" or dut["view"] != "schematic":
            raise ValueError("Pre-Sim requires schematic views for the testbench and DUT")
        requested_tb = options.get("tb_cell")
        if options.get("reuse_existing_tb"):
            if not isinstance(requested_tb, str) or not requested_tb.strip():
                requested_tb = tb["cell"]
            if requested_tb != tb["cell"]:
                raise ValueError("tb_cell must match the verified existing testbench cell")
        _bind_arguments(arguments, {"action": "run", "lib": tb["lib"], "cell": requested_tb or tb["cell"]})
        validate_maestro(arguments)
    elif stage_id in PV_STAGES:
        _bind_arguments(arguments, {"action": stage_id})
        for file_role, cv_role, field, view in (
            ("gds", "layout_rev", "gds_path", "view"),
            ("cdl", "schematic_rev", "cdl_path", "sch_view"),
        ):
            if file_role in refs:
                if "path" not in refs[file_role]:
                    raise ValueError(f"{file_role} requires a content-addressed file")
                _bind_arguments(arguments, {field: refs[file_role]["path"]})
            elif cv_role in refs:
                cv = _cellview(refs, cv_role)
                _bind_arguments(arguments, {"lib": cv["lib"], "cell": cv["cell"], view: cv["view"]})
            if field in arguments and file_role not in refs:
                raise ValueError(f"arguments.{field} requires a verified {file_role} artifact")
        if stage_id == "pex":
            lvs_receipt = _json_artifact(refs, "lvs_receipt")
            if lvs_receipt.get("verification_status") != "passed":
                raise ValueError("lvs_mismatch_blocks_pex")
            if lvs_receipt != {"sources": _source_identities(refs), "verification_status": "passed"}:
                raise ValueError("pv_revision_drift: lvs_receipt must match the current GDS/layout and CDL/schematic identities")
            if "drc_receipt" in refs:
                drc_receipt = _json_artifact(refs, "drc_receipt")
                if _drc_receipt_has_residual_violations(drc_receipt):
                    if not (options.get("waive_drc") is True or options.get("allow_drc_waiver") is True):
                        raise ValueError(
                            "drc_residual_violations_warning: DRC has residual violations while LVS is CORRECT; "
                            "pass waive_drc=True or allow_drc_waiver=True to consciously waive DRC risk for PEX"
                        )
    elif stage_id == "post_sim":
        parameters = arguments.pop("parameters", {})
        if not isinstance(parameters, dict):
            raise ValueError("Post-Sim parameters must be an object")
        netlist, extracted_include = _post_inputs(refs, parameters)
        include_files = {}
        supplied = arguments.pop("include_files", {})
        if not isinstance(supplied, dict):
            raise ValueError("Post-Sim include_files must be an object")
        for path, text in supplied.items():
            _bind_arguments(include_files, {_relative(path): text})
        _bind_arguments(include_files, extracted_include)
        _bind_arguments(arguments, {"netlist": netlist, "include_files": include_files})
        if not arguments.get("measurements"):
            raise ValueError("Post-Sim requires explicit waveform measurements")
        if options.get("delta_specs"):
            _json_artifact(refs, "pre_baseline")
    return [(tool, arguments)]


def _v15_option(options, *names):
    """Return the first configured v1.5 option, preserving falsey booleans."""
    for name in names:
        if name in options:
            value = options[name]
            return {} if value is True else value
    return None


def _architecture_gate(options, data, settings):
    """Optionally pause pre-schematic planning until a topology is selected."""
    candidates = options.get("candidate_topologies")
    required = options.get("require_architecture_choice", False)
    if isinstance(options.get("architecture_choice"), Mapping):
        choice = options["architecture_choice"]
        candidates = choice.get("candidate_topologies", candidates)
        required = choice.get("required", required)
    if not required and not (isinstance(candidates, list) and len(candidates) > 1):
        return None
    if not isinstance(candidates, list) or len(candidates) < 2 or not all(isinstance(item, str) and item for item in candidates):
        raise ValueError("candidate_topologies must contain at least two topology IDs")
    if settings is None:
        return {"status": "unknown", "reason": "Architecture choice requires a persistent settings data directory"}
    candidates = list(dict.fromkeys(candidates))
    goal = str(options.get("architecture_goal", "Select the analog topology before schematic planning"))
    state = EngineeringStateCard(settings.data_dir).context_snapshot()
    context = {"candidate_topologies": candidates, "goal": goal, "engineering_state": state,
               "engineering_state_sha256": sha256_json(state)}
    store = ActionRequiredStore(settings.data_dir)
    choice = options.get("architecture_choice") if isinstance(options.get("architecture_choice"), Mapping) else {}
    prompt_id, decision = choice.get("prompt_id"), choice.get("decision")
    if prompt_id or decision:
        if not isinstance(prompt_id, str) or not isinstance(decision, str):
            raise ValueError("architecture_choice.prompt_id and decision are required together")
        resolved = store.resolve_action_prompt(prompt_id, decision, live_snapshot_fn=lambda _prompt=None: context)
        if resolved.get("status") != "resolved":
            return resolved
        return {**resolved, "selected_topology": decision, "goal": goal}
    options_list = [
        {"id": item, "label": item, "summary": f"Candidate analog topology {item}",
         "tradeoffs": {"gain": "review", "ugbw": "review", "swing_headroom": "review", "power": "review", "complexity": "review"}}
        for item in candidates
    ]
    prompt = store.create_action_prompt(kind="architecture_choice", title="Choose the analog architecture", summary=goal,
                                         options=options_list, context_snapshot=context,
                                         resume_tool="eda_architecture_select",
                                         resume_args_template={"candidate_topologies": candidates, "goal": goal})
    from ..mcp_server import presentation_contract
    prompt["action_required"].update(presentation_contract(choice.get("harness")))
    return prompt


def run_v15_stage_checks(options, data, *, settings=None, output_dir=None):
    """Run configured offline verification add-ons for a pipeline stage.

    Each check is isolated.  Native pipeline execution remains authoritative,
    while optional v1.5 receipts are attached as bounded, serialisable data.
    """
    from .. import ams_modeling, design_review, verification_matrix

    options = dict(options or {})
    data = dict(data or {})
    result = {"status": "not_evaluated", "pvt": None, "monte_carlo": None,
              "dc_op": None, "ams": None, "design_review": None, "errors": []}

    architecture = _architecture_gate(options, data, settings)
    if architecture is not None:
        result["architecture_selection"] = architecture
        if architecture.get("status") == "action_required":
            result["status"] = "action_required"
            return result

    pvt_config = _v15_option(options, "pvt_matrix", "pvt")
    if pvt_config is not None:
        try:
            config = dict(pvt_config or {}) if isinstance(pvt_config, Mapping) else {}
            supplied = config.pop("results", data.get("pvt_results"))
            specs = config.pop("specs", data.get("pvt_specs"))
            planner = verification_matrix.PVTMatrixPlanner(**config)
            if supplied is not None:
                planner.record_results(supplied)
            summary = planner.aggregate(specs)
            result["pvt"] = {"matrix": [corner.to_dict() for corner in planner.plan()], "summary": summary}
        except (TypeError, ValueError, OSError) as exc:
            result["errors"].append({"check": "pvt", "error": str(exc)})

    mc_config = _v15_option(options, "monte_carlo", "mc")
    if mc_config is not None:
        try:
            config = dict(mc_config or {}) if isinstance(mc_config, Mapping) else {}
            samples = config.pop("samples", data.get("mc_samples", data.get("samples")))
            if samples is None:
                raise ValueError("Monte Carlo samples are required")
            limits = {key: config.pop(key) for key in tuple(config) if key in {"min_samples", "max_samples"}}
            result["monte_carlo"] = verification_matrix.MonteCarloAnalyzer(**limits).analyze(samples, **config)
        except (TypeError, ValueError, OSError) as exc:
            result["errors"].append({"check": "monte_carlo", "error": str(exc)})

    dc_config = _v15_option(options, "dc_op", "dcop")
    if dc_config is not None:
        try:
            config = dict(dc_config or {}) if isinstance(dc_config, Mapping) else {}
            devices = config.pop("devices", data.get("devices", data.get("oppoints")))
            if devices is None:
                raise ValueError("DC operating-point devices are required")
            result["dc_op"] = verification_matrix.check_dc_op(devices, **config)
        except (TypeError, ValueError, OSError) as exc:
            result["errors"].append({"check": "dc_op", "error": str(exc)})

    ams_config = _v15_option(options, "ams_modeling", "ams")
    if ams_config is not None:
        try:
            config = dict(ams_config or {}) if isinstance(ams_config, Mapping) else {}
            contract = config.pop("contract", data.get("contract"))
            views = config.pop("views", data.get("views"))
            if contract is None:
                raise ValueError("AMS contract is required")
            binding = ams_modeling.bind_views(contract, views, preferred_view=config.pop("preferred_view", None))
            smoke = None
            if config.pop("smoke", False):
                smoke = ams_modeling.run_closed_loop(**config)
            result["ams"] = {"binding": binding, "smoke": smoke}
        except (TypeError, ValueError, OSError) as exc:
            result["errors"].append({"check": "ams", "error": str(exc)})

    export = options.get("export_design_review")
    if export is True or isinstance(export, Mapping) or isinstance(options.get("design_review"), Mapping):
        try:
            config = dict(options.get("design_review") or {})
            if isinstance(export, Mapping):
                config.update(export)
            config["enabled"] = True
            if output_dir is not None:
                config.setdefault("output_dir", str(Path(output_dir) / "design_review"))
            review_payload = dict(data)
            if result.get("pvt"):
                review_payload["pvt_summary"] = result["pvt"]["summary"]
            if result.get("monte_carlo"):
                review_payload["monte_carlo"] = result["monte_carlo"]
            if result.get("dc_op"):
                review_payload["dc_op"] = result["dc_op"]
            result["design_review"] = design_review.export_design_review(config, data=review_payload)
        except (TypeError, ValueError, OSError) as exc:
            result["errors"].append({"check": "design_review", "error": str(exc)})

    checks = [result[key] for key in ("pvt", "monte_carlo", "dc_op", "ams") if result[key] is not None]
    statuses = []
    for check in checks:
        if isinstance(check, Mapping):
            statuses.append(check.get("status", check.get("verification_status", "not_evaluated")))
            if "summary" in check and isinstance(check["summary"], Mapping):
                statuses.append(check["summary"].get("status", "not_evaluated"))
            if "binding" in check:
                statuses.append("passed" if check["binding"].get("valid") else "failed")
    if result["errors"] or "failed" in statuses:
        result["status"] = "failed"
    elif "passed" in statuses and all(status in {"passed", "not_evaluated", "unavailable"} for status in statuses):
        result["status"] = "passed"
    elif "unavailable" in statuses:
        result["status"] = "unavailable"
    else:
        result["status"] = "not_evaluated"
    return result


def _numeric(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _metric(metrics, name):
    if name in metrics:
        return metrics[name]
    value = metrics
    for part in name.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _spec_gate(stage_id, options, refs, observation, report):
    metrics = dict(observation.get("metrics", {}))
    data = observation["data"]
    raw_bounds = options.get("specs", {})
    bounds = {name: spec for name, spec in raw_bounds.items()
              if spec is not None and (not isinstance(spec, Mapping) or any(value is not None for value in spec.values()))}
    spec_optional = options.get("spec_optional") is True
    failed, unevaluated, checks, checked = [], [], {}, 0
    if stage_id == "pre_sim":
        if spec_optional and not bounds:
            return {"status": "not_applicable", "scope": "Pre-Sim exploratory run has no hard bounds",
                    "checked_count": 0, "failed_specs": [], "unevaluated_specs": [],
                    "metrics": metrics, "spec_optional": True}
        summary = data.get("spec_summary", {})
        checked = summary.get("checked_count", 0)
        checked = checked if type(checked) is int and checked > 0 else 0
        failed.extend(summary.get("failed_specs", []))
        unevaluated.extend(summary.get("unevaluated_specs", []))
        if has_no_quantitative_specs(data):
            if not bounds or spec_optional:
                return {"status": "not_applicable", "scope": "Maestro run declares no quantitative specs",
                        "checked_count": 0, "failed_specs": [], "unevaluated_specs": []}
        elif (not checked or data.get("missing_measurements")
              or (summary.get("all_specs_passed") is not True and not failed and not unevaluated)):
            unevaluated.append("All configured Maestro specs need measured verdicts")
    elif stage_id == "post_sim":
        native_checks = data.get("checks", {})
        checked = len(native_checks)
        failed.extend(name for name, check in native_checks.items() if check.get("passed") is False)
        unevaluated.extend(name for name, check in native_checks.items()
                           if type(check.get("passed")) is not bool or not _numeric(check.get("value")))
        if spec_optional and not bounds:
            return {"status": "not_applicable", "scope": "Post-Sim exploratory run has no hard bounds",
                    "checked_count": 0, "failed_specs": [], "unevaluated_specs": [], "metrics": metrics,
                    "spec_optional": True}
        if set(native_checks) != set(options.get("arguments", {}).get("specs", {})) or not (checked or bounds):
            unevaluated.append("Post-Sim requires measured verdicts for its frozen specs")
        deltas = options.get("delta_specs", {})
        if deltas:
            baseline = _json_artifact(refs, "pre_baseline")
            for name, spec in deltas.items():
                pre_metric = spec.get("pre_metric", name) if isinstance(spec, dict) else name
                before = _metric(baseline, pre_metric) if isinstance(pre_metric, str) else None
                after = _metric(metrics, name)
                key = f"delta.{name}"
                metrics[key] = abs(after - before) if _numeric(before) and _numeric(after) else None
                bounds[key] = spec
    elif stage_id == "layout":
        metrics.update({name: len(data[name]) for name in ("lay_instances", "lay_pins", "lay_nets")
                        if isinstance(data.get(name), list)})
    elif stage_id in PV_STAGES:
        if stage_id == "pex" and not bounds:
            unevaluated.append("Parasitic bounds")
        name = PV_COUNTS[stage_id]
        count = {
            "drc": report.get("total_results"),
            "lvs": report.get("erc_errors"),
            "pex": len(report["errors"]) if isinstance(report.get("errors"), list) else None,
        }[stage_id]
        metrics[name] = count if type(count) is int and count >= 0 else None
        bounds[name] = {"min": 0, "max": 0}
        if stage_id == "drc" and report.get("rules_with_violations"):
            failed.append("drc_rules_with_violations")
    elif not bounds:
        return {"status": "not_applicable", "scope": "No quantitative bounds were supplied",
                "checked_count": 0, "failed_specs": [], "unevaluated_specs": [],
                "metrics": metrics, "spec_optional": spec_optional}

    for name, spec in bounds.items():
        value = _metric(metrics, name)
        if not _numeric(value):
            unevaluated.append(name)
            continue
        try:
            passed, result, _ = judge_metrics({name: value}, {name: spec})
        except (ValueError, TypeError, OverflowError):
            unevaluated.append(name)
            continue
        checks.update(result)
        checked += 1
        if not passed:
            failed.append(name)
    status = "failed" if failed and not spec_optional else "not_evaluated" if unevaluated or not checked else "passed"
    return {"status": status, "checked_count": checked, "failed_specs": failed,
            "unevaluated_specs": unevaluated, "checks": checks, "spec_optional": spec_optional,
            "metrics": metrics}


def _pre_sim_checks(data, options):
    points = data.get("points", [])
    completed = {(p.get("test"), p.get("corner")) for p in points if p.get("ok") is True}
    expected = {(p["test"], p["corner"]) for p in options.get("expected_points", [])}
    oppoints = data.get("oppoints", {})
    regions = options.get("operating_regions", [])
    return {
        "spectre_points_completed": data.get("all_points_ok") is True and bool(points)
        and all(p.get("ok") is True for p in points) and not data.get("missing_points") and expected <= completed,
        "operating_regions_match": all(oppoints.get(r["corner"], {}).get(r["device"], {}).get("region") == r["region"]
                                       for r in regions),
    }


def _has_numeric_result(value):
    if type(value) in (int, float):
        return math.isfinite(value)
    if isinstance(value, str):
        try:
            return math.isfinite(float(value.strip()))
        except (TypeError, ValueError):
            return False
    if isinstance(value, dict):
        return any(_has_numeric_result(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_numeric_result(item) for item in value)
    return False


def _simulation_result_evaluated(data, metrics=None):
    """Require a real engineering verdict and at least one checked scalar."""
    metrics = metrics if isinstance(metrics, dict) else {}
    scalar = _has_numeric_result(data.get("results")) or _has_numeric_result(metrics.get("outputs"))
    summary = data.get("spec_summary") if isinstance(data.get("spec_summary"), dict) else {}
    checked_count = summary.get("checked_count", metrics.get("specs_total"))
    return (data.get("engineering_result") == "passed" and scalar
            and type(checked_count) is int and checked_count > 0)


def _post_sim_result_evaluated(data):
    """Require measured extracted scalars and a non-empty post-sim verdict."""
    if not isinstance(data, dict):
        return False
    simulations = data.get("simulations", [])
    measured = [measurement for simulation in simulations
                if isinstance(simulation, dict) and simulation.get("representation") == "extracted"
                for measurement in (simulation.get("measurements") or {}).values()
                if isinstance(measurement, dict) and measurement.get("status") == "measured"
                and _has_numeric_result(measurement.get("value"))]
    summary = data.get("spec_summary") if isinstance(data.get("spec_summary"), dict) else {}
    checked_count = summary.get("checked_count", data.get("checked_count"))
    if checked_count is None and isinstance(data.get("gate2"), dict):
        checked_count = data["gate2"].get("evaluated")
    return (data.get("engineering_result") == "passed" and bool(measured)
            and type(checked_count) is int and checked_count > 0)


def _extracted_binding(observation, arguments, refs, job_dir):
    data = observation["data"]
    netlist = hashlib.sha256(arguments["netlist"].encode()).hexdigest()
    dspf = refs["pex_manifest"]["sha256"]
    if "extracted_binding" in data:
        binding = data["extracted_binding"]
        return (binding.get("netlist_sha256") == netlist and binding.get("dspf_sha256") == dspf
                and binding.get("schematic_fallback") is False)
    name, = map(_relative, DSPF_INCLUDE.findall(arguments["netlist"]))
    try:
        local = Path(data["local_dir"]).resolve()
        if not local.is_relative_to(job_dir.resolve()):
            return False
        request = json.loads((local / "request.json").read_text())
        source_hashes = request["source_hashes"]
        if source_hashes.get("tb.scs") != netlist or source_hashes.get(name) != dspf:
            return False
        loaded = False
        with (local / "evidence/run/spectre.log").open(errors="replace") as stream:
            for line in stream:
                if re.search(r"SFE-2957|schematic fallback|DSPF.*(?:ignored|disregarded)", line, re.I):
                    return False
                if re.search(r"""\bReading (?:DSPF )?file:[ \t]+['"]?(?:[^\s]*/)?"""
                             + re.escape(name) + r"""['"]?(?:\s|$)""", line, re.I):
                    loaded = True
        return loaded
    except (OSError, KeyError, ValueError, TypeError):
        return False


def _layout_acceptance(options, jobs, revision, *, published=()):
    candidates = [job["observation"]["data"] for job in reversed(jobs)]
    # An explicit routing call can produce the physical check. A subsequent
    # binding-only read may report that it did not perform any routing check.
    routing = next((job["observation"]["data"] for job in reversed(jobs)
                    if job["arguments"].get("action") == "route" and "route_summary" in job["observation"]["data"]),
                   next((data for data in candidates if "route_summary" in data), {}))
    route = routing.get("route_summary")
    route = route if isinstance(route, dict) else {}
    route_status = route.get("route_status")
    route_status = route_status[:80] if isinstance(route_status, str) and route_status else "not_run"
    unrouted = route.get("unrouted_nets")
    listed = isinstance(unrouted, list) and all(isinstance(net, str) for net in unrouted)
    zero_faults = all(type(route.get(key)) is int and route[key] == 0 for key in ("opens", "shorts"))
    verified = (route_status == "verified" and bool(revision) and route.get("layout_revision") == revision
                and route.get("binding_ok") is True and isinstance(route.get("routed_nets"), list)
                and unrouted == [] and zero_faults)
    target = options.get("completion_target", DEFAULT_LAYOUT_COMPLETION)
    reasons = []
    if target == "routed" and not verified:
        reasons.append("layout_route_unverified")
    if next((data["prototype_views"] for data in candidates if "prototype_views" in data), None) == []:
        reasons.append("layout_prototypes_missing")
    return {"completion_target": target, "route_status": route_status, "route_verified": verified,
            "unrouted_nets": [net[:120] for net in unrouted[:12]] if listed else None,
            "unrouted_net_count": len(unrouted) if listed else None,
            "pv_not_verified": [stage for stage in STAGE_ORDER if stage in PV_STAGES and stage not in published],
            **({"route_detail": routing["reason"][:300]} if isinstance(routing.get("reason"), str) else {}),
            "reason_codes": reasons}


def _exit_gates(stage_id, options, refs, calls, jobs, output_ok, job_dir, maestro_bound):
    job = jobs[-1]
    observation = job["observation"]
    data = observation["data"]
    execution_ok = all(child["status"] == "succeeded" and child["observation"]["execution_status"] == "succeeded"
                       for child in jobs)
    checks = {"execution_succeeded": execution_ok, "output_artifacts_verified": output_ok}
    report = {}
    if execution_ok:
        if stage_id == "schematic":
            symbol = data.get("symbol", {})
            pins = calls[0][1].get("pins", [])
            checks.update(schematic_saved=data.get("saved") is True,
                          schcheck_zero_errors=type(data.get("check_errors")) is int and data["check_errors"] == 0,
                          connectivity_matches=data.get("mismatches") == [],
                          requested_symbol_saved=("symbol" not in calls[0][1]
                                                  or (symbol.get("saved") is True and symbol.get("pins") == len(pins))))
        elif stage_id == "pre_sim":
            checks.update(_pre_sim_checks(data, options))
            checks["maestro_dut_bound"] = maestro_bound
            checks["engineering_result_evaluated"] = (
                True if options.get("spec_optional") is True else _simulation_result_evaluated(data, observation.get("metrics"))
                if "results" in data or "engineering_result" in data else True)
        elif stage_id == "layout":
            fields = ("missing_instances", "missing_pins", "missing_pin_labels", "missing_nets")
            checks.update(source_binding=data.get("binding_ok") is True and all(data.get(key) == [] for key in fields),
                          layout_saved=calls[0][1]["action"] not in {"gen_from_source", "promote_pulsic"}
                          or jobs[0]["observation"]["data"].get("saved") is True)
        elif stage_id in PV_STAGES:
            completed = data.get("stages", {}).get(stage_id, {})
            report = completed.get("report", {})
            checks["native_report_completed"] = completed.get("completed") is True and report.get("parsed") is True
            checks["input_paths_match"] = all(data.get(key) == calls[0][1][key] for key in ("gds_path", "cdl_path")
                                              if key in calls[0][1])
            if stage_id == "lvs":
                checks["layout_matches_source"] = report.get("status") == "CORRECT"
            if stage_id == "drc":
                rules = report.get("total_rules_checked")
                checks["rules_executed"] = type(rules) is int and rules > 0
        else:
            state = data.get("state", {})
            checks["spectre_completed"] = (isinstance(state, dict) and state.get("state") == "completed"
                                            and not state.get("collection_error"))
            checks["extracted_dut_bound"] = _extracted_binding(observation, calls[0][1], refs, job_dir)
            if stage_id == "post_sim":
                checks["numeric_results_evaluated"] = (
                    True if options.get("spec_optional") is True else _post_sim_result_evaluated(data)
                    if "simulations" in data or "engineering_result" in data else True)
    gate1 = {"status": "passed" if all(checks.values()) else "failed", "checks": checks}
    gate2 = (_spec_gate(stage_id, options, refs, observation, report) if execution_ok else
             {"status": "not_evaluated", "checked_count": 0, "failed_specs": [],
              "unevaluated_specs": ["Child execution did not complete"]})
    return {"gate1_functional": gate1, "gate2_spec": gate2}


def _drc_receipt_has_residual_violations(receipt: Mapping[str, Any] | None) -> bool:
    """Return True when a DRC receipt reports residual hard or unwaived violations."""
    if not isinstance(receipt, Mapping):
        return False
    verdict = str(receipt.get("verdict") or "").strip().lower()
    if verdict and verdict != "clean":
        return True
    if receipt.get("passed") is False or receipt.get("clean") is False:
        return True
    if receipt.get("verification_status") in {"failed", "mismatch", "not_clean"}:
        return True
    for key in ("hard_violation_count", "physical_results", "total_results"):
        val = receipt.get(key)
        if type(val) is int and val > 0:
            return True
    cls = receipt.get("drc_classification")
    if isinstance(cls, Mapping):
        if cls.get("passed") is False:
            return True
        for key in ("hard_violation_count", "physical_results"):
            val = cls.get(key)
            if type(val) is int and val > 0:
                return True
    return False


def _drc_receipt_violation_count(receipt: Mapping[str, Any] | None) -> int:
    if not isinstance(receipt, Mapping):
        return 0
    for key in ("hard_violation_count", "physical_results", "total_results", "raw_violation_count"):
        val = receipt.get(key)
        if type(val) is int and val > 0:
            return val
    cls = receipt.get("drc_classification")
    if isinstance(cls, Mapping):
        for key in ("hard_violation_count", "physical_results", "raw_violation_count"):
            val = cls.get(key)
            if type(val) is int and val > 0:
                return val
    return 1 if _drc_receipt_has_residual_violations(receipt) else 0


def _normalize_session_alias(args: Mapping[str, Any]) -> dict[str, Any]:
    """Accept stage_run_id as an alias for session_id on workflow_stage commands."""
    normalized = dict(args)
    if "stage_run_id" in normalized:
        alias = normalized.pop("stage_run_id")
        if "session_id" not in normalized:
            normalized["session_id"] = alias
        elif normalized["session_id"] != alias:
            raise ValueError("stage_run_id conflicts with session_id; pass session_id")
    return normalized


def _recommended_skill_for_failure(stage_id: str | None, *, reasons: list[str] | tuple[str, ...] = (),
                                   detail: str = "", gates: Mapping[str, Any] | None = None) -> str | None:
    """Map deterministic stage gate/integrity failures to the matching Analog Copilot skill signpost."""
    reason_set = {str(item) for item in (reasons or ())}
    detail_cf = str(detail or "").casefold()
    if ({"lvs_mismatch_blocks_pex", "lvs_failed", "lvs_mismatch"} & reason_set
            or any(token in detail_cf for token in ("lvs_mismatch_blocks_pex", "lvs_failed", "lvs_mismatch"))):
        return "calibre-lvs-debug"
    if ({"drc_violations_block_lvs", "drc_residual_violations_warning"} & reason_set
            or "drc_residual_violations_warning" in detail_cf):
        return "calibre-drc-triage"
    if stage_id == "drc":
        return "calibre-drc-triage"
    if stage_id == "lvs":
        return "calibre-lvs-debug"
    if stage_id == "pex":
        if "pv_revision_drift" in reason_set or "revision_drift" in detail_cf:
            return None
        if ("dspf" in detail_cf or "pex_manifest" in detail_cf or "subcircuit" in detail_cf
                or "gate1_failed" in reason_set or "gate2_failed" in reason_set
                or "stage_output_invalid" in reason_set or "required_outputs_missing" in reason_set):
            return "dspf-parasitic-integrity"
        return "dspf-parasitic-integrity"
    if stage_id == "post_sim":
        gate1 = (gates or {}).get("gate1_functional") or (gates or {}).get("gate1") or {}
        gate2 = (gates or {}).get("gate2_spec") or (gates or {}).get("gate2") or {}
        checks1 = gate1.get("checks") if isinstance(gate1, Mapping) else {}
        if ((isinstance(checks1, Mapping) and checks1.get("extracted_dut_bound") is False)
                or "dspf" in detail_cf or "sfe-2957" in detail_cf or "schematic fallback" in detail_cf):
            return "dspf-parasitic-integrity"
        if ("gate2_failed" in reason_set
                or (isinstance(gate2, Mapping) and gate2.get("status") == "failed")):
            return "postlayout-degradation-closure"
    return None


def _legacy_stage_block_skill(stage_id: str, detail: str) -> dict[str, Any]:
    skill = _recommended_skill_for_failure(stage_id, detail=detail)
    return {"recommended_skill": skill} if skill else {}


def _recovery_job(job):
    receipt = {"id": job["id"], "tool": job["tool"]}
    if job["tool"] == "virtuoso_maestro":
        arguments = job["arguments"]
        fields = ("action", "lib", "cell", "profile", "history", "marker")
        receipt["arguments"] = {key: arguments[key] for key in fields if key in arguments}
        source = (job["observation"] or {}).get("data", {})
        data = {key: source[key] for key in ("history", "marker") if key in source}
        bridge = source.get("bridge_result")
        metadata = bridge.get("metadata") if isinstance(bridge, dict) else None
        if isinstance(metadata, dict) and "request_handle" in metadata:
            data["bridge_result"] = {"metadata": {"request_handle": metadata["request_handle"]}}
        receipt["observation"] = {"data": data}
    return receipt


class _LegacyStageComposer:
    """One prepared or advanced stage per call, with a cursor per workflow run."""

    def __init__(self, settings, engine, scheduler=None):
        self.settings = settings
        self.engine = engine
        self.scheduler = scheduler_from_settings(settings, scheduler or getattr(engine, "circuit_scheduler", None))

    def _catalog(self):
        relative = Path("workflows/stages/analog.json")
        path = self.settings.root / relative
        if not path.is_file():
            path = Path(__file__).resolve().parents[2] / relative
        return json.loads(path.read_text())

    def catalog(self):
        catalog = self._catalog()
        # The M1 catalog hash is part of existing checkpoints.
        catalog.pop("stage_specs", None)
        catalog["v15_stage_options"] = {
            "verification": ["pvt", "pvt_matrix", "monte_carlo", "mc", "dc_op", "dcop"],
            "ams": ["ams", "ams_modeling"],
            "design_review": "export_design_review (default false)",
        }
        return catalog

    def _probe_oa(self, context, phase, targets, profile, maestro, *, instance=None):
        if not targets:
            return {"revisions": {}, "maestro": None}
        from ..managed_bootstrap import worker_environment
        from ..virtuoso_adapter import _gui_lock, _managed_profile, _managed_scope

        profile, config = _managed_profile(context, instance["profile"] if instance else profile)
        if config is not None and instance is None and phase in {"patch-approval", "auto-entry"} and maestro is None:
            revisions = {}
            for role, cellview in targets.items():
                job = self.engine.inline("virtuoso_query", {
                    "profile": profile, "query": "cell_summary", "expected_cell": cellview,
                }, context)
                observation = job["observation"] or {}
                found = observation.get("data", {}).get("query_result", {})
                path, revision = found.get("saved_oa_path"), found.get("revision_sha256")
                if (job["status"] != "succeeded" or found.get("cell") != cellview or found.get("saved_state") != "saved"
                        or not isinstance(path, str) or not path.startswith("/")
                        or not isinstance(revision, str) or not SHA256.fullmatch(revision)):
                    raise ValueError(f"Managed {role} readback did not verify the saved revision. See {job['id']}.")
                revisions[role] = {"sha256": revision, "path": path}
            return {"revisions": revisions, "maestro": None}
        lock = (_managed_scope(context, profile, config) / "lane.lock" if config is not None else
                self.settings.data_dir / "virtuoso.gui.lock")

        for cellview in targets.values():
            arguments = {"query": "cell_summary", "expected_cell": cellview}
            if profile is not None:
                arguments["profile"] = profile
            self.engine.validate("virtuoso_query", arguments, context.principal)
        python = (
            self.settings.resolved_bridge_python()
            if hasattr(self.settings, "resolved_bridge_python")
            else Path(getattr(self.settings, "bridge_python", None) or sys.executable)
        )
        bridge = (
            self.settings.resolved_bridge_src()
            if hasattr(self.settings, "resolved_bridge_src")
            else (Path(self.settings.bridge_src) if getattr(self.settings, "bridge_src", None) else None)
        )
        if bridge is None or not python.is_file() or not bridge.is_dir():
            raise ValueError("Configured Virtuoso bridge runtime cannot verify native OA revisions")
        cwd = getattr(self.settings, "managed_bridge_dir", None) or getattr(self.settings, "bridge_root", None) or bridge.parent
        directory = context.work_dir / f"stage-oa-{phase}"
        directory.mkdir(exist_ok=True)
        env = dict(worker_environment(self.settings),
                   PYTHONPATH=os.pathsep.join([str(Path(__file__).resolve().parents[2]), str(bridge)]),
                   PYTHONDONTWRITEBYTECODE="1")
        venv_dir = python.parent.parent
        if (venv_dir / "pyvenv.cfg").is_file():
            env["VIRTUAL_ENV"] = str(venv_dir)
        request = {"profile": profile, "targets": targets, "maestro": maestro, "instance": instance}
        with _gui_lock(lock, 12, context.cancelled):
            result = subprocess.run([str(python), "-m", "edastack.stages", "--native-evidence", str(directory)],
                                    input=json.dumps(request), text=True, capture_output=True, env=env, cwd=cwd, timeout=45)
        if result.returncode:
            errors = result.stderr.splitlines()
            raise ValueError("Native OA probe failed" + (f": {errors[-1][:250]}" if errors else ""))
        proof = json.loads(result.stdout)
        if maestro:
            tb = maestro["tb"]
            metadata = self.settings.data_dir / f"maestro_meta_{tb['lib']}__{tb['cell']}.json"
            proof["maestro"]["spec_metadata_sha256"] = _file_ref(metadata)["sha256"] if metadata.is_file() else None
        atomic_json(directory / "receipt.json", proof)
        return proof

    @staticmethod
    def _legacy_selection(selected):
        if (not isinstance(selected, list) or not selected
                or any(not isinstance(stage, str) or stage not in STAGE_ORDER for stage in selected)):
            raise ValueError("Select one or more known analog stage IDs")
        order = [STAGE_ORDER.index(stage) for stage in selected]
        if order != sorted(set(order)):
            raise ValueError("Stages must be unique and follow canonical analog stage order")
        return selected

    def _plan(self, inputs):
        requested_start = inputs.get("start_stage")
        requested_stop = inputs.get("stop_stage")
        selected = inputs.get("stages")
        if selected is None and requested_start is not None:
            requested_stop = requested_stop or requested_start
            selected = list(STAGE_ORDER[STAGE_ORDER.index(requested_start):STAGE_ORDER.index(requested_stop) + 1])
        stages = self._legacy_selection(selected)
        if requested_start is not None and requested_start != stages[0]:
            raise ValueError("start_stage must match the first selected stage")
        if requested_stop is not None and requested_stop != stages[-1]:
            raise ValueError("stop_stage must match the last selected stage")
        interaction = inputs.get("interaction", "interactive")
        if interaction not in ("interactive", "autopilot"):
            raise ValueError("interaction must be interactive or autopilot")
        stage_inputs = inputs.get("stage_inputs", {})
        external = inputs.get("external_artifacts", {})
        if not isinstance(stage_inputs, dict) or stage_inputs.keys() - set(stages) or not isinstance(external, dict):
            raise ValueError("stage_inputs must map selected stages and external_artifacts must be an object")
        for name, options in stage_inputs.items():
            if not isinstance(options, dict) or options.keys() - (COMMON_OPTIONS | STAGE_OPTIONS.get(name, set())):
                raise ValueError(f"Unknown or invalid stage_inputs for {name}")
            for key in ("arguments", "artifacts", "specs", "delta_specs"):
                if key in options and not isinstance(options[key], dict):
                    raise ValueError(f"{name}.{key} must be an object")
            for key in ("pvt", "pvt_matrix", "monte_carlo", "mc", "dc_op", "dcop",
                        "ams", "ams_modeling", "design_review"):
                if key in options and options[key] is not True and not isinstance(options[key], dict):
                    raise ValueError(f"{name}.{key} must be an object or true")
            if "export_design_review" in options and type(options["export_design_review"]) is not bool \
                    and not isinstance(options["export_design_review"], dict):
                raise ValueError(f"{name}.export_design_review must be boolean or an object")
            if name in PV_COUNTS and PV_COUNTS[name] in options.get("specs", {}):
                raise ValueError(f"{name}.specs reserves {PV_COUNTS[name]} for its mandatory zero-count check")
            if options.get("specs", {}).keys() & {f"delta.{metric}" for metric in options.get("delta_specs", {})}:
                raise ValueError(f"{name}: specs and delta_specs declare the same derived metric")
            for key, fields in (("expected_points", {"test", "corner"}), ("operating_regions", {"corner", "device", "region"})):
                if key in options and (not isinstance(options[key], list) or any(
                        not isinstance(item, dict) or set(item) != fields
                        or any(not isinstance(item[field], str) or not item[field] for field in fields - {"region"})
                        or ("region" in fields and not (_numeric(item["region"]) or isinstance(item["region"], str)))
                        for item in options[key])):
                    raise ValueError(f"{name}.{key} requires objects with {', '.join(sorted(fields))}")
            if "requires_visual_selection" in options and type(options["requires_visual_selection"]) is not bool:
                raise ValueError("layout.requires_visual_selection must be boolean")
            if "completion_target" in options:
                validate_contract("LayoutCompletionTarget", options["completion_target"])
        return {"stages": stages, "interaction": interaction, "stage_inputs": stage_inputs,
                "external_artifacts": external, "start_stage": stages[0], "stop_stage": stages[-1]}

    @staticmethod
    def _card(context, stage, attempt, input_sha256, calls, refs) -> StageCard:
        stage_id = stage["id"]
        card_id = digest({"run_id": context.run_id, "stage": stage_id, "attempt": attempt, "input_sha256": input_sha256})
        tools = [{"tool": tool, **({"action": args["action"]} if "action" in args else {}),
                  "arguments_sha256": digest(args)} for tool, args in calls]
        arguments = calls[0][1]
        targets = [f"runs/{context.run_id}/"]
        if stage_id in {"schematic", "layout", "pre_sim"}:
            view = {"schematic": "schematic", "layout": arguments.get("layout_view", "layout"), "pre_sim": "maestro"}[stage_id]
            if stage_id != "layout" or arguments["action"] != "check_binding":
                targets.append(f"{arguments['lib']}/{arguments['cell']}/{view}")
            if stage_id == "schematic" and "symbol" in arguments:
                targets.append(f"{arguments['lib']}/{arguments['cell']}/symbol")
            if stage_id == "pre_sim":
                targets.append(f"{arguments['lib']}/{arguments['cell']}/schematic")
                dut = _cellview(refs, "schematic_rev")
                targets.append(f"{dut['lib']}/{dut['cell']}/{dut['view']}")
                targets.append(f"Referenced schematics in {arguments['lib']}/{arguments['cell']}/maestro")
        elif stage_id in PV_STAGES:
            targets.append(f"{context.settings.remote_root.rstrip('/')}/pv/{arguments['lib']}__{arguments['cell']}__*/")
        else:
            targets.append(f"{context.settings.remote_root.rstrip('/')}/{context.run_id}/")
        return {"card_id": card_id, "stage": stage_id, "attempt": attempt, "input_sha256": input_sha256,
                "planned_tools": tools, "write_targets": targets, "gate1_criteria": stage["gate1_criteria"],
                "gate2_criteria": stage["gate2_criteria"],
                "ask_user_question_payload": {"questions": [{
                    "id": card_id, "header": stage["label"], "question": f"Run {stage['label']} against these frozen inputs?",
                    "multi_select": False, "options": [
                        {"label": "Continue", "description": "Run the planned tools and evaluate both gates."},
                        {"label": "Modify", "description": "Keep the evidence and start a new run with revised inputs."},
                        {"label": "Stop", "description": "Close this plan and keep its evidence."},
                    ],
                }]}}

    def _outputs(self, stage_id, calls, job, refs, proof):
        data_dir = self.settings.data_dir.resolve()
        job_dir = self.engine.state.work_dir(job)
        arguments = calls[0][1]
        observation = job["observation"]
        if stage_id in {"schematic", "layout"}:
            view = "schematic" if stage_id == "schematic" else arguments.get("layout_view", "layout")
            role = f"{stage_id}_rev"
            revision = proof["revisions"][role]["sha256"]
            cv = {"lib": arguments["lib"], "cell": arguments["cell"], "view": view, "revision": revision}
            return {role: _verify_ref(data_dir, {"cellview": cv})}
        if stage_id == "lvs":
            return {"lvs_receipt": _inline_ref({"sources": _source_identities(refs), "verification_status": "passed"})}
        if stage_id == "pre_sim":
            return {"pre_baseline": _inline_ref(observation["metrics"])}
        if stage_id == "pex":
            ref = observation["data"].get("stage_outputs", {}).get("pex_manifest", {})
            dspf = _verify_ref(data_dir, ref)
            if "path" not in dspf or not Path(dspf["path"]).is_relative_to(job_dir.resolve()):
                raise ValueError("PEX needs a verified DSPF produced in its own job directory")
            _dspf_snapshot({"pex_manifest": dspf})
            return {"pex_manifest": dspf}
        role = "post_report" if stage_id == "post_sim" else "drc_receipt"
        return {role: _file_ref(job_dir / "observation.json")}

    def run(self, inputs, context):
        def rejected(message):
            return Observation(execution_status="not_run", summary=message, errors=[message],
                               data={"state": "invalid_request"}, evidence_level="administrative")

        path = self.settings.data_dir / "runs" / identifier(context.run_id) / f"{WORKFLOW_NAME}.state.json"
        catalog = self.catalog()
        catalog_sha = digest(catalog)
        operation = inputs.get("operation", "advance")
        ack = inputs.get("card_ack")
        if operation not in ("prepare", "advance") or inputs.keys() - (PLAN_KEYS | {"operation", "card_ack"}):
            return rejected("Unsupported analog-stages operation or input field")
        try:
            json.dumps(inputs, allow_nan=False)
            if path.exists():
                state = json.loads(path.read_text())
                plan = state["plan"]
                if catalog_sha != state["catalog_sha256"] or any(
                        inputs[k] != plan[k] for k in PLAN_KEYS & inputs.keys()):
                    raise ValueError("Frozen stage plan or registry changed. Start a new run_id for revised inputs.")
            else:
                plan = self._plan(inputs)
                state = {"version": 1, "plan": plan, "catalog_sha256": catalog_sha,
                         "cursor": 0, "attempt": 1, "state": "entry_pending", "upstream_manifest": {},
                         "card": None, "history": []}
                atomic_json(path, state)
        except (ValueError, TypeError) as exc:
            return rejected(str(exc))

        cursor = state["cursor"]
        if state["state"] in {"completed", "stage_failed", "reconcile_required", "stopped", "cancelled"}:
            return Observation.model_validate(state["last_result"])
        selected = plan["stages"]
        stage_id = selected[cursor]
        stage = next(item for item in catalog["stages"] if item["id"] == stage_id)

        def respond(state_name, summary, *, execution="not_run", verification="not_evaluated", level="administrative",
                    terminal=False, **extra):
            state["state"] = state_name
            next_cursor = state["cursor"]
            result = Observation(execution_status=execution, verification_status=verification, summary=summary,
                                 evidence_level=level, data={
                                     "state": state_name, "run_id": context.run_id, "stage": stage_id, "cursor": next_cursor,
                                     "next_stage": selected[next_cursor] if next_cursor < len(selected) else None,
                                     "attempt": state["attempt"], "card": state["card"],
                                     "upstream_manifest": state["upstream_manifest"], **extra,
                                 })
            if terminal:
                state["last_result"] = result.model_dump()
            atomic_json(path, state)
            return result

        if state["state"] == "running":
            return respond("reconcile_required", "Stage was interrupted during dispatch or publication. Reconcile its existing child jobs.",
                           execution="unknown", terminal=True, gates=GATES_NOT_EVALUATED,
                           child_job_ids=state["child_job_ids"], decision_receipt=state["decision_receipt"])
        if context.cancelled():
            return respond("cancelled", "Stage plan cancelled before dispatch", execution="cancelled", terminal=True)

        options = plan["stage_inputs"].get(stage_id, {})
        external = plan["external_artifacts"] | options.get("artifacts", {})
        refs, missing, invalid = entry_check(stage, options | {"artifacts": external}, state["upstream_manifest"],
                                             data_dir=self.settings.data_dir.resolve(), verify_job=self.engine.verify_evidence)
        if missing or invalid:
            return respond("entry_blocked", f"{stage['label']} entry check could not verify its prerequisites",
                           missing_artifacts=missing, invalid_artifacts=invalid)
        try:
            calls = _tool_calls(stage, options, refs)
            for tool, arguments in calls:
                self.engine.validate(tool, arguments, context.principal)
                if stage_id == "pex" and "pex_manifest" not in self.engine.tools[tool].stage_outputs:
                    raise ValueError("PEX entry requires a tool that publishes a verified DSPF pex_manifest. "
                                     "To run Post-Sim independently, supply a verified external pex_manifest.")
        except (KeyError, ValueError, OSError, TypeError, PermissionError) as exc:
            detail = str(exc)
            extra_skill = _legacy_stage_block_skill(stage_id, detail) if stage_id == "pex" and (
                "lvs_mismatch_blocks_pex" in detail or "dspf" in detail.casefold()
            ) else {}
            return respond("entry_blocked", f"{stage['label']} entry check did not admit its tools",
                           invalid_arguments=detail, **extra_skill)
        targets = {role: _lcv(ref["cellview"]) for role, ref in refs.items() if "cellview" in ref}
        maestro = None
        profile = calls[0][1].get("profile")
        try:
            if stage_id == "pre_sim":
                maestro = {"tb": targets["tb_snapshot"], "dut": targets["schematic_rev"]}
                targets["maestro_setup"] = {**maestro["tb"], "view": "maestro"}
            entry_proof = self._probe_oa(context, "entry", targets, profile, maestro)
            for role in targets:
                if role in refs and entry_proof["revisions"][role]["sha256"] != refs[role]["cellview"]["revision"]:
                    invalid[role] = "saved OA revision SHA-256 mismatch"
            if maestro:
                binding = entry_proof["maestro"]
                if binding and binding.get("dirty"):
                    invalid["tb_snapshot"] = "Maestro setup has unsaved changes"
                elif not _maestro_binding_valid(binding, maestro["tb"]):
                    invalid["tb_snapshot"] = "Open the saved Maestro setup with enabled tests bound to this testbench and DUT"
        except (OSError, RuntimeError, TypeError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            invalid["native_oa"] = str(exc)
        if invalid:
            return respond("entry_blocked", f"{stage['label']} entry check could not verify saved OA inputs",
                           missing_artifacts=[], invalid_artifacts=invalid)
        input_sha256 = digest({"registry": catalog_sha, "stage": stage_id, "options": options, "artifacts": refs,
                               "calls": calls, "native_oa": entry_proof})
        card = self._card(context, stage, state["attempt"], input_sha256, calls, refs)
        previous_card = state["card"]
        state["card"] = card
        human_required = (plan["interaction"] == "interactive" or options.get("requires_visual_selection", False)
                          or (stage_id == "layout" and calls[0][1]["action"] == "promote_pulsic"))
        valid_ack = (previous_card == card and isinstance(ack, dict) and ack.get("card_id") == card["card_id"]
                     and ack.get("decision") in ("continue", "modify", "stop"))
        if operation == "prepare":
            state_name = "awaiting_card" if human_required else "ready"
            return respond(state_name, f"{stage['label']} stage card prepared")
        if (human_required or ack is not None) and not valid_ack:
            return respond("awaiting_card", f"{stage['label']} awaits a matching stage card decision")
        decision = ack["decision"] if valid_ack else "continue"
        approval = {"card_id": card["card_id"], "decision": decision, "input_sha256": input_sha256,
                    "source": "card_ack" if valid_ack else "autopilot"}
        state["decision_receipt"] = approval
        if decision != "continue":
            return respond("stopped", f"{stage['label']} plan closed by card decision", terminal=True, decision_receipt=approval)

        principal = context.principal if isinstance(context.principal, Mapping) else {}
        lease = acquire_scheduler_lease(
            self.scheduler, stage=stage_id, run_id=context.run_id,
            circuit_id=options.get("circuit_id", context.run_id),
            owner_id=options.get("owner_id", principal.get("owner_id", "local")),
            project_id=options.get("project_id", principal.get("project_id", "default")),
            pdk_id=options.get("pdk_id", calls[0][1].get("pdk", "unknown")),
            workspace_dir=getattr(context, "work_dir", None),
            worker_id=f"pipeline-{options.get('owner_id', principal.get('owner_id', 'local'))}-{context.run_id}",
            metadata={"stage": stage_id, "pipeline": WORKFLOW_NAME},
        )
        if self.scheduler is not None and not lease.acquired:
            return respond("entry_pending", f"{stage['label']} is waiting for {stage_pool(stage_id)} capacity",
                           blocking_reason=f"waiting_for_{stage_pool(stage_id)}_capacity")
        state.update(state="running", child_job_ids=[])
        atomic_json(path, state)

        def record_child(job):
            state["child_job_ids"].append(job["id"])
            atomic_json(path, state)

        jobs = []
        for tool, arguments in calls:
            try:
                job = self.engine.inline(tool, arguments, context, record_child)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError, PermissionError) as exc:
                lease.release(success=False, error=str(exc))
                return respond("reconcile_required", f"{stage['label']} dispatch did not settle cleanly",
                               execution="unknown", terminal=True, errors=[str(exc)],
                               child_job_ids=state["child_job_ids"], decision_receipt=approval)
            jobs.append(job)
            observation = job["observation"] or {}
            native_state = observation.get("data", {}).get("state")
            if isinstance(native_state, dict):
                native_state = native_state.get("state")
            if (job["status"] == "interrupted" or observation.get("execution_status") in ("unknown", "interrupted")
                    or native_state in ("running", "preparing", "unknown")):
                lease.release(success=False, error="child job requires reconciliation")
                return respond("reconcile_required", f"Reconcile original child job {job['id']} before continuing.",
                               execution="unknown", terminal=True, gates=GATES_NOT_EVALUATED, child_job_ids=state["child_job_ids"],
                               recovery_job=_recovery_job(job), decision_receipt=approval)
            if job["status"] != "succeeded" or observation.get("execution_status") != "succeeded":
                break
        outputs = {}
        evidence_error = None
        maestro_bound = False
        exit_proof = None
        try:
            if len(jobs) == len(calls) and job["status"] == "succeeded" and observation["execution_status"] == "succeeded":
                for child in jobs:
                    self.engine.verify_evidence(child["id"])
                for ref in refs.values():
                    if "path" in ref:
                        _verify_ref(self.settings.data_dir.resolve(), ref)
                output_targets = dict(targets)
                if stage_id in {"schematic", "layout"}:
                    args = calls[0][1]
                    view = "schematic" if stage_id == "schematic" else args.get("layout_view", "layout")
                    output_targets[f"{stage_id}_rev"] = {"lib": args["lib"], "cell": args["cell"], "view": view}
                exit_proof = self._probe_oa(context, "exit", output_targets, profile, maestro)
                for role in targets:
                    before, after = entry_proof["revisions"][role], exit_proof["revisions"][role]
                    if role == "maestro_setup":
                        changed = any(before[key] != after[key] for key in ("path", "sha256"))
                    else:
                        changed = before != after
                    if changed:
                        raise ValueError(f"{role} changed during stage execution")
                if maestro:
                    binding = entry_proof["maestro"]
                    data = observation["data"]
                    maestro_bound = (binding == exit_proof["maestro"] and binding["session"] == data.get("session")
                                      and {test[0] for test in binding["tests"]} == {point["test"] for point in data.get("points", [])})
                outputs = self._outputs(stage_id, calls, job, refs, exit_proof)
        except (OSError, KeyError, RuntimeError, TypeError, ValueError, subprocess.TimeoutExpired) as exc:
            evidence_error = str(exc)
        output_ok = (set(outputs) == set(stage["produced_artifacts"]))
        gates = _exit_gates(stage_id, options, refs, calls, jobs, output_ok, self.engine.state.work_dir(job), maestro_bound)
        result_fields = {"gates": gates, "child_job_ids": state["child_job_ids"], "decision_receipt": approval}
        # Optional v1.5 checks are deliberately advisory.  Keep their receipt
        # beside the native gates and never let an unavailable local simulator
        # turn a valid native stage into a false PASS or a hard block.
        if any(key in options for key in V15_STAGE_OPTIONS):
            result_fields["v15_verification"] = run_v15_stage_checks(
                options, observation.get("data", {}), settings=self.settings,
                output_dir=self.engine.state.work_dir(job),
            )
            from . import gates as pipeline_gates
            gates["v15_verification"] = pipeline_gates.v15_verification_gate(
                result_fields["v15_verification"], required=False,
            )
        if evidence_error:
            result_fields["artifact_error"] = evidence_error
        if exit_proof and exit_proof["revisions"]:
            result_fields["native_oa"] = exit_proof
        level = observation.get("evidence_level", "administrative")
        gate1 = gates["gate1_functional"]["status"]
        gate2 = gates["gate2_spec"]["status"]
        partial = False
        if stage_id == "layout" and observation["execution_status"] == "succeeded":
            revision = outputs.get("layout_rev", {}).get("cellview", {}).get("revision")
            acceptance = _layout_acceptance(options, jobs, revision,
                                            published={entry["stage"] for entry in state["history"]})
            partial = bool(acceptance["reason_codes"])
            if partial:
                gates["gate2_spec"].update(status="partial", reason_codes=acceptance["reason_codes"])
                gate2 = "partial"
            result_fields["layout_acceptance"] = acceptance
        if gate1 != "passed" or gate2 not in {"passed", "not_applicable"}:
            execution = observation["execution_status"]
            verification = ("partial" if partial else "failed" if execution == "succeeded" and "failed" in (gate1, gate2)
                            else "not_evaluated")
            skill = _recommended_skill_for_failure(stage_id, detail=evidence_error or "", gates=gates)
            if skill:
                result_fields["recommended_skill"] = skill
            lease.release(success=False, error="stage exit gates failed")
            return respond("stage_failed", f"{stage['label']} exit gates did not permit publication",
                           execution=execution, verification=verification, level=level, terminal=True, **result_fields)

        for role, ref in outputs.items():
            state["upstream_manifest"][role] = {"ref": ref, "stage": stage_id, "job_id": job["id"]}
        state["history"].append({"stage": stage_id, "card": card, **result_fields})
        state["cursor"] += 1
        completed = state["cursor"] == len(selected)
        lease.release(success=True)
        return respond("completed" if completed else "entry_pending", f"{stage['label']} stage passed both exit gates",
                       execution="succeeded", verification="passed", level=level, terminal=completed, **result_fields)



_PLAN_ENDED = {"completed", "plan_completed", "stopped", "cancelled"}
_LEGACY_PDK_POLICY_DEFAULTS: dict[str, dict[str, str]] = {}
_ACTIVE_NATIVE = {"queued", "preparing", "freezing", "preflight", "searching", "running", "cancel_requested",
                  "writeback", "validating_choice", "fixed_recheck"}
_UNKNOWN_NATIVE = {"unknown", "interrupted", "reconcile_required"}
_CHECKPOINT_LIMIT = 64 * 1024 * 1024
_CONTROL_ENVELOPE_LIMIT = 8192
_OPAQUE_WRITES = {"virtuoso_skill", "virtuoso_skill_interpreter", "virtuoso_execute_shortcut",
                  "virtuoso_dialog", "virtuoso_bridge_mcp"}
_IDENTITY_KEYS = ("lib", "cell", "view", "pdk", "stack", "revision_sha256", "interface_sha256")
_LAYOUT_CHAIN = ("layout", "drc", "lvs", "pex", "post_sim")
_SIM_STAGES = {"pre_sim", "post_sim"}
_PVT_CORNERS = ["tt", "ss", "ff"]
_MARGIN_IMPROVEMENT = 0.02
_CONTROL_CHOICES = {
    "proceed": ("Continue", "Run the stage against the frozen inputs."),
    "revise_inputs": ("Revise inputs", "Close this attempt and prepare a new plan with revised inputs."),
    "stop_keep_evidence": ("Stop and keep evidence", "Close this plan and retain the evidence collected so far."),
    "continue_reserved": ("Use reserved candidates", "Continue once within the original sizing budget."),
    "revise_specs": ("Revise specs", "Close this attempt so a revised plan can freeze new specs."),
    "accept_best_so_far": ("Accept best so far", "Waive the measured Gate 2 shortfall and export a partial bundle."),
    "retry_layout_bounded": ("Retry layout once", "Allow one further layout-to-post-simulation iteration."),
    "reopen_schematic_sizing": ("Reopen schematic sizing", "Revisit an upstream sizing stage with parasitic margin feedback."),
    "tt_only": ("TT only", "Run the nominal TT corner."),
    "pvt_3corner": ("TT, SS, FF", "Run the three process corners TT, SS, and FF."),
    "custom": ("Custom corners", "Enter corner names separated by commas or spaces."),
    "extend_budget": ("Extend budget", "Grant one more tranche of the configured run budget."),
    "stop_and_bundle": ("Stop and bundle", "Close the run and archive its verified evidence."),
}


class StageConflict(RuntimeError):
    """A different cursor, binding, or owner must be resolved first."""


class ComposeIntentError(ValueError):
    def __init__(self, issues, *, role=None, required=()):
        super().__init__(", ".join(f"{issue['path']}: {issue['message']}" for issue in issues))
        needs_layout = role == "layout_intent" or any(issue["path"].startswith(
            ("options.layout", "external.layout_intent")) for issue in issues)
        self.hint = {"issues": issues, "example": compose_example("layout" if needs_layout else "schematic")}
        if role in INTENT_TOOLS:
            self.hint.update(path=f"external.{role}.value", tool=INTENT_TOOLS[role], required_fields=list(required))


class EntryBlocked(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class _ManagedPatchReadbackRequired(Exception):
    """Request an OA read after the global stage transaction releases its lock."""


@contextmanager
def _stage_lock(path, *, blocking=True):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise StageConflict("A stage operation already owns this run") from exc
        yield


def _write_stage_json(path, value):
    """Commit a private record before making its reference visible."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


def _read_stage_json(path, limit=MAESTRO_CONFIG_LIMIT):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Stage metadata exceeds its read limit")
    result = json.loads(raw, parse_constant=_reject_constant)
    if not isinstance(result, dict):
        raise ValueError("Stage metadata must be an object")
    return result


def _reject_constant(value):
    raise ValueError(f"Non-finite JSON value: {value}")


def _stage_file_ref(path, *, run_id, job_id, local_dir, kind, host_id):
    return {"artifact_id": f"art_{digest([job_id, str(path.relative_to(local_dir))])[:24]}",
            "kind": kind, "host_id": host_id, "run_id": run_id, "job_id": job_id,
            "path": path.relative_to(local_dir).as_posix(), "sha256": _file_ref(path)["sha256"],
            "bytes": path.stat().st_size}


def _dispatch_targets(value, root):
    """Look at explicit OA identities and file arguments, including nested tool requests."""
    targets = set()
    if isinstance(value, dict):
        lib = value.get("lib", value.get("libName"))
        cell = value.get("cell", value.get("cellName"))
        if isinstance(lib, str) and isinstance(cell, str):
            targets.add(f"oa:{lib.strip().casefold()}/{cell.strip().casefold()}")
        for key, item in value.items():
            if isinstance(item, str) and (key in {"path", "filePath"} or key.endswith("_path")):
                targets.add("file:" + str((root / item).resolve()))
            elif isinstance(item, (dict, list)):
                targets.update(_dispatch_targets(item, root))
    elif isinstance(value, list):
        for item in value:
            targets.update(_dispatch_targets(item, root))
    return targets


def _targets_conflict(left, right):
    if set(left).intersection(right):
        return True
    left_paths = [Path(target[5:]) for target in left if target.startswith("file:")]
    right_paths = [Path(target[5:]) for target in right if target.startswith("file:")]
    return any(a.is_relative_to(b) or b.is_relative_to(a) for a in left_paths for b in right_paths)


def _stage_execution(job):
    observation = job.get("observation") or {}
    data = observation.get("data", {})
    native = data.get("native_receipt") or data.get("native_stage_receipt") or {}
    sizing = data.get("sizing_result") or {}
    state = data.get("state")
    states = {value for value in (state.get("state") if isinstance(state, dict) else state,
                                 native.get("execution_phase"), sizing.get("state")) if isinstance(value, str)}
    if (job["status"] == "interrupted" or observation.get("execution_status") == "unknown"
            or states & _UNKNOWN_NATIVE):
        return "unknown"
    if job["status"] in _ACTIVE_NATIVE or states & _ACTIVE_NATIVE:
        return "running"
    for terminal in ("cancelled", "failed", "not_run"):
        if terminal in states:
            return terminal
    return observation.get("execution_status", "unknown")


def _superseded_jobs(record):
    return {*record.get("superseded_native_jobs", ()), *record.get("superseded_maestro_jobs", ())}


def _passed_gate(gate, *, allow_not_applicable=False):
    validate_contract("Gate", gate)
    if allow_not_applicable and gate["status"] == "not_applicable":
        return gate["required"] == gate["evaluated"] == gate["failed"] == 0
    return (gate["status"] == "passed" and gate["failed"] == 0
            and gate["required"] == gate["evaluated"] > 0)


def _make_gate(checks, evidence, incomplete=()):
    failed = sum(not passed for passed in checks)
    return {"status": "failed" if failed else "partial" if incomplete else "passed",
            "required": len(checks) + len(incomplete), "evaluated": len(checks), "failed": failed,
            "reason_codes": (["native_checks_failed"] if failed else []) + list(incomplete), "evidence": evidence}


def _drc_rule_counts(rows, *, raw=None):
    if not isinstance(rows, list):
        return None
    counts = {}
    for row in rows:
        if isinstance(row, dict):
            name, count = row.get("rule"), row.get("count")
        elif isinstance(row, str) and raw is not None:
            name, count = row, raw.get(row.casefold())
        else:
            return None
        if (not isinstance(name, str) or not name or name.casefold() in counts
                or type(count) is not int or count <= 0):
            return None
        counts[name.casefold()] = count
    return counts


def _drc_passed(report, data, *, block_mode):
    scope = "block" if block_mode else "chip"
    classifications = (report.get("classification", {}), data.get("drc_classification", {}))
    sources = (report, data, *classifications)
    for source in sources:
        if (not isinstance(source, dict) or source.get("passed", True) is not True
                or any(source.get(key, scope) != scope for key in ("drc_scope", "verification_scope"))
                or any(source.get(key, True) is not True for key in ("rule_details_complete", "rule_count_reconciled"))
                or source.get("hard_violations")):
            return False
        for key in ("physical_results", "hard_violation_count", "unclassified_violation_count"):
            count = source.get(key, 0)
            if type(count) is not int or count != 0:
                return False
        expected_rules = source.get("expected_rule_set_sha256")
        if (expected_rules is not None and report.get("native_summary") is True
                and (source.get("registered_rule_set_verified") is not True
                     or expected_rules != report.get("executed_rule_set_sha256"))):
            return False

    violations = _drc_rule_counts(report.get("rules_with_violations", []))
    if violations is None:
        return False
    scoped = any({"physical_results", "waived_block_findings", "waived_density_rules"} & source.keys()
                 for source in sources)
    if not block_mode or not scoped:
        total = report.get("total_results")
        return (type(total) is int and total == 0 and not violations
                and not any(source.get(key) for source in sources for key in (
                    "raw_violation_count", "raw_rules_with_violations", "density_results", "density_rules",
                    "waived_density_rules", "waived_block_findings", "waived_block_finding_count")))

    # P1 reports the post-waiver count in total_results and retains the raw
    # rule counts. Older block reports can still use the raw total here.
    if "total_results" not in report and not any(
        {"raw_violation_count", "physical_results"} & source.keys() for source in sources
    ):
        return False
    raw_count = next((source["raw_violation_count"] for source in sources if "raw_violation_count" in source),
                     report.get("total_results", 0))
    total = report.get("total_results", raw_count)
    raw = _drc_rule_counts(report.get("raw_rules_with_violations", report.get("rules_with_violations", [])))
    if (report.get("passed") is not True or raw is None or type(raw_count) is not int or raw_count < 0
            or type(total) is not int or total not in (0, raw_count)):
        return False
    if violations and ("total_results" not in report or total == 0 or total != raw_count or violations != raw):
        return False

    density_sets = [_drc_rule_counts(source["waived_density_rules"], raw=raw)
                    for source in sources if "waived_density_rules" in source]
    waiver_sets = [_drc_rule_counts(source["waived_block_findings"], raw=raw)
                   for source in sources if "waived_block_findings" in source]
    density = next(iter(density_sets), {})
    waived = next(iter(waiver_sets), density)
    if (density is None or waived is None or any(row != density for row in density_sets)
            or any(row != waived for row in waiver_sets)
            or any(waived.get(rule) != count for rule, count in density.items())
            or raw_count != sum(waived.values())
            or raw != waived):
        return False

    totals = {"raw_violation_count": raw_count, "density_results": sum(density.values()),
              "waived_block_finding_count": raw_count}
    return all(
        all(type(source.get(key, count)) is int and source.get(key, count) == count for key, count in totals.items())
        and ("density_rules" not in source or _drc_rule_counts(source["density_rules"]) == density)
        for source in sources
    )


def _covers_points(required, observed):
    """Match full PointKeys and legacy test/corner requirements without dropping fields."""
    if not isinstance(required, list) or any(not isinstance(point, dict) or not point for point in required):
        raise ValueError("Invalid frozen test plan point")
    if any(not isinstance(point, dict) for point in observed):
        return False
    projections = {}
    for point in required:
        fields = tuple(sorted(point))
        if fields not in projections:
            projections[fields] = {digest({key: item[key] for key in fields}) for item in observed if item.keys() >= point.keys()}
        if digest(point) not in projections[fields]:
            return False
    return True


def _metric_point_candidates(selector, points, definition, *, require_analysis_match=False):
    from ..post_sim import measurement_point_analyses

    if isinstance(selector, str):
        matches = [point for point in points if point.get("test") == selector]
        if not matches:
            # Companion results such as stb_margin can have an analysis name but no test of that name.
            matches = [point for point in points if point.get("analysis") == selector]
    else:
        matches = [point for point in points if selector and _covers_points([selector], [point])]
    definition = definition if isinstance(definition, dict) else {}
    if analysis := definition.get("analysis"):
        return [point for point in matches if point.get("analysis") == analysis]
    if len(matches) > 1 or require_analysis_match:
        analyses = measurement_point_analyses(definition, (point.get("analysis") for point in matches))
        if analyses:
            return [point for point in matches if point.get("analysis") in analyses
                    or require_analysis_match and "analysis" not in point]
    return matches


def _metric_declaration_matches(selector, declaration, definition):
    # An omitted field leaves the declared scope open until capture.
    overlap = {key: selector[key] for key in selector.keys() & declaration.keys()}
    if overlap and not _covers_points([overlap], [declaration]):
        return False
    analysis = declaration.get("analysis") or selector.get("analysis")
    if analysis is None:
        return True
    point = {"analysis": analysis}
    return bool(_metric_point_candidates(point, [point], definition, require_analysis_match=True))


def _point_corners(points):
    return list(dict.fromkeys(point["corner"].lower() for point in points
                              if isinstance(point.get("corner"), str) and point["corner"]))


def _corner_coverage(corners, points):
    groups = {}
    for point in points:
        if point.get("corner"):
            group = (point.get("test"), point.get("analysis"), point.get("metric"))
            groups.setdefault(group, set()).add(point["corner"].lower())
    return bool(groups) and all(set(corners) <= found for found in groups.values())


def _run_limits(plan):
    limits = dict(plan.get("run_budget", {}))
    if "max_stage_dispatches" in plan:
        _bind_arguments(limits, {"max_stage_dispatches": plan["max_stage_dispatches"]})
    return limits


def _corner_selection(state):
    return state.get("selected_corners") or (["tt"] if state["plan"].get("corner_policy") == "tt_only" else None)


def _stage_scope(requested, publications):
    return {"scope": "full_flow" if tuple(requested) == STAGE_ORDER else "selected_stages",
            "requested_stages": requested,
            "completed_stages": [stage for stage in STAGE_ORDER if stage in publications],
            "missing_stages": [stage for stage in STAGE_ORDER if stage not in publications]}


def _control_view(control):
    """Keep the client cursor and complete card within the control envelope."""
    def fits():
        return len(canonical(view).encode("utf-8")) <= _CONTROL_ENVELOPE_LIMIT

    view = dict(control)
    if fits():
        return view
    if feedback := view.get("post_sim_feedback"):
        view["post_sim_feedback"] = {key: feedback[key] for key in ("post_report", "iteration", "worst_margin")}
    if not fits() and (best := view.get("best_so_far")):
        keys = ("iteration", "worst_margin", "sha256", "locked", "post_report")
        view["best_so_far"] = {key: best[key] for key in keys}
        if waiver := best.get("waiver"):
            view["best_so_far"]["waiver"] = {key: waiver[key] for key in ("card_id", "source", "sha256")}
    for name in ("post_sim_feedback", "signoff_bundle", "corners", "best_so_far", "layout_acceptance",
                 "published_outputs", "workspace_publish"):
        if fits():
            break
        view.pop(name, None)
    return view


def _margin_gain(previous, current):
    return (current - previous) / max(abs(previous), 1e-12)


def _layout_allows_replacement(arguments):
    return (arguments.get("action") in {"gen_from_source", "promote_pulsic"}
            and arguments.get("replace") is True)


def _layout_breaker(rounds, limit):
    from ..sizing import _dominates

    def tradeoff(left, right):
        return left != right and not (_dominates(left, right) or _dominates(right, left))

    if len(rounds) >= 2:
        older, newer = rounds[-2:]
        keys = sorted(older["margins"])
        left, right = ([-row["margins"][key] for key in keys] for row in (older, newer))
        bottleneck = {index for index, margin in enumerate(left) if margin == max(left)}
        flipped = all(right[index] < max(right) for index in bottleneck)
        if (flipped and tradeoff(left, right)
                and _margin_gain(older["worst_margin"], newer["worst_margin"]) < _MARGIN_IMPROVEMENT):
            return "pareto_oscillation"
    if len(rounds) >= 3:
        first = max(row["worst_margin"] for row in rounds[:-2])
        second, third = (row["worst_margin"] for row in rounds[-2:])
        previous = [-rounds[-3]["margins"][key] for key in keys]
        reversals = sum(a < b > c or a > b < c for a, b, c in zip(previous, left, right, strict=True))
        if (reversals >= 2 and tradeoff(previous, left) and tradeoff(left, right)
                and _margin_gain(max(first, second), third) < _MARGIN_IMPROVEMENT):
            return "pareto_oscillation"
        if max(_margin_gain(first, second), _margin_gain(max(first, second), third)) < _MARGIN_IMPROVEMENT:
            return "margin_stagnation"
    if len(rounds) >= limit:
        return "layout_round_cap"
    return None


class StageComposer(_LegacyStageComposer):
    """Persist the managed controller separately from M1's analog-stages cursor."""

    def __init__(self, settings, engine, specs=None, scheduler=None):
        super().__init__(settings, engine, scheduler=scheduler)
        self._configured_specs = specs
        self.root = settings.data_dir.resolve()
        self.sessions = self.root / "stage-sessions"
        self._issued = {}

    @staticmethod
    def _probe_observation(job):
        """Return a plain observation mapping from an inline read-only child."""
        if hasattr(job, "model_dump"):
            job = job.model_dump()
        if not isinstance(job, Mapping):
            return {}
        observation = job.get("observation", job)
        if hasattr(observation, "model_dump"):
            observation = observation.model_dump()
        return dict(observation or {}) if isinstance(observation, Mapping) else {}

    def _probe_existing_cell(self, ctx, cellview, profile):
        """Read one exact saved cellview without opening it for editing."""
        if "virtuoso_query" not in self.engine.tools:
            return {}
        arguments = {"query": "inspect_cell", "expected_cell": dict(cellview)}
        if profile:
            arguments["profile"] = profile
        self.engine.validate("virtuoso_query", arguments, ctx.principal)
        job = self.engine.inline("virtuoso_query", arguments, ctx)
        observation = self._probe_observation(job)
        if (job.get("status") if isinstance(job, Mapping) else None) not in {None, "succeeded"}:
            raise ValueError("Read-only OA inspection did not complete")
        if observation.get("execution_status") != "succeeded":
            raise ValueError(observation.get("summary") or "Read-only OA inspection did not complete")
        result = observation.get("data", {}).get("query_result", {})
        return dict(result) if isinstance(result, Mapping) else {}

    def _probe_existing_revision(self, ctx, role, cellview, profile):
        """Read a saved OA byte fingerprint through the existing entry probe."""
        proof = self._probe_oa(ctx, "auto-entry", {role: dict(cellview)}, profile, None)
        revision = ((proof or {}).get("revisions") or {}).get(role, {})
        checksum = revision.get("sha256")
        if not isinstance(checksum, str) or not SHA256.fullmatch(checksum):
            raise ValueError(f"Read-only OA inspection did not return a verified {role} SHA-256")
        return checksum, proof

    def _probe_profile_pdk(self, plan, profile):
        if plan.get("pdk"):
            return plan["pdk"]
        profiles = getattr(self.settings, "virtuoso_managed_profiles", {}) or {}
        configured = profiles.get(profile, {}) if isinstance(profiles, Mapping) else {}
        pdk = configured.get("pdk") if isinstance(configured, Mapping) else None
        if isinstance(pdk, str) and pdk:
            plan["pdk"] = pdk
        return pdk

    @staticmethod
    def _probe_pins(result):
        rows = result.get("terminals", []) if isinstance(result, Mapping) else []
        names = []
        for row in rows:
            name = row.get("name") if isinstance(row, Mapping) else row[0] if isinstance(row, (list, tuple)) and row else None
            if isinstance(name, str) and name.strip() and name.strip() not in names:
                names.append(name.strip())
        return names

    def _probe_local_export(self, role, candidate, ctx):
        """Copy a local staged export into the compose evidence directory.

        Native probes may return an already collected ArtifactRef.  A local
        workspace fixture can instead provide a path, which is copied into
        this run so later stages consume a content-addressed ref.
        """
        if isinstance(candidate, Mapping) and {"artifact_id", "kind", "host_id", "run_id", "job_id", "path", "sha256", "bytes"} <= candidate.keys():
            return dict(candidate)
        path = candidate.get("path") if isinstance(candidate, Mapping) else candidate
        if not isinstance(path, (str, os.PathLike)):
            return None
        source = Path(path)
        if not source.is_file():
            return None
        suffix = source.suffix or ("." + role)
        destination = ctx.work_dir / "stage-evidence" / f"probe-{role}{suffix}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        return _stage_file_ref(destination, run_id=ctx.run_id, job_id=ctx.job_id,
                               local_dir=ctx.work_dir, kind=role,
                               host_id=getattr(self.settings, "effective_host_id", self.settings.ssh_alias))

    def _probe_export_ref(self, role, proof, query, plan, ctx):
        candidates = []
        for source in (proof, query, (proof or {}).get("artifacts", {}), (query or {}).get("artifacts", {})):
            if not isinstance(source, Mapping):
                continue
            if role in source:
                candidates.append(source[role])
            for key in ("exports", "stage_outputs", "exported"):
                nested = source.get(key, {})
                if isinstance(nested, Mapping) and role in nested:
                    candidates.append(nested[role])
            if (path := source.get(role + "_path")) is not None:
                candidates.append(path)
            candidates.extend(item for item in source.get("outputs", {}).values() if isinstance(item, Mapping)
                              and item.get("kind") == role)
            candidates.extend(item for item in source.get("artifacts", []) if isinstance(item, Mapping)
                              and item.get("kind") == role)
        workspace = plan.get("workspace")
        if isinstance(workspace, str):
            candidates.extend(Path(workspace).glob(f"{plan['cell']}*.{role}"))
        for candidate in candidates:
            if (ref := self._probe_local_export(role, candidate, ctx)) is not None:
                return ref
        return None

    def _probe_remote_export(self, role, proof, target, config, ctx):
        """Run a read-only strmout (gds) or auCdl (cdl) export on the OA host without mutating OA."""
        import posixpath
        import shlex
        from ..eda import RemoteJob, run_with_native_limits

        rev_key = "layout_rev" if role == "gds" else "schematic_rev"
        rev = ((proof or {}).get("revisions") or {}).get(rev_key) or {}
        oa_path = rev.get("path")
        oa_sha = rev.get("sha256")
        if not (isinstance(oa_path, str) and oa_path.startswith("/") and isinstance(oa_sha, str) and SHA256.fullmatch(oa_sha)):
            return None
        if not getattr(self.settings, "effective_host_id", getattr(self.settings, "ssh_alias", None)):
            return None
        workdir = (oa_path.split("/project/", 1)[0] + "/work") if "/project/" in oa_path else posixpath.normpath(posixpath.join(oa_path, "../../../.."))
        dest_dir = ctx.work_dir / "stage-evidence"
        dest_dir.mkdir(parents=True, exist_ok=True)
        if role == "gds":
            from ..layout_vxl import _streamout_command

            stream_proof = {
                "workdir": workdir, "path": oa_path, "sha256": oa_sha,
                "source_sha256": None, "lib": target["lib"], "cell": target["cell"], "view": target["view"],
            }
            script = _streamout_command(stream_proof, config, 90.0)
            job = RemoteJob(ctx, "probe-gds")
            state = run_with_native_limits(job, {}, ["/bin/bash", "-c", script], timeout=120,
                                           collect=("run/layout.gds", "run/strmout.log"), cadence_mps=True)
            if state.get("state") != "completed" or state.get("returncode") != 0:
                return None
            src = job.local / "evidence/run/layout.gds"
            if not src.is_file() or src.stat().st_size == 0:
                return None
            dest = dest_dir / "probe-gds.gds"
            shutil.copyfile(src, dest)
            return _stage_file_ref(dest, run_id=ctx.run_id, job_id=ctx.job_id,
                                   local_dir=ctx.work_dir, kind="gds",
                                   host_id=getattr(self.settings, "effective_host_id", self.settings.ssh_alias))
        if role == "cdl":
            from ..pv_calibre import (_AUCDL_SUPPLEMENT, _aucdl_supplement_program, _complete_aucdl,
                                      _unresolved_aucdl_calls, cdl_environment)

            job = RemoteJob(ctx, "probe-cdl")
            cdl_name = f"{target['cell']}.cdl"
            mapping = posixpath.join(workdir, "cds.lib")
            sources = {"si.env": cdl_environment(target["lib"], target["cell"], target["view"],
                                                 posixpath.join(job.remote, "run"), cdl_name)}
            identity = shlex.quote(oa_sha + "  " + oa_path)
            check = f"printf '%s\\n' {identity} | /usr/bin/sha256sum --check --status"
            script = (f"{check} && ln -s -- {shlex.quote(mapping)} cds.lib && "
                      f"si -batch -command netlist > si.log 2>&1 && {check}")
            collect = [f"run/{cdl_name}", "run/si.log"]
            lvs_cfg = config.get("pv", {}).get("lvs", {})
            augment = "source.added" in (lvs_cfg.get("aux_files") or ())
            if augment:
                source_additions = posixpath.join(lvs_cfg["aux_dir"], "source.added")
                sources["aucdl-supplement.py"] = _aucdl_supplement_program()
                script += " && " + shlex.join(["/usr/bin/python3", "-I", "-B", "aucdl-supplement.py", cdl_name, source_additions])
                collect.append(f"run/{_AUCDL_SUPPLEMENT}")
            state = run_with_native_limits(job, sources, ["/bin/bash", "-c", script], timeout=120,
                                           collect=tuple(collect), cadence_mps=True)
            if state.get("state") != "completed" or state.get("returncode") != 0:
                return None
            src = job.local / "evidence/run" / cdl_name
            if not src.is_file() or src.stat().st_size == 0:
                return None
            dest = dest_dir / "probe-cdl.cdl"
            if augment:
                raw = src.read_text(encoding="utf-8", errors="replace")
                if calls := _unresolved_aucdl_calls(raw):
                    supp_path = src.with_name(_AUCDL_SUPPLEMENT)
                    if supp_path.is_file():
                        supp = json.loads(supp_path.read_text(encoding="utf-8"))
                        if isinstance(supp, dict) and isinstance(supp.get("declarations"), str):
                            merged, _ = _complete_aucdl(raw, supp["declarations"], calls=calls)
                            dest.write_text(merged, encoding="ascii")
                        else:
                            shutil.copyfile(src, dest)
                    else:
                        shutil.copyfile(src, dest)
                else:
                    shutil.copyfile(src, dest)
            else:
                shutil.copyfile(src, dest)
            return _stage_file_ref(dest, run_id=ctx.run_id, job_id=ctx.job_id,
                                   local_dir=ctx.work_dir, kind="cdl",
                                   host_id=getattr(self.settings, "effective_host_id", self.settings.ssh_alias))
        return None

    def _probe_cdl_ordered_pins(self, cdl_source, cell: str, ctx=None) -> list[str] | None:
        """Extract authoritative top-level `.SUBCKT <cell> <pins...>` pin order from CDL."""
        from io import BytesIO
        from ..pex_dspf import CDL_LIMIT, _logical_dspf, matches_source_primary

        if not isinstance(cdl_source, Mapping) or not isinstance(cell, str) or not cell:
            return None
        try:
            if "value" in cdl_source:
                val = cdl_source["value"]
                if isinstance(val, Mapping) and isinstance(val.get("netlist"), str):
                    raw = val["netlist"].encode("utf-8")
                elif isinstance(val, str):
                    raw = val.encode("utf-8")
                else:
                    return None
            elif "artifact_id" in cdl_source:
                if (ctx is not None
                        and cdl_source.get("run_id") == ctx.run_id
                        and cdl_source.get("job_id") == ctx.job_id
                        and isinstance(cdl_source.get("path"), str)):
                    work_root = ctx.work_dir.resolve()
                    path = (work_root / cdl_source["path"]).resolve()
                    if not path.is_relative_to(work_root) or not path.is_file():
                        return None
                else:
                    path = self._artifact(cdl_source)
                if path.stat().st_size > CDL_LIMIT:
                    return None
                raw = path.read_bytes()
            else:
                return None
            target = [
                tokens
                for row, _, _ in _logical_dspf(BytesIO(raw), max_items=1000000, cdl=True)
                if (tokens := row.split())[0].upper() == ".SUBCKT"
                and len(tokens) > 2
                and matches_source_primary(tokens[1], cell)
            ]
            if len(target) != 1 or target[0][1] != cell:
                return None
            cdl_pins = target[0][2:]
            if not cdl_pins or len({pin.casefold() for pin in cdl_pins}) != len(cdl_pins):
                return None
            return list(cdl_pins)
        except (OSError, KeyError, TypeError, ValueError, PermissionError, ValidationError):
            return None

    def _auto_probe_existing_oa(self, plan, specs, ctx, issues):
        """Populate missing mid-pipeline receipts from saved OA readbacks.

        This path is intentionally limited to ``virtuoso_query`` and the
        existing read-only OA fingerprint probe.  It never admits schematic or
        layout writers, and all generated documents remain ordinary frozen
        external inputs for the managed cursor.
        """
        selected = plan.get("stages") or []
        start = plan.get("start_stage") or (selected[0] if selected else None)
        if start in (None, "schematic"):
            return
        external = plan.setdefault("external", {})
        required = set()
        emitted = set()
        for stage in selected:
            spec = self.specs()[stage]
            required.update(set(spec["required_roles"]) - emitted)
            emitted.update(spec["emitted_roles"])
        omitted = required - set(external)
        auto = plan.get("auto_probe_existing_oa")
        if auto is None:
            auto = bool(omitted and start != "schematic")
        if auto is not True or not omitted:
            return
        if not isinstance(plan.get("lib"), str) or not isinstance(plan.get("cell"), str):
            issues.append({"path": "lib", "message": "auto_probe_existing_oa requires lib and cell"})
            return
        if any(plan[key] in {".", ".."} for key in ("lib", "cell")):
            issues.append({"path": "lib", "message": "lib and cell must name an OA target"})
            return
        profile = plan.get("profile") or getattr(self.settings, "virtuoso_bridge_profile", None)
        pdk = self._probe_profile_pdk(plan, profile)
        if not isinstance(pdk, str) or not pdk:
            issues.append({"path": "pdk", "message": "auto_probe_existing_oa requires a PDK or managed profile"})
            return
        try:
            config = get_pdk_config(pdk)
        except (KeyError, TypeError, ValueError) as exc:
            issues.append({"path": "pdk", "message": str(exc)})
            return
        stack = config["default_metal_stack"]
        sch_view = plan.get("sch_view", "schematic")
        layout_view = plan.get("layout_view", "layout")
        schematic_cv = {"lib": plan["lib"], "cell": plan["cell"], "view": sch_view}
        layout_cv = {"lib": plan["lib"], "cell": plan["cell"], "view": layout_view}
        try:
            schematic_query = self._probe_existing_cell(ctx, schematic_cv, profile)
            schematic_sha, schematic_proof = self._probe_existing_revision(
                ctx, "schematic_rev", schematic_cv, profile)
            prior_lvs_doc = None
            prior_drc_doc = None
            for receipt_role in ("lvs_receipt", "drc_receipt"):
                if receipt_role in external:
                    receipt_ref = external[receipt_role]
                    try:
                        doc = (receipt_ref["value"] if isinstance(receipt_ref, Mapping) and "value" in receipt_ref
                               else self._artifact_json(receipt_ref))
                    except (OSError, KeyError, TypeError, ValueError, ValidationError):
                        doc = None
                    if isinstance(doc, Mapping):
                        if receipt_role == "lvs_receipt":
                            prior_lvs_doc = doc
                        else:
                            prior_drc_doc = doc
            need_cdl_export = "schematic" not in selected and bool({"lvs", "pex"} & set(selected))
            cdl_probed = False
            if (need_cdl_export and "cdl" not in external and isinstance(prior_lvs_doc, Mapping)
                    and isinstance(prior_lvs_doc.get("design"), Mapping)
                    and prior_lvs_doc["design"].get("revision_sha256") == schematic_sha
                    and isinstance(prior_lvs_doc.get("cdl"), Mapping)):
                try:
                    self._artifact(prior_lvs_doc["cdl"])
                    external["cdl"] = dict(prior_lvs_doc["cdl"])
                except (OSError, KeyError, TypeError, ValueError, ValidationError):
                    pass
            if need_cdl_export and "cdl" not in external:
                cdl_probed = True
                cdl_ref = self._probe_export_ref("cdl", schematic_proof, schematic_query, plan, ctx)
                if cdl_ref is None:
                    cdl_ref = self._probe_remote_export("cdl", schematic_proof, schematic_cv, config, ctx)
                if cdl_ref is not None:
                    external["cdl"] = cdl_ref

            prior_pin_doc = None
            if "pin_contract" in external:
                prior_pin_ref = external["pin_contract"]
                try:
                    prior_pin_doc = (prior_pin_ref["value"] if isinstance(prior_pin_ref, Mapping) and "value" in prior_pin_ref
                                     else self._artifact_json(prior_pin_ref))
                except (OSError, KeyError, TypeError, ValueError, ValidationError):
                    prior_pin_doc = None

            probed_pins = self._probe_pins(schematic_query)
            pins = list(probed_pins)
            if isinstance(prior_pin_doc, Mapping) and prior_pin_doc.get("ordered_pins"):
                pins = list(prior_pin_doc["ordered_pins"])
            elif "cdl" in external:
                cdl_pins = self._probe_cdl_ordered_pins(external["cdl"], plan["cell"], ctx)
                if cdl_pins and (not probed_pins or set(cdl_pins) == set(probed_pins)):
                    pins = cdl_pins
            if not pins:
                pins = ["IN", "OUT", "VDD", "VSS"]

            design = None
            if "schematic_rev" in external:
                prior_sch_ref = external["schematic_rev"]
                try:
                    prior_sch_doc = (prior_sch_ref["value"] if isinstance(prior_sch_ref, Mapping) and "value" in prior_sch_ref
                                     else self._artifact_json(prior_sch_ref))
                    design = self._revision({"schematic_rev": prior_sch_doc}, "schematic_rev")
                except (OSError, KeyError, TypeError, ValueError, ValidationError):
                    design = None
            if design is None:
                design = {"lib": plan["lib"], "cell": plan["cell"], "view": sch_view,
                          "pdk": pdk, "stack": stack, "revision_sha256": schematic_sha,
                          "interface_sha256": digest(pins)}
            external.setdefault("schematic_rev", {"value": design})
            external.setdefault("pin_contract", {"value": {
                "design": design, "cdl_primary": design["cell"],
                "ordered_pins": pins, "aliases": {},
                "ground": "0",
            }})
            if "pre_sim" in selected and "cdl" not in external and not ({"lvs", "pex"} & set(selected)):
                external["cdl"] = {"value": {
                    "design": design, "source": "auto_probe_existing_oa",
                    "netlist": ".SUBCKT " + design["cell"] + " " + " ".join(pins) + "\n.ENDS " + design["cell"] + "\n",
                }}

            if "pre_sim" in selected and "tb_snapshot" not in external:
                if plan.get("spec_optional", True) is True:
                    plan.setdefault("options", {}).setdefault("pre_sim", {})["spec_optional"] = True
                tb_cell = plan.get("tb_cell") or f"{plan['cell']}_tb"
                tb_cv = {"lib": plan["lib"], "cell": tb_cell, "view": sch_view}
                tb_query, tb_sha, tb_proof = {}, digest([plan["lib"], tb_cell, sch_view, schematic_sha]), None
                if plan.get("tb_cell"):
                    tb_query = self._probe_existing_cell(ctx, tb_cv, profile)
                    tb_sha, tb_proof = self._probe_existing_revision(ctx, "tb_snapshot", tb_cv, profile)
                tb = {"lib": plan["lib"], "cell": tb_cell, "view": sch_view,
                      "pdk": pdk, "stack": stack, "revision_sha256": tb_sha,
                      "interface_sha256": digest(pins)}
                tb_snapshot_val = {
                    "tb": tb, "dut": design, "corners": ["tt"],
                    "source": "auto_probe_existing_oa",
                    "saved_state": tb_query.get("saved_state", "synthetic_exploratory"),
                }
                tb_oa_path = (((tb_proof or {}).get("revisions") or {}).get("tb_snapshot") or {}).get("path")
                if isinstance(tb_oa_path, str) and tb_oa_path.startswith("/") and getattr(self.settings, "effective_host_id", getattr(self.settings, "ssh_alias", None)):
                    import base64
                    import posixpath
                    import shlex
                    maestro_dir = posixpath.normpath(posixpath.join(tb_oa_path, "../../maestro"))
                    sdb_path = posixpath.join(maestro_dir, "maestro.sdb")
                    act_path = posixpath.join(maestro_dir, "active.state")
                    cmd = (
                        f"if [ -f {shlex.quote(sdb_path)} ] && [ -f {shlex.quote(act_path)} ]; then "
                        f"base64 -w0 -- {shlex.quote(sdb_path)}; printf '\\n'; base64 -w0 -- {shlex.quote(act_path)}; fi"
                    )
                    if hasattr(self.settings, "host_target"):
                        res = self.settings.host_target().run_cmd(cmd, timeout=20, text=True)
                    else:
                        res = subprocess.run(["/usr/bin/ssh", self.settings.ssh_alias, cmd],
                                             text=True, capture_output=True, timeout=20, check=False)
                    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
                    if res.returncode == 0 and len(lines) == 2:
                        tb_snapshot_val["maestro_setup_sha256"] = _maestro_setup_fingerprint(
                            base64.b64decode(lines[0], validate=True),
                            base64.b64decode(lines[1], validate=True),
                        )
                external["tb_snapshot"] = {"value": tb_snapshot_val}
            if "pre_sim" in selected and "test_plan" not in external:
                if plan.get("spec_optional", True) is True:
                    plan.setdefault("options", {}).setdefault("pre_sim", {})["spec_optional"] = True
                tb_doc = external.get("tb_snapshot", {}).get("value", {})
                tb = tb_doc.get("tb", {}) if isinstance(tb_doc, Mapping) else {}
                tb_cv = {"lib": tb.get("lib", plan["lib"]),
                         "cell": tb.get("cell", plan.get("tb_cell") or f"{plan['cell']}_tb")}
                external.setdefault("test_plan", {"value": {
                    "tb_plan": {"schematic": tb_cv,
                                 "dut_connections": {pin: pin for pin in pins},
                                 "maestro": {"tests": [
                                     {"name": "dc", "analyses": {"dc": {"saveOppoint": "t"}}},
                                     {"name": "tran", "analyses": {"tran": {"stop": "10n"}}},
                                 ]}},
                    "expected_points": [{"test": "dc", "corner": "tt", "analysis": "dc"},
                                        {"test": "tran", "corner": "tt", "analysis": "tran"}],
                    "specs": [], "source": "auto_probe_existing_oa",
                }})

            if {"drc", "lvs", "pex"} & set(selected):
                scope = {"pdk": pdk, "stack": stack, "block_mode": True,
                         "config_sha256": config["config_sha256"]}
                if "drc" in selected:
                    external.setdefault("drc_policy", {"value": dict(scope)})
                if "lvs" in selected:
                    external.setdefault("lvs_policy", {"value": dict(scope)})
                layout_proof = None
                layout_query = {}
                if "layout" not in selected:
                    layout_query = self._probe_existing_cell(ctx, layout_cv, profile)
                    layout_sha, layout_proof = self._probe_existing_revision(ctx, "layout_rev", layout_cv, profile)
                    layout = {"lib": plan["lib"], "cell": plan["cell"], "view": layout_view,
                              "pdk": pdk, "stack": stack, "revision_sha256": layout_sha,
                              "interface_sha256": design["interface_sha256"], "schematic": design,
                              "source": "auto_probe_existing_oa",
                              "saved_state": layout_query.get("saved_state", "saved")}
                    external.setdefault("layout_rev", {"value": layout})
                    if "gds" in required and "gds" not in external:
                        for receipt_doc in (prior_lvs_doc, prior_drc_doc):
                            if (isinstance(receipt_doc, Mapping)
                                    and isinstance(receipt_doc.get("layout"), Mapping)
                                    and receipt_doc["layout"].get("revision_sha256") == layout_sha
                                    and isinstance(receipt_doc.get("gds"), Mapping)):
                                try:
                                    self._artifact(receipt_doc["gds"])
                                    external["gds"] = dict(receipt_doc["gds"])
                                    break
                                except (OSError, KeyError, TypeError, ValueError, ValidationError):
                                    continue
                export_roles = []
                if "layout" not in selected and "gds" in required:
                    export_roles.append(("gds", layout_proof, layout_cv, layout_query))
                if "schematic" not in selected and ({"lvs", "pex"} & set(selected)):
                    export_roles.append(("cdl", schematic_proof, schematic_cv, schematic_query))
                for role, proof, target_cv, query_res in export_roles:
                    if role in external or (role == "cdl" and cdl_probed):
                        continue
                    ref = self._probe_export_ref(role, proof, query_res, plan, ctx)
                    if ref is None:
                        ref = self._probe_remote_export(role, proof, target_cv, config, ctx)
                    if ref is not None:
                        external[role] = ref
                # A runtime staged exporter can supply these refs after the
                # compose probe.  Keep the diagnostic precise when it cannot.
                for role, _, _, _ in export_roles:
                    if role not in external:
                        issues.append({"path": f"external.{role}",
                                       "message": f"auto_probe_existing_oa could not stage a verified {role} export"})
        except (OSError, KeyError, RuntimeError, TypeError, ValueError, PermissionError, subprocess.TimeoutExpired) as exc:
            issues.append({"path": "auto_probe_existing_oa", "message": str(exc)[:400]})

    def specs(self) -> dict[str, StageSpec]:
        specs = self._configured_specs
        if specs is None:
            catalog = self._catalog()
            rows = catalog.get("stage_specs")
            if rows is None:
                builtin = Path(__file__).resolve().parents[2] / "workflows/stages/analog.json"
                rows = _read_stage_json(builtin)["stage_specs"]
            specs = {spec["id"]: spec for spec in rows}
        labels = dict(zip(STAGE_ORDER, ("Schematic", "Pre-Sim", "Layout", "DRC", "LVS", "PEX", "Post-Sim")))
        for stage, spec in specs.items():
            validate_contract("StageSpec", spec)
            if stage != spec["id"] or labels.get(stage) != spec["label"]:
                raise ValueError("Stage catalog labels do not match stage IDs")
        return specs

    def _checkpoint(self, run_id):
        return self.root / "runs" / identifier(run_id) / "stages" / "checkpoint.json"

    def _session_path(self, session_id):
        validate_contract("Id", session_id)
        return self.sessions / (digest(session_id) + ".json")

    def _transaction(self):
        # Short transactions serialize the session index and target reservations
        # with per-run cursor updates. Native dispatch never holds this lock.
        return _stage_lock(self.sessions / ".lock")

    def _driver(self, run_id):
        return _stage_lock(self._checkpoint(run_id).with_name(".driver.lock"), blocking=False)

    def _load(self, run_id):
        path = self._checkpoint(run_id)
        if not path.is_file():
            return None
        state = _read_stage_json(path, _CHECKPOINT_LIMIT)
        if interaction := state["plan"].get("interaction"):
            state["control"]["interaction"] = interaction
        if "requested_stages" not in state["control"]:
            state["control"].update(_stage_scope(state["plan"]["stages"], state["publications"]))
            if ref := state["control"]["publication"]:
                try:
                    state["control"]["published_outputs"] = self._publication(ref)["outputs"]
                except (KeyError, OSError, ValueError, ValidationError):
                    pass
        return state

    def _save(self, state):
        control = state["control"]
        validate_contract("StageControl", control)
        _write_stage_json(self._checkpoint(control["run_id"]), state)
        return dict(control)

    def _change(self, state, *, bump=False, **fields):
        control = state["control"]
        clear_layout = "layout_acceptance" in control and fields.get("status") in {
            "entry_pending", "ready", "running", "awaiting_card", "blocked",
        }
        clear_recovery = "recovery" in control and fields.get("status") in {"entry_pending", "ready", "running"}
        if bump or clear_layout or clear_recovery or any(control.get(key) != value for key, value in fields.items()):
            if clear_layout:
                control.pop("layout_acceptance")
            if clear_recovery:
                control.pop("recovery")
            control.pop("signoff_bundle", None)
            if fields.get("status") != "blocked":
                control.pop("reason_detail", None)
            control.update(fields)
            control["cursor_version"] += 1
        return self._save(state)

    def _check_cursor(self, run_id, cmd):
        cmd = _normalize_session_alias(cmd)
        if "session_id" not in cmd:
            raise ValueError("session_id is required (pass session_id from compose; stage_run_id is accepted as an alias)")
        state = self._load(run_id)
        if state is None or state["control"]["session_id"] != cmd["session_id"]:
            raise KeyError("Stage run is not bound to this session")
        control = state["control"]
        if "start_stage" in cmd or "stop_stage" in cmd:
            stages = state["plan"]["stages"]
            expected = {"start_stage": stages[0], "stop_stage": stages[-1]}
            for key, value in expected.items():
                if key in cmd and cmd[key] != value:
                    raise StageConflict(f"{key} does not match the frozen stage range")
        if "expected_version" in cmd and cmd["expected_version"] != control["cursor_version"]:
            raise StageConflict("Stage cursor version has changed")
        return state

    def _index_session(self, state):
        control = state["control"]
        _write_stage_json(self._session_path(control["session_id"]), {
            "session_id": control["session_id"], "active_run_id": control["run_id"],
            "plan_sha256": control["plan_sha256"],
        })

    def _detach_cancelled_session_index(self, old_control):
        old_path = self._session_path(old_control["session_id"])
        if not old_path.is_file():
            return
        try:
            index = _read_stage_json(old_path)
        except (OSError, ValueError):
            return
        if (index.get("active_run_id") == old_control["run_id"]
                and index.get("plan_sha256") == old_control["plan_sha256"]):
            old_path.unlink(missing_ok=True)

    def _checkpoints(self):
        for path in self.root.glob("runs/*/stages/checkpoint.json"):
            yield _read_stage_json(path, _CHECKPOINT_LIMIT)

    def _session_state(self, session_id):
        path = self._session_path(session_id)
        state = None
        if path.is_file():
            index = _read_stage_json(path)
            state = self._load(index["active_run_id"])
            if state is None or (session_id, index["plan_sha256"]) != (
                    state["control"]["session_id"], state["control"]["plan_sha256"]):
                raise StageConflict("Stage session index disagrees with its checkpoint")
            if state["control"]["status"] not in _PLAN_ENDED:
                return state
        # A crash can leave a newly bound checkpoint newer than an absent or
        # settled index. Never use the index alone as authorization.
        candidates = (item for item in self._checkpoints() if item["control"]["session_id"] == session_id)
        newest = max(candidates, key=lambda item: item["created_at"], default=None)
        if newest is not None and (state is None or newest["created_at"] > state["created_at"]):
            self._index_session(newest)
            return self._load(newest["control"]["run_id"])
        return state

    def resolve_session(self, session_id: str) -> StageControl | None:
        with self._transaction():
            state = self._session_state(session_id)
            return _control_view(state["control"]) if state else None

    def status(self, run_id: str, *, session_id: str) -> StageControl:
        with self._transaction():
            return _control_view(self._check_cursor(run_id, {"session_id": session_id})["control"])

    def dashboard_progress(self, run_id: str) -> dict:
        """Read an atomic checkpoint without advancing the stage or rebuilding the session index."""
        run_id = identifier(run_id)
        result = {"plan_sha256": None, "cursor_version": None, "status": "no_checkpoint",
                  "stages": [{"id": stage, "status": "unselected"} for stage in STAGE_ORDER],
                  "comparisons": [], "comparison_source": None}
        try:
            with open_owned(self.root, f"runs/{run_id}/stages/checkpoint.json") as (stream, size):
                if not 0 < size <= _CHECKPOINT_LIMIT:
                    raise ValueError("Stage checkpoint exceeds its read limit")
                raw = stream.read(size + 1)
            if len(raw) != size:
                raise ValueError("Stage checkpoint changed during read")
            state = json.loads(raw, parse_constant=_reject_constant)
            return self._dashboard_checkpoint(result, state, run_id)
        except FileNotFoundError:
            return result
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            return {**result, "status": "checkpoint_unavailable"}

    def _dashboard_checkpoint(self, result, state, run_id):
        control = state["control"]
        if control["run_id"] != run_id:
            raise ValueError("Checkpoint belongs to another run")
        requested = control.get("requested_stages", state["plan"]["stages"])
        publications = state["publications"]
        published_attempts = {}
        for item in reversed(state["history"]):
            stage = item["stage"]
            if stage in publications and item["record"].get("draft") == publications[stage]:
                published_attempts.setdefault(stage, item)
                if len(published_attempts) == len(publications):
                    break

        ctx = ToolContext(run_id, "", self.root, self.settings)
        current = control["stage"]
        control_status = control["status"]
        reasons = control["reasons"]
        record = state.get("record") or {}
        if control_status == "running":
            execution_status = None
            if active_job_id := control.get("active_job_id"):
                execution_status = self.engine.state.run_job_status(run_id, active_job_id)
            elif pending := record.get("pending"):
                try:
                    job = self._pending_job(pending, run_id)
                except StageConflict:
                    control_status, reasons = "reconcile_required", [*reasons, "dispatch_identity_unavailable"]
                else:
                    execution_status = job["status"] if job else None
            if execution_status == "interrupted":
                control_status, reasons = "reconcile_required", [*reasons, "job_interrupted"]
        post_report = record.get("candidate_post_report") if current == "post_sim" else None
        comparison_source = "candidate" if post_report else None
        if (best := control.get("best_so_far")) and best.get("waiver") and control_status == "stopped":
            post_report = best["post_report"]
            comparison_source = "accepted_with_waiver"
        stages = []
        for stage in STAGE_ORDER:
            status = "pending" if stage in requested else "unselected"
            attempt, gates, fields = None, {}, {}
            if stage in requested and stage in publications:
                ref = publications[stage]
                prior = published_attempts.get(stage, {})
                attempt, gates = prior.get("attempt"), prior.get("record", {}).get("gates", {})
                status = "published"
                if not gates or stage == "post_sim":
                    try:
                        if ref["run_id"] != run_id:
                            raise ValueError("Publication belongs to another run")
                        publication = self._check_publication(ref, read_json_artifact(ctx, ref))
                        if (publication["stage"], publication["plan_sha256"]) != (stage, control["plan_sha256"]):
                            raise ValueError("Publication belongs to another stage plan")
                        attempt, gates = publication["attempt"], publication
                        if stage == "post_sim":
                            post_report = publication["outputs"]["post_report"]
                            comparison_source = "published"
                    except (OSError, KeyError, TypeError, ValueError, ValidationError):
                        fields["publication_evidence"] = "unavailable"
                        if stage == "post_sim":
                            post_report, comparison_source = None, "unavailable"
            elif stage in requested and stage == current:
                attempt, gates = control["attempt"], record.get("gates", {})
                if control_status == "running":
                    status = "active"
                elif control_status not in {"entry_pending", "ready"}:
                    status = "blocked"
                fields = {"control_status": control_status, "reasons": reasons,
                          "reason_detail": control.get("reason_detail"),
                          "recovery_required": control_status == "reconcile_required"}
            stages.append({"id": stage, "status": status, "attempt": attempt,
                           **{name: gates.get(name, {}).get("status") for name in ("gate1", "gate2")},
                           **fields})

        comparisons = []
        if post_report:
            try:
                if post_report["run_id"] != run_id:
                    raise ValueError("Post-Sim report belongs to another run")
                ctx.artifact_job = self.engine.state.job
                report = read_json_artifact(ctx, post_report)
                comparisons = [self._dashboard_comparison(row) for row in comparison_rows(report)]
            except (OSError, KeyError, TypeError, ValueError, ValidationError):
                comparison_source = "unavailable"
        return {**result, "plan_sha256": control["plan_sha256"], "cursor_version": control["cursor_version"],
                "status": control_status, "stages": stages, "comparisons": comparisons,
                "comparison_source": comparison_source}

    @staticmethod
    def _dashboard_comparison(row):
        metric = row["metric"]
        result = {key: row.get(key) for key in ("point", "comparison_status", "delta_abs", "delta_unit",
                                               "delta_rel", "delta_margin", "transition", "reasons")}
        result["metric"] = {key: metric[key] for key in ("id", "unit", "limit")}
        for side in ("pre", "post"):
            measurement = row[side]
            result[side] = {key: measurement.get(key) for key in ("value", "status", "unit")}
            result[f"{side}_margin"] = (measure_limit(measurement["value"], metric["limit"])[1]
                                         if row["comparison_status"] == "evaluated" else None)
        return result

    def _artifact(self, ref, *, ledger=True):
        validate_contract("ArtifactRef", ref)
        directory = collected_artifact_root(self.settings, ref, lookup=self.engine.state.job if ledger else None)
        with verified_artifact(directory, ref):
            return directory / ref["path"]

    def _artifact_json(self, ref, *, ledger=True):
        return _read_stage_json(self._artifact(ref, ledger=ledger))

    @staticmethod
    def _write_record(ctx, kind, filename, data):
        path = ctx.work_dir / "stage-evidence" / filename
        _write_stage_json(path, data)
        return _stage_file_ref(path, run_id=ctx.run_id, job_id=ctx.job_id,
                               local_dir=ctx.work_dir, kind=kind,
                               host_id=getattr(ctx.settings, "effective_host_id", ctx.settings.ssh_alias))

    @staticmethod
    def _requirements(plan, spec, compare):
        stage = spec["id"]
        roles = list(spec["required_roles"])
        if stage == "lvs" and "drc" in plan["stages"]:
            roles.append("drc_receipt")
        if (stage == "post_sim" and compare) or (stage == "layout" and plan["options"].get(stage, {}).get("require_pre_baseline")):
            roles.append("pre_baseline")
        return roles

    def _resolve_plan(self, plan, specs, compare, bindings, issues):
        resolutions = {}
        order = plan["stages"]
        for index, stage in enumerate(order):
            sources = {}
            for role in self._requirements(plan, specs[stage], compare):
                if (role == "tb_snapshot" and stage == "pre_sim" and "schematic" in order[:index]
                        and role not in plan["external"]
                        and plan["options"].get(stage, {}).get("tool", "virtuoso_maestro") == "virtuoso_maestro"):
                    continue
                producer = next((name for name in reversed(order[:index]) if role in specs[name]["emitted_roles"]), None)
                if producer is None:
                    if any(role in specs[name]["emitted_roles"] for name in order[index + 1:]):
                        issues.append({"path": "stages", "message": f"invalid_order: {stage} requires {role} from an earlier stage"})
                    elif role not in plan["external"]:
                        issues.append({"path": f"external.{role}", "message": f"missing_required_roles: {stage} requires {role}"})
                sources[role] = producer
            for role in specs[stage].get("optional_inputs", ()):
                producer = next((s for s in reversed(order[:index]) if role in specs[s]["emitted_roles"]), None)
                if producer or role in plan["external"]:
                    sources[role] = producer
            if stage == "pex":
                drc_prod = next((s for s in reversed(order[:index]) if "drc_receipt" in specs[s]["emitted_roles"]), None)
                if drc_prod is not None or "drc_receipt" in plan["external"]:
                    sources.setdefault("drc_receipt", drc_prod)
            if stage == "pre_sim" and plan["options"].get(stage, {}).get("tool") != "virtuoso_pre_sim_size":
                cdl = next((name for name in reversed(order[:index]) if "cdl" in specs[name]["emitted_roles"]), None)
                if cdl is not None or "cdl" in plan["external"]:
                    sources["cdl"] = cdl
            if stage == "layout" and {"layout_rev", "gds"} <= bindings.keys():
                try:
                    layout = _read_stage_json(bindings["layout_rev"])
                    if layout.get("gds") == plan["external"]["gds"]:
                        sources.update(layout_rev=None, gds=None)
                except (OSError, ValueError) as exc:
                    issues.append({"path": "external.layout_rev", "message": str(exc)})
            resolutions[stage] = sources
        return resolutions

    def _reserve(self, state, *, current_job):
        control = state["control"]
        for prior in self._checkpoints():
            previous = prior["control"]
            if previous["run_id"] == control["run_id"] or previous["status"] in _PLAN_ENDED:
                continue
            if prior["plan"]["scope_id"] == state["plan"]["scope_id"]:
                raise StageConflict("Stage scope already has an active run")
            if _targets_conflict(prior["targets"], state["targets"]):
                raise StageConflict("Stage write target is reserved by a different run")
        # A standalone job that passed its handler admission before this lock
        # was acquired owns its target until the job becomes terminal.
        with self.engine.state.connect() as db:
            running = db.execute("SELECT * FROM jobs WHERE status IN ('running', 'cancel_requested')").fetchall()
        for row in running:
            if row["id"] == current_job:
                continue
            job = self.engine.state._decode(row)
            if self._dispatch_conflict(state, job["tool"], job["arguments"], job["run_id"]):
                raise StageConflict("A running job already owns the stage scope or write target")

    def _intent_fields(self, role):
        definition = self.engine.tools.get(INTENT_TOOLS[role])
        required = definition.input_schema.get("required", []) if definition else []
        if role == "layout_intent":
            required = [field for field in required if field not in {"lib", "cell", "action", "sch_view"}]
        return required

    def _inline_intents(self, plan, bindings, sources, ctx, issues):
        documents = {role: ref["value"] for role, ref in plan["external"].items() if "value" in ref}
        for stage in ("schematic", "layout"):
            role = f"{stage}_intent"
            if role not in documents:
                continue
            path = f"external.{role}.value"
            if stage not in sources:
                issues.append({"path": path, "message": f"select the {stage} stage to supply this intent"})
                continue
            intent = documents[role]
            raw_arguments = plan["options"].get(stage, {}).get("arguments", {})
            arguments = dict(raw_arguments) if isinstance(raw_arguments, dict) else {}
            tool = plan["options"].get(stage, {}).get("tool", INTENT_TOOLS[role])
            definition = self.engine.tools.get(tool)
            try:
                for key in arguments.keys() & intent.keys():
                    if arguments[key] != intent[key]:
                        issues.append({"path": f"options.{stage}.arguments.{key}",
                                       "message": f"conflicts with {path}.{key}"})
                arguments.update(intent)
                if stage == "layout":
                    if sources[stage]["schematic_rev"] == "schematic":
                        scheme = documents.get("schematic_intent", {})
                        if "schematic_intent" in bindings:
                            scheme = _read_stage_json(bindings["schematic_intent"])
                        scheme = scheme.get("arguments", scheme)
                    elif sources[stage]["schematic_rev"] is None and "schematic_rev" in bindings:
                        scheme = self._revision({"schematic_rev": _read_stage_json(bindings["schematic_rev"])},
                                                "schematic_rev")
                    else:
                        # An upstream sizing result can select the final revision.
                        # The layout entry binds and validates it after publication.
                        scheme = {}
                    for key in ("lib", "cell"):
                        if key in scheme:
                            _bind_arguments(arguments, {key: scheme[key]})
                    arguments.setdefault("action", "check_binding")
                    if tool == "virtuoso_vxl":
                        arguments = _filter_vxl_action_args(arguments)
                if definition is None:
                    raise ValueError(f"{tool} is unavailable")
                native_issues = schema_issues(Draft202012Validator(definition.input_schema), arguments, path)
                if stage == "layout":
                    native_issues = [issue for issue in native_issues if issue["message"] != "required"
                                     or issue["path"] not in {f"{path}.lib", f"{path}.cell"}]
                elif tool == "virtuoso_schematic_draw" and {"lib", "cell"} <= arguments.keys():
                    deferred = {f"{path}.devices"} if "pins" in arguments else set()
                    if "lib" in plan:
                        deferred.update((f"{path}.pins", f"{path}.devices"))
                    native_issues = [issue for issue in native_issues if issue["message"] != "required"
                                     or issue["path"] not in deferred]
                issues.extend(native_issues)
                if native_issues:
                    continue
                if stage == "schematic" and (tool != "virtuoso_schematic_draw" or {"pins", "devices"} <= arguments.keys()):
                    self.engine.validate(tool, arguments, ctx.principal)
                elif stage == "layout" and {"lib", "cell"} <= arguments.keys():
                    self.engine.validate(tool, arguments, ctx.principal)
            except (OSError, KeyError, ValueError, PermissionError) as exc:
                issues.append({"path": path, "message": str(exc)})
        for role, intent in documents.items():
            if len(canonical(intent).encode("utf-8")) > MAESTRO_CONFIG_LIMIT // 2:
                issues.append({"path": f"external.{role}.value", "message": "exceeds 2 MiB; use a verified ArtifactRef"})
        return documents

    def _compose_defaults(self, plan, specs, issues, *, legacy_run_id=None):
        plan = copy.deepcopy(plan)
        default_interaction = "autopilot" if os.environ.get("EDA_HEADLESS_STAGE_INTERACTION") == "autopilot" else "interactive"
        plan.setdefault("interaction", default_interaction)
        external = plan.setdefault("external", {})
        options = plan.setdefault("options", {})
        if alias := external.pop("post_sim_policy", None):
            if external.setdefault("post_policy", alias) != alias:
                issues.append({"path": "external.post_sim_policy", "message": "conflicts with external.post_policy"})
        if "lib" in plan:
            mid_pipeline_target = "schematic" not in specs and {"schematic_rev", "pin_contract"} <= external.keys()
            if "schematic" not in specs and not mid_pipeline_target:
                issues.append({"path": "lib", "message": "lib and cell require the schematic stage without an external schematic_intent"})
            elif any(plan[key] in {".", ".."} for key in ("lib", "cell")):
                issues.append({"path": "lib", "message": "lib and cell must name an OA target"})
            elif "schematic_intent" in external:
                intent_ref = external["schematic_intent"]
                intent_val = intent_ref.get("value") if isinstance(intent_ref, dict) else None
                if isinstance(intent_val, dict):
                    conflict = False
                    for key in ("lib", "cell"):
                        if key in intent_val and intent_val[key] != plan[key]:
                            issues.append({
                                "path": key,
                                "message": f"{key} conflicts with external.schematic_intent.value.{key}",
                            })
                            conflict = True
                    if not conflict:
                        for key in ("lib", "cell"):
                            intent_val.setdefault(key, plan[key])
                else:
                    issues.append({"path": "lib", "message": "lib and cell require the schematic stage without an external schematic_intent"})
            elif "schematic" in specs:
                external["schematic_intent"] = {"value": {key: plan[key] for key in ("lib", "cell")}}
        if "schematic" in specs:
            default_pdk = getattr(self.settings, "default_pdk", "") or ""
            pdk = plan.setdefault("pdk", default_pdk) if (legacy_run_id is not None and default_pdk) else plan.get("pdk")
            if pdk is None:
                documents = [entry.get("arguments") for entry in options.values()]
                for role in ("layout_intent", "drc_policy", "lvs_policy", "pex_policy", "post_policy"):
                    if ref := external.get(role):
                        try:
                            document = ref["value"] if "value" in ref else self._artifact_json(ref)
                        except (OSError, KeyError, TypeError, ValueError, ValidationError):
                            continue  # Normal compose validation reports an invalid artifact.
                        if isinstance(document, dict):
                            documents.extend((document, document.get("arguments")))
                known = set(list_pdks())
                candidates = {document["pdk"] for document in documents if isinstance(document, dict)
                              and document.get("pdk") in known}
                if len(candidates) > 1:
                    issues.append({"path": "pdk", "message": "conflicting process declarations in stage inputs"})
                elif candidates:
                    pdk, = candidates
                    plan["pdk"] = pdk
            post_args = options.get("post_sim", {}).get("arguments", {})
            compare = "pre_sim" in specs and not {"test_plan", "tb_snapshot"} & external.keys()
            if isinstance(post_args, dict):
                compare = post_args.get("compare", compare)
            scope, default_layout, pex_policy = {}, {}, {}
            if pdk is not None:
                config = get_pdk_config(pdk)
                scope = {"pdk": pdk, "stack": config["default_metal_stack"],
                         "config_sha256": config["config_sha256"]}
            if legacy_run_id is not None:
                # Reproduce the old plan fingerprint when checking an existing checkpoint.
                layout_args = options.get("layout", {}).get("arguments", {})
                layout_args = layout_args if isinstance(layout_args, dict) else {}
                reuse = {"layout_rev", "gds"} <= external.keys()
                action = layout_args.get("action", "check_binding" if reuse else "gen_from_source")
                default_layout = {"action": action, "pdk": pdk}
                if action == "gen_from_source" and "layout_view" not in layout_args:
                    default_layout["layout_view"] = f"layout_{digest(legacy_run_id)[:12]}"
                scope["block_mode"] = True
                if dspf := config.get("dspf"):
                    pex_policy = {"rc_corner": dspf["rc_corners"][0], "mode": dspf["modes"][0]}
                schematic = external.get("schematic_intent", {}).get("value", {})
                compare = (not options and "test_plan" not in external and "pre_sim" in specs
                           and set(schematic) == {"lib", "cell", "pins"})
            defaults = {"layout": ("layout_intent", default_layout), "drc": ("drc_policy", scope),
                        "lvs": ("lvs_policy", scope), "pex": ("pex_policy", {**scope, **pex_policy}),
                        "post_sim": ("post_policy", {**scope, "compare": compare})}
            for stage, (role, value) in defaults.items():
                if stage in specs:
                    external.setdefault(role, {"value": value})
            if "pre_sim" in specs or "post_sim" in specs:
                external.setdefault("test_plan", {"value": {}})
        for schematic in (external.get("schematic_intent", {}).get("value", {}),
                          options.get("schematic", {}).get("arguments", {})):
            if not isinstance(schematic, dict):
                continue
            if isinstance(schematic.get("pins"), list):
                for index, pin in enumerate(schematic["pins"]):
                    if isinstance(pin, str):
                        name, separator, direction = pin.rpartition(":")
                        schematic["pins"][index] = ({"name": name.strip(), "direction": direction.strip()}
                                                     if separator else {"name": pin.strip()})
            if "symbol_shape" in schematic:
                shape = schematic.pop("symbol_shape")
                symbol = schematic.setdefault("symbol", {"shape": shape})
                if not isinstance(symbol, dict) or symbol.setdefault("shape", shape) != shape:
                    issues.append({"path": "external.schematic_intent.value.symbol_shape", "message": "conflicts with symbol.shape"})
        if "layout" in specs:
            layout = options.setdefault("layout", {})
            intent = external.get("layout_intent", {}).get("value", {})
            if "completion_target" in intent:
                target = intent.pop("completion_target")
                if layout.setdefault("completion_target", target) != target:
                    issues.append({"path": "external.layout_intent.value.completion_target",
                                   "message": "conflicts with options.layout.completion_target"})
            default = specs["layout"].get("completion_target", DEFAULT_LAYOUT_COMPLETION)
            target = layout.setdefault("completion_target", default)
            issues.extend(schema_issues(Draft202012Validator(schema_for("LayoutCompletionTarget")),
                                       target, "options.layout.completion_target"))
        return plan

    @staticmethod
    def _capture_from_points(test_plan):
        if "maestro_capture" in test_plan or "site_models" not in test_plan:
            return None
        candidates = [*test_plan.get("expected_points", ()),
                      *(spec.get("point") for spec in test_plan.get("specs", ()))]
        points = {digest(point): point for point in candidates
                  if isinstance(point, dict) and _POINT_KEY_FIELDS <= point.keys()}
        return ({"points": list(points.values()), "measurements": test_plan.get("measurements", {}),
                 "site_models": test_plan["site_models"]} if points else None)

    @staticmethod
    def _normalize_capture_point(point, *, partial=False):
        if not isinstance(point, dict) or "conditions" not in point:
            return point
        point = dict(point)
        conditions = point.pop("conditions")
        if (not isinstance(conditions, dict) or set(conditions) != {"parameters", "sections"}
                or not isinstance(conditions["parameters"], dict)
                or any(not isinstance(value, str) for value in conditions["parameters"].values())
                or not isinstance(conditions["sections"], list)
                or any(not isinstance(section, str) for section in conditions["sections"])):
            raise ValueError("Point conditions require a parameter string map and an ordered list of model sections")
        if point.setdefault("conditions_sha256", digest(conditions)) != digest(conditions):
            raise ValueError("Point conditions disagree with the supplied fingerprint")
        if not partial or _POINT_KEY_FIELDS - {"coordinates"} <= point.keys():
            point.setdefault("coordinates", {})
        if not partial:
            validate_native("common", "PointKey", point)
        return point

    _VSOURCE_POS_TERM_RE = re.compile(r"^/?v[\w.]*:(?:p|plus|1)$", re.I)

    @classmethod
    def _vsource_instances(cls, tb_plan) -> set[str]:
        if not isinstance(tb_plan, Mapping):
            return set()
        schematic = tb_plan.get("schematic")
        devices = schematic.get("devices") if isinstance(schematic, Mapping) else tb_plan.get("devices")
        if not isinstance(devices, list):
            return set()
        names: set[str] = set()
        for dev in devices:
            if not isinstance(dev, Mapping):
                continue
            master = str(dev.get("master", "")).strip().casefold()
            cell = master.rsplit("/", 1)[-1]
            if master in {"analoglib/vdc", "analoglib/vsource"} or cell in {"vdc", "vsource"}:
                name = str(dev.get("name", "")).strip()
                if name:
                    names.add(name.casefold())
        return names

    @classmethod
    def _spec_has_nonnegative_lower(cls, spec) -> bool:
        if not isinstance(spec, Mapping):
            return False
        limit = spec.get("limit")
        lower = None
        if isinstance(limit, list) and len(limit) == 2:
            lower = limit[0]
        elif isinstance(limit, Mapping):
            lower = limit.get("lower")
        return isinstance(lower, (int, float)) and not isinstance(lower, bool) and math.isfinite(lower) and lower >= 0

    @classmethod
    def _normalize_idd_current_signs(cls, plan, measurements, *, tb_plan=None):
        """Freeze current_sign='entering_source' for voltage-source positive-terminal idd/icc specs with non-negative lower bounds."""
        if not isinstance(measurements, dict):
            return
        specs = plan.get("specs") or ()
        nonneg_ids = {spec.get("id") for spec in specs if cls._spec_has_nonnegative_lower(spec) and spec.get("id")}
        if not nonneg_ids:
            return
        vsource_names = cls._vsource_instances(plan.get("tb_plan"))
        if tb_plan is not None:
            vsource_names |= cls._vsource_instances(tb_plan)
        updated_shas: dict[str, tuple[str, str]] = {}
        for metric_id, definition in measurements.items():
            if metric_id not in nonneg_ids or not isinstance(definition, dict):
                continue
            if definition.get("kind") not in {"idd", "icc"} or "current_sign" in definition:
                continue
            signal = str(definition.get("signal") or "").strip()
            is_vsrc_pos = bool(cls._VSOURCE_POS_TERM_RE.match(signal))
            if not is_vsrc_pos and ":" in signal:
                inst, _, term = signal.removeprefix("/").rpartition(":")
                if inst.casefold() in vsource_names and term.casefold() in {"p", "plus", "1"}:
                    is_vsrc_pos = True
            if is_vsrc_pos:
                old_sha = digest(definition)
                definition["current_sign"] = "entering_source"
                updated_shas[metric_id] = (old_sha, digest(definition))
        if updated_shas:
            for spec in specs:
                if not isinstance(spec, dict):
                    continue
                pair = updated_shas.get(spec.get("id"))
                if pair and spec.get("definition_sha256") == pair[0]:
                    spec["definition_sha256"] = pair[1]

    def _normalize_test_plan(self, plan, pdk, *, incremental=False, tb_plan=None):
        if "maestro_capture" in plan:
            return plan, None
        plan = copy.deepcopy(plan)
        if "expected_points" in plan:
            plan["expected_points"] = [self._normalize_capture_point(point) for point in plan["expected_points"]]
        measurements = plan.get("measurements", {})
        self._normalize_idd_current_signs(plan, measurements, tb_plan=tb_plan)
        for spec in plan.get("specs", ()):
            definition = measurements.get(spec.get("id"))
            if "point" in spec:
                point = self._normalize_capture_point(spec["point"], partial=True)
                if isinstance(point, str) or isinstance(point, dict) and not _POINT_KEY_FIELDS <= point.keys():
                    candidates = _metric_point_candidates(point, plan.get("expected_points", ()), definition)
                    if incremental and not candidates:
                        raise EntryBlocked("test_plan_points_required",
                                           f"Supply an expected point for metric {spec.get('id')!r}")
                    if len(candidates) != 1:
                        raise ValueError(f"Metric {spec.get('id')!r} must match one expected point. "
                                         "Specify its analysis, corner or coordinates.")
                    point = candidates[0]
                spec["point"] = point
            if isinstance(limit := spec.get("limit"), list) and len(limit) == 2:
                spec["limit"] = {"lower": limit[0], "upper": limit[1], "lower_closed": True, "upper_closed": True}
            spec.setdefault("epsilon", 1e-9)
            spec.setdefault("weight", 1)
            if isinstance(definition, dict) and "unit" in definition:
                spec.setdefault("unit", definition["unit"])
                spec.setdefault("definition_sha256", digest(definition))
            if incremental and {"id", "point", "limit"} <= spec.keys() and not {
                    "unit", "definition_sha256"} <= spec.keys():
                raise EntryBlocked("test_plan_measurements_required",
                                   f"Supply a measurement definition with a unit for {spec['id']!r}")
            validate_native("common", "MetricSpec", spec)
        if "site_models" in plan or not pdk or not (plan.get("expected_points") or plan.get("specs")):
            return plan, None
        stack = get_pdk_config(pdk)["default_metal_stack"]
        models = self.settings.native_spectre_admissions.get(f"{pdk}/{stack}", {}).get("models")
        if models is not None and (
                not isinstance(models, dict) or not 1 <= len(models) <= 128
                or any(not Path(path).is_absolute() or not isinstance(sha, str) or not SHA256.fullmatch(sha)
                       for path, sha in models.items())):
            raise ValueError("Configured Spectre site model fingerprints are invalid")
        return plan, models

    @classmethod
    def _point_defaults(cls, plan, options, pdk, *, incremental=False):
        """Bind abbreviated capture points to the generated Maestro setup."""
        cls._normalize_idd_current_signs(plan, plan.get("measurements", {}), tb_plan=options.get("tb_plan"))
        points = plan.get("expected_points", ())
        abbreviated = [point for point in points if not {"conditions", "conditions_sha256"} & point.keys()]
        if not abbreviated:
            return
        bench = _merge_options(plan.get("tb_plan", {}), options.get("tb_plan", {}))
        setup = dict(bench.get("maestro", {}))
        arguments = options.get("arguments", {})
        if arguments.get("action") != "run":
            _bind_arguments(setup, arguments)
        if not pdk or setup.get("sweeps") or setup.get("model_files"):
            raise ValueError("Supply explicit capture conditions for sweeps, multiple models or an unknown PDK")
        preset = get_pdk_config(pdk)["spectre"]
        tests = {test["name"]: test for test in setup.get("tests", [])}
        corners = {
            (corner if isinstance(corner, str) else corner["name"]): ({"name": corner} if isinstance(corner, str) else corner)
            for corner in setup.get("corners", [])
        }
        for point in abbreviated:
            test, name = tests.get(point.get("test")), point.get("corner")
            corner = corners.get(name, {})
            section = corner.get("section") or preset.get("corners", {}).get(name)
            section = resolve_model_section(preset, setup.get("model_file", preset["model_file"]), section)
            if incremental and test is None and section is not None and isinstance(point.get("test"), str):
                raise EntryBlocked("maestro_capture_test_required",
                                   f"Use prepare with stage_options.tb_plan.maestro.tests to supply Maestro test "
                                   f"{point['test']!r}. The configured execution host supplies Spectre site models automatically.")
            if test is None or section is None:
                raise ValueError("Abbreviated capture points need a configured Maestro test and a registered corner")
            parameters = {**design_variables(setup, "vars"), **design_variables(test, "test vars"),
                          **corner.get("vars", {})}
            parameters["temperature"] = corner.get("temperature", parameters.get("temperature", "27"))
            point["conditions"] = {"parameters": {key: str(value) for key, value in parameters.items()},
                                   "sections": [section]}

    def _legacy_compose_sha(self, original, existing, layout, run_id):
        specs = existing["specs"]
        legacy = self._compose_defaults(original, specs, [], legacy_run_id=run_id)
        if layout is not None:
            legacy["options"]["layout"]["completion_target"] = layout["completion_target"]
        supplied = original.get("external", {})
        frozen = existing["plan"]["external"]
        for role in ("drc_policy", "lvs_policy", "pex_policy", "post_policy"):
            if role in supplied or (role == "post_policy" and "post_sim_policy" in supplied):
                continue
            if role not in legacy["external"] or role not in frozen:
                continue
            # Use the checkpoint policy to identify the historical registry.
            # An explicitly chosen PEX mode is still part of the request.
            ref = frozen[role]
            policy = ref["value"] if "value" in ref else self._artifact_json(ref)
            config_hash = policy.get("config_sha256")
            historical = _LEGACY_PDK_POLICY_DEFAULTS.get(config_hash)
            if historical is None or historical["pdk"] != legacy.get("pdk"):
                continue
            defaults = {**legacy["external"][role]["value"], "stack": historical["stack"], "config_sha256": config_hash}
            if role == "pex_policy":
                defaults.update(mode=historical["mode"], rc_corner=historical["rc_corner"])
            legacy["external"][role] = {"value": defaults}
        site_models = None
        if {"pre_sim", "post_sim"} <= specs.keys() and (ref := legacy["external"].get("test_plan")):
            plan = ref["value"] if "value" in ref else self._artifact_json(ref)
            normalized, site_models = self._normalize_test_plan(plan, legacy.get("pdk"))
            if capture := self._capture_from_points(normalized):
                normalized = {**normalized, "maestro_capture": capture}
            if normalized != plan:
                legacy["external"]["test_plan"] = {"value": normalized}
        return digest({"plan": legacy, "specs": specs, **({"site_models": site_models} if site_models else {})})

    def _preflight_compose_locks(self, plan, ctx, request_sha):
        """Fail fast on active session, scope, or known write-target conflicts before remote OA probing."""
        known_targets = _dispatch_targets(plan.get("options", {}), self.root)
        if isinstance(plan.get("lib"), str) and isinstance(plan.get("cell"), str):
            known_targets.add(f"oa:{plan['lib'].strip().casefold()}/{plan['cell'].strip().casefold()}")
        for ref in (plan.get("external") or {}).values():
            if isinstance(ref, Mapping) and "value" in ref:
                known_targets.update(_dispatch_targets(ref["value"], self.root))
        with self._transaction():
            existing = self._load(ctx.run_id)
            if existing:
                control = existing["control"]
                if control["session_id"] != plan["session_id"]:
                    if not _is_confirmed_cancelled(existing):
                        raise KeyError("Stage run is not bound to this session")
                else:
                    if existing.get("compose_sha256") == request_sha:
                        self._session_state(plan["session_id"])
                        return existing["control"]
                    return None
            active = self._session_state(plan["session_id"])
            if active and active["control"]["status"] not in _PLAN_ENDED:
                raise StageConflict("Stage session already owns an active run")
            for prior in self._checkpoints():
                previous = prior["control"]
                if previous["run_id"] == ctx.run_id or previous["status"] in _PLAN_ENDED:
                    continue
                if prior["plan"]["scope_id"] == plan["scope_id"]:
                    raise StageConflict("Stage scope already has an active run")
                if known_targets and _targets_conflict(prior["targets"], known_targets):
                    raise StageConflict("Stage write target is reserved by a different run")
            return None

    def compose(self, plan: ComposeArgs, ctx) -> StageControl:
        # Phase 2 callers may provide explicit inclusive bounds while older
        # clients continue to send ``stages``. Normalize the aliases before
        # validating the stable ComposeArgs contract.
        if isinstance(plan, dict):
            plan = _normalize_session_alias(plan)
        if isinstance(plan, dict) and ("start_stage" in plan or "stop_stage" in plan):
            plan = copy.deepcopy(plan)
            start = plan.get("start_stage") or "schematic"
            stop = plan.get("stop_stage") or start
            if start not in STAGE_ORDER or stop not in STAGE_ORDER or STAGE_ORDER.index(start) > STAGE_ORDER.index(stop):
                raise ComposeIntentError([{"path": "start_stage", "message": "start_stage must precede or equal stop_stage"}])
            selected = list(STAGE_ORDER[STAGE_ORDER.index(start):STAGE_ORDER.index(stop) + 1])
            if "stages" in plan and plan["stages"] != selected:
                raise ComposeIntentError([{"path": "stages", "message": "conflicts with start_stage/stop_stage"}])
            plan["stages"] = selected
        issues = schema_issues(Draft202012Validator(schema_for("ComposeArgs")), plan)
        if issues:
            raise ComposeIntentError(issues)
        validate_contract("Id", ctx.run_id)
        json.dumps(plan, allow_nan=False)
        limits = _run_limits(plan)
        available = self.specs()
        specs = {stage: available[stage] for stage in plan["stages"]}
        original = plan
        request_sha = digest(original)
        if list(specs) != [stage for stage in STAGE_ORDER if stage in specs]:
            issues.append({"path": "stages", "message": "invalid_order: stages must follow the canonical analog order"})
        if not issues:
            if idempotent := self._preflight_compose_locks(plan, ctx, request_sha):
                return idempotent
        self._auto_probe_existing_oa(plan, specs, ctx, issues)
        implicit_layout = {"schematic", "layout"} <= specs.keys() and "layout_intent" not in plan.get("external", {})
        plan = self._compose_defaults(plan, specs, issues)
        for name, options in plan["options"].items():
            if name not in specs:
                issues.append({"path": f"options.{name}", "message": "select this stage to supply options"})
            else:
                issues.extend(self._check_options(name, options, specs[name]))
        if plan["options"].get("pre_sim", {}).get("tool") == "virtuoso_pre_sim_size":
            definition = self.engine.tools.get("virtuoso_pre_sim_size")
            if definition and definition.stage_outputs:
                derived = [MATCHING_ROLE] if MATCHING_ROLE in specs["pre_sim"]["emitted_roles"] else []
                native = list(definition.stage_outputs)
                # A sized draft has a new OA identity. Export its own pins/CDL
                # when a later selected stage needs those revision-bound inputs.
                downstream = {role for stage in plan["stages"][plan["stages"].index("pre_sim") + 1:]
                              for role in specs[stage]["required_roles"]}
                available_exports = ("pin_contract", "cdl") if "virtuoso_export_stage_artifacts" in self.engine.tools else ("pin_contract",)
                exports = [r for r in available_exports if r in downstream and r not in native]
                specs["pre_sim"] = {**specs["pre_sim"], "emitted_roles": [*native, *exports, *derived]}
        bindings = {}
        for role, ref in plan["external"].items():
            if "value" not in ref:
                # Auto-probed local exports are written into this compose
                # job's evidence directory.  The manifest is sealed only
                # after the handler returns, so defer their verification to
                # the first prepare call.
                if ref.get("job_id") == ctx.job_id and role in {"gds", "cdl"}:
                    continue
                try:
                    bindings[role] = self._artifact(ref)
                except (OSError, KeyError, ValueError, ValidationError) as exc:
                    issues.append({"path": f"external.{role}", "message": str(exc)})
        if "layout" in specs and "layout_intent" in bindings:
            try:
                layout_intent = _read_stage_json(bindings["layout_intent"])
                if "completion_target" in layout_intent:
                    target = layout_intent["completion_target"]
                    layout = original.get("options", {}).get("layout", {})
                    if layout.get("completion_target", target) != target:
                        issues.append({"path": "external.layout_intent.completion_target",
                                       "message": "conflicts with options.layout.completion_target"})
                    plan["options"]["layout"]["completion_target"] = target
                    issues.extend(schema_issues(Draft202012Validator(schema_for("LayoutCompletionTarget")),
                                               target, "external.layout_intent.completion_target"))
            except (OSError, ValueError) as exc:
                issues.append({"path": "external.layout_intent", "message": str(exc)})
        compare = False
        for role in ("drc_policy", "lvs_policy", "pex_policy", "post_policy"):
            if role not in plan["external"]:
                continue
            try:
                policy = (_read_stage_json(bindings[role]) if role in bindings
                          else plan["external"][role].get("value", {}))
                issues.extend(self._policy_issues(plan.get("pdk"), role, policy))
                if role == "post_policy":
                    compare = policy.get("compare", policy.get("arguments", {}).get("compare", False)) is True
            except (OSError, TypeError, AttributeError, ValueError) as exc:
                issues.append({"path": f"external.{role}", "message": str(exc)})
        site_models = None
        if "test_plan" in plan["external"]:
            try:
                test_plan = (_read_stage_json(bindings["test_plan"]) if "test_plan" in bindings
                             else plan["external"]["test_plan"].get("value", {}))
                plan_issues = schema_issues(Draft202012Validator(schema_for("StageTestPlan")), test_plan, "external.test_plan")
                issues.extend(plan_issues)
                if isinstance(test_plan.get("tb_plan"), dict):
                    issues.extend(self._tb_plan_issues(test_plan["tb_plan"], "external.test_plan.tb_plan"))
                if not plan_issues and {"pre_sim", "post_sim"} <= specs.keys():
                    normalized, site_models = self._normalize_test_plan(
                        test_plan, plan.get("pdk"), tb_plan=plan["options"].get("pre_sim", {}).get("tb_plan"))
                    if normalized != test_plan:
                        plan["external"]["test_plan"] = {"value": normalized}
                        bindings.pop("test_plan", None)
                    test_plan = normalized
                    if capture := self._capture_from_points(test_plan):
                        plan["external"]["test_plan"] = {"value": {**test_plan, "maestro_capture": capture}}
                        bindings.pop("test_plan", None)
                elif not plan_issues and ({"pre_sim", "post_sim"} & specs.keys()):
                    normalized = copy.deepcopy(test_plan)
                    self._normalize_idd_current_signs(
                        normalized, normalized.get("measurements", {}),
                        tb_plan=plan["options"].get("pre_sim", {}).get("tb_plan"))
                    if normalized != test_plan:
                        plan["external"]["test_plan"] = {"value": normalized}
                        bindings.pop("test_plan", None)
            except (OSError, ValueError, ValidationError) as exc:
                issues.append({"path": "external.test_plan", "message": str(exc)})
        sources = self._resolve_plan(plan, specs, compare, bindings, issues)
        inline = self._inline_intents(plan, bindings, sources, ctx, issues)
        if plan["options"].get("post_sim", {}).get("delta_specs") and not compare:
            issues.append({"path": "options.post_sim.delta_specs", "message": "requires an enabled Post-Sim comparison policy"})
        if issues:
            role = next((role for role in INTENT_TOOLS if any(
                issue["path"].startswith(f"external.{role}") for issue in issues)), None)
            raise ComposeIntentError(issues, role=role, required=self._intent_fields(role) if role else ())
        plan_sha = digest({"plan": plan, "specs": specs, **({"site_models": site_models} if site_models else {}),
                           **({"implicit_layout": True} if implicit_layout else {})})
        with self._transaction():
            existing = self._load(ctx.run_id)
            rebind_cancelled = False
            if existing:
                control = existing["control"]
                if control["session_id"] != plan["session_id"]:
                    if _is_confirmed_cancelled(existing):
                        rebind_cancelled = True
                    else:
                        raise KeyError("Stage run is not bound to this session")
                else:
                    if (existing.get("compose_sha256") != request_sha and control["plan_sha256"] not in {
                            plan_sha, digest({"plan": original, "specs": existing["specs"]})}):
                        legacy_sha = None
                        if ("compose_sha256" not in existing and "lib" not in original
                                and original["stages"] == existing["plan"]["stages"]):
                            legacy_sha = self._legacy_compose_sha(original, existing,
                                                                  plan["options"].get("layout"), ctx.run_id)
                        if control["plan_sha256"] != legacy_sha:
                            raise StageConflict("Stage run already has a different frozen plan")
                    self._session_state(plan["session_id"])
                    return existing["control"]
            active = self._session_state(plan["session_id"])
            if active and active["control"]["status"] not in _PLAN_ENDED:
                raise StageConflict("Stage session already owns an active run")
            if rebind_cancelled:
                self._detach_cancelled_session_index(existing["control"])
            targets = _dispatch_targets(plan["options"], self.root)
            targets.update("file:" + str(path) for path in bindings.values())
            for role, path in bindings.items():
                if role not in {"gds", "cdl"}:
                    targets.update(_dispatch_targets(_read_stage_json(path), self.root))
            targets.update(_dispatch_targets(inline, self.root))
            control = {"schema_version": 1, "run_id": ctx.run_id, "session_id": plan["session_id"],
                       "plan_sha256": plan_sha, "cursor_version": 0, "stage": plan["stages"][0],
                       "interaction": plan["interaction"],
                       "attempt": 1, "status": "entry_pending", "stage_execution_status": "not_run",
                       "card": None, "reasons": [], "active_job_id": None, "publication": None,
                       **_stage_scope(plan["stages"], {})}
            schematic_document = plan.get("external", {}).get("schematic_rev", {}).get("value", {})
            if isinstance(schematic_document, Mapping) and isinstance(schematic_document.get("revision_sha256"), str):
                control["original_sch_sha256"] = schematic_document["revision_sha256"]
                control["after_sch_sha256"] = schematic_document["revision_sha256"]
            state = {"control": control, "created_at": time.time_ns(), "plan": plan, "specs": specs,
                     "compose_sha256": request_sha, "compare": compare, "sources": sources,
                     "targets": sorted(targets), "cursor": 0,
                     "publications": {}, "record": None, "history": [], "binding": None, "decisions": {},
                     "workspace_publish_source": workspace_publish.managed_source(self.settings)}
            if implicit_layout:
                state["implicit_layout"] = True
            if set(plan["stages"]) & _SIM_STAGES:
                control["corners"] = ["tt"]
            if limits:
                control["run_budget"] = {**limits, "stage_dispatches": 0}
                if "max_wall_s" in limits:
                    control["run_budget"]["deadline"] = time.time() + limits["max_wall_s"]
            if "layout" in plan["stages"]:
                start = plan["stages"].index("layout")
                if tuple(plan["stages"][start:start + len(_LAYOUT_CHAIN)]) == _LAYOUT_CHAIN:
                    state["layout_refinement"] = {"rounds": [], "cycle_start": 0,
                                                  "limit": 1 + plan.get("max_layout_fix_iterations", 2)}
            self._reserve(state, current_job=ctx.job_id)
            if site_models:
                from ..native_contracts import publish_json

                test_plan = inline.get("test_plan") or _read_stage_json(bindings["test_plan"])
                model_ref = publish_json(ctx, "stage-evidence/site-models.json", "spectre_site_model", site_models)
                test_plan = {**test_plan, "site_models": model_ref}
                capture = self._capture_from_points(test_plan)
                if capture:
                    inline["test_plan"] = {**test_plan, "maestro_capture": capture}
            if inline:
                frozen = {role: self._write_record(ctx, role, f"{role}.json", value) for role, value in inline.items()}
                state["plan"] = {**plan, "external": {**plan["external"], **frozen}}
            self._save(state)
            self._index_session(state)
            return control

    def _dispatch_conflict(self, state, tool, args, run_id, *, mutability=None):
        control = state["control"]
        if control["status"] in _PLAN_ENDED or tool == "workflow_stage":
            return False
        if mutability is None:
            definition = self.engine.tools.get(tool)
            mutability = definition.mutability if definition else "run"
        if not self._stage_guarded(tool, args, mutability):
            return False
        if tool == "virtuoso_session_ensure":
            prefix = "oa:" + args["lib"].strip().casefold() + "/"
            return run_id == control["run_id"] or any(target.startswith(prefix) for target in state["targets"])
        targets = _dispatch_targets(args, self.root)
        if tool == "virtuoso_pre_sim_size" and args.get("action") == "start" and args.get("apply") is True:
            plan = self._artifact_json(args["test_plan"])
            targets.update(_dispatch_targets(plan.get("writer"), self.root))
        opaque = (self._opaque_tool(tool) or
                  (tool.startswith("virtuoso_") and not any(target.startswith("oa:") for target in targets)))
        return (run_id == control["run_id"] or args.get("scope_id") == state["plan"]["scope_id"] or opaque
                or _targets_conflict(targets, state["targets"]))

    def _opaque_tool(self, tool):
        if tool in _OPAQUE_WRITES or tool.startswith("mcp_vb__"):
            return True
        return any(
            config.get("virtuoso_gate") and tool.startswith(f"mcp_{config['id']}__")
            for config in getattr(self.settings, "external_mcp", [])
        )

    def _stage_guarded(self, tool, args, mutability):
        if raw_skill_read_only(tool, args) is True:
            return False
        if tool == "virtuoso_dialog" and args.get("action", "inspect") == "inspect":
            return False
        if (tool == "blackboard_put" and args.get("blocking") is True
                and re.fullmatch(r"help/[^/\s]+", args.get("key", ""))):
            return False
        if tool == "virtuoso_session_ensure":
            return "lib" in args
        if mutability == "read" and tool in STAGE_DISCOVERY_TOOLS:
            return False
        if mutability not in {"read", "control"}:
            return True
        return self._opaque_tool(tool)

    def _dialog_recovery(self, state, args, run_id):
        from ..workflows import maestro_start_binding

        control = state["control"]
        if (control["run_id"] != run_id or control["status"] != "reconcile_required"
                or not control["active_job_id"] or (state["record"] or {}).get("cancel_requested")):
            return None
        job = self.engine.state.job(control["active_job_id"])
        if (job["run_id"] != run_id or job["tool"] != "virtuoso_maestro" or job["status"] != "interrupted"
                or args.get("profile") != job["arguments"].get("profile")):
            return None
        start = maestro_start_binding(self.engine, job)
        binding = {key: start[key] for key in ("source_job_id", "request_handle")} if start else {}
        if args.get("action", "inspect") == "inspect":
            return binding or None

        found = (job["observation"] or {}).get("data", {}).get("dialogs")
        if binding:
            for inspected in self.engine.state.jobs_with_arguments("virtuoso_dialog", {"profile": args.get("profile")}, run_id=run_id):
                observation = inspected["observation"] or {}
                data = observation.get("data", {})
                if inspected["arguments"].get("action", "inspect") != "inspect" or data.get("stage_request") != binding:
                    continue
                try:
                    if (inspected["status"] != "succeeded" or observation.get("execution_status") != "succeeded"
                            or not self.engine.verify_evidence(inspected["id"])):
                        return None
                except (KeyError, OSError, ValueError):
                    return None
                found = data
                break
            if not isinstance(found, dict) or found.get("pid") != binding["request_handle"]["virtuoso_pid"]:
                return None
        if not isinstance(found, dict) or type(found.get("pid")) is not int or not found.get("display"):
            return None
        for dialog in found.get("dialogs", ()):
            if (dialog.get("window") == args.get("window") and dialog.get("title")
                    and any(button.get("label") == args.get("button") for button in dialog.get("buttons", ()))):
                return {**binding, "pid": found["pid"], "display": found["display"],
                        "window": dialog["window"], "title": dialog["title"]}
        return None

    def admit_dispatch(self, tool, args, run_id, grant, *, parent_job_id=None, child_job_id=None, mutability="run"):
        if grant is None:
            if (tool == "virtuoso_export_stage_artifacts"
                    or tool == "virtuoso_vxl" and args.get("action") == "export_gds"
                    or tool == "virtuoso_pre_sim_size" and args.get("action") == "resume"):
                raise ValueError("This action requires a server-issued stage grant")
            guarded = self._stage_guarded(tool, args, mutability)
            if tool == "workflow_stage" or (not guarded and (tool != "virtuoso_dialog" or run_id is None)):
                return
            with self._transaction():
                if tool == "virtuoso_dialog" and run_id is not None and (state := self._load(run_id)) is not None:
                    if recovery := self._dialog_recovery(state, args, run_id):
                        return recovery
                if guarded and any(self._dispatch_conflict(state, tool, args, run_id, mutability=mutability)
                                   for state in self._checkpoints()):
                    raise ValueError("A managed stage owns this run or write target")
            return

        with self._transaction():
            issued = self._issued.get(id(grant))
            if (issued is None or issued[0] is not grant or grant.run_id != run_id or grant.tool != tool
                    or grant.args_sha256 != digest(args) or grant.parent_job_id != parent_job_id):
                raise ValueError("Invalid server stage grant")
            state = self._load(run_id)
            control = state["control"]
            pending = state["record"]["pending"]
            if (control["status"] != "running" or state["record"].get("cancel_requested")
                    or (control["stage"], control["attempt"], state["plan"]["scope_id"], tuple(state["targets"]))
                    != (grant.stage, grant.attempt, grant.scope_id, grant.target_keys)
                    or pending["operation_id"] != grant.operation_id
                    or pending["version"] != grant.cursor_version
                    or pending.get("expected_layout_revision") != grant.expected_layout_revision):
                raise ValueError("Stage grant no longer matches the active cursor")
            if child_job_id is None:
                if issued[1] or pending["phase"] != "planned" or control["cursor_version"] != grant.cursor_version:
                    raise ValueError("Stage grant has already been consumed")
                self._issued[id(grant)] = (grant, True)
            else:
                if (not issued[1] or pending["phase"] != "allocated" or pending["job_id"] != child_job_id
                        or control["cursor_version"] != grant.cursor_version + 1):
                    raise ValueError("Stage grant does not match the allocated child")
                pending["phase"] = "sent"
                self._save(state)
                del self._issued[id(grant)]

    def _check_options(self, stage, options, spec, *, incremental=False):
        path = f"options.{stage}"
        issues = []
        allowed = {"tool", "arguments", "specs", "spec_optional", "reuse_existing_tb", "tb_cell",
                   "owner_id", "project_id", "circuit_id", "pdk_id"} | STAGE_OPTIONS.get(stage, set())
        if stage == "layout":
            allowed.add("require_pre_baseline")
        if stage == "pre_sim":
            allowed.update(("run_arguments", "tb_plan"))
            if incremental:
                allowed.add("test_plan")
        if stage in _SIM_STAGES:
            allowed.add("signoff")
        issues.extend({"path": f"{path}.{key}", "message": "unsupported option"} for key in sorted(set(options) - allowed))
        allowed_tools = {action.split(":")[0] for action in spec["actions"]}
        if stage == "pre_sim":
            allowed_tools &= {"virtuoso_maestro", "virtuoso_pre_sim_size"}
        if "tool" in options and (not isinstance(options["tool"], str) or options["tool"] not in allowed_tools):
            issues.append({"path": f"{path}.tool", "message": "unsupported stage tool"})
        for key in ("arguments", "specs", "delta_specs", "run_arguments", "tb_plan", "test_plan"):
            if key in options and not isinstance(options[key], dict):
                issues.append({"path": f"{path}.{key}", "message": "must be an object"})
        for key in ("require_pre_baseline", "requires_visual_selection", "signoff", "spec_optional",
                    "reuse_existing_tb", "waive_drc", "allow_drc_waiver"):
            if key in options and type(options[key]) is not bool:
                issues.append({"path": f"{path}.{key}", "message": "must be boolean"})
        if "tb_cell" in options and (not isinstance(options["tb_cell"], str) or not options["tb_cell"].strip()):
            issues.append({"path": f"{path}.tb_cell", "message": "must be a non-empty cell name"})
        if options.get("reuse_existing_tb") and stage != "pre_sim":
            issues.append({"path": f"{path}.reuse_existing_tb", "message": "only Pre-Sim can reuse an existing TB"})
        if isinstance(tb_plan := options.get("tb_plan"), dict):
            issues.extend(self._tb_plan_issues(tb_plan, f"{path}.tb_plan"))
        return issues

    def _stage_tool(self, stage, options):
        tools = self.engine.tools
        defaults = {
            "schematic": "virtuoso_schematic_draw", "pre_sim": "virtuoso_maestro",
            "layout": "virtuoso_vxl", "drc": "virtuoso_pv", "lvs": "virtuoso_pv",
            "pex": "eda_pex_dspf" if "eda_pex_dspf" in tools else "virtuoso_pv",
            "post_sim": "eda_post_simulate" if "eda_post_simulate" in tools else "virtuoso_maestro",
        }
        return options.get("tool", defaults[stage])

    def _stage_argument_schema(self, tool, args):
        schema = self.engine.tools[tool].input_schema
        if tool == "virtuoso_pre_sim_size" and args.get("action", "start") == "start":
            if start := schema.get("$defs", {}).get("SizingStart"):
                return {**start, "$defs": schema["$defs"]}
        return schema

    def _draft_argument_issues(self, state, options, key):
        stage = state["control"]["stage"]
        tool = self._stage_tool(stage, options)
        if not isinstance(tool, str) or tool not in self.engine.tools:
            return []
        args = options.get(key, {})
        path = f"stage_options.{key}"
        schema = self._stage_argument_schema(tool, args)
        if tool == "virtuoso_maestro":
            generated = stage == "pre_sim" and "tb_snapshot" not in state["sources"][stage]
            args = {"action": "setup" if generated and key == "arguments" else "run", **args}
            if key == "run_arguments" and args["action"] != "run":
                return [{"path": f"{path}.action", "message": "must be run"}]
        elif tool == "eda_post_simulate" and "specs" in args:
            # Post-Sim can normalize a copy of the frozen plan's abbreviated specs at entry.
            args = {key: value for key, value in args.items() if key != "specs"}
        issues = schema_issues(Draft202012Validator(schema), args, path)
        if tool == "virtuoso_maestro" and "pex_manifest" not in schema.get("properties", {}) and isinstance(args["action"], str):
            issues.extend({"path": f"{path}.{name}", "message": f"not accepted for {args['action']}"}
                          for name in sorted(unsupported_maestro_arguments(args, args["action"])))
        return [issue for issue in issues if issue["message"] != "required"]

    def _check_draft_arguments(self, state, options):
        issues = self._draft_argument_issues(state, options, "arguments")
        if "run_arguments" in options:
            issues.extend(self._draft_argument_issues(state, options, "run_arguments"))
        if issues:
            raise ValueError("; ".join(f"{row['path']}: {row['message']}" for row in issues))

    def _tb_plan_issues(self, tb_plan, path):
        issues = schema_issues(Draft202012Validator(schema_for("TestbenchPlan")), tb_plan, path)
        tools = self.engine.tools
        for key, tool, deferred in (
            ("schematic", "virtuoso_schematic_draw", {"lib", "cell", "devices", "pins"}),
            ("maestro", "virtuoso_maestro", {"lib", "cell", "pdk", "tests"}),
        ):
            document = tb_plan.get(key)
            if not isinstance(document, dict) or (definition := tools.get(tool)) is None:
                continue
            schema = definition.input_schema
            schema = {**schema, "required": [field for field in schema.get("required", ()) if field not in deferred]}
            args = {"action": "setup", **document} if key == "maestro" else document
            if key == "maestro" and isinstance(args.get("corners"), list):
                args = {
                    **args,
                    "corners": [
                        {"name": item} if isinstance(item, str) and item.strip() else item
                        for item in args["corners"]
                    ],
                }
            field_path = f"{path}.{key}"
            issues.extend(schema_issues(Draft202012Validator(schema), args, field_path))
            if key == "maestro":
                if args["action"] != "setup":
                    issues.append({"path": f"{field_path}.action", "message": "must be setup"})
                issues.extend({"path": f"{field_path}.{name}", "message": "not accepted for setup"}
                              for name in sorted(unsupported_maestro_arguments(args, "setup")))
        return issues

    @staticmethod
    def _policy_issues(pdk, role, policy):
        path = f"external.{role}"
        issues = schema_issues(Draft202012Validator(schema_for("StagePolicy")), policy, path)
        if not isinstance(policy, dict):
            return issues
        if pdk and policy.get("pdk", pdk) != pdk:
            issues.append({"path": f"{path}.pdk", "message": "does not match the compose PDK"})
        if role == "post_policy" and isinstance(policy.get("arguments"), dict):
            if "compare" in policy["arguments"] and type(policy["arguments"]["compare"]) is not bool:
                issues.append({"path": f"{path}.arguments.compare", "message": "must be boolean"})
        return issues

    def _publication(self, ref):
        return self._check_publication(ref, self._artifact_json(ref, ledger=False))

    @staticmethod
    def _check_publication(ref, publication):
        validate_contract("StagePublication", publication)
        if (not _passed_gate(publication["gate1"])
                or not _passed_gate(publication["gate2"], allow_not_applicable=(
                    publication["stage"] == "pre_sim" or publication["gate2"].get("spec_optional") is True
                    or publication["gate2"].get("status") == "not_applicable"))
                or publication["outputs"] != publication["producer"]["outputs"]
                or publication["producer"]["execution_phase"] != "completed"
                or (publication["stage"], publication["input_sha256"]) != (
                    publication["producer"]["stage"], publication["producer"]["input_sha256"])
                or publication["run_id"] != ref["run_id"]):
            raise ValueError("Stage publication was not accepted by both exit gates")
        return publication

    def _recover_matching_publication(self, ref, ctx):
        """Reseal a controller-derived file if its job died before collecting its manifest."""
        pub = self._publication(ref)
        matching = pub["outputs"].get(MATCHING_ROLE)
        if not matching or matching["job_id"] != ref["job_id"] or matching["run_id"] != ctx.run_id:
            return ref
        job = self.engine.state.job(ref["job_id"])
        if (job["tool"] != "workflow_stage" or job["status"] != "interrupted"
                or (self.engine.state.work_dir(job) / "manifest.json").exists()):
            return ref
        # The checkpoint pins the accepted publication hash, which in turn pins
        # the derived payload and the settled native revision. Check both before
        # issuing replacement refs under the reconcile job's own manifest.
        design = self._revision({"schematic_rev": self._artifact_json(pub["outputs"]["schematic_rev"])}, "schematic_rev")
        contract = validate_matching_contract(self._artifact_json(matching, ledger=False), design)
        replacement = self._write_record(ctx, MATCHING_ROLE, "design_matching_contract.json", contract)
        pub["outputs"][MATCHING_ROLE] = replacement
        pub["producer"]["outputs"][MATCHING_ROLE] = replacement
        return self._write_record(ctx, "stage_publication", "publication.json", pub)

    def _stage_inputs(self, state):
        stage = state["control"]["stage"]
        plan = state["plan"]
        refs = {}
        for role, producer in state["sources"][stage].items():
            if producer is None:
                if stage == "post_sim" and role == "test_plan" and "stage_test_plan" in state:
                    refs[role] = state["stage_test_plan"]
                else:
                    refs[role] = plan["external"][role]
            else:
                ref = state["publications"].get(producer)
                if ref is None:
                    raise EntryBlocked("upstream_not_published", f"{producer} did not publish {role}")
                publication = self._publication(ref)
                if (publication["stage"] != producer
                        or publication["plan_sha256"] != state["control"]["plan_sha256"]):
                    raise ValueError("Stage publication belongs to another plan")
                if role in state["specs"][stage].get("optional_inputs", ()) and role not in publication["outputs"]:
                    continue
                refs[role] = publication["outputs"][role]
        paths, docs = {}, {}
        if stage == "layout" and {"layout_rev", "gds"} <= refs.keys():
            paths["layout_intent"] = self._artifact(refs["layout_intent"])
            docs["layout_intent"] = _read_stage_json(paths["layout_intent"])
            args = dict(_stage_options(state, stage).get("arguments", {}))
            self._bind_layout_intent(state, args, docs["layout_intent"])
            if args.get("action") in {"gen_from_source", "promote_pulsic"}:
                del refs["layout_rev"], refs["gds"]
        paths.update({role: self._artifact(ref) for role, ref in refs.items() if role not in paths})
        docs.update({role: _read_stage_json(path) for role, path in paths.items() if role not in {*docs, "gds", "cdl"}})
        sources = state["sources"][stage]
        if "cdl" in refs and sources.get("cdl") != "pre_sim" and sources.get("schematic_rev") == "pre_sim":
            producer = state["sources"]["pre_sim"]["schematic_rev"]
            previous = self._publication(state["publications"][producer])["outputs"] if producer else plan["external"]
            origin = self._revision({"schematic_rev": self._artifact_json(previous["schematic_rev"])}, "schematic_rev")
            sized = self._revision(docs, "schematic_rev")
            if origin != sized:
                export = plan["external"].get("cdl")
                if not export or not self._cdl_export_matches(export, sized):
                    raise EntryBlocked("sized_cdl_required", "This sized schematic revision requires its own CDL export")
                refs["cdl"], paths["cdl"] = export, self._artifact(export)
        options = _stage_options(state, stage)
        drc_options = _stage_options(state, "drc") if "drc" in state.get("plan", {}).get("stages", ()) else {}
        pex_policy = docs.get("pex_policy", {}) if isinstance(docs.get("pex_policy"), Mapping) else {}
        waive_drc = bool(
            options.get("waive_drc") is True
            or options.get("allow_drc_waiver") is True
            or drc_options.get("waive_drc") is True
            or drc_options.get("allow_drc_waiver") is True
            or pex_policy.get("waive_drc") is True
            or pex_policy.get("allow_drc_waiver") is True
        )
        drc_warning = self._check_identities(
            refs, docs, stage=stage, waive_drc=waive_drc, interaction=plan.get("interaction"),
        )
        if drc_warning is not None:
            state["_drc_waiver_warning"] = drc_warning
        else:
            state.pop("_drc_waiver_warning", None)
        if pdk := plan.get("pdk"):
            for role in ("schematic_rev", "layout_rev"):
                if (revision := self._revision(docs, role)) and revision["pdk"] != pdk:
                    raise ValueError(f"{role}: published PDK differs from the declared plan PDK")
        return refs, paths, docs

    def _cdl_export_matches(self, ref, design):
        job = self.engine.state.job(ref["job_id"])
        data = (job["observation"] or {}).get("data", {})
        receipt = data.get("native_receipt") or data.get("native_stage_receipt") or {}
        outputs = receipt.get("outputs", {})
        if (job["status"] != "succeeded" or ref["kind"] != "cdl" or outputs.get("cdl") != ref
                or receipt.get("execution_phase") != "completed" or receipt.get("job_ids") != [ref["job_id"]]
                or not (revision := outputs.get("schematic_rev")) or revision["job_id"] != ref["job_id"]):
            return False
        validate_contract("NativeStageReceipt", receipt)
        return self._revision({"schematic_rev": self._artifact_json(revision)}, "schematic_rev") == design

    def _can_refine_layout(self, state):
        arguments = dict(_stage_options(state, "layout").get("arguments", {}))
        producer = state["sources"]["layout"]["layout_intent"]
        source = (self._publication(state["publications"][producer])["outputs"]
                  if producer else state["plan"]["external"])
        intent = self._artifact_json(source["layout_intent"])
        self._bind_layout_intent(state, arguments, intent)
        return _layout_allows_replacement(arguments)

    @staticmethod
    def _bind_layout_intent(state, args, intent):
        declared = dict(intent.get("arguments", intent))
        declared.pop("completion_target", None)
        _bind_arguments(args, declared)
        frozen = state["plan"].get("options", {}).get("layout", {}).get("arguments", {})
        if frozen.get("expected_endpoint") and frozen.get("source_revision"):
            fields = ("action", "lib", "cell", "sch_view", "source_view", "profile", "expected_endpoint", "source_revision")
            _bind_arguments(args, {key: frozen[key] for key in fields if key in frozen})
        if state.get("implicit_layout"):
            reuse = {"layout_rev", "gds"} <= state["plan"]["external"].keys()
            args.setdefault("action", "check_binding" if reuse else "gen_from_source")
            if args["action"] == "gen_from_source":
                implicit_view = f"layout_{digest(state['control']['run_id'])[:12]}"
                args.setdefault("layout_view", implicit_view)
                if state["control"].get("attempt", 1) > 1 and args.get("layout_view") == implicit_view:
                    args.setdefault("replace", True)

    @staticmethod
    def _layout_refinement_view(state, schematic):
        cycle_start = state.get("layout_refinement", {}).get("cycle_start", 0)
        if cycle_start:
            control = state["control"]
            suffix = digest([control["plan_sha256"], cycle_start, schematic])[:16]
            return f"layout_{suffix}"
        return None

    @staticmethod
    def _revision(docs, role):
        payload = docs.get(role)
        if payload is None:
            return None
        target = payload.get("design", payload)
        if role == "layout_rev":
            target = payload.get("layout", target)
        revision = {key: target[key] for key in _IDENTITY_KEYS if key in target}
        validate_contract("DesignRev", revision)
        if any(revision[key] in {".", ".."} for key in CELLVIEW_KEYS):
            raise ValueError("Unsafe cellview identity")
        return revision

    @staticmethod
    def _whole_lvs_report(path):
        with path.open("rb") as stream:
            raw = stream.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            return False
        return clean_lvs_report(raw.decode("utf-8", errors="replace"))

    def _check_identities(self, refs, docs, *, stage=None, waive_drc=False, interaction=None):
        schematic = self._revision(docs, "schematic_rev")
        if MATCHING_ROLE in docs:
            if refs[MATCHING_ROLE]["kind"] != MATCHING_ROLE:
                raise ValueError("Matching contract reference has the wrong artifact kind")
            validate_matching_contract(docs[MATCHING_ROLE], schematic)
        layout = self._revision(docs, "layout_rev")
        pex_manifest = docs.get("pex_manifest", {})
        design = schematic or pex_manifest.get("request", {}).get("design") or layout
        if design is None:
            return None
        validate_contract("DesignRev", design)
        for role, doc in docs.items():
            if role in {"schematic_rev", "layout_rev"}:
                continue
            if any(key in doc and doc[key] != design[key] for key in ("pdk", "stack")):
                raise ValueError(f"{role}: PDK or stack mismatch")
            if "config_sha256" in doc and role.endswith("_policy"):
                if doc["config_sha256"] != get_pdk_config(design["pdk"])["config_sha256"]:
                    raise ValueError(f"{role}: frozen PDK configuration changed")
            bound = doc.get("dut") if role == "tb_snapshot" else doc.get("design")
            if isinstance(bound, dict) and "revision_sha256" in bound and bound != design:
                raise ValueError(f"{role}: design revision or interface mismatch")
        if layout and any(layout[key] != design[key] for key in ("pdk", "stack")):
            raise ValueError("Layout and schematic PDK or stack mismatch")
        if layout and schematic:
            source = docs["layout_rev"].get("schematic")
            if ((source is not None and source != schematic)
                    or (source is None and (layout["lib"], layout["cell"]) != (schematic["lib"], schematic["cell"]))
                    or layout["interface_sha256"] != schematic["interface_sha256"]):
                raise ValueError("Layout source revision or interface mismatch")
        pin = docs.get("pin_contract")
        if pin is not None:
            pins = pin.get("ordered_pins")
            if (pin.get("design") != design or not isinstance(pins, list) or not pins
                    or any(not isinstance(port, str) or not port for port in pins)
                    or len({port.casefold() for port in pins}) != len(pins)):
                raise ValueError("Pin contract does not describe the frozen schematic interface")
        drc_warning = None
        # Always check lvs_receipt BEFORE drc_receipt so LVS mismatch is ALWAYS hard-blocked
        # and impossible to waive, even when waive_drc=True is set for PEX.
        for role in ("lvs_receipt", "drc_receipt"):
            if role not in docs:
                continue
            receipt = docs[role]
            if role == "lvs_receipt":
                verdict = str(receipt.get("verdict") or "").strip().lower()
                if (verdict != "correct"
                        or receipt.get("verification_status") in {"failed", "mismatch"}
                        or receipt.get("passed") is False):
                    raise EntryBlocked(
                        "lvs_mismatch_blocks_pex",
                        "lvs_receipt: LVS verdict is not correct (lvs_mismatch_blocks_pex; impossible to waive — use calibre-lvs-debug)",
                    )
            drifted = (
                receipt.get("gds") != refs.get("gds")
                or receipt.get("layout") != layout
                or (role == "lvs_receipt" and (
                    receipt.get("cdl") != refs.get("cdl")
                    or receipt.get("design") != schematic
                ))
            )
            if drifted:
                raise EntryBlocked(
                    "pv_revision_drift",
                    f"{role}: pv_revision_drift — accepted verdict or frozen GDS/CDL/revision identity mismatch",
                )
            if role == "drc_receipt" and _drc_receipt_has_residual_violations(receipt):
                vcount = _drc_receipt_violation_count(receipt)
                if stage == "drc" or (stage == "lvs" and waive_drc):
                    # DRC stage Gate 2 explicitly evaluates `_drc_passed(...) or drc_waived`;
                    # LVS runs after an explicitly waived DRC while LVS itself remains unwaivable.
                    pass
                elif stage == "pex":
                    warning_msg = (
                        f"drc_residual_violations_warning: DRC has {vcount} residual violation(s) while LVS is CORRECT. "
                        "Pass stage_options.waive_drc=True (or external.pex_policy.value.waive_drc=True) to consciously "
                        "accept DRC risk and proceed to PEX, or triage with calibre-drc-triage."
                    )
                    if waive_drc:
                        drc_warning = {
                            "code": "drc_residual_violations_warning",
                            "waived": True,
                            "violation_count": vcount,
                            "message": (
                                f"drc_residual_violations_warning: proceeding to PEX with explicit DRC waiver "
                                f"({vcount} residual DRC violation(s); LVS is CORRECT)."
                            ),
                        }
                    elif interaction == "interactive":
                        drc_warning = {
                            "code": "drc_residual_violations_warning",
                            "waived": False,
                            "violation_count": vcount,
                            "message": warning_msg,
                        }
                    else:
                        raise EntryBlocked("drc_residual_violations_warning", warning_msg)
                else:
                    raise EntryBlocked(
                        "drc_violations_block_lvs",
                        "drc_receipt: accepted verdict is not clean",
                    )
            if role == "lvs_receipt" and not SHA256.fullmatch(str(receipt.get("connectivity_sha256", ""))):
                raise ValueError(f"{role}: accepted verdict or frozen GDS/CDL/revision identity mismatch")
            if "report" in receipt:
                report_ref = receipt["report"]
                path = self._artifact(report_ref)
                if role == "lvs_receipt":
                    require_lvs_report_producer(refs[role], report_ref)
                    if not self._whole_lvs_report(path):
                        raise ValueError("LVS evidence lacks a correct whole-design comparison")
        return drc_warning

    def _pex_manifest(self, ref, *, expected=None, expected_arguments=None):
        manifest = self._artifact_json(ref)
        request = manifest.get("request", {})
        validate_contract("DesignRev", request.get("design"))
        if (manifest.get("schema_version") != 1 or manifest.get("naming") != "source"
                or request.get("mode") not in {"rc", "rcc"}):
            raise ValueError("PEX requires a source-named DSPF manifest")
        expected_phases = ("prepare_lvs", "pdb", "fmt", "check")
        phases = manifest.get("phases", [])
        if (tuple(phase.get("phase") for phase in phases) != expected_phases
                or any(phase.get("state") != "completed" or phase.get("termination_verified") is not True
                       or type(phase.get("exit_code")) is not int or phase["exit_code"] != 0 for phase in phases)):
            raise ValueError("PEX phase evidence is incomplete, including the DSPF formatter and checker")
        operation_ids = set()
        for phase in phases:
            execution = phase.get("ref")
            validate_contract("ExecRef", execution)
            identity = (execution["operation_id"], execution["native_id"])
            if ((execution["host_id"], execution["run_id"], execution["job_id"]) != (
                    ref["host_id"], ref["run_id"], ref["job_id"]) or identity in operation_ids):
                raise ValueError("PEX phase belongs to another execution")
            operation_ids.add(identity)
            for artifact in [phase["log"], *phase["outputs"]]:
                self._artifact(artifact)
                if (artifact["run_id"], artifact["job_id"]) != (ref["run_id"], ref["job_id"]):
                    raise ValueError("PEX phase evidence belongs to a different job")
        if expected and any(request.get(role) != expected[role]
                            for role in ("gds", "cdl", "lvs_receipt", "pin_contract")):
            raise ValueError("PEX manifest input references differ from the frozen GDS/CDL/LVS/pin identities")
        if expected_arguments and any(request.get(key) != value for key, value in expected_arguments.items()
                                      if key in {"design", "rc_corner", "mode", "layout_primary", "source_primary"}):
            raise ValueError("PEX manifest does not match the admitted design or extraction policy")
        netlist = manifest.get("netlist")
        path = self._artifact(netlist)
        verified_dspf_path(manifest)
        if (netlist["run_id"], netlist["job_id"]) != (ref["run_id"], ref["job_id"]):
            raise ValueError("DSPF belongs to a different job")
        if netlist["kind"] != "dspf" or netlist not in phases[2]["outputs"]:
            raise ValueError("DSPF identity was not published by the formatter")
        for sidecar in manifest.get("netlist_includes", []):
            self._artifact(sidecar)
            if (sidecar["run_id"], sidecar["job_id"]) != (ref["run_id"], ref["job_id"]) or sidecar not in phases[2]["outputs"]:
                raise ValueError("DSPF sidecar identity was not published by the formatter")
        pin_contract = self._artifact_json(request["pin_contract"])
        lvs = self._artifact_json(request["lvs_receipt"])
        if (pin_contract.get("design") != request["design"] or lvs.get("design") != request["design"]
                or any(request[key] != lvs.get(key) for key in ("gds", "cdl", "layout_primary", "source_primary"))
                or lvs.get("verdict") != "correct"
                or manifest.get("pin_contract_sha256") != request["pin_contract"]["sha256"]
                or manifest.get("connectivity_sha256") != lvs.get("connectivity_sha256")):
            raise ValueError("DSPF pin or connectivity identity differs from the validated inputs")
        with path.open("rb") as stream:
            subckt, pins = read_dspf_interface(stream)
        if not matches_source_primary(subckt, request["source_primary"]):
            raise ValueError("DSPF does not contain the frozen source primary")
        dspf_pin_order(pin_contract["ordered_pins"], pins)
        return manifest

    def _required_points(self, state, test_plan):
        stage = state["control"]["stage"]
        options = _stage_options(state, stage)
        points = test_plan.get("expected_points", options.get("expected_points", []))
        if not isinstance(points, list) or any(not isinstance(point, dict) or not point for point in points):
            raise ValueError("Invalid frozen test plan point")
        if selected := _corner_selection(state):
            points = [point for point in points if not isinstance(point.get("corner"), str)
                      or point["corner"].lower() in selected]
        return [self._normalize_capture_point(point) for point in points] if stage == "post_sim" else points

    @staticmethod
    def _normalize_setup_corners(args, pdk):
        raw = args.get("corners")
        if not isinstance(raw, list) or not any(isinstance(row, str) for row in raw):
            return
        from ..pdk_profile import PdkProfileV2
        from ..pdk_registry import get_pdk_config

        config = get_pdk_config(pdk)
        site = config["spectre"]
        composite = len(PdkProfileV2.from_dict(config).model_files) > 1 and "model_file" not in args
        sections = {name.lower(): section for name, section in site.get("corners", {}).items()}
        if site.get("default_section"):
            sections.setdefault("tt", site["default_section"])
        normalized = []
        for row in raw:
            if isinstance(row, str):
                entry = {"name": row}
                if not composite and (sec := sections.get(row.lower())):
                    entry["section"] = sec
                normalized.append(entry)
            else:
                normalized.append(row)
        args["corners"] = normalized

    @staticmethod
    def _maestro_corners(args, pdk, selected):
        from ..pdk_registry import get_pdk_config

        site = get_pdk_config(pdk)["spectre"]
        available = {name: {"name": name, "section": section} for name, section in site.get("corners", {}).items()}
        if site.get("default_section"):
            available.setdefault("tt", {"name": "tt", "section": site["default_section"]})
        for row in args.get("corners", []):
            if isinstance(row, str):
                key = row.lower()
                available.setdefault(key, {"name": row})
            else:
                available[row["name"].lower()] = row
        if not set(selected) <= available.keys():
            raise EntryBlocked("corner_configuration_required", "Maestro setup needs definitions for the selected corners")
        args.update(corners=[available[name] for name in selected], nominal=False)

    @staticmethod
    def _default_bench(ports, pdk):
        """Create a TT operating-point bench for a named, single-ended DUT interface."""
        power = {"VDD", "VDD!", "AVDD", "VCC"}
        ground = {"0", "GND", "GND!", "VSS", "VSS!", "AVSS"}
        positive = {"VIN", "VINP", "IN", "INP", "VIP", "VIN+", "IN+"}
        negative = {"VINN", "INN", "VIM", "VIN-", "IN-"}
        outputs = {"VOUT", "OUT", "VO"}
        bias = {"VBN", "VBIAS", "VCM"}
        names = {port.upper() for port in ports}
        if (not names <= power | ground | positive | negative | outputs | bias
                or not all(names & group for group in (power, ground, positive, outputs))
                or len(names & outputs) != 1):
            raise EntryBlocked("testbench_plan_required", "Use prepare with stage_options.tb_plan for this DUT's supply, "
                               "stimulus, load and pin connections, then advance once ready. "
                               "The configured execution host supplies Spectre site models automatically.")
        rail = float(get_pdk_config(pdk).get("device_targets", {}).get("vdd_nominal_v", 0.9))
        nets = {}
        devices = []
        for port in ports:
            name = port.upper()
            if name in ground:
                nets[port] = "gnd!"
            elif name in outputs | negative:
                nets[port] = "OUT"
            else:
                net = "VDD" if name in power else f"BIAS_{len(devices)}"
                nets[port] = net
                if not any(device["nets"]["PLUS"] == net for device in devices):
                    dc = rail if name in power else rail / 2
                    devices.append({"name": f"V{len(devices)}", "master": "analogLib/vdc",
                                    "row": 2 * len(devices), "col": 0, "params": {"vdc": f"{dc:g}"},
                                    "nets": {"PLUS": net, "MINUS": "gnd!"}})
        devices.append({"name": "CL", "master": "analogLib/cap", "row": 2, "col": 24,
                        "params": {"c": "1p"}, "nets": {"PLUS": "OUT", "MINUS": "gnd!"}})
        return devices, nets

    @staticmethod
    def _schematic_call(state):
        return next((item["record"]["calls"][0]["arguments"] for item in reversed(state["history"])
                     if item["stage"] == "schematic" and item["record"].get("draft")), {})

    @staticmethod
    def _maestro_capture_outputs(setup, test_plan):
        from ..schematic_draw import si

        setup["tests"] = copy.deepcopy(setup["tests"])
        measurements = test_plan.get("measurements", {})
        for test in setup["tests"]:
            if test.get("outputs"):
                continue
            for spec in test_plan.get("specs", ()):
                point = spec["point"]
                if point["test"] != test["name"]:
                    continue
                definition = measurements.get(spec["id"], {})
                signal = definition.get("signal")
                if not signal:
                    continue
                out = json.dumps("/" + signal.lstrip("/"))
                kind = {"gain_db": "dc_gain_db", "low_frequency_gain_db": "dc_gain_db"}.get(
                    definition.get("kind"), definition.get("kind"))
                if point["analysis"] in {"dc", "op", "oppoint"} and kind in {"final", "offset_v", "dc_offset_v"}:
                    name, expr = "dc_output", f"VDC({out})"
                elif point["analysis"] in {"dc", "op", "oppoint"} and kind == "idd":
                    terminal = definition.get("maestro_terminal", signal)
                    if not isinstance(terminal, str):
                        continue
                    terminal = "/" + terminal.lstrip("/")
                    if not re.fullmatch(r"(?:/[^/:]+){2,}", terminal):
                        continue
                    name, expr = "supply_current", f"IDC({json.dumps(terminal)})"
                elif point["analysis"] == "ac" and kind == "dc_gain_db" and definition.get("input_signal"):
                    start = si(test["analyses"].get("ac", {}).get("start"))
                    if start is None or not 0 < start < float("inf"):
                        continue
                    src = json.dumps("/" + definition["input_signal"].lstrip("/"))
                    denominator = f"VF({src})"
                    if negative := definition.get("negative_input_signal"):
                        negative = json.dumps("/" + negative.lstrip("/"))
                        denominator = f"({denominator}-VF({negative}))"
                    name, expr = "gain_at_start_db", f"value(db20(VF({out})/{denominator}) {start:.15g})"
                elif point["analysis"] == "tran" and kind in {"peak_to_peak", "slew_rate", "slew_rate_vus",
                                                              "settling_time", "settling_time_s"}:
                    name, expr = "transient_swing", f"ymax(VT({out}))-ymin(VT({out}))"
                else:
                    continue
                test["outputs"] = [{"name": name, "expr": expr}]
                break

    def _generated_pre_sim_calls(self, state, options, scheme, pin_contract, test_plan):
        plan = dict(test_plan.get("tb_plan", {}))
        _bind_arguments(plan, options.get("tb_plan", {}))
        draw = dict(plan.get("schematic", {}))
        setup = dict(plan.get("maestro", {}))
        run = dict(options.get("run_arguments", {}))
        arguments = dict(options.get("arguments", {}))
        _bind_arguments(run if arguments.get("action") == "run" else setup, arguments)
        ports = pin_contract["ordered_pins"]
        master = f"{scheme['lib']}/{scheme['cell']}"
        devices = draw.get("devices", [])
        if not isinstance(devices, list) or any(not isinstance(device, dict) for device in devices):
            raise ValueError("tb_plan.schematic.devices must be a list of device objects")
        devices = list(devices)
        matches = [device for device in devices if self._dut_master(device, scheme)]
        connections = plan.get("dut_connections")
        if len(matches) > 1:
            raise ValueError("Testbench must instantiate exactly one copy of the published DUT")
        if matches:
            device_nets = matches[0].get("nets", matches[0].get("connections"))
            if connections is not None and connections != device_nets:
                raise ValueError("DUT instance conflicts with tb_plan.dut_connections")
            connections = device_nets
        else:
            if connections is None and not devices:
                devices, connections = self._default_bench(ports, scheme["pdk"])
            dut = {"name": "DUT", "master": master, "nets": connections}
            if all("row" in device and "col" in device for device in devices):
                dut.update(row=2, col=12)
            devices.append(dut)
        if not isinstance(connections, dict) or set(connections) != set(ports):
            raise EntryBlocked("testbench_pin_mismatch", "Connect every terminal in the published DUT pin contract")
        draw.update(devices=devices)
        draw.setdefault("pins", [])
        control = state["control"]
        suffix = digest([control["run_id"], scheme["revision_sha256"]])[:12]
        # Preserve an explicit TB cell name across prepare, Maestro setup and
        # scalar PSF readback.  Generate a deterministic run-scoped name only
        # when the caller left the cell unspecified.
        reuse_existing_tb = options.get("reuse_existing_tb") is True
        requested_tb_cell = options.get("tb_cell") or draw.get("cell")
        if reuse_existing_tb and not requested_tb_cell:
            raise EntryBlocked("tb_cell_required", "reuse_existing_tb requires an explicit tb_cell or saved tb_snapshot")
        draw["cell"] = requested_tb_cell or f"{scheme['cell'][:60]}_tb_{suffix}"
        # The managed controller may pre-create the requested TB cellview while
        # probing its write target.  Reusing that stage-owned empty view must
        # be safe, otherwise every freshly generated TB is rejected as already
        # existing before the native draw can write it.
        _bind_arguments(draw, {"lib": scheme["lib"], "purpose": "testbench", "replace": not reuse_existing_tb})
        if draw["cell"].casefold() == scheme["cell"].casefold():
            raise ValueError("Testbench must use a separate cell from the DUT")
        source = self._schematic_call(state)
        profile = next((args["profile"] for args in (source, draw, setup, run) if "profile" in args), None)
        if profile is not None:
            _bind_arguments(draw, {"profile": profile})
        common = {key: draw[key] for key in ("lib", "cell", "profile") if key in draw}
        _bind_arguments(setup, {**common, "view": "schematic", "pdk": scheme["pdk"],
                                "action": "setup", "replace": not reuse_existing_tb})
        _bind_arguments(run, {**common, "action": "run"})
        setup.setdefault("tests", [{"name": "dc_op", "analyses": {"dc": {}}}])
        if state.get("incremental_test_plan"):
            self._maestro_capture_outputs(setup, test_plan)
        selected = _corner_selection(state)
        corners = selected or _point_corners([
            *self._required_points(state, test_plan), *test_plan.get("maestro_capture", {}).get("points", ())])
        if selected or not {"corners", "nominal", "section"} & setup.keys():
            self._maestro_corners(setup, scheme["pdk"], corners or ["tt"])
        else:
            self._normalize_setup_corners(setup, scheme["pdk"])
        configured = _point_corners([{"corner": row["name"]} for row in setup.get("corners", [])])
        if setup.get("nominal", not configured) and (not configured or "nominal" in corners):
            configured.append("nominal")
        calls = []
        symbol_disabled = isinstance(source.get("symbol"), dict) and source["symbol"].get("enabled") is False
        if "symbol" not in source or symbol_disabled:
            symbol = {"lib": scheme["lib"], "cell": scheme["cell"], "schematic_view": scheme["view"]}
            if "profile" in common:
                symbol["profile"] = common["profile"]
            calls.append({"tool": "virtuoso_symbol_generate", "arguments": symbol})
        calls.extend([{"tool": "virtuoso_schematic_draw", "arguments": draw},
                      *({"tool": "virtuoso_maestro", "arguments": args} for args in (setup, run))])
        return calls, None, configured

    @staticmethod
    def _dut_master(device, design):
        master = device.get("master")
        return isinstance(master, str) and master.split("/", 2)[:2] == [design["lib"], design["cell"]]

    def _generated_dut_target(self, state, design, primary):
        for item in reversed(state["history"]):
            record = item["record"]
            if item["stage"] != "pre_sim" or not record.get("generated_tb") or not record.get("draft"):
                continue
            for call in record["calls"]:
                if call["tool"] == "virtuoso_schematic_draw":
                    instance = next((device["name"] for device in call["arguments"]["devices"]
                                     if self._dut_master(device, design)), None)
                    if instance:
                        return {"instance_path": instance, "schematic_subckt": primary, "dspf_subckt": primary}
        return None

    def _check_pre_sim_capture(self, state, docs, scheme, ctx):
        plan = docs["test_plan"]
        incremental = "incremental_test_plan" in state
        post_options = _stage_options(state, "post_sim")
        native_post = ("post_sim" in state["plan"]["stages"]
                       and self._stage_tool("post_sim", post_options) == "eda_post_simulate")
        capture = plan.get("maestro_capture")
        if not native_post and not (incremental and capture is not None):
            return
        if incremental and capture is not None:
            validate_contract("StageMaestroCapture", capture)
            missing = {"points", "measurements", "site_models"} - capture.keys()
            if missing:
                raise EntryBlocked("maestro_capture_required", "Supply maestro_capture " + ", ".join(sorted(missing)))
            measurements = capture["measurements"]
            partial = {spec["id"] for spec in plan.get("specs", ()) if "id" in spec} - measurements.keys()
            partial.update(name for name, definition in measurements.items()
                           if {"kind", "signal", "unit"} - definition.keys())
            if partial:
                raise EntryBlocked("test_plan_measurements_required", "Complete the measurement definitions for "
                                   + ", ".join(sorted(partial)))
        if capture:
            from ..maestro_stage import capture_for_test_plan, validate_capture

            try:
                if incremental:
                    capture = capture_for_test_plan(plan, ctx, scheme["pdk"])
                else:
                    validate_capture(capture, ctx, scheme["pdk"])
            except (KeyError, OSError, TypeError, ValueError, ValidationError) as exc:
                if incremental:
                    raise ValueError(f"Invalid Maestro capture: {exc}") from exc
                raise EntryBlocked("maestro_capture_invalid", str(exc)) from exc
            if incremental and native_post:
                self._check_replay_measurements(plan, capture)
        elif not (docs.get("tb_snapshot", {}).get("snapshots") or "point" in docs.get("tb_snapshot", {})):
            raise EntryBlocked("maestro_capture_required",
                               "Use prepare with stage_options.test_plan.expected_points, measurements and specs "
                               "for the same testbench, then advance once ready. "
                               "The configured execution host supplies Spectre site models automatically. Omit site_models there. "
                               "Other sites can provide a verified capture in the test plan.")
        if not native_post:
            return
        schema = self.engine.tools["eda_post_simulate"].input_schema
        if ("specs" in schema.get("required", ()) and schema["properties"]["specs"].get("minItems", 0)
                and not (plan.get("specs") or post_options.get("arguments", {}).get("specs"))):
            raise EntryBlocked("post_sim_specs_required", "Declare extracted acceptance measurements in test_plan.specs")

    def _calls(self, state, refs, paths, docs, ctx):
        stage = state["control"]["stage"]
        options = _stage_options(state, stage)
        tools = self.engine.tools
        native_only = {"eda_pex_dspf", "eda_post_simulate", "virtuoso_pre_sim_size"}
        tool = self._stage_tool(stage, options)
        definition = tools.get(tool)
        properties = definition.input_schema.get("properties", {}) if definition else {}
        default_action = {"pre_sim": "run", "post_sim": "run", "layout": "check_binding",
                          "drc": "drc", "lvs": "lvs", "pex": "pex"}
        args = dict(options.get("arguments", {}))
        if tool in {"virtuoso_vxl", "virtuoso_pv", "virtuoso_maestro"}:
            if profile := self._schematic_call(state).get("profile"):
                args.setdefault("profile", profile)
        policy = docs.get("post_policy" if stage == "post_sim" else f"{stage}_policy", {})
        policy_args = dict(policy.get("arguments", {}))
        _bind_arguments(policy_args, {key: value for key, value in policy.items() if key != "arguments"})
        scheme = self._revision(docs, "schematic_rev")
        layout = self._revision(docs, "layout_rev")
        if stage == "pre_sim" and tool == "virtuoso_maestro":
            self._check_pre_sim_capture(state, docs, scheme, ctx)
        if stage == "pre_sim" and tool == "virtuoso_maestro" and "tb_snapshot" not in refs:
            calls, external, corners = self._generated_pre_sim_calls(
                state, options, scheme, docs["pin_contract"], docs["test_plan"])
            for call in calls:
                self._check_call(state, call, ctx.principal)
                if call["tool"] == "virtuoso_maestro":
                    validate_maestro(call["arguments"])
            return calls, external, corners
        if (stage == "pex" and "pex_manifest" in state["plan"]["external"]
                and not state.get("layout_refinement", {}).get("rounds")):
            external = state["plan"]["external"]["pex_manifest"]
            constraints = {"design": scheme}
            for source in (policy_args, args):
                _bind_arguments(constraints, {key: source[key] for key in ("rc_corner", "mode", "source_primary",
                                                                         "layout_primary") if key in source})
            self._pex_manifest(external, expected=refs, expected_arguments=constraints)
            return [], external, None
        if stage == "pex" and tool != "eda_pex_dspf":
            if definition is None or "pex_manifest" not in definition.stage_outputs:
                raise EntryBlocked("dspf_producer_unavailable", "PEX needs a validated DSPF producer or external PEX manifest")
        if stage in {"schematic", "layout"}:
            intent = docs[f"{stage}_intent"]
            if stage == "schematic":
                _bind_arguments(args, intent.get("arguments", intent))
            else:
                self._bind_layout_intent(state, args, intent)
                _bind_arguments(args, {"lib": scheme["lib"], "cell": scheme["cell"], "sch_view": scheme["view"]})
                if "pdk" in properties:
                    _bind_arguments(args, {"pdk": scheme["pdk"]})
                loop = state.get("layout_refinement")
                if not _layout_allows_replacement(args):
                    if loop and len(loop["rounds"]) > loop["cycle_start"]:
                        raise EntryBlocked("layout_refinement_unavailable",
                                           "The frozen layout operation has no authorization to replace the layout")
                    if (args.get("action") in {"gen_from_source", "promote_pulsic"}
                            and (view := self._layout_refinement_view(state, scheme))):
                        args["layout_view"] = view
        if stage in PV_STAGES and tool == "virtuoso_pv":
            _bind_arguments(args, {"action": stage, "lib": layout["lib"], "cell": layout["cell"],
                                   "view": layout["view"], "pdk": layout["pdk"], "gds_path": str(paths["gds"])})
            if scheme:
                _bind_arguments(args, {"sch_view": scheme["view"], "cdl_path": str(paths["cdl"])})
            for name in ("block_mode", "deck_path", "turbo", "extract_type"):
                if name in policy_args:
                    _bind_arguments(args, {name: policy_args[name]})
            if "schematic" in state["plan"]["stages"]:
                args.setdefault("block_mode", True)
        if stage == "pex" and tool == "eda_pex_dspf":
            _bind_arguments(args, {"schema_version": 1, "design": scheme,
                                   **{role: refs[role] for role in ("gds", "cdl", "lvs_receipt", "pin_contract")}})
            lvs = docs["lvs_receipt"]
            _bind_arguments(args, {key: lvs[key] for key in ("source_primary", "layout_primary")})
            _bind_arguments(args, {key: policy_args[key] for key in ("mode", "rc_corner", "turbo", "source_primary",
                                                                    "layout_primary") if key in policy_args})
            defaults = get_pdk_config(scheme["pdk"]).get("dspf")
            if defaults:
                args.setdefault("rc_corner", defaults["rc_corners"][0])
                args.setdefault("mode", defaults["modes"][0])
        corners = None
        if stage in _SIM_STAGES:
            tb = docs["tb_snapshot"]
            plan = docs["test_plan"]
            required = self._required_points(state, plan)
            selected = _corner_selection(state)
            corners = selected or _point_corners(required) or ["tt"]
            if tool == "virtuoso_pre_sim_size":
                _bind_arguments(args, {"schema_version": 1, "action": "start", "dut": scheme,
                                       "tb": tb.get("tb", tb.get("design", tb)), "test_plan": refs["test_plan"]})
                if selected and (set(_point_corners(args.get("expected_points", []))) != set(selected)
                                 or not _corner_coverage(selected, args.get("expected_points", []))):
                    raise EntryBlocked("corner_configuration_required", "Sizing needs a frozen test plan for the selected corners")
                corners = _point_corners(args.get("expected_points", [])) or corners
                if args.get("apply") is True:
                    from ..sizing import validate_draft_target
                    validate_draft_target(scheme, docs["test_plan"].get("writer", {}).get("target"))
            elif tool == "eda_post_simulate":
                if "snapshots" not in tb and "point" not in tb:
                    raise EntryBlocked("frozen_tb_snapshots_required",
                                       "Pre-Sim must publish captured Maestro points for extracted simulation")
                frozen_snapshots = [(ref, self._artifact_json(ref))
                                    for ref in tb.get("snapshots", [refs["tb_snapshot"]])]
                if "specs" in plan:
                    submitted_specs = plan["specs"]
                    if "maestro_capture" not in plan and (plan.get("measurements") or "specs" in properties):
                        # Resolve each metric against the captured points, including captures
                        # selected by a requirement that omitted the test name.
                        bound_points = [doc["point"] for _, doc in frozen_snapshots
                                        if (not selected or doc["point"]["corner"].lower() in selected)
                                        and any(_covers_points([selector], [doc["point"]]) for selector in required)]
                        declared = []
                        for raw in plan.get("expected_points", options.get("expected_points", [])):
                            point = self._normalize_capture_point(raw, partial=True)
                            if "test" in point:
                                declared.append(point)
                                continue
                            names = sorted({doc["point"]["test"] for _, doc in frozen_snapshots
                                            if doc["point"].get("test") and _covers_points([point], [doc["point"]])})
                            declared.extend([{**point, "test": name} for name in names] or [point])
                        test_names = {point.get("test") for point in [*declared, *bound_points]}
                        measurements = plan.get("measurements", {})
                        specs = []
                        for spec in submitted_specs:
                            point = self._normalize_capture_point(spec.get("point"), partial=True)
                            abbreviated = (isinstance(point, str) or
                                           isinstance(point, dict) and not _POINT_KEY_FIELDS <= point.keys())
                            metric_definition = measurements.get(spec.get("id"))
                            corner = point.get("corner") if isinstance(point, dict) else None
                            if selected and isinstance(corner, str) and corner.lower() not in selected:
                                continue
                            if abbreviated:
                                selector = point
                                if isinstance(point, str):
                                    field = "test" if point in test_names else "analysis"
                                    selector = {field: point}
                                captured = _metric_point_candidates(selector, bound_points, metric_definition,
                                                                    require_analysis_match=True)
                                if not captured and selected:
                                    possible = [row for row in declared
                                                if _metric_declaration_matches(selector, row, metric_definition)]
                                    if possible and all(isinstance(row.get("corner"), str)
                                                        and row["corner"].lower() not in selected for row in possible):
                                        continue
                                if len(captured) != 1:
                                    raise EntryBlocked("required_points_missing",
                                                       f"Metric {spec.get('id')!r} needs exactly one captured PointKey")
                                spec = {**spec, "point": captured[0]}
                            specs.append(spec)
                        selected_plan = {**plan, "expected_points": bound_points, "specs": specs}
                        plan, _ = self._normalize_test_plan(selected_plan, None)
                    # A duplicate of the submitted plan uses its normalized specs too.
                    if args.get("specs") == submitted_specs:
                        args["specs"] = plan["specs"]
                    _bind_arguments(args, {"specs": plan["specs"]})
                specs = args.get("specs")
                if specs is not None:
                    if not isinstance(specs, list):
                        raise ValueError("Post-Sim specs must be a list")
                    for spec in specs:
                        point = spec.get("point") if isinstance(spec, dict) else None
                        if not isinstance(point, dict) or not isinstance(point.get("corner"), str):
                            raise ValueError("Post-Sim specs require PointKeys from the frozen testbench snapshots")
                corners = selected or _point_corners([*required, *(spec["point"] for spec in specs or [])]) or ["tt"]
                if specs is not None:
                    args["specs"] = [spec for spec in specs if spec["point"]["corner"].lower() in corners]
                spec_points = {digest(spec["point"]) for spec in args.get("specs", [])}
                snapshots = []
                points = []
                for snapshot, frozen in frozen_snapshots:
                    point = frozen["point"]
                    if point.get("corner", "").lower() not in corners:
                        continue
                    if (spec_points and digest(point) not in spec_points
                            and not any(_covers_points([selector], [point]) for selector in required)):
                        continue
                    if frozen.get("design") != docs["pex_manifest"].get("request", {}).get("design"):
                        raise ValueError("Frozen testbench snapshot design differs from the PEX revision")
                    snapshots.append(snapshot)
                    points.append(point)
                identities = {digest(point) for point in points}
                if len(points) != len(identities) or spec_points - identities:
                    raise EntryBlocked("required_points_missing", "Post-Sim needs exactly one frozen snapshot per specified PointKey")
                if (not _covers_points(required, points) or set(_point_corners(points)) != set(corners)
                        or selected and not _corner_coverage(corners, points)):
                    raise EntryBlocked("required_points_missing", "Frozen Post-Sim snapshots omit required test points")
                if state["compare"] and not self._paired_baseline(docs["pre_baseline"], snapshots):
                    raise EntryBlocked("baseline_mismatch", "Frozen Post-Sim points do not match the accepted baseline")
                if specs is not None and selected and not _corner_coverage(corners, [
                        {**spec["point"], "metric": spec["id"]} for spec in args["specs"]]):
                    raise EntryBlocked("required_points_missing", "Frozen Post-Sim specifications omit selected corners")
                _bind_arguments(args, {"schema_version": 1, "pex_manifest": refs["pex_manifest"],
                                       "snapshots": snapshots, "compare": state["compare"],
                                       **{key: policy_args[key] for key in ("dut", "attribution") if key in policy_args}})
                request = docs["pex_manifest"]["request"]
                if "dut" not in args:
                    if target := self._generated_dut_target(state, request["design"], request["source_primary"]):
                        args["dut"] = target
                    elif definition and "dut" in definition.input_schema.get("required", ()):
                        raise EntryBlocked("post_sim_dut_required",
                                           "Set stage_options.arguments.dut with instance_path, schematic_subckt and "
                                           "dspf_subckt. Use the exact instance name from the frozen Spectre deck.")
                if "attribution" in properties and "attribution" not in args:
                    args["attribution"] = {"top_n": 5, "scopes": [], "max_variants": 0}
                if (definition and "specs" in definition.input_schema.get("required", ())
                        and not args.get("specs") and properties["specs"].get("minItems", 0)):
                    raise EntryBlocked("post_sim_specs_required", "Declare extracted acceptance measurements in test_plan.specs")
            else:
                design = tb.get("tb", tb.get("design", tb))
                validate_contract("DesignRev", design)
                if stage == "pre_sim" and tb.get("bind_from_schematic_stage") is True:
                    if tool != "virtuoso_maestro" or state["sources"][stage]["schematic_rev"] != "schematic":
                        raise ValueError("A deferred Maestro DUT requires this plan's schematic publication")
                _bind_arguments(args, {key: design[key] for key in ("lib", "cell")})
                if args.get("action") == "setup":
                    _bind_arguments(args, {"view": design["view"]})
                    if "pdk" in properties:
                        _bind_arguments(args, {"pdk": design["pdk"]})
                    if selected or (not args.get("corners") and not required and not {"nominal", "section"} & args.keys()):
                        self._maestro_corners(args, design["pdk"], selected or ["tt"])
                    else:
                        self._normalize_setup_corners(args, design["pdk"])
                    corners = _point_corners([{"corner": row["name"]} for row in args.get("corners", [])]) or corners
                else:
                    configured = tb.get("corners") or _point_corners(plan.get("expected_points", []))
                    if selected and configured and {name.lower() for name in configured} != set(selected):
                        raise EntryBlocked("corner_configuration_required",
                                           "Maestro run needs a saved setup for the selected corners")
                    corners = selected or [name.lower() for name in configured] or None
                if stage == "post_sim":
                    if "pex_manifest" in properties:
                        _bind_arguments(args, {"pex_manifest": refs["pex_manifest"]})
                    elif tb.get("pex_manifest") != refs["pex_manifest"]:
                        raise EntryBlocked("extracted_binding_unavailable", "Maestro does not admit an explicit extracted DUT binding")
        if stage == "post_sim":
            self._pex_manifest(refs["pex_manifest"])
        if tool not in native_only and stage in default_action:
            if (stage == "layout" and tool == "virtuoso_vxl"
                    and options.get("completion_target", DEFAULT_LAYOUT_COMPLETION) == "routed"
                    and "virtuoso_vxl:route" in state["specs"][stage]["actions"]):
                args.setdefault("action", "route")
            else:
                args.setdefault("action", default_action[stage])
        if stage == "layout" and tool == "virtuoso_vxl":
            args = _filter_vxl_action_args(args)
        if tool in {"virtuoso_maestro", "virtuoso_pre_sim_size"} and args.get("action") in {"results", "resume"}:
            raise ValueError("Recovery actions must be authorized by the active stage")
        calls = [{"tool": tool, "arguments": args}]
        if tool == "virtuoso_maestro" and args.get("action") == "setup":
            run = dict(options.get("run_arguments", {}))
            _bind_arguments(run, {**{key: args[key] for key in ("lib", "cell", "profile") if key in args},
                                  "action": "run"})
            calls.append({"tool": tool, "arguments": run})
        if stage == "layout" and args["action"] != "check_binding":
            followup = {key: args[key] for key in ("lib", "cell", "sch_view", "layout_view", "profile", "timeout_seconds", "pdk")
                        if key in args}
            if (options.get("completion_target", DEFAULT_LAYOUT_COMPLETION) == "routed"
                    and "virtuoso_vxl:place_pins" in state["specs"][stage]["actions"]):
                if args["action"] in {"gen_from_source", "promote_pulsic"}:
                    pins = {key: args[key] for key in ("pins", "pin_layer", "pin_size") if key in args}
                    calls.append({"tool": tool, "arguments": {**followup, **pins, "action": "place_pins"}})
                if args["action"] in {"gen_from_source", "promote_pulsic", "place_pins"}:
                    calls.append({"tool": tool, "arguments": {**followup, "action": "route"}})
            calls.append({"tool": tool, "arguments": {**followup, "action": "check_binding"}})
        for call in calls:
            if tool == "virtuoso_maestro" and "action" in properties and "pex_manifest" not in properties:
                validate_maestro(call["arguments"])
            self._check_call(state, call, ctx.principal)
        return calls, None, corners

    def _check_call(self, state, call, principal):
        tool, args = call["tool"], call["arguments"]
        stage = state["control"]["stage"]
        action = args.get("action", args.get("query"))
        operation = tool if action is None else f"{tool}:{action}"
        if operation not in state["specs"][stage]["actions"]:
            raise ValueError(f"{operation} is outside the {stage} action contract")
        if tool in {"virtuoso_schematic_draw", "virtuoso_schematic_patch"} and (pdk := state["plan"].get("pdk")):
            profile = args.get("profile") or getattr(self.settings, "virtuoso_bridge_profile", None)
            managed = getattr(self.settings, "virtuoso_managed_profiles", {}).get(profile)
            if managed is not None and pdk != managed["pdk"]:
                raise EntryBlocked("managed_pdk_mismatch", f"Managed profile {profile} is configured for {managed['pdk']}, "
                                   f"but the stage plan declares {pdk}.")
        try:
            self.engine.validate(tool, args, principal)
        except ValueError as exc:
            errors = list(Draft202012Validator(self._stage_argument_schema(tool, args)).iter_errors(args))
            if errors and all(error.validator == "required" for error in errors):
                # Persist a valid partial draft so the next prepare can supply the missing fields.
                raise EntryBlocked("input_or_tool_invalid", "; ".join(error.message for error in errors[:5])) from exc
            raise
        if tool == "virtuoso_schematic_draw" and isinstance(devices := args.get("devices"), list):
            from ..pdk_profile import check_silent_traps
            from ..schematic_draw import validate_device_finger_widths

            pdk = state["plan"].get("pdk") or args.get("pdk")
            if pdk:
                traps = check_silent_traps(devices, pdk)
                if not traps["ok"]:
                    details = "; ".join(f"{row['device']}.{row['parameter']} ({row['code']})"
                                         for row in traps["warnings"] if row["severity"] == "error")
                    raise ValueError(f"PDK silent-trap validation failed: {details}")
            else:
                validate_device_finger_widths(devices)
        return operation

    def _size_pin_contract(self, observation, ctx):
        """Rebind a CDF-only sized draft's verified, unchanged ordered interface."""
        from ..native_contracts import read_json_artifact

        data = observation.data
        commit = (data.get("sizing_result") or {}).get("commit") or {}
        native = data.get("native_receipt") or {}
        outputs = native.get("outputs", {})
        if (observation.execution_status != "succeeded" or commit.get("state") != "committed"
                or "pin_contract" in outputs or "schematic_rev" not in outputs
                or "pin_contract" not in self._load(ctx.run_id)["specs"]["pre_sim"]["emitted_roles"]):
            return observation
        try:
            prior = read_json_artifact(ctx, ctx.stage_inputs["pin_contract"])
            before = self._revision({"schematic_rev": read_json_artifact(ctx, ctx.stage_inputs["schematic_rev"])}, "schematic_rev")
            after = self._revision({"schematic_rev": read_json_artifact(ctx, outputs["schematic_rev"])}, "schematic_rev")
            if (prior["design"] != before or commit["before"] != before or commit["after"] != after
                    or digest(prior["ordered_pins"]) != before["interface_sha256"]
                    or after["interface_sha256"] != before["interface_sha256"]
                    or prior.get("cdl_primary", before["cell"]) != before["cell"]):
                raise ValueError("CDF-only sizing did not preserve the frozen ordered pin interface")
            outputs["pin_contract"] = self._write_record(ctx, "pin_contract", "sized-pins.json",
                                                        {**prior, "design": after, "cdl_primary": after["cell"]})
        except (OSError, KeyError, TypeError, ValueError, ValidationError) as exc:
            observation.errors.append(str(exc))
        return observation

    def finish_child(self, job, observation, ctx):
        """Seal revision-bound derived inputs before the native child commits its evidence."""
        if job["tool"] == "virtuoso_pre_sim_size" and "virtuoso_export_stage_artifacts" not in self.engine.tools:
            return self._size_pin_contract(observation, ctx)
        args = job["arguments"]
        refs = ctx.stage_inputs
        if (job["tool"] != "virtuoso_maestro" or args.get("action") != "setup"
                or "schematic_rev" not in refs or "tb_snapshot" in refs
                or observation.execution_status != "succeeded"):
            return observation
        data = observation.data
        if "tb_snapshot" in (data.get("native_receipt") or {}).get("outputs", {}) or "tb_snapshot" in data.get("stage_outputs", {}):
            return observation
        try:
            dut = self._revision({"schematic_rev": self._artifact_json(refs["schematic_rev"])}, "schematic_rev")
            tb = {"lib": args["lib"], "cell": args["cell"], "view": args["view"]}
            targets = {"schematic_rev": _lcv(dut), "tb_snapshot": tb, "maestro_setup": {**tb, "view": "maestro"}}
            instance = None
            if identity := data.get("instance"):
                candidates = [request["_instance"] for path in ctx.work_dir.glob("virtuoso-*/request.json")
                              if (request := _read_stage_json(path)).get("_instance", {}).get("ref") == identity
                              and request.get("operation") == "maestro" and request.get("action") == "setup"
                              and all(request.get(key) == value for key, value in tb.items())]
                if len(candidates) != 1:
                    raise ValueError("Could not bind the saved setup to its original managed generation")
                instance = candidates[0]
            proof = self._probe_oa(ctx, "maestro-setup", targets, args.get("profile"),
                                   {"tb": tb, "dut": _lcv(dut)}, instance=instance)
            revisions = proof["revisions"]
            binding = proof["maestro"]
            if (revisions["schematic_rev"]["sha256"] != dut["revision_sha256"]
                    or not _maestro_binding_valid(binding, tb)
                    or binding["session"] != data.get("session")):
                raise ValueError("Saved Maestro setup, testbench or DUT failed readback")
            bench = {**tb, "pdk": dut["pdk"], "stack": dut["stack"],
                     "revision_sha256": revisions["tb_snapshot"]["sha256"], "interface_sha256": digest([])}
            snapshot = {"tb": bench, "dut": dut, "corners": data.get("corners") or [],
                        "maestro_setup_sha256": revisions["maestro_setup"]["sha256"]}
            data.setdefault("stage_outputs", {})["tb_snapshot"] = self._write_record(
                ctx, "tb_snapshot", "testbench-setup.json", snapshot)
            return observation
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.TimeoutExpired) as exc:
            return observation.model_copy(update={"execution_status": "failed", "verification_status": "not_evaluated",
                                                  "summary": f"Could not freeze the saved Maestro setup: {exc}"})

    def _prepare_record(self, state, ctx, patch_readback=None):
        refs, paths, docs = self._stage_inputs(state)
        stage = state["control"]["stage"]
        runtime_plan = state.get("incremental_test_plan", state.get("deferred_test_plan")) if stage == "pre_sim" else None
        if runtime_plan is not None:
            docs["test_plan"] = runtime_plan
        calls, external, corners = self._calls(state, refs, paths, docs, ctx)
        generated_tb = stage == "pre_sim" and "tb_snapshot" not in refs
        selected_plan = None
        if corners and stage == "pre_sim" and any(
                call["tool"] == "virtuoso_maestro" and call["arguments"]["action"] == "run" for call in calls):
            selected_plan = self._select_capture(docs["test_plan"], corners)
            if (selected_plan is not None and "post_sim" in state["plan"]["stages"]
                    and _corner_selection(state) is None):
                raise EntryBlocked("maestro_capture_points_missing",
                                   "Maestro must cover every declared capture corner unless the plan explicitly selects corners")
            self._check_capture_tests(selected_plan or docs["test_plan"], calls)
        if selected_plan is None:
            selected_plan = runtime_plan
        runtime_tb = self._reusable_testbench(state, refs, calls) if generated_tb else None
        if runtime_tb is not None:
            calls = [call for call in calls if call["tool"] == "virtuoso_maestro" and call["arguments"]["action"] == "run"]
        patch_target = None
        if patch := next((call["arguments"] for call in calls if call["tool"] == "virtuoso_schematic_patch"), None):
            from ..virtuoso_adapter import _managed_profile

            cellview = {"lib": patch["lib"], "cell": patch["cell"], "view": patch.get("view", "schematic")}
            try:
                profile, managed = _managed_profile(ctx, patch.get("profile"))
                if managed is None:
                    proof = self._probe_oa(ctx, "patch-approval", {"schematic_rev": cellview}, profile, None)
                else:
                    control = state["control"]
                    key = digest([control["plan_sha256"], control["cursor_version"], control["status"], profile, patch])
                    if patch_readback is None:
                        raise _ManagedPatchReadbackRequired(key, profile, cellview)
                    probed_key, proof, error = patch_readback
                    if probed_key != key:
                        raise ValueError("Schematic patch inputs changed during the saved revision readback")
                    if error:
                        raise ValueError(error)
                patch_target = {**cellview, "revision_sha256": proof["revisions"]["schematic_rev"]["sha256"]}
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                raise EntryBlocked("schematic_revision_unavailable", str(exc)) from exc
        tools = self.engine.tools
        native_path = (
            self.settings.resolved_bridge_src()
            if hasattr(self.settings, "resolved_bridge_src")
            else getattr(self.settings, "bridge_root", None)
        )
        known = set(list_pdks())
        known_pdks = {doc.get("pdk") for doc in docs.values() if doc.get("pdk") in known}
        profile = digest({
            "backend": getattr(self.settings, "execution_backend", None),
            "host": getattr(self.settings, "effective_host_id", getattr(self.settings, "ssh_alias", None)),
            "remote_root": getattr(self.settings, "effective_execution_root", self.settings.remote_root),
            "bridge_root": str(native_path) if native_path is not None else None,
            "pdks": {name: get_pdk_config(name)["config_sha256"] for name in sorted(known_pdks)},
            "tools": {name: {"schema": tools[name].input_schema, "identity": tools[name].identity()}
                      for name in sorted({call["tool"] for call in calls})},
        })
        selected = _corner_selection(state)
        input_sha = digest({"plan_sha256": state["control"]["plan_sha256"], "stage": stage,
                            "profile_sha256": profile, "refs": refs, "calls": calls, "external": external,
                            **({"schematic_patch_target": patch_target} if patch_target else {}),
                            **({"stage_options": state["stage_options"][stage]}
                               if stage in state.get("stage_options", {}) else {}),
                            **({"corners": selected} if selected else {}),
                            **({"runtime_tb": runtime_tb} if runtime_tb else {}),
                            **({"capture_plan_sha256": digest(selected_plan)} if selected_plan is not None else {})})
        drc_warning = state.pop("_drc_waiver_warning", None)
        return {"input_sha256": input_sha, "refs": refs, "profile": profile, "calls": calls, "external": external,
                "corners": corners,
                **({"schematic_patch_target": patch_target} if patch_target else {}),
                **({"selected_test_plan": selected_plan} if selected_plan is not None else {}),
                **({"runtime_tb": runtime_tb} if runtime_tb else {}),
                **({"drc_waiver_warning": drc_warning} if drc_warning is not None else {}),
                "generated_tb": generated_tb,
                "pending": None, "jobs": [], "draft": None, "cancel_requested": False}

    def _reusable_testbench(self, state, refs, calls):
        for item in reversed(state["history"]):
            record = item["record"]
            if (item["stage"] == "pre_sim" and record.get("draft") and record.get("runtime_tb")
                    and record["refs"] == refs and record["calls"] == calls):
                ref = record["runtime_tb"]
                self._artifact(ref)
                return ref
        return None

    @staticmethod
    def _check_capture_tests(plan, calls):
        capture = plan.get("maestro_capture")
        setup = next((call["arguments"] for call in calls if call["tool"] == "virtuoso_maestro"
                      and call["arguments"]["action"] == "setup"), None)
        if not capture or setup is None:
            return
        tests = {test["name"]: test["analyses"] for test in setup["tests"]}
        analyses = {"op": "dc", "oppoint": "dc", "stb_margin": "stb"}
        missing = sorted({f"{point['test']}/{point['analysis']}" for point in capture["points"]
                          if analyses.get(point["analysis"], point["analysis"]) not in tests.get(point["test"], {})})
        if missing:
            raise EntryBlocked("maestro_capture_test_mismatch", "Maestro setup must include " + ", ".join(missing))

    @staticmethod
    def _select_capture(plan, corners):
        capture = plan.get("maestro_capture")
        if not capture:
            return None
        selected = {corner.lower() for corner in corners}

        def included(point):
            corner = point.get("corner")
            return not isinstance(corner, str) or corner.lower() in selected

        points = [point for point in capture["points"] if included(point)]
        if {point["corner"].lower() for point in points} != selected:
            raise EntryBlocked("maestro_capture_points_missing", "Frozen Maestro capture must cover each selected corner")
        if len(points) == len(capture["points"]):
            return None
        filtered = {**plan, "maestro_capture": {**capture, "points": points}}
        if "expected_points" in filtered:
            filtered["expected_points"] = [point for point in plan["expected_points"] if included(point)]
        if "specs" in filtered:
            filtered["specs"] = [spec for spec in plan["specs"] if included(spec["point"])]
        return filtered

    @staticmethod
    def _card_input(state, kind, ref):
        record = state["record"] or {}
        if kind not in {"corner_selection", "budget_extension"}:
            return record["input_sha256"]
        control = state["control"]
        return digest([kind, control["plan_sha256"], control["stage"], control["attempt"],
                       record.get("input_sha256"), ref["sha256"]])

    def _card_v1(self, state, kind, ref, choices, question, *, header) -> DecisionCard:
        control = state["control"]
        version = control["cursor_version"] + 1
        input_sha = self._card_input(state, kind, ref)
        card_id = "card_" + digest([control["run_id"], version, input_sha])[:32]
        card = {"card_id": card_id, "kind": kind, "question_id": card_id + "_decision",
                "run_id": control["run_id"], "session_id": control["session_id"], "stage": control["stage"],
                "attempt": control["attempt"], "cursor_version": version, "input_sha256": input_sha,
                "question": question, "header": header, "choices": [
                    {"id": choice, "label": _CONTROL_CHOICES[choice][0], "description": _CONTROL_CHOICES[choice][1]}
                    for choice in choices], "details": ref}
        return {**card, "card_sha256": digest(card)}

    @staticmethod
    def _budget_exhausted(state):
        budget = state["control"].get("run_budget", {})
        return (budget.get("stage_dispatches", 0) >= budget.get("max_stage_dispatches", math.inf)
                or time.time() >= budget.get("deadline", math.inf))

    def _budget_card(self, state, ctx, *, resume_status):
        budget = state["control"]["run_budget"]
        details = {"budget": budget, "extension": _run_limits(state["plan"]),
                   "completed_stages": list(state["publications"]),
                   "completed_child_jobs": (state["record"] or {}).get("jobs", []),
                   "best_so_far": state["control"].get("best_so_far")}
        ref = self._write_record(ctx, "stage_card", "budget-extension.json", details)
        card = self._card_v1(state, "budget_extension", ref, ("extend_budget", "stop_and_bundle"),
                             "The run budget is exhausted. Extend it or archive the completed evidence?",
                             header="Run budget")
        state["budget_resume_status"] = resume_status
        state["binding"] = None
        return self._change(state, status="awaiting_card", card=card, active_job_id=None,
                            stage_execution_status="not_run", reasons=["run_budget_exhausted"])

    def _corner_card(self, state, ctx):
        ref = self._write_record(ctx, "stage_card", "corner-selection.json",
                                 {"default_corners": ["tt"], "pvt_3corner": _PVT_CORNERS})
        card = self._card_v1(state, "corner_selection", ref, ("tt_only", "pvt_3corner", "custom"),
                             "Which corners should the simulation stages use for this run?", header="Simulation corners")
        state["binding"] = None
        return self._change(state, status="awaiting_card", card=card, reasons=[])

    def _complete_capture(self, plan, pdk, ctx, *, incremental=False, tb_plan=None):
        plan, models = self._normalize_test_plan(plan, pdk, incremental=incremental, tb_plan=tb_plan)
        if models:
            plan["site_models"] = self._write_record(ctx, "spectre_site_model", "site-models.json", models)
        if capture := self._capture_from_points(plan):
            plan["maestro_capture"] = capture
        return plan

    @staticmethod
    def _check_replay_measurements(plan, capture, *, partial=False):
        from ..post_sim import validate_measurement_definition

        definitions = capture.get("measurements", {})
        for spec in plan.get("specs", ()):
            metric = spec.get("id")
            definition = definitions.get(metric)
            if not isinstance(definition, dict) or "kind" not in definition:
                continue
            selector = spec.get("point")
            analysis = selector.get("analysis") if isinstance(selector, dict) else None
            if analysis is None:
                candidates = _metric_point_candidates(selector, capture.get("points", ()), definition)
                if len(candidates) == 1:
                    analysis = candidates[0].get("analysis")
            if analysis is not None:
                try:
                    validate_measurement_definition(definition, analysis, partial=partial)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"stage_options.test_plan.measurements.{metric}: {exc}") from exc

    def _incremental_capture_plan(self, state, options, ctx):
        from ..native_contracts import read_json_artifact

        original = self._artifact_json(state["plan"]["external"]["test_plan"])
        plan = copy.deepcopy(_merge_options(original, options["test_plan"]))
        validate_contract("IncrementalStageTestPlan", plan)
        if "tb_plan" in plan:
            issues = self._tb_plan_issues(plan["tb_plan"], "stage_options.test_plan.tb_plan")
            if issues:
                raise ValueError("; ".join(f"{row['path']}: {row['message']}" for row in issues))
        if "site_models" in plan and "maestro_capture" not in plan:
            try:
                if plan["site_models"]["kind"] != "spectre_site_model":
                    raise ValueError("expected a Spectre site model fingerprint artifact")
                read_json_artifact(ctx, plan["site_models"])
            except (KeyError, OSError, TypeError, ValueError, ValidationError) as exc:
                raise ValueError("Invalid stage_options.test_plan.site_models. "
                                 "Omit site_models on the configured execution host to use the configured fingerprints.") from exc
        pdk = state["plan"].get("pdk")
        if pdk is None:
            _, _, docs = self._stage_inputs(state)
            pdk = self._revision(docs, "schematic_rev")["pdk"]
        if "maestro_capture" not in plan:
            try:
                self._point_defaults(plan, options, pdk, incremental=True)
            except EntryBlocked:
                post_options = _stage_options(state, "post_sim") if "post_sim" in state["plan"].get("stages", ()) else None
                if post_options is not None and self._stage_tool("post_sim", post_options) == "eda_post_simulate":
                    self._check_replay_measurements(plan, {"measurements": plan.get("measurements", {}),
                                                           "points": plan.get("expected_points", ())}, partial=True)
                raise
        return self._complete_capture(plan, pdk, ctx, incremental=True, tb_plan=options.get("tb_plan"))

    @staticmethod
    def _has_unstarted_record(state):
        control, record = state["control"], state["record"]
        return (record is not None and control["stage_execution_status"] == "not_run"
                and not (record["pending"] or record["jobs"] or record.get("maestro_source_job_id")))

    def _can_reprepare(self, state):
        control = state["control"]
        card = control["card"]
        record = state.get("record")
        recovery = record.get("recovery") if isinstance(record, Mapping) else None
        failed_uncompleted = (
            control["status"] == "stage_failed"
            and control.get("stage") not in state.get("publications", {})
            and isinstance(record, Mapping)
            and not record.get("pending")
            and not record.get("cancel_requested")
            and control.get("active_job_id") is None
            and (recovery is None or recovery.get("termination_verified") is True)
        )
        unstarted_card = (
            card is not None and card["kind"] == "pre_stage" and self._has_unstarted_record(state)
            and (control["status"] == "awaiting_card"
                 or control["status"] == "ready" and (state["approval"] or {}).get("source") == "auto_approved")
        )
        return unstarted_card or failed_uncompleted

    def _merge_stage_options(self, state, supplied, *, replacing=False):
        control = state["control"]
        stage = control["stage"]
        if stage is None:
            raise StageConflict("The plan has no active stage for stage_options")
        prior = _stage_options(state, stage)
        defaults = state["plan"]["options"].get(stage, {})
        merged = _merge_options(prior, supplied) if supplied else defaults
        for key in ("arguments", "run_arguments"):
            if supplied.get(key) == {}:
                merged[key] = defaults.get(key, {})
        encoded = canonical(merged)
        if encoded == canonical(prior):
            return False
        retrying_entry = (
            state["record"] is None
            and control["status"] in {"entry_pending", "blocked"}
            and stage not in state.get("publications", {})
        )
        if not replacing and not retrying_entry and (state["record"] is not None
                                                     or control["status"] not in {"entry_pending", "blocked"}):
            raise StageConflict("Stage options are frozen for this attempt")
        if len(encoded.encode("utf-8")) > MAESTRO_CONFIG_LIMIT // 2:
            raise ValueError("stage_options exceed 2 MiB")
        issues = self._check_options(stage, merged, state["specs"][stage], incremental=True)
        if stage == "layout":
            if merged.get("require_pre_baseline") != prior.get("require_pre_baseline"):
                raise ValueError("Set layout require_pre_baseline in compose to bind the prerequisite")
            if "completion_target" in merged:
                validate_contract("LayoutCompletionTarget", merged["completion_target"])
        if stage == "pre_sim":
            tool = merged.get("tool", "virtuoso_maestro")
            if tool != prior.get("tool", "virtuoso_maestro"):
                raise ValueError("Select the Pre-Sim producer in compose to bind its prerequisites")
            if tool == "virtuoso_pre_sim_size" and {"test_plan", "tb_plan", "run_arguments"} & supplied.keys():
                raise ValueError("Bind the sizing test plan and testbench via compose external.test_plan and tb_snapshot")
        if stage == "post_sim" and merged.get("delta_specs") and not state["compare"]:
            raise ValueError("stage_options.delta_specs requires an enabled Post-Sim comparison policy")
        if isinstance(test_plan := merged.get("test_plan"), dict):
            path = "stage_options.test_plan"
            issues.extend(schema_issues(Draft202012Validator(schema_for("IncrementalStageTestPlan")), test_plan, path))
            if isinstance(test_plan.get("tb_plan"), dict):
                issues.extend(self._tb_plan_issues(test_plan["tb_plan"], f"{path}.tb_plan"))
        if issues:
            raise ValueError("; ".join(f"{row['path']}: {row['message']}" for row in issues))
        if stage == "pre_sim" and "incremental_test_plan" in state and any(
                canonical(merged.get(key)) != canonical(prior.get(key)) for key in ("test_plan", "tb_plan", "arguments")):
            state.pop("incremental_test_plan", None)
        state.setdefault("stage_options", {})[stage] = merged
        # Updating stage_options on retry or re-prepare intentionally revises the stage inputs.
        state.pop("retry_input_sha256", None)
        return True

    def _with_patch_readback(self, action, cmd, ctx, **options):
        try:
            return action(cmd, ctx, **options)
        except _ManagedPatchReadbackRequired as request:
            key, profile, cellview = request.args
        try:
            proof = self._probe_oa(ctx, "patch-approval", {"schematic_rev": cellview}, profile, None)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            return action(cmd, ctx, (key, None, str(exc)), **options)
        return action(cmd, ctx, (key, proof, None), **options)

    def prepare(self, cmd, ctx):
        return self._with_patch_readback(self._prepare, cmd, ctx)

    def _prepare(self, cmd, ctx, patch_readback=None):
        with self._transaction():
            state = self._check_cursor(ctx.run_id, cmd)
            control = state["control"]
            replacing = "stage_options" in cmd and self._can_reprepare(state)
            if control["status"] not in {"entry_pending", "blocked"} and not replacing:
                if "stage_options" in cmd:
                    self._merge_stage_options(state, cmd["stage_options"])
                return control
            previous = state
            state = dict(state)
            changed = False
            if "stage_options" in cmd:
                state["stage_options"] = dict(state.get("stage_options", {}))
                changed = self._merge_stage_options(state, cmd["stage_options"], replacing=replacing)
                if replacing:
                    if not changed:
                        return control
                    if control["status"] == "awaiting_card":
                        # A new draft replaces the question while preserving the required human decision.
                        state["require_stage_approval"] = True
                    elif control["status"] == "stage_failed" and state.get("record") is not None:
                        state["history"] = [*state["history"], {
                            "stage": control["stage"], "attempt": control["attempt"], "record": state["record"],
                        }]
                        control = dict(control)
                        control["attempt"] = control["attempt"] + 1
                        control["stage_execution_status"] = "not_run"
                        state["control"] = control
                    provisional_targets = (state["record"] or {}).get("added_targets", ())
                    state["targets"] = sorted(set(state["targets"]).difference(provisional_targets))
                    state.update(record=None, binding=None, approval=None)
                    state.pop("retry_input_sha256", None)
            plan = state["plan"]
            stage = control["stage"]
            options = _stage_options(state, stage)
            original_targets = state["targets"]
            try:
                if changed:
                    self._check_draft_arguments(state, options)
                if self._budget_exhausted(state) and not (state["record"] or {}).get("maestro_source_job_id"):
                    return self._budget_card(state, ctx, resume_status="entry_pending")
                if (stage in _SIM_STAGES and not state.get("selected_corners")
                        and (plan.get("corner_policy") == "prompt_before_signoff" or plan.get("signoff") or options.get("signoff"))):
                    return self._corner_card(state, ctx)
                if stage == "pre_sim" and "test_plan" in options and "incremental_test_plan" not in state:
                    state["incremental_test_plan"] = self._incremental_capture_plan(state, options, ctx)
                if (stage == "pre_sim" and "post_sim" in plan["stages"] and "pdk" not in plan
                        and not {"incremental_test_plan", "deferred_test_plan"} & state.keys()):
                    _, _, docs = self._stage_inputs(state)
                    original = docs["test_plan"]
                    pdk = self._revision(docs, "schematic_rev")["pdk"]
                    completed = self._complete_capture(original, pdk, ctx)
                    if original != completed:
                        state["deferred_test_plan"] = completed
                record = self._prepare_record(state, ctx, patch_readback)
                if state.get("retry_input_sha256") not in (None, record["input_sha256"]):
                    raise EntryBlocked("frozen_inputs_changed", "Retry must use the original frozen inputs")
                permanent_targets = set(original_targets)
                if self._has_unstarted_record(state):
                    # A prepare after transient input drift still owns the same provisional targets.
                    permanent_targets.difference_update(state["record"].get("added_targets", ()))
                targets = _dispatch_targets([call["arguments"] for call in record["calls"]], self.root)
                record["added_targets"] = sorted(targets - permanent_targets)
                state["targets"] = sorted(targets | permanent_targets)
                self._reserve(state, current_job=ctx.job_id)
                if (selected_plan := record.pop("selected_test_plan", None)) is not None:
                    record["runtime_test_plan"] = self._write_record(
                        ctx, "test_plan", "selected-test-plan.json", selected_plan)
            except StageConflict:
                # Preserve the original reservation if the effective action discovered
                # a new target which is already owned by another scope.
                return self._change(state | {"targets": original_targets}, bump=changed, status="blocked", card=None,
                                    reasons=["write_target_busy"])
            except EntryBlocked as exc:
                return self._change(state, bump=changed, status="blocked", card=None, reasons=[exc.code],
                                    reason_detail=str(exc)[:400])
            except (KeyError, OSError, TypeError, ValueError, PermissionError, ValidationError) as exc:
                detail = str(exc)[:400]
                ctx.emit("stage_entry_blocked", {"reason": detail})
                if replacing:
                    raise ValueError(detail) from exc
                return self._change(previous, status="blocked", card=None, reasons=["input_or_tool_invalid"],
                                    reason_detail=detail)
            state["record"] = record
            state["binding"] = None
            spec = state["specs"][control["stage"]]
            calls = record["calls"]
            options = _stage_options(state, control["stage"])
            ops = [self._check_call(state, call, ctx.principal) for call in calls]
            _, _, docs = self._stage_inputs(state)
            designs = []
            for role in ("schematic_rev", "layout_rev"):
                if (design := self._revision(docs, role)) is not None:
                    designs.append(design)
            question = f"Run {spec['label']} against the frozen inputs?"
            drc_warning = record.get("drc_waiver_warning")
            if drc_warning and not drc_warning.get("waived"):
                question = (
                    f"DRC has {drc_warning.get('violation_count', 1)} residual violation(s) while LVS is CORRECT. "
                    "Accept DRC risk and proceed to PEX?"
                )
            if patch_target := record.get("schematic_patch_target"):
                designs.append(patch_target)
                target = "/".join(patch_target[key] for key in ("lib", "cell", "view"))
                question = f"Patch saved schematic {target} at revision {patch_target['revision_sha256']}?"
            if (calls and calls[0]["tool"] == "virtuoso_pre_sim_size"
                    and calls[0]["arguments"].get("apply") is True):
                designs.append(docs["test_plan"]["writer"]["target"])
            details = {"effective_profile_sha256": record["profile"], "input_roles": record["refs"],
                       "operations": ops or ["reuse_verified_dspf"], "write_targets": designs,
                       "gate1_checks": ["native_completion", "artifact_identity"],
                       "gate2_checks": ["frozen_acceptance_policy"], "on_failure": "pause",
                       "budget_s": sum(self.engine.tools[call["tool"]].timeout_seconds for call in calls) or 1}
            ref = self._write_record(ctx, "stage_card", "pre-stage.json", details)
            card = self._card_v1(state, "pre_stage", ref, ("proceed", "revise_inputs", "stop_keep_evidence"),
                                 question, header=spec["label"])
            record["card"] = card
            drc_needs_confirmation = bool(drc_warning and not drc_warning.get("waived"))
            interactive = (state.get("require_stage_approval") or state["plan"]["interaction"] == "interactive"
                           or options.get("requires_visual_selection") or bool(patch_target)
                           or drc_needs_confirmation
                           or "virtuoso_vxl:promote_pulsic" in ops)
            if not interactive:
                state["approval"] = {"card_id": card["card_id"], "input_sha256": record["input_sha256"],
                                     "choice": "proceed", "source": "auto_approved"}
            prepare_reasons = ["drc_residual_violations_warning"] if drc_warning else []
            return self._change(state, status="awaiting_card" if interactive else "ready", card=card,
                                reasons=prepare_reasons,
                                **({"corners": record["corners"]} if record["corners"] else {}))

    def _question_state(self, binding):
        state = self._check_cursor(binding["run_id"], {"session_id": binding["session_id"]})
        control = state["control"]
        card = control["card"]
        if (control["status"] not in {"awaiting_card", "awaiting_tradeoff"} or card is None
                or any(binding[key] != card[key] for key in ("card_id", "card_sha256", "question_id", "cursor_version"))
                or digest({key: value for key, value in card.items() if key != "card_sha256"}) != card["card_sha256"]
                or control["cursor_version"] != binding["cursor_version"]
                or self._card_input(state, card["kind"], card["details"]) != card["input_sha256"]):
            raise StageConflict("Question does not match the current stage card")
        if card["kind"] in {"post_sim_tradeoff", "corner_selection", "budget_extension"}:
            self._artifact(card["details"])
        return state

    @staticmethod
    def _decision_key(binding):
        return digest([binding["card_id"], binding["call_id"]])

    def _sizing_decision(self, state, answer, approval):
        # The native sizing controller verifies the decision against an already
        # settled workflow_stage ledger job, before it admits a new search.
        control, record = state["control"], state["record"]
        tradeoff = record["tradeoff"]
        run_id = control["run_id"]
        job, _ = self.engine.state.create_job(
            "workflow_stage", {"op": "host_sizing_decision", "answer": answer}, run_id,
            parent_id=record["jobs"][-1], idempotency_key=self._decision_key(answer["binding"]),
        )
        if job["status"] == "succeeded":
            self.engine.verify_evidence(job["id"])
            return job["observation"]["data"]["decision_receipt"]
        context = ToolContext(run_id, job["id"], self.engine.state.work_dir(job), self.settings)
        ref = self._write_record(context, "stage_decision", "sizing-decision.json", {
            **approval, "run_id": run_id, "sizing_id": tradeoff["sizing_id"],
            "card_id": tradeoff["native_card_id"], "revision": tradeoff["revision"],
            "tradeoff_sha256": tradeoff["ref"]["sha256"], "selected": approval["choice"],
        })
        self.engine._save_job_evidence(job, self.engine.tools["workflow_stage"], context.work_dir, Observation(
            summary="Verified host sizing decision", data={"decision_receipt": ref}, evidence_level="administrative"))
        return ref

    def bind_question(self, binding, *, caller):
        if not isinstance(caller, ControlPrincipal):
            raise PermissionError("Verified stage control principal required")
        validate_contract("QuestionBinding", binding)
        with self._transaction():
            state = self._check_cursor(binding["run_id"], {"session_id": binding["session_id"]})
            previous = state["decisions"].get(self._decision_key(binding))
            if previous is not None and previous["answer"]["binding"] == binding:
                return _control_view(previous["control"])
            state = self._question_state(binding)
            if state["binding"] not in (None, binding):
                raise StageConflict("Another question call already owns this card")
            state["binding"] = binding
            return _control_view(self._save(state))

    def _apply_stage_decision(self, state, card, approval, answer):
        control = state["control"]
        choice = approval["choice"]
        fields = {"card": None, "reasons": [], "active_job_id": None}
        match card["kind"]:
            case "corner_selection":
                if choice == "custom":
                    corners = re.split(r"[,\s]+", (answer["custom"] or "").strip().lower())
                    if not 1 <= len(corners) <= 20 or len(set(corners)) != len(corners):
                        raise ValueError("Enter 1 to 20 unique corner names")
                    for corner in corners:
                        validate_contract("Name", corner)
                else:
                    corners = ["tt"] if choice == "tt_only" else list(_PVT_CORNERS)
                state["selected_corners"] = corners
                approval["corners"] = corners
                fields.update(status="entry_pending", corners=corners)
            case "budget_extension":
                resume = state.pop("budget_resume_status")
                if choice == "extend_budget":
                    budget = dict(control["run_budget"])
                    limits = _run_limits(state["plan"])
                    if "max_stage_dispatches" in limits:
                        budget["max_stage_dispatches"] += limits["max_stage_dispatches"]
                    if "max_wall_s" in limits:
                        budget["deadline"] = max(time.time(), budget["deadline"]) + limits["max_wall_s"]
                    approval["run_budget"] = budget
                    fields.update(status=resume, run_budget=budget)
                else:
                    fields.update(status="stopped", reasons=["run_budget_stopped"])
            case "post_sim_tradeoff":
                best = self._locked_best(state, card)
                approval["snapshot_sha256"] = best["snapshot"]["sha256"]
                if choice == "accept_best_so_far":
                    approval["waived_margins"] = best["violations"]
                    approval["sha256"] = digest(approval)
                    state["publications"] = best["publications"]
                    ref = state["publications"]["pex"]
                    fields.update(status="stopped", reasons=["post_sim_margin_waived"],
                                  best_so_far={**control["best_so_far"], "waiver": approval},
                                  publication=ref, published_outputs=self._publication(ref)["outputs"],
                                  **_stage_scope(state["plan"]["stages"], state["publications"]))
                elif choice == "retry_layout_bounded":
                    if not self._can_refine_layout(state):
                        raise StageConflict("The frozen layout operation has no authorization to replace the layout")
                    loop = state["layout_refinement"]
                    loop["limit"] = len(loop["rounds"]) - loop["cycle_start"] + 1
                    fields.update(self._rewind(state, "layout"))
                    fields["best_so_far"] = {**best["snapshot"], "locked": False}
                    fields["post_sim_feedback"] = self._post_feedback(best["snapshot"])
                elif choice == "reopen_schematic_sizing":
                    feedback = self._post_feedback(best["snapshot"])
                    fields.update(self._rewind(state, self._sizing_stage(state)))
                    loop = state["layout_refinement"]
                    loop.update(cycle_start=len(loop["rounds"]),
                                limit=1 + state["plan"].get("max_layout_fix_iterations", 2))
                    control.pop("best_so_far")
                    fields["post_sim_feedback"] = feedback
                else:
                    fields.update(status="stopped", reasons=control["reasons"])
            case _:
                state["approval"] = approval
                if choice == "continue_reserved":
                    approval["decision_receipt"] = self._sizing_decision(state, answer, approval)
                fields.update(status="ready" if choice in {"proceed", "continue_reserved"} else "stopped")
        control.pop("signoff_bundle", None)
        control.update(fields, cursor_version=control["cursor_version"] + 1)

    def answer(self, answer, *, caller):
        if not isinstance(caller, ControlPrincipal):
            raise PermissionError("Verified stage control principal required")
        validate_contract("QuestionAnswer", answer)
        binding = answer["binding"]
        key = self._decision_key(binding)
        with self._transaction():
            state = self._check_cursor(binding["run_id"], {"session_id": binding["session_id"]})
            previous = state["decisions"].get(key)
            if previous is not None:
                if previous["answer"] != answer:
                    raise StageConflict("Question call already has a different answer")
                control = previous["control"]
            else:
                state = self._question_state(binding)
                if state["binding"] != binding:
                    raise StageConflict("Question call has not been bound to this card")
                control = state["control"]
                card = control["card"]
                choice = None
                if answer["selected"]:
                    choice = next((item["id"] for item in card["choices"] if item["label"] == answer["selected"][0]), None)
                    if choice is None:
                        raise StageConflict("Answer does not select a current card option")
                elif card["kind"] == "corner_selection" and answer["custom"]:
                    choice = "custom"
                if choice == "continue_reserved":
                    tradeoff = state["record"]["tradeoff"]
                    if tradeoff["deadline"] <= time.time() or state["record"].get("reserved_consumed"):
                        raise StageConflict("Reserved sizing continuation has expired or was used")
                approval = None
                if choice is not None:
                    approval = {"choice": choice, "binding": binding, "card_id": card["card_id"],
                                "input_sha256": card["input_sha256"], "source": "host_question",
                                "key_id": caller.key_id, "answered_at": caller.verified_at}
                    self._apply_stage_decision(state, card, approval, answer)
                state["binding"] = None
                state["decisions"][key] = {"answer": answer, "control": dict(control), "card": card, "receipt": approval}
                control = self._save(state)
        if set(control["reasons"]) & {"post_sim_margin_waived", "run_budget_stopped"}:
            control = self._ensure_bundle(control, decision_key=key)
        return _control_view(control)

    def _readback_job(self, job_id):
        job = self.engine.state.job(job_id)
        if job["status"] == "interrupted":
            try:
                self.engine.verify_evidence(job_id)
                directory = self.engine.state.work_dir(job)
                proof = _stage_file_ref(directory / "observation.json", run_id=job["run_id"], job_id=job_id,
                                        local_dir=directory, kind="observation",
                                        host_id=getattr(self.settings, "effective_host_id", self.settings.ssh_alias))
                obs = self._artifact_json(proof)
                status = obs.get("execution_status")
                if status in {"succeeded", "failed", "cancelled", "not_run"}:
                    job.update(status="failed" if status == "not_run" else status, observation=obs)
            except (OSError, ValueError, KeyError):
                # An incomplete evidence transaction cannot establish a terminal result.
                pass
        return job

    def _dispatch(self, ctx, call):
        with self._transaction():
            state = self._load(ctx.run_id)
            control, record = state["control"], state["record"]
            if control["status"] != "running" or record["cancel_requested"]:
                return None, control
            if self._budget_exhausted(state) and not record.get("maestro_source_job_id"):
                return None, self._budget_card(state, ctx, resume_status="ready")
            self._check_call(state, call, ctx.principal)
            inputs = dict(record["refs"])
            expected_layout_revision = None
            frozen_layout = {"layout_rev", "gds"} <= inputs.keys()
            if (control["stage"] == "layout" and record["jobs"] and call["tool"] == "virtuoso_vxl"
                    and call["arguments"].get("action") in {"route", "place_pins", "check_binding", "export_gds"}):
                superseded = _superseded_jobs(record)
                predecessor = next((job_id for job_id in reversed(record["jobs"]) if job_id not in superseded), None)
                try:
                    if predecessor is None:
                        raise ValueError("No current predecessor for layout continuation")
                    previous = self._readback_job(predecessor)
                    if previous["tool"] != "virtuoso_vxl" or _stage_execution(previous) != "succeeded":
                        raise ValueError("Previous VXL step has no successful saved result")
                    self.engine.verify_evidence(predecessor)
                    data = previous["observation"]["data"]
                    expected_layout_revision = (data.get("layout_revision")
                                                or (data.get("route_summary") or {}).get("layout_revision"))
                    if not isinstance(expected_layout_revision, str) or not SHA256.fullmatch(expected_layout_revision):
                        raise ValueError("Previous VXL step did not report a saved layout revision")
                    if frozen_layout:
                        frozen = self._revision({"layout_rev": self._artifact_json(inputs["layout_rev"])}, "layout_rev")
                        if expected_layout_revision != frozen["revision_sha256"] or data.get("layout_flat") is not True:
                            # A top-level hash cannot attest to changes in referenced layout masters.
                            del inputs["layout_rev"], inputs["gds"]
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    return None, self._change(state, status="stage_failed", stage_execution_status="succeeded",
                                              active_job_id=None, reasons=["stage_output_invalid"],
                                              reason_detail=f"Cannot verify layout continuation {predecessor}: {exc}"[:400])
            if call["tool"] == "virtuoso_maestro" and call["arguments"]["action"] in {"run", "results"}:
                for role, key in (("tb_snapshot", "runtime_tb"), ("test_plan", "runtime_test_plan")):
                    if ref := record.get(key):
                        self._artifact(ref)
                        inputs[role] = ref
            ordinal = record.get("operation_count", 0)
            operation = digest([ctx.run_id, control["stage"], control["attempt"], ordinal,
                                record["input_sha256"], call])
            record["operation_count"] = ordinal + 1
            if "run_budget" in control and not record.get("maestro_source_job_id"):
                control["run_budget"]["stage_dispatches"] += 1
            record["pending"] = {"operation_id": operation, "phase": "planned", "parent_job_id": ctx.job_id,
                                 "version": control["cursor_version"], "job_id": None, "call": call}
            if expected_layout_revision is not None:
                record["pending"]["expected_layout_revision"] = expected_layout_revision
            self._save(state)
            grant = StageGrant(ctx.job_id, ctx.run_id, state["plan"]["scope_id"], control["stage"],
                               control["attempt"], control["cursor_version"], tuple(state["targets"]),
                               call["tool"], digest(call["arguments"]), operation, tuple(inputs.items()),
                               expected_layout_revision=expected_layout_revision)
            self._issued[id(grant)] = (grant, False)

        def allocated(job):
            with self._transaction():
                state = self._load(ctx.run_id)
                pending = state["record"]["pending"]
                if pending["operation_id"] != operation or pending["phase"] != "planned":
                    raise StageConflict("Allocated child does not match the pending stage operation")
                pending.update(phase="allocated", job_id=job["id"])
                self._change(state, active_job_id=job["id"])

        try:
            return self.engine.inline(call["tool"], call["arguments"], ctx, allocated, stage_grant=grant), None
        finally:
            with self._transaction():
                self._issued.pop(id(grant), None)

    def _tradeoff(self, state, job):
        if job["tool"] != "virtuoso_pre_sim_size":
            raise ValueError("Only the sizing tool can issue a sizing tradeoff")
        self.engine.verify_evidence(job["id"])
        observation = job["observation"]
        result = observation["data"].get("sizing_result", observation["data"])
        ref = result.get("tradeoff")
        tradeoff = self._artifact_json(ref)
        if (ref["job_id"] != job["id"] or ref["run_id"] != job["run_id"]
                or result.get("sizing_id") != tradeoff.get("sizing_id")
                or result.get("revision") != tradeoff.get("revision")):
            raise ValueError("Sizing tradeoff belongs to another execution")
        validate_contract("Id", tradeoff["sizing_id"])
        if type(tradeoff["revision"]) is not int or tradeoff["revision"] < 0:
            raise ValueError("Sizing tradeoff revision is invalid")
        deadline = datetime.fromisoformat(tradeoff["deadline"].replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            raise ValueError("Sizing tradeoff deadline needs a time zone")
        deadline = deadline.astimezone(timezone.utc).timestamp()
        choices = ["stop_keep_evidence", "revise_specs"]
        if (not state["record"].get("reserved_consumed") and deadline > time.time()
                and "continue_reserved" in tradeoff.get("option_ids", [])
                and type(tradeoff.get("reserved_points")) is int and tradeoff["reserved_points"] > 0):
            start = state["record"]["calls"][0]["arguments"]
            if 0 < tradeoff["reserved_points"] <= start.get("budget", {}).get("reserved_search_points", 0):
                choices.append("continue_reserved")
        native_card = observation["data"].get("sizing_tradeoff", {}).get("card_id")
        if native_card is None:
            native_card = "sizing_" + digest([job["run_id"], tradeoff["sizing_id"], tradeoff["revision"], ref["sha256"]])[:18]
        validate_contract("Id", native_card)
        state["record"]["tradeoff"] = {"sizing_id": tradeoff["sizing_id"], "revision": tradeoff["revision"],
                                        "deadline": deadline, "ref": ref, "native_card_id": native_card}
        state["binding"] = None
        card = self._card_v1(state, "sizing_tradeoff", ref, choices,
                             "Sizing stopped without an accepted point. How should the plan proceed?",
                             header="Sizing tradeoff")
        return self._change(state, status="awaiting_tradeoff", card=card, active_job_id=None,
                            stage_execution_status="succeeded", reasons=[])

    def _settle_child(self, state, job):
        record = state["record"]
        execution = _stage_execution(job)
        if execution in {"running", "unknown"}:
            return self._change(state, status="running" if execution == "running" else "reconcile_required",
                                stage_execution_status=execution, reasons=["child_reconciliation_required"])
        data = (job["observation"] or {}).get("data", {})
        if original := record.get("maestro_source_job_id"):
            terminal = data.get("state") == "completed" or (data.get("native_receipt") or {}).get(
                "execution_phase") == "completed"
            if not terminal:
                record["pending"] = None
                record.setdefault("readback_failures", []).append(job["id"])
                return self._change(state, status="reconcile_required", stage_execution_status="unknown",
                                    active_job_id=original, reasons=["child_reconciliation_required"])
            record.pop("maestro_source_job_id")
        record["jobs"].append(job["id"])
        record["pending"] = None
        if record["cancel_requested"] or execution == "cancelled":
            return self._change(state, status="cancelled", stage_execution_status=execution,
                                active_job_id=None, card=None, reasons=[])
        if data.get("state") == "awaiting_tradeoff" or data.get("sizing_result", {}).get("state") == "awaiting_tradeoff":
            try:
                return self._tradeoff(state, job)
            except (KeyError, OSError, TypeError, ValueError, ValidationError):
                return self._change(state, status="stage_failed", stage_execution_status=execution,
                                    active_job_id=None, card=None, reasons=["invalid_sizing_tradeoff"])
        if execution != "succeeded":
            stage = state["control"]["stage"]
            pure = stage in (PV_STAGES | {"post_sim"})
            deterministic_terminal_failure = (
                execution == "failed"
                and job.get("status") not in (_ACTIVE_NATIVE | {"interrupted"})
                and not record.get("cancel_requested")
            )
            record["retryable"] = (
                execution == "not_run" and (pure or len(record["jobs"]) == 1)
                or execution == "failed" and (pure or len(record["jobs"]) == 1 and data.get("retry_safe") is True)
                or deterministic_terminal_failure
            )
            if deterministic_terminal_failure:
                record["recovery"] = {
                    "phase": "terminated",
                    "job_id": job["id"],
                    "termination_verified": True,
                    "generation_replaced": False,
                }
            if stage == "layout" and ("route_summary" in data or data.get("prototype_views") == []):
                acceptance = self._layout_status(state, [job])
                if acceptance["reason_codes"]:
                    return self._reject_layout(state, acceptance, execution, "child_execution_failed")
            return self._change(state, status="stage_failed", stage_execution_status=execution,
                                active_job_id=None, card=None, reasons=["child_execution_failed"])
        if record.get("generated_tb"):
            args = job["arguments"]
            failed = job["tool"] == "virtuoso_symbol_generate" and not (
                data.get("saved") is True and job["observation"]["verification_status"] == "passed")
            failed |= job["tool"] == "virtuoso_schematic_draw" and not (
                data.get("saved") is True and type(data.get("check_errors")) is int and data["check_errors"] == 0
                and data.get("mismatches") == [] and data.get("ground_reference_warning") is not True)
            if job["tool"] == "virtuoso_maestro" and args.get("action") == "setup":
                try:
                    if job["observation"]["verification_status"] in {"failed", "partial"}:
                        raise ValueError("Maestro setup did not pass its saved setup checks")
                    native = data.get("native_receipt") or data.get("native_stage_receipt") or {}
                    ref = (native.get("outputs") or data.get("stage_outputs", {}))["tb_snapshot"]
                    if (ref["job_id"], ref["run_id"]) != (job["id"], job["run_id"]):
                        raise ValueError("Testbench snapshot does not belong to the setup job")
                    snapshot = self._artifact_json(ref)
                    bench = snapshot["tb"]
                    validate_contract("DesignRev", bench)
                    validate_contract("Sha", snapshot["maestro_setup_sha256"])
                    dut = self._revision({"schematic_rev": self._artifact_json(record["refs"]["schematic_rev"])},
                                         "schematic_rev")
                    if (snapshot["dut"] != dut or any(bench[key] != args[key] for key in CELLVIEW_KEYS)
                            or any(bench[key] != dut[key] for key in ("pdk", "stack"))):
                        raise ValueError("Frozen testbench does not describe the prepared testbench and DUT")
                    record["runtime_tb"] = ref
                except (OSError, KeyError, TypeError, ValueError, ValidationError):
                    failed = True
            if failed:
                return self._change(state, status="stage_failed", stage_execution_status=execution, active_job_id=None,
                                    card=None, reasons=["testbench_setup_evidence_invalid"])
        self._save(state)
        return None

    def advance(self, cmd, ctx, *, prepare_requested=False):
        return self._with_patch_readback(self._advance, cmd, ctx, prepare_requested=prepare_requested)

    def _advance(self, cmd, ctx, patch_readback=None, *, prepare_requested=False):
        with self._driver(ctx.run_id):
            with self._transaction():
                state = self._check_cursor(ctx.run_id, cmd)
                control, record = state["control"], state["record"]
                needs_prepare = (prepare_requested or "stage_options" in cmd) and control["status"] in {"entry_pending", "blocked"}
            if needs_prepare:
                # Preparation materializes attestable inputs in this job. The
                # next advance admits children after this producer has settled.
                return self.prepare(cmd, ctx)
            with self._transaction():
                state = self._check_cursor(ctx.run_id, cmd)
                control, record = state["control"], state["record"]
                if "stage_options" in cmd:
                    self._merge_stage_options(state, cmd["stage_options"])
                if control["status"] != "ready":
                    return control
                try:
                    current = self._prepare_record(state, ctx, patch_readback)
                    if current["input_sha256"] != record["input_sha256"]:
                        raise EntryBlocked("frozen_inputs_changed", "Prepare again against the changed inputs")
                    if (selected_plan := current.get("selected_test_plan")) is not None:
                        if self._artifact_json(record["runtime_test_plan"]) != selected_plan:
                            raise EntryBlocked("frozen_inputs_changed", "Selected Maestro capture changed after preparation")
                except (EntryBlocked, KeyError, OSError, TypeError, ValueError, PermissionError, ValidationError) as exc:
                    state["binding"] = None
                    if record["jobs"]:
                        return self._change(state, status="stage_failed", card=None, reasons=["frozen_inputs_changed"])
                    return self._change(state, status="blocked", card=None,
                                        reasons=[getattr(exc, "code", "input_or_tool_invalid")], reason_detail=str(exc)[:400])
                approval = state["approval"]
                if approval["input_sha256"] != record["input_sha256"]:
                    raise StageConflict("Stage approval does not match the frozen input")
                if approval["choice"] == "continue_reserved" and not record.get("reserved_consumed"):
                    tradeoff = record["tradeoff"]
                    if tradeoff["deadline"] <= time.time():
                        return self._change(state, status="stopped", card=None, reasons=["reserved_budget_expired"])
                    decision = approval["decision_receipt"]
                    self._artifact(decision)
                    resume = {"tool": "virtuoso_pre_sim_size", "arguments": {
                        "action": "resume", "schema_version": 1, "sizing_id": tradeoff["sizing_id"],
                        "expected_revision": tradeoff["revision"], "decision_receipt": decision,
                    }}
                    self._check_call(state, resume, ctx.principal)
                    record.setdefault("run_calls", list(record["calls"])).append(resume)
                    record["reserved_consumed"] = True
                self._change(state, status="running", stage_execution_status="running", card=None, reasons=[])
            return self._drive(ctx)

    def _drive(self, ctx):
        while True:
            with self._transaction():
                state = self._load(ctx.run_id)
                record = state["record"]
                if record["cancel_requested"] or ctx.cancelled():
                    if original := record.get("maestro_source_job_id"):
                        return self._change(state, status="reconcile_required", stage_execution_status="unknown",
                                            active_job_id=original, reasons=["child_reconciliation_required"])
                    return self._change(state, status="cancelled", stage_execution_status="cancelled",
                                        active_job_id=None, card=None, reasons=[])
                calls = record.get("run_calls", record["calls"])
                if len(record["jobs"]) == len(calls):
                    break
                call = calls[len(record["jobs"])]
                stage_id = state["control"]["stage"]
                stage_options = _stage_options(state, stage_id)
            principal = ctx.principal if isinstance(ctx.principal, Mapping) else {}
            lease = acquire_scheduler_lease(
                self.scheduler, stage=stage_id, run_id=ctx.run_id,
                circuit_id=stage_options.get("circuit_id", state["plan"].get("scope_id", ctx.run_id)),
                owner_id=stage_options.get("owner_id", principal.get("owner_id", "local")),
                project_id=stage_options.get("project_id", principal.get("project_id", state["plan"].get("scope_id", "default"))),
                pdk_id=state["plan"].get("pdk", call["arguments"].get("pdk", "unknown")),
                workspace_dir=getattr(ctx, "work_dir", None),
                worker_id=f"pipeline-{stage_options.get('owner_id', principal.get('owner_id', 'local'))}-{ctx.run_id}",
                metadata={"stage": stage_id, "pipeline": WORKFLOW_NAME, "tool": call["tool"]},
            )
            if self.scheduler is not None and not lease.acquired:
                with self._transaction():
                    state = self._load(ctx.run_id)
                    return self._change(state, status="entry_pending", reasons=[f"waiting_for_{stage_pool(stage_id)}_capacity"])
            try:
                job, paused = self._dispatch(ctx, call)
                if paused is not None:
                    lease.release(success=False, error="stage paused before child dispatch")
                    return paused
            except (KeyError, TypeError, OSError, ValueError, PermissionError) as exc:
                lease.release(success=False, error=str(exc))
                ctx.emit("stage_dispatch_failed", {"reason": str(exc)[:400]})
                with self._transaction():
                    state = self._load(ctx.run_id)
                    return self._change(state, status="reconcile_required", stage_execution_status="unknown",
                                        reasons=["dispatch_receipt_incomplete"])
            with self._transaction():
                state = self._load(ctx.run_id)
                if control := self._settle_child(state, job):
                    lease.release(success=False, error="child job did not settle")
                    return control
            lease.release(success=True)
        return self._finish_stage(ctx)

    def _pending_job(self, pending, run_id):
        with self.engine.state.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE idempotency_key=?", (pending["operation_id"],)).fetchone()
        if row is None:
            if pending["job_id"] is not None or pending["phase"] != "planned":
                raise StageConflict("Allocated operation has no matching job ledger row")
            return None
        job = self.engine.state._decode(row)
        call = pending["call"]
        if (job["run_id"] != run_id or job["parent_id"] != pending["parent_job_id"]
                or job["tool"] != call["tool"] or job["arguments"] != call["arguments"]
                or pending["job_id"] not in (None, job["id"])):
            raise StageConflict("Original child identity does not match the recorded dispatch")
        return job

    def _lookup_pending(self, pending, run_id):
        job = self._pending_job(pending, run_id)
        return self._readback_job(job["id"]) if job else None

    def reconcile(self, cmd, ctx):
        with self._driver(ctx.run_id):
            with self._transaction():
                state = self._check_cursor(ctx.run_id, cmd)
                control, record = state["control"], state["record"]
                if control["status"] not in {"running", "reconcile_required"}:
                    ref = control.get("publication")
                    if (ref and control.get("published_outputs", {}).get(MATCHING_ROLE, {}).get("job_id") == ref["job_id"]
                            and (recovered := self._recover_matching_publication(ref, ctx)) != ref):
                        pub = self._publication(recovered)
                        state["publications"][pub["stage"]] = recovered
                        for item in reversed(state["history"]):
                            if (item.get("record") or {}).get("draft") == ref:
                                item["record"]["draft"] = recovered
                                break
                        return self._change(state, publication=recovered, published_outputs=pub["outputs"])
                    return control
                pending = record["pending"]
                job = self._lookup_pending(pending, ctx.run_id) if pending else None
                original = record.get("maestro_source_job_id")
                if (pending and pending["phase"] in {"planned", "allocated"}) or (
                        not pending and not record["jobs"] and not record["draft"] and record["calls"]):
                    if job is not None:
                        self.engine.state.update(job["id"], "cancelled", Observation(
                            execution_status="not_run", summary="Stage dispatch did not reach the native handler",
                            evidence_level="administrative").model_dump())
                    if original:
                        record["pending"] = None
                        return self._change(state, status="reconcile_required", stage_execution_status="unknown",
                                            active_job_id=original, reasons=["child_reconciliation_required"])
                    record["retryable"] = not record["jobs"] or control["stage"] in (PV_STAGES | {"post_sim"})
                    record["recovery"] = {"phase": "not_dispatched", "job_id": job["id"] if job else None}
                    record["pending"] = None
                    return self._change(state, status="cancelled" if record["cancel_requested"] else "stage_failed",
                                        stage_execution_status="cancelled" if record["cancel_requested"] else "not_run",
                                        active_job_id=None, reasons=["dispatch_not_run"])
                cancelling = record["cancel_requested"]
                if original and job is None:
                    job = self._readback_job(original)
            if job is not None and _stage_execution(job) in {"running", "unknown"}:
                return self._reconcile_child(ctx, state, job, cancelling)
            with self._transaction():
                state = self._load(ctx.run_id)
                if job is not None:
                    if control := self._settle_child(state, job):
                        return control
                record = state["record"]
                if len(record["jobs"]) < len(record.get("run_calls", record["calls"])):
                    return self._change(state, status="ready", active_job_id=None, reasons=[],
                                        stage_execution_status="not_run")
            return self._finish_stage(ctx)

    def _reconcile_child(self, ctx, state, job, cancelling):
        from ..workflows import maestro_run_identity, reconcile_maestro_start

        call = receipt = data = None
        source_job_id = state["record"].get("maestro_source_job_id") if cancelling else None
        original_id = source_job_id or job["id"]
        if "job_reconcile" in self.engine.tools:
            try:
                receipt = self.engine.inline("job_reconcile", {"job_id": original_id, "cancel_remote": cancelling}, ctx)
                if receipt["status"] == "succeeded" and self.engine.verify_evidence(receipt["id"]):
                    result = receipt["observation"]["data"]
                    if result.get("job_id") == original_id:
                        data = result
            except (OSError, KeyError, TypeError, ValueError, PermissionError) as exc:
                ctx.emit("stage_reconciliation_unavailable", {"reason": str(exc)[:400]})
        replaced = bool(data and data.get("generation_replaced") is True)
        terminated = bool(data and (replaced or data.get("all_terminated") is True))

        if job["tool"] == "virtuoso_maestro" and not cancelling and not terminated:
            native_run = maestro_run_identity(self.engine, job) or reconcile_maestro_start(self.engine, job, ctx)
            if native_run:
                history, marker = native_run
                args = {key: value for key, value in job["arguments"].items()
                        if key in ("lib", "cell", "profile", "timeout_seconds", "tests")}
                call = {"tool": "virtuoso_maestro", "arguments": {
                    **args, "action": "results", "history": history, "marker": marker,
                }}
        elif job["tool"] in {"virtuoso_schematic_draw", "virtuoso_symbol_generate", "virtuoso_vxl"} and not cancelling and not replaced:
            from ..virtuoso_adapter import managed_stage_result_pending

            if managed_stage_result_pending(ctx, job):
                work = self.engine.state.work_dir(job)
                export_started = job["tool"] == "virtuoso_schematic_draw" and any(
                    any((directory / name).is_file() for name in ("execution.json", "exec-ref.json"))
                    for directory in work.glob("aucdl-stage-*"))
                if not export_started or terminated:
                    call = {"tool": job["tool"], "arguments": job["arguments"]}
        if call:
            self._check_call(state, call, ctx.principal)
            with self._transaction():
                state = self._load(ctx.run_id)
                record = state["record"]
                if not record["cancel_requested"]:
                    original_unsettled = job["id"] not in record["jobs"]
                    if original_unsettled:
                        record["jobs"].append(job["id"])
                        record.setdefault("superseded_native_jobs", []).append(job["id"])
                    if job["tool"] == "virtuoso_maestro":
                        record.setdefault("maestro_source_job_id", job["id"])
                    calls = record.setdefault("run_calls", list(record["calls"]))
                    if original_unsettled or len(record["jobs"]) == len(calls):
                        calls.insert(len(record["jobs"]), call)
                    record["pending"] = None
                    self._change(state, status="running", stage_execution_status="running")
                else:
                    return state["control"]
            return self._drive(ctx)
        with self._transaction():
            state = self._load(ctx.run_id)
            record = state["record"]
            if terminated:
                receipts = data.get("receipts", [])
                phases = {item.get("state") for item in receipts}
                before_admission = (phases == {"not_run"} and len(receipts) == 1
                                    and receipts[0].get("managed_admission") is True and not replaced)
                layout_input_detail = _layout_input_validation_detail(job)
                retryable = before_admission or (not replaced and bool(phases)
                    and state["control"]["stage"] in (PV_STAGES | {"post_sim"})
                    and phases <= {"not_run", "failed", "cancelled", "timed_out"}) or layout_input_detail is not None
                recovery = {"phase": "not_dispatched" if before_admission else "terminated",
                            "job_id": original_id, "reconciliation_id": receipt["id"],
                            "termination_verified": True, "generation_replaced": replaced}
                if not retryable:
                    args = job["arguments"]
                    if {"lib", "cell"} <= args.keys():
                        default_view = {"virtuoso_vxl": "layout", "virtuoso_maestro": "maestro",
                                        "virtuoso_symbol_generate": "symbol"}.get(job["tool"], "schematic")
                        recovery["unverified_target"] = {"lib": args["lib"], "cell": args["cell"],
                            "view": args.get("layout_view", args.get("symbol_view", default_view))}
                    child_data = (job.get("observation") or {}).get("data", {})
                    for field in ("scratch_view", "candidate_view", "recovery_view"):
                        if isinstance(child_data.get(field), str):
                            recovery.setdefault("scratch_views", []).append(child_data[field][:200])
                    recovery["publication_quarantined"] = True
                record["recovery"] = recovery
                record["pending"] = None
                record["retryable"] = retryable
                cancelled = record["cancel_requested"] or phases == {"cancelled"}
                return self._change(state, status="cancelled" if cancelled else "stage_failed" if retryable else "stopped",
                                    stage_execution_status="cancelled" if cancelled else "not_run" if before_admission else "failed",
                                    active_job_id=None, card=None, recovery=recovery,
                                    reasons=["original_child_terminated_without_stage_evidence"],
                                    **({"reason_detail": layout_input_detail} if layout_input_detail else {}))
            recovery = {"phase": "unknown", "job_id": original_id,
                        "termination_verified": False, "generation_replaced": False}
            record["recovery"] = recovery
            if receipt is not None:
                recovery["reconciliation_id"] = receipt["id"]
            return self._change(state, status="reconcile_required", stage_execution_status="unknown",
                                recovery=recovery, reasons=["cancel_requested" if record["cancel_requested"]
                                                            else "child_reconciliation_required"])

    def retry(self, cmd, ctx):
        with self._driver(ctx.run_id), self._transaction():
            state = self._check_cursor(ctx.run_id, cmd)
            control, record = state["control"], state["record"]
            recovery = record.get("recovery") if isinstance(record, Mapping) else None
            deterministic_stage_failure = (
                control["status"] == "stage_failed"
                and isinstance(record, Mapping)
                and not record.get("cancel_requested")
                and not record.get("pending")
                and control.get("active_job_id") is None
                and control.get("stage_execution_status") in {"failed", "succeeded"}
                and (recovery is None or recovery.get("termination_verified") is True)
            )
            stopped_after_verified_termination = (
                control["status"] == "stopped"
                and isinstance(record, Mapping)
                and not record.get("cancel_requested")
                and control.get("stage_execution_status") in {"failed", "interrupted"}
                and isinstance(recovery, Mapping)
                and recovery.get("termination_verified") is True
            )
            if not (
                (control["status"] == "stage_failed" and record and record.get("retryable"))
                or deterministic_stage_failure
                or stopped_after_verified_termination
            ):
                raise StageConflict("Retry requires a failed attempt with confirmed termination")
            if stopped_after_verified_termination:
                active = self._session_state(control["session_id"])
                if active and active["control"]["run_id"] != ctx.run_id and active["control"]["status"] not in _PLAN_ENDED:
                    raise StageConflict("Stage session already owns an active run")
            retries = state.get("stage_retries", control["attempt"] - 1)
            if retries >= 2:
                raise StageConflict("Stage retry limit reached")
            state["history"].append({"stage": control["stage"], "attempt": control["attempt"], "record": record})
            state["stage_retries"] = retries + 1
            state["retry_input_sha256"] = record["input_sha256"]
            state["record"] = None
            if "stage_options" in cmd:
                state["stage_options"] = dict(state.get("stage_options", {}))
                self._merge_stage_options(state, cmd["stage_options"], replacing=True)
                state.pop("retry_input_sha256", None)
            if state.get("implicit_layout") and control["stage"] == "layout":
                # Attempt > 1 automatically enables replace=True for the stage-owned implicit
                # layout_<hash> view, which legitimately revises input_sha256 vs attempt 1.
                state.pop("retry_input_sha256", None)
            updated = self._change(state, attempt=control["attempt"] + 1, status="entry_pending", card=None,
                                   stage_execution_status="not_run", active_job_id=None, reasons=[])
            if stopped_after_verified_termination:
                self._index_session(state)
            return updated

    def cancel(self, cmd, ctx):
        with self._transaction():
            state = self._check_cursor(ctx.run_id, cmd)
            control = state["control"]
            if control["status"] in _PLAN_ENDED:
                return control
            record = state["record"]
            if control["status"] in {"running", "reconcile_required"}:
                record["cancel_requested"] = True
                if control["active_job_id"]:
                    self.engine.state.cancel(control["active_job_id"])
                marked = self._change(state, status="reconcile_required", reasons=["cancel_requested"])
            else:
                state["binding"] = None
                return self._change(state, status="cancelled", stage_execution_status="cancelled",
                                    active_job_id=None, card=None, reasons=[])
        try:
            return self.reconcile({**cmd, "expected_version": marked["cursor_version"]}, ctx)
        except StageConflict:
            # An in-flight advance retains the driver and observes the saved intent.
            return self.status(ctx.run_id, session_id=cmd["session_id"])

    def _publish_options(self, args, ctx):
        options = args.get("stage_options", {})
        if args.get("publish_to_workspace") is False or options.get("publish_to_workspace") is False:
            with self._transaction():
                state = self._check_cursor(ctx.run_id, args)
                publish = state["control"].get("workspace_publish")
                if state.get("workspace_publish_admitted"):
                    raise StageConflict("Workspace publishing was already admitted. This opt-out did not take effect.")
                if (not publish or publish.get("reconcile_required")) and not state.get("workspace_publish_opt_out"):
                    state["workspace_publish_opt_out"] = True
                    self._save(state)
        if "publish_to_workspace" not in options:
            return args
        args = dict(args)
        args.pop("stage_options")
        native_options = {key: value for key, value in options.items() if key != "publish_to_workspace"}
        if native_options:
            args["stage_options"] = native_options
        return args

    def invoke(self, args, ctx):
        operations = {"prepare": self.prepare, "reconcile": self.reconcile, "retry": self.retry, "cancel": self.cancel}
        try:
            args = _normalize_session_alias(args)
            if "session_id" not in args:
                raise ValueError("session_id is required (pass session_id; stage_run_id is accepted as an alias)")
            op = args["op"]
            if op == "status":
                control = self.status(ctx.run_id, session_id=args["session_id"])
            elif op == "bundle":
                self._publish_options(args, ctx)
                with self._transaction():
                    control = self._check_cursor(ctx.run_id, args)["control"]
            elif op == "compose":
                control = self.compose(args, ctx)
            elif op == "advance":
                control = self.advance(self._publish_options(args, ctx), ctx, prepare_requested="stage_options" in args)
            else:
                control = operations[op](self._publish_options(args, ctx), ctx)
            if op == "bundle" or (op in {"advance", "reconcile"} and control["status"] in {"completed", "plan_completed"}
                                 or op != "status" and set(control["reasons"]) & {
                    "run_budget_stopped", "post_sim_margin_waived"}):
                control = self._ensure_bundle(control, explicit=op == "bundle", ctx=ctx)
        except ComposeIntentError as exc:
            return Observation(execution_status="not_run", summary=str(exc)[:500],
                               data={"compose_hint": exc.hint}, evidence_level="administrative")
        except (KeyError, ValueError, StageConflict, ValidationError) as exc:
            return Observation(execution_status="not_run", summary=str(exc)[:500], evidence_level="administrative")
        data = {"stage_control": _control_view(control)}
        if (control.get("status") in {"stage_failed", "blocked", "awaiting_tradeoff"}
                or "drc_residual_violations_warning" in control.get("reasons", ())):
            skill = _recommended_skill_for_failure(
                control.get("stage"),
                reasons=control.get("reasons", ()),
                detail=control.get("reason_detail", ""),
            )
            if skill:
                data["recommended_skill"] = skill
                data["recommended_skills"] = [skill]
        if "drc_residual_violations_warning" in control.get("reasons", ()):
            data["drc_residual_violations_warning"] = True
            current_state = self._load(ctx.run_id)
            rec_warn = ((current_state or {}).get("record") or {}).get("drc_waiver_warning")
            if isinstance(rec_warn, Mapping):
                data["drc_waived"] = bool(rec_warn.get("waived"))
                data["warnings"] = [rec_warn.get("message", "drc_residual_violations_warning")]
            else:
                data["drc_waived"] = False
                data["warnings"] = [control.get("reason_detail") or "drc_residual_violations_warning"]
        if outputs := control.get("published_outputs"):
            data["published_outputs"] = outputs
        if bundle := control.get("signoff_bundle"):
            data["signoff_bundle"] = bundle
        if publish := control.get("workspace_publish"):
            data["workspace_publish"] = publish
        layout = control.get("layout_acceptance")
        if layout:
            data["layout_acceptance"] = layout
        verification = bundle["verification_status"] if op == "bundle" else (
            layout["verification_status"] if layout else "not_evaluated")
        return Observation(summary="Stage control state", data=data, evidence_level="administrative",
                           execution_status="failed" if op == "bundle" and bundle.get("error") else "succeeded",
                           verification_status=verification)

    def _bundle_contents(self, state):
        control = state["control"]
        completed = control["status"] == "plan_completed"
        if control["status"] in {"running", "reconcile_required"}:
            raise StageConflict("Cannot build signoff bundle while a stage is running or requires reconciliation")
        best = self._best_entry(state)
        selected = best if not completed else None
        publications = selected["publications"] if selected else state["publications"]
        current = state["record"]
        if not publications and not selected and not (current and current.get("candidate_post_report")):
            raise StageConflict("Cannot build signoff bundle before terminal stage completion")
        attempts = {item["record"]["draft"]["sha256"]: item for item in state["history"]
                    if item["record"].get("draft")}
        roles = {}
        corners = {}
        approvals = []
        for stage, ref in publications.items():
            publication = self._publication(ref)
            if (publication["stage"], publication["plan_sha256"]) != (stage, control["plan_sha256"]):
                raise ValueError("Signoff publication belongs to another stage plan")
            if attempt := attempts.get(ref["sha256"]):
                record = attempt["record"]
                roles.update({role: source for role, source in record["refs"].items() if role in ARTIFACT_NAMES})
                if observed := record.get("observed_corners"):
                    corners[stage] = observed
            roles.update(publication["outputs"])
        if selected:
            roles.update({**selected["input_roles"], "post_report": selected["snapshot"]["post_report"]})
            if observed := selected.get("corners"):
                corners["post_sim"] = observed
        elif current and current.get("candidate_post_report"):
            roles.update({role: ref for role, ref in current["refs"].items() if role in ARTIFACT_NAMES})
            roles["post_report"] = current["candidate_post_report"]
            if observed := current.get("observed_corners"):
                corners["post_sim"] = observed
        for attempt in [*state["history"], {"record": current, "approval": state.get("approval")}]:
            record = attempt["record"] or {}
            if record.get("card"):
                approvals.append({"card": record["card"], "receipt": attempt.get("approval")})
        if ref := roles.get("pex_manifest"):
            pex = self._pex_manifest(ref)
            _bind_arguments(roles, {role: pex["request"][role] for role in ("gds", "cdl", "lvs_receipt", "pin_contract")})
        for role, ref in roles.items():
            if role in ARTIFACT_NAMES:
                self._artifact(ref)
        documents = {role: self._artifact_json(ref) for role, ref in roles.items()
                     if role in ARTIFACT_NAMES and role not in {"gds", "cdl"}}
        if "drc_receipt" in documents or "lvs_receipt" in documents:
            # Verify post-PV revision integrity so schematic/layout tampering after DRC/LVS blocks bundle export.
            external = state.get("plan", {}).get("external", {})
            for rev_role in ("schematic_rev", "layout_rev", "gds", "cdl"):
                if rev_role in external and rev_role in roles and external[rev_role] != roles[rev_role]:
                    if not any(rev_role in self._publication(pub_ref)["outputs"] for pub_ref in publications.values()):
                        raise EntryBlocked(
                            "pv_revision_drift",
                            f"pv_revision_drift: {rev_role} changed after DRC/LVS verification",
                        )
            pex_opts = _stage_options(state, "pex") if "pex" in state.get("plan", {}).get("stages", ()) else {}
            pex_pol = documents.get("pex_policy", {}) if isinstance(documents.get("pex_policy"), Mapping) else {}
            bundle_waive_drc = bool(
                pex_opts.get("waive_drc") is True
                or pex_opts.get("allow_drc_waiver") is True
                or pex_pol.get("waive_drc") is True
                or pex_pol.get("allow_drc_waiver") is True
                or any(
                    isinstance((item.get("record") or {}).get("drc_waiver_warning"), Mapping)
                    for item in state.get("history", ())
                )
            )
            self._check_identities(
                roles, documents,
                stage="pex" if bundle_waive_drc else None,
                waive_drc=bundle_waive_drc,
            )
        pre, post = documents.get("pre_baseline", {}), documents.get("post_report", {})
        if post.get("pex_id") != documents.get("pex_manifest", {}).get("pex_id"):
            if post:
                raise ValueError("Signoff Post-Sim report and PEX manifest identify different extractions")
        simulations = post.get("simulations", [])
        pv_not_verified = [name for name in STAGE_ORDER if name in PV_STAGES and name not in publications]
        scope = _stage_scope(state["plan"]["stages"], publications)
        summary = {"schema_version": 1, "run_id": control["run_id"], "plan_sha256": control["plan_sha256"],
                   "verification_status": "passed" if completed and ("layout" not in publications or not pv_not_verified)
                   else "partial",
                   **scope,
                   "corners": corners.get("post_sim", corners.get("pre_sim")),
                   "simulation_corners": corners,
                   "pre_metrics": [{"point": sim["point"], "measurements": sim.get("measurements", {})}
                                   for sim in simulations if sim["representation"] == "schematic"]
                   or pre.get("metrics", pre.get("points", [])),
                   "post_metrics": [{"point": sim["point"], "measurements": sim.get("measurements", {})}
                                    for sim in simulations if sim["representation"] == "extracted"]
                   or post.get("metrics", []),
                   "pre_vs_post": comparison_rows(post), "top_rc": post.get("top_rc", [])}
        if "layout" in state["plan"]["stages"]:
            summary["pv_not_verified"] = pv_not_verified
            layout = publications.get("layout")
            layout_record = attempts.get(layout["sha256"], {}).get("record") if layout else current
            if acceptance := (layout_record or {}).get("layout_acceptance"):
                summary["layout_acceptance"] = {**acceptance, "pv_not_verified": pv_not_verified}
        if best and best["snapshot"]["post_report"] == roles.get("post_report"):
            summary["best_so_far"] = control["best_so_far"]
        if publish := control.get("workspace_publish"):
            summary["workspace_publish"] = publish
        audit = {"stage_approvals": approvals, "active_card": control["card"],
                 "decisions": [{key: value for key, value in decision.items() if key != "control"}
                               for decision in state["decisions"].values()],
                 "post_sim_rounds": state.get("layout_refinement", {}).get("rounds", []),
                 "waiver": control.get("best_so_far", {}).get("waiver")}
        if recovery := (current or {}).get("recovery"):
            audit["recovery"] = recovery
        if control["stage"] == "layout" and current and current.get("layout_acceptance"):
            audit["current_layout_attempt"] = {"attempt": control["attempt"], "status": control["status"],
                                               "acceptance": current["layout_acceptance"]}
        return roles, documents, summary, audit

    def _workspace_readback_path(self, publication, role, design, binding):
        library = Path(binding["bridge"]) / "project" / design["lib"]
        for ref in publication["producer"]["evidence"]:
            if ref["host_id"] != binding["host_alias"]:
                continue
            if ref["kind"] == "schematic_readback" and role == "schematic_rev":
                proof = self._artifact_json(ref)
            elif ref["kind"] in {"layout_readback", "maestro_readback"}:
                document = self._artifact_json(ref)
                proof = document.get("after", document).get("revisions", {}).get(role, document)
            else:
                continue
            path = Path(proof.get("path", ""))
            if (path.is_absolute() and ".." not in path.parts and library in path.parents
                    and proof.get("sha256") == design["revision_sha256"]):
                return path.relative_to(library)

    def _workspace_frozen_inputs(self, state, publications, library, binding, revisions):
        for item in reversed(state["history"]):
            stage, record = item["stage"], item["record"]
            if stage not in publications or record.get("draft") != state["publications"][stage]:
                continue
            if ref := record["refs"].get("schematic_rev"):
                design = self._revision({"schematic_rev": self._artifact_json(ref)}, "schematic_rev")
                if design["lib"] == library.name:
                    filename = str(Path(design["cell"], design["view"], OA_FILES["schematic_rev"]))
                    revisions.setdefault(filename, design["revision_sha256"])
            for ref in publications[stage]["producer"]["evidence"]:
                if ref["kind"] not in {"layout_readback", "maestro_readback"} or ref["host_id"] != binding["host_alias"]:
                    continue
                proof = self._artifact_json(ref)
                native = proof.get("after", proof).get("revisions", {})
                if "source_path" in proof:
                    native = {**native, "layout_source": {"path": proof["source_path"], "sha256": proof["source_sha256"]}}
                for role, entry in native.items():
                    path = Path(entry["path"])
                    if ".." in path.parts or library not in path.parents:
                        continue
                    relative = path.relative_to(library)
                    if role == "maestro_setup":
                        hashes = entry.get("files")
                        if not hashes:
                            raise ValueError("Frozen Maestro setup lacks byte-level evidence for workspace publication")
                        for name, sha in hashes.items():
                            if Path(name).name != name:
                                raise ValueError("Invalid frozen Maestro setup filename")
                            revisions.setdefault(str(relative.with_name(name)), sha)
                    else:
                        revisions.setdefault(str(relative), entry["sha256"])

    def _admit_workspace_publish(self, control):
        with self._transaction():
            current = self._check_cursor(control["run_id"], {"session_id": control["session_id"],
                                                             "expected_version": control["cursor_version"]})
            if current.get("workspace_publish_opt_out"):
                return "run_opt_out"
            if os.environ.get("EDASTACK_NO_PUBLISH") == "1" or os.environ.get("EDASTACK_WORKSPACE_PUBLISH") == "0":
                return "server_opt_out"
            current["workspace_publish_admitted"] = {
                "cds_lib_path": str(self.settings.workspace_publish_cds_lib),
                "project_dir": str(self.settings.workspace_publish_project_dir),
            }
            self._save(current)
        return None

    def _publish_workspace(self, state, ctx, *, previous=None):
        def skipped(reason):
            return previous or workspace_publish.receipt("skipped", cds_lib, reason=reason)

        cds_lib = self.settings.workspace_publish_cds_lib
        if state["plan"].get("publish_to_workspace") is False or state.get("workspace_publish_opt_out"):
            return skipped("run_opt_out")
        if os.environ.get("EDASTACK_NO_PUBLISH") == "1" or os.environ.get("EDASTACK_WORKSPACE_PUBLISH") == "0":
            return skipped("server_opt_out")
        if not self.settings.workspace_publish_enabled:
            return skipped("disabled")
        if previous and (previous["cds_lib_path"], previous["project_dir"]) != (
                str(cds_lib), str(self.settings.workspace_publish_project_dir)):
            return {**previous, "reason": "Restore the original workspace publish destination to reconcile this run."}
        binding = workspace_publish.managed_source(self.settings)
        pinned = "workspace_publish_source" in state
        if binding is None or pinned and state["workspace_publish_source"] != binding:
            return skipped("managed_workspace_unbound_or_changed")
        try:
            revisions = {}
            source_lib = None
            proved_workspace = pinned
            roles = set()
            publications = {}
            plan_sha = state["control"]["plan_sha256"]
            for stage, role in (("layout", "layout_rev"), ("pre_sim", "schematic_rev"), ("schematic", "schematic_rev")):
                if ref := state["publications"].get(stage):
                    publication = self._publication(ref)
                    publications[stage] = publication
                    if publication["plan_sha256"] != plan_sha:
                        raise ValueError("Workspace publication source belongs to another plan")
                    if role not in roles and (source := publication["outputs"].get(role)):
                        design = self._revision({role: self._artifact_json(source)}, role)
                        path = self._workspace_readback_path(publication, role, design, binding)
                        source_lib = source_lib or design["lib"]
                        if design["lib"] == source_lib:
                            proved_workspace = proved_workspace or path is not None
                            relative = path or Path(design["cell"], design["view"], OA_FILES[role])
                            revisions[str(relative)] = design["revision_sha256"]
                        roles.add(role)
            if source_lib and proved_workspace:
                library = Path(binding["bridge"]) / "project" / source_lib
                self._workspace_frozen_inputs(state, publications, library, binding, revisions)
                result = workspace_publish.publish(ctx, binding, source_lib, plan_sha, revisions,
                                                   reconcile=previous is not None,
                                                   admit=lambda: self._admit_workspace_publish(state["control"]))
                if previous and result["status"] == "skipped":
                    return previous
                return result
        except (OSError, KeyError, TypeError, ValueError, ValidationError) as exc:
            return {**previous, "reason": str(exc)[:400]} if previous else workspace_publish.receipt(
                "failed", cds_lib, reason=str(exc)[:400])
        reason = "no_published_oa_library" if pinned else "managed_workspace_unbound_or_changed"
        return skipped(reason)

    def _ensure_bundle(self, control, *, explicit=False, decision_key=None, ctx=None):
        def settled(control):
            return ("signoff_bundle" in control and not explicit
                    and (control["status"] != "plan_completed" or "workspace_publish" in control))

        if settled(control):
            return control
        run = control["run_id"]
        cmd = {"session_id": control["session_id"], "expected_version": control["cursor_version"]}
        archive = SignoffBundle(self.settings, self.engine.state.job, run)
        try:
            with _stage_lock(self._checkpoint(run).with_name(".bundle.lock")):
                with self._transaction():
                    state = self._check_cursor(run, cmd)
                    if settled(state["control"]):
                        return state["control"]
                previous = state["control"].get("workspace_publish")
                if state["control"]["status"] == "plan_completed" and (
                        previous is None or explicit and previous.get("reconcile_required")):
                    if previous is None and (admitted := state.get("workspace_publish_admitted")):
                        previous = {**workspace_publish.receipt(
                            "failed", admitted["cds_lib_path"], reason="The original publication was interrupted"),
                                    **admitted, "reconcile_required": True}
                    publish = self._publish_workspace(state, ctx, previous=previous)
                    with self._transaction():
                        state = self._check_cursor(run, cmd)
                        state.pop("workspace_publish_admitted", None)
                        state["control"]["workspace_publish"] = publish
                        state["control"].pop("signoff_bundle", None)
                        control = self._save(state)
                with archive.build(*self._bundle_contents(state)) as (directory, bundle):
                    with self._transaction():
                        current = self._check_cursor(run, cmd)
                        archive.publish(directory)
                        current["control"]["signoff_bundle"] = bundle
                        if decision_key is not None:
                            current["decisions"][decision_key]["control"] = dict(current["control"])
                        return self._save(current)
        except StageConflict:
            raise
        except (OSError, KeyError, TypeError, ValueError, ValidationError) as exc:
            err_text = str(exc)
            code = getattr(exc, "code", None)
            if not code:
                err_cf = err_text.casefold()
                if ("revision_drift" in err_cf or "sha-256" in err_cf or "sha256" in err_cf
                        or "identity mismatch" in err_cf or "changed" in err_cf or "digest" in err_cf):
                    code = "pv_revision_drift"
                else:
                    code = "bundle_verification_failed"
            return {**control, "signoff_bundle": {
                "verification_status": "partial",
                "error": err_text[:400],
                "reason_codes": [code],
            }}

    def _export_call(self, state, jobs, outputs):
        """Request native exports only when a finished action identified the saved revision."""
        if not jobs:
            return None
        stage = state["control"]["stage"]
        if stage not in {"schematic", "pre_sim", "layout"} or any(
                self._is_export(job) for job in jobs):
            return None
        roles = [role for role in state["specs"][stage]["emitted_roles"]
                 if role not in outputs and role in {"schematic_rev", "pin_contract", "cdl", "layout_rev", "gds"}]
        if not roles:
            return None
        data = jobs[-1]["observation"]["data"]
        target = data.get("layout" if stage == "layout" else "design")
        if target is None and "schematic_rev" in outputs:
            target = self._artifact_json(outputs["schematic_rev"])
        tools = self.engine.tools
        if stage == "layout":
            binding = jobs[-1]["arguments"]
            revision = data.get("layout_revision") or (data.get("route_summary") or {}).get("layout_revision")
            if target is not None:
                revision = target["revision_sha256"]
            if (not isinstance(revision, str) or not SHA256.fullmatch(revision)
                    or data.get("binding_ok") is not True
                    or any(data.get(key) != [] for key in ("missing_instances", "missing_pins", "missing_pin_labels", "missing_nets"))
                    or self._layout_status(state, jobs, revision)["reason_codes"]):
                return None
            source = self._artifact_json(state["record"]["refs"]["schematic_rev"])
            design = self._revision({"schematic_rev": source}, "schematic_rev")
            target = {"lib": binding["lib"], "cell": binding["cell"], "view": binding.get("layout_view", "layout"),
                      "revision_sha256": revision, **{key: design[key] for key in ("pdk", "stack", "interface_sha256")}}
            vxl_actions = tools["virtuoso_vxl"].input_schema.get("properties", {}).get("action", {}).get("enum", [])
            if "virtuoso_export_stage_artifacts" not in tools and "export_gds" in vxl_actions:
                state["record"]["binding_revision"] = revision
                fields = ("lib", "cell", "sch_view", "layout_view", "profile", "timeout_seconds", "pdk")
                return {"tool": "virtuoso_vxl", "arguments": {
                    **{key: binding[key] for key in fields if key in binding}, "action": "export_gds"}}
        if "virtuoso_export_stage_artifacts" not in tools:
            return None
        if target is None:
            return None
        validate_contract("DesignRev", target)
        if not _dispatch_targets(target, self.root) <= set(state["targets"]):
            raise ValueError("Native export target is outside the stage reservation")
        if stage == "layout":
            state["record"]["binding_revision"] = target["revision_sha256"]
        return {"tool": "virtuoso_export_stage_artifacts", "arguments": {"target": target, "want": roles}}

    @staticmethod
    def _is_export(job):
        return job["tool"] == "virtuoso_export_stage_artifacts" or (
            job["tool"] == "virtuoso_vxl" and job["arguments"].get("action") == "export_gds")

    def _collect_outputs(self, state, jobs):
        control, record = state["control"], state["record"]
        stage = control["stage"]
        outputs = {}
        maestro = stage == "pre_sim" and jobs and (record.get("generated_tb") or jobs[0]["tool"] == "virtuoso_maestro")
        if maestro:
            available = {**state["plan"].get("external", {}), **state.get("outputs", {}), **record["refs"]}
            outputs.update({role: available[role] for role in ("schematic_rev", "pin_contract", "cdl")
                            if role in available and isinstance(available[role], Mapping) and "artifact_id" in available[role]})
        evidence = []
        superseded = _superseded_jobs(record)
        for job in jobs:
            if job["id"] in superseded:
                # The recovery child supplies checked evidence. The original stays in the lineage.
                continue
            self.engine.verify_evidence(job["id"])
            if record.get("generated_tb") and (job["tool"] in {"virtuoso_schematic_draw", "virtuoso_symbol_generate"}
                                                or job["arguments"].get("action") == "setup"):
                continue
            if stage == "layout" and job["arguments"].get("action") not in {None, "check_binding", "export_gds"}:
                continue
            data = job["observation"]["data"]
            native = data.get("native_receipt") or data.get("native_stage_receipt")
            if native is not None:
                validate_contract("NativeStageReceipt", native)
                admitted = {record["input_sha256"], digest(job["arguments"])}
                if job["tool"] == "virtuoso_pre_sim_size" and job["arguments"].get("action") == "resume":
                    admitted.add(digest(record["calls"][0]["arguments"]))
                if (native["stage"] != stage or native["execution_phase"] != "completed"
                        or native["job_ids"] != [job["id"]]
                        or native["input_sha256"] not in admitted):
                    raise ValueError("Native stage receipt does not match the admitted job and inputs")
            provided = native["outputs"] if native is not None else data.get("stage_outputs", {})
            if stage == "pex" and native is None and "pex_manifest" in data:
                provided = {"pex_manifest": data["pex_manifest"]}
            validate_contract("RoleMap", provided)
            if set(provided) - set(state["specs"][stage]["emitted_roles"]):
                raise ValueError("Child advertised an artifact outside its stage output contract")
            for role, ref in provided.items():
                if role == MATCHING_ROLE:
                    if ref != record["refs"].get(role):
                        raise ValueError("Matching contracts are derived by the stage publisher")
                    continue
                self._artifact(ref)
                if ((ref["job_id"], ref["run_id"]) != (job["id"], job["run_id"])
                        and ref != record["refs"].get(role)):
                    raise ValueError("Stage output belongs to a different job and is not an unchanged input")
                if role in outputs and outputs[role] != ref:
                    raise ValueError("Stage child outputs conflict")
                outputs[role] = ref
            if native:
                for ref in native["evidence"]:
                    self._artifact(ref)
                    if (ref["job_id"], ref["run_id"]) != (job["id"], job["run_id"]):
                        raise ValueError("Native evidence belongs to a different job")
                    evidence.append(ref)
        if maestro:
            outputs.setdefault("tb_snapshot", record.get("runtime_tb") or record["refs"]["tb_snapshot"])
        return outputs, evidence

    def _verify_outputs(self, state, outputs, jobs):
        stage = state["control"]["stage"]
        refs = state["record"]["refs"]
        stage_docs = {role: self._artifact_json(ref) for role, ref in outputs.items() if role not in {"gds", "cdl"}}
        if stage == "schematic":
            design = self._revision(stage_docs, "schematic_rev")
            if state["plan"].get("pdk", design["pdk"]) != design["pdk"]:
                raise ValueError("Schematic publication differs from the declared PDK")
            arguments = jobs[0]["arguments"]
            if any(design[key] != arguments.get(key, "schematic" if key == "view" else None)
                   for key in CELLVIEW_KEYS):
                raise ValueError("Schematic publication targets another cellview")
            self._check_identities(outputs, stage_docs)
        elif stage == "pre_sim":
            design = self._revision(stage_docs, "schematic_rev")
            origin = self._revision({"schematic_rev": self._artifact_json(refs["schematic_rev"])}, "schematic_rev")
            gate_job = next(j for j in reversed(jobs) if not self._is_export(j))
            sizing = gate_job["observation"]["data"].get("sizing_result")
            if jobs[0]["tool"] == "virtuoso_pre_sim_size" and sizing is not None:
                from ..sizing import validate_draft_target

                writer = self._artifact_json(refs["test_plan"])["writer"]
                target = validate_draft_target(origin, writer["target"])
                commit = sizing.get("commit") or {}
                if (not _dispatch_targets(target, self.root) <= set(state["targets"])
                        or any(design[key] != target[key] for key in target if key != "revision_sha256")
                        or commit.get("before") != origin or commit.get("after") != design
                        or commit.get("state") != "committed" or commit.get("check_errors") != 0
                        or commit.get("final_evidence") != outputs["pre_baseline"]):
                    raise ValueError("Sizing publication differs from the reserved draft or its checked commit")
                patch = self._artifact_json(commit["patch_receipt"])
                if (patch.get("state") != "saved" or patch.get("before_sha256") != target["revision_sha256"]
                        or patch.get("after_sha256") != design["revision_sha256"]):
                    raise ValueError("Sizing commit lacks saved OA revision readback")
            else:
                if any(design[key] != origin[key] for key in (*CELLVIEW_KEYS, "pdk", "stack", "interface_sha256")):
                    raise ValueError("Pre-Sim output changed the frozen DUT identity or interface")
                if (jobs[0]["tool"] == "virtuoso_maestro" or state["record"].get("generated_tb")) and design != origin:
                    raise ValueError("Fixed-point Pre-Sim changed the DUT revision")
            self._check_identities(outputs, stage_docs)
        elif stage == "layout":
            scheme = self._artifact_json(refs["schematic_rev"])
            design = self._revision(stage_docs, "layout_rev")
            arguments = jobs[0]["arguments"]
            if ((design["lib"], design["cell"], design["view"])
                    != (arguments["lib"], arguments["cell"], arguments.get("layout_view", "layout"))):
                raise ValueError("Layout publication targets another cellview")
            if any(self._is_export(job) for job in jobs) and (
                    stage_docs["layout_rev"].get("gds") != outputs["gds"]
                    or state["record"].get("binding_revision") != design["revision_sha256"]):
                raise ValueError("Native streamout differs from the accepted layout binding and GDS")
            if "gds" in stage_docs["layout_rev"] and stage_docs["layout_rev"]["gds"] != outputs["gds"]:
                raise ValueError("Layout revision references a different GDS artifact")
            self._check_identities(refs | outputs, stage_docs | {"schematic_rev": scheme})
        elif stage in {"drc", "lvs"}:
            input_docs = {"layout_rev": self._artifact_json(refs["layout_rev"])}
            if stage == "lvs":
                input_docs["schematic_rev"] = self._artifact_json(refs["schematic_rev"])
            drc_waived = (
                _stage_options(state, "drc").get("waive_drc") is True
                or _stage_options(state, "drc").get("allow_drc_waiver") is True
            )
            self._check_identities(refs | outputs, stage_docs | input_docs, stage=stage, waive_drc=drc_waived)
        elif stage == "pex":
            constraints = jobs[0]["arguments"] if jobs[0]["tool"] == "eda_pex_dspf" else {}
            self._pex_manifest(outputs["pex_manifest"], expected=refs, expected_arguments=constraints)
        elif stage == "post_sim":
            pex = self._artifact_json(refs["pex_manifest"])
            report = stage_docs["post_report"]
            if report.get("pex_id") != pex["pex_id"]:
                raise ValueError("Post-Sim publication did not use the admitted DSPF manifest")

    def _paired_baseline(self, baseline, snapshots):
        if not snapshots:
            return False
        if all(ref in baseline.get("snapshots", []) for ref in snapshots):
            return True
        for ref in snapshots:
            frozen = self._artifact_json(ref)
            if frozen.get("design") != baseline.get("design"):
                return False
            history = self._artifact_json(frozen["history_receipt"])
            if baseline.get("source") == "virtuoso_maestro":
                session = history.get("session_lcv")
                if isinstance(session, dict):
                    session = [session.get(key) for key in CELLVIEW_KEYS]
                if (not all(baseline.get(key) for key in ("history", "session_lcv", "setup_sha256"))
                        or history.get("history") != baseline["history"]
                        or session != baseline["session_lcv"]
                        or history.get("setup_sha256") != baseline.get("setup_sha256")):
                    return False
            elif not any(row.get("point") == frozen["point"]
                         and row.get("netlist", {}).get("sha256") == frozen["entry"]["sha256"]
                         and row.get("log", {}).get("sha256") == history["log"]["sha256"]
                         for row in baseline.get("points", ())):
                return False
        return True

    def _post_checks(self, state, job, report):
        refs = state["record"]["refs"]
        pex = self._artifact_json(refs["pex_manifest"])
        data = job["observation"]["data"]
        simulations = report.get("simulations")
        required = self._required_points(state, self._artifact_json(refs["test_plan"]))
        if simulations is None:
            observed = report.get("points", data.get("points", []))
            bound = ((report.get("extracted_bound") is True or data.get("extracted_bound") is True)
                     and _covers_points(required, observed))
        else:
            extracted = [point for point in simulations if point.get("representation") == "extracted"]
            snapshots = job["arguments"].get("snapshots", [])
            points = {digest(self._artifact_json(ref)["point"]) for ref in snapshots}
            bound = (bool(extracted) and len(extracted) == len(points)
                     and {digest(point["point"]) for point in extracted} == points
                     and _covers_points(required, [point["point"] for point in extracted])
                     and all(point.get("design") == pex["request"]["design"]
                             and point.get("pex_id") == pex["pex_id"] and point.get("ports")
                             and point["phase"].get("state") == "completed"
                             and point["phase"].get("termination_verified") is True
                             and type(point["phase"].get("exit_code")) is int and point["phase"]["exit_code"] == 0
                             for point in extracted))
            observed = [point["point"] for point in extracted]
        if selected := _corner_selection(state):
            bound = (bound and set(_point_corners(observed)) == set(selected)
                     and _corner_coverage(selected, observed))
        if not state["compare"]:
            return bool(bound), []
        baseline = self._artifact_json(refs["pre_baseline"])
        rows = comparison_rows(report)
        snapshots = job["arguments"].get("snapshots", [])
        paired = (report.get("baseline_sha256") == refs["pre_baseline"]["sha256"]
                  or self._paired_baseline(baseline, snapshots))
        specs = job["arguments"].get("specs")
        checks = [paired, baseline.get("design") == pex["request"]["design"],
                  bool(rows) and all(row.get("comparison_status") == "evaluated" for row in rows)]
        if isinstance(specs, list):
            checks.append(sorted(digest(row.get("metric")) for row in rows) == sorted(digest(spec) for spec in specs)
                          and all(row.get("point") == row["metric"].get("point") for row in rows))
        for metric, limit in _stage_options(state, "post_sim").get("delta_specs", {}).items():
            measured = [row.get("delta_abs") for row in rows
                        if isinstance(row.get("metric"), dict) and row["metric"].get("id") == metric]
            checks.append(bool(measured) and all(
                _numeric(value) and judge_metrics({metric: value}, {metric: limit})[0] for value in measured))
        return bool(bound), checks

    def _checks(self, state, job, evidence, output_docs, layout_acceptance=None):
        stage, record = state["control"]["stage"], state["record"]
        options = _stage_options(state, stage)
        obs = job["observation"]
        data = obs["data"]
        native1, native2 = data.get("gate1"), data.get("gate2")
        for gate in (native1, native2):
            if gate is not None:
                validate_contract("Gate", gate)
                if not 0 <= gate["failed"] <= gate["evaluated"] <= gate["required"]:
                    raise ValueError("Invalid native gate counts")
                for ref in gate["evidence"]:
                    self._artifact(ref)
        checked_native = obs["evidence_level"] == "native"
        drc_waived_stage = stage == "drc" and (
            options.get("waive_drc") is True or options.get("allow_drc_waiver") is True
        )
        accepted_verdict = (
            obs["verification_status"] not in {"failed", "partial"}
            or (stage == "layout" and obs["verification_status"] == "partial")
            or (drc_waived_stage and obs["execution_status"] == "succeeded")
        )
        gate1 = [checked_native and (accepted_verdict or stage == "post_sim" and native1 is not None)]
        gate2 = [checked_native and accepted_verdict]
        if native1 is not None:
            gate1.append(_passed_gate(native1))
        if native2 is not None:
            gate2.append(_passed_gate(native2))
        if stage == "schematic":
            gate1.extend([data.get("saved") is True, type(data.get("check_errors")) is int and data["check_errors"] == 0,
                          data.get("mismatches") == []])
            args = job["arguments"]
            if job["tool"] == "virtuoso_schematic_draw" and args.get("devices"):
                from ..schematic_draw import uses_trunk_routing

                if uses_trunk_routing(args):
                    gate1.append(type(data.get("check_warnings")) is int and data["check_warnings"] == 0)
            if "symbol" in record["calls"][0]["arguments"]:
                symbol = data.get("symbol", {})
                expected_pins = record["calls"][0]["arguments"].get("pins", [])
                gate1.append(symbol.get("saved") is True and symbol.get("pins") == len(expected_pins))
            gate2.append(bool(output_docs["pin_contract"].get("ordered_pins")))
        elif stage == "pre_sim":
            if job["tool"] == "virtuoso_pre_sim_size":
                sizing = data.get("sizing_result", data)
                commit = sizing.get("commit")
                if isinstance(commit, dict) and "artifact_id" in commit:
                    commit = self._artifact_json(commit)
                gate1.append(sizing.get("state") == "completed")
                gate2.extend([native1 is not None, native2 is not None,
                              (sizing.get("fixed_recheck") is True or
                               isinstance(commit, dict) and commit.get("state") == "committed"
                               and isinstance(commit.get("final_evidence"), dict)
                               and self._artifact(commit["final_evidence"]).is_file())])
            else:
                plan = self._artifact_json(record.get("runtime_test_plan") or record["refs"]["test_plan"])
                point_options = {**options, "expected_points": self._required_points(state, plan)}
                observed = [point for point in data.get("points", []) if point.get("ok") is True]
                gate1.extend(_pre_sim_checks(data, point_options).values())
                gate1.append(_covers_points(point_options["expected_points"], observed))
                if selected := _corner_selection(state):
                    gate1.append(set(_point_corners(observed)) == set(selected) and _corner_coverage(selected, observed))
                gate1.append(data.get("state") == "completed" and data.get("design") ==
                             self._revision(output_docs, "schematic_rev"))
                if "results" in data or "engineering_result" in data:
                    gate1.append(_simulation_result_evaluated(data, obs.get("metrics")))
                summary = data.get("spec_summary", {})
                if has_no_quantitative_specs(data) and (not plan.get("specs") or state.get("incremental_test_plan")):
                    if not options.get("specs") and native2 is None:
                        return _make_gate(gate1, evidence), {
                            "status": "not_applicable", "required": 0, "evaluated": 0, "failed": 0,
                            "reason_codes": ["no_quantitative_specs"], "evidence": evidence}
                else:
                    gate2.append(type(summary.get("checked_count")) is int and summary["checked_count"] > 0
                                 and summary.get("all_specs_passed") is True and not data.get("missing_measurements"))
        elif stage == "layout":
            fields = ("missing_instances", "missing_pins", "missing_pin_labels", "missing_nets")
            gate1.extend([data.get("binding_ok") is True, all(data.get(key) == [] for key in fields)])
            if record["calls"][0]["arguments"]["action"] in {"gen_from_source", "promote_pulsic"}:
                write = self._readback_job(record["jobs"][0])["observation"]
                gate1.append(write["data"].get("saved") is True)
        elif stage in {"drc", "lvs"}:
            native = data.get("stages", {}).get(stage, {})
            report = native.get("report", data.get("report", {}))
            if not isinstance(report, dict):
                report = {}
            gate1.extend([native.get("completed") is True or data.get("state") == "completed",
                          report.get("parsed") is True])
            if stage == "drc":
                rules = report.get("total_rules_checked")
                gate1.append(type(rules) is int and rules > 0)
                drc_opts = _stage_options(state, "drc")
                drc_waived = bool(drc_opts.get("waive_drc") is True or drc_opts.get("allow_drc_waiver") is True)
                drc_ok = _drc_passed(report, data, block_mode=job["arguments"].get("block_mode", True))
                if not drc_ok and drc_waived:
                    record["drc_waiver_warning"] = {
                        "code": "drc_residual_violations_warning",
                        "waived": True,
                        "violation_count": report.get("raw_violation_count") or report.get("physical_results") or 1,
                        "message": "DRC residual violations explicitly waived via stage_options.waive_drc=True; LVS remains a hard gate.",
                    }
                gate2.append(drc_ok or drc_waived)
            else:
                erc = report.get("erc_errors")
                # _verify_outputs already checked any raw report in this LVS
                # receipt. P1's parsed summary omits an explicit overall flag.
                whole_design = (report.get("overall_correct", True) is True
                                and report.get("scope", "overall") in ("overall", "top_level")
                                and ("overall_correct" in report or "scope" in report
                                     or output_docs["lvs_receipt"].get("report") in evidence))
                gate1.extend([report.get("status") == "CORRECT",
                              whole_design, report.get("mismatches", []) == []])
                gate2.append(report.get("passed", True) is True and type(erc) is int and erc == 0)
        elif stage == "pex":
            gate1.append(bool(output_docs["pex_manifest"]["phases"]))
            gate2.append(native2 is not None or obs["verification_status"] == "passed")
        elif stage == "post_sim":
            bound, comparisons = self._post_checks(state, job, output_docs["post_report"])
            gate1.extend([native1 is not None, bound])
            if "simulations" in data or "engineering_result" in data:
                gate1.append(_post_sim_result_evaluated(data))
            gate2.extend([native2 is not None, *comparisons])
        for name, spec in options.get("specs", {}).items():
            value = _metric(obs["metrics"], name)
            gate2.append(_numeric(value) and judge_metrics({name: value}, {name: spec})[0])
        incomplete = layout_acceptance["reason_codes"] if layout_acceptance else ()
        return _make_gate(gate1, evidence), _make_gate(gate2, evidence, incomplete)

    def _post_margins(self, state, job, report):
        """Score only fully measured limits in one frozen comparison domain."""
        options = _stage_options(state, "post_sim")
        observation = job["observation"]
        native = observation["data"].get("gate2")
        if (not native or native["required"] != native["evaluated"] or not native["required"]
                or native["status"] != ("failed" if native["failed"] else "passed")):
            return None
        margins, violations = {}, {}

        def observe(name, value, limit, epsilon=None):
            passed, margin = measure_limit(value, limit)
            scale = max(abs(bound) for bound in (limit["lower"], limit["upper"]) if bound is not None)
            normalized = margin / (max(scale, epsilon or 0) or 1.0)
            if not _numeric(normalized):
                raise ValueError("Post-Sim normalized margin exceeds numeric range")
            margins[name] = min(margins.get(name, math.inf), normalized)
            if not passed:
                violations[name] = min(violations.get(name, math.inf), normalized)
            return passed, margin

        specs = job["arguments"].get("specs")
        if specs:
            points = {digest(sim["point"]): sim["measurements"] for sim in report.get("simulations", [])
                      if sim["representation"] == "extracted"}
            native_failures = 0
            for spec in specs:
                measurement = points.get(digest(spec["point"]), {}).get(spec["id"], {})
                source = measurement.get("analysis_file")
                if (measurement.get("status") != "measured" or measurement.get("unit") != spec["unit"]
                        or not _numeric(measurement.get("value")) or source not in native["evidence"]
                        or (source["run_id"], source["job_id"]) != (job["run_id"], job["id"])):
                    return None
                result, margin = observe(spec["id"], measurement["value"], spec["limit"], spec["epsilon"])
                if measurement.get("pass") is not result or measurement.get("margin") != margin:
                    return None
                native_failures += not result
            if (native["required"], native["failed"]) != (len(specs), native_failures):
                return None
        elif native["status"] == "failed":
            return None

        def configured(name, value, spec):
            if not _numeric(value):
                return False
            _, checked, _ = judge_metrics({name: value}, {name: spec})
            check = checked[name]
            observe(name, value, {"lower": check["min"], "upper": check["max"],
                                  "lower_closed": True, "upper_closed": True})
            return True

        for name, spec in options.get("specs", {}).items():
            if not configured(f"post.{name}", _metric(observation["metrics"], name), spec):
                return None
        if state["compare"]:
            _, comparisons = self._post_checks(state, job, report)
            if not all(comparisons[:4 if isinstance(specs, list) else 3]):
                return None
            for name, spec in options.get("delta_specs", {}).items():
                values = [row.get("delta_abs") for row in comparison_rows(report) if row["metric"]["id"] == name]
                if not values or not all(configured(f"delta.{name}", value, spec) for value in values):
                    return None
        return (margins, violations) if margins else None

    @staticmethod
    def _next_attempt(state, stage):
        return 1 + max((item["attempt"] for item in state["history"] if item["stage"] == stage), default=0)

    @staticmethod
    def _sizing_stage(state):
        stages = state["plan"]["stages"]
        prefix = stages[:stages.index("layout")]
        return next((stage for stage in ("pre_sim", "schematic") if stage in prefix), None)

    def _rewind(self, state, stage):
        control = state["control"]
        state["history"].append({"stage": control["stage"], "attempt": control["attempt"],
                                 "record": state["record"], "approval": state.get("approval")})
        stages = state["plan"]["stages"]
        index = stages.index(stage)
        state["publications"] = {name: ref for name, ref in state["publications"].items() if name in stages[:index]}
        state.update(cursor=index, record=None, binding=None, stage_retries=0)
        state.pop("approval", None)
        state.pop("require_stage_approval", None)
        state.pop("retry_input_sha256", None)
        publication = next(reversed(state["publications"].values()), None)
        return {"stage": stage, "attempt": self._next_attempt(state, stage), "status": "entry_pending",
                "stage_execution_status": "not_run", "card": None, "active_job_id": None,
                "publication": publication, "published_outputs": self._publication(publication)["outputs"] if publication else {},
                **_stage_scope(stages, state["publications"])}

    def _post_feedback(self, snapshot):
        report = self._artifact_json(snapshot["post_report"])
        rows = comparison_rows(report)
        return {"post_report": snapshot["post_report"], "iteration": snapshot["iteration"],
                "worst_margin": snapshot["worst_margin"],
                "margin_deltas": [{"metric": row["metric"]["id"],
                                   "point": {key: row["point"][key] for key in ("test", "corner", "analysis")
                                             if key in row["point"]},
                                   "delta_abs": row.get("delta_abs"), "delta_margin": row.get("delta_margin")}
                                  for row in rows[:12] if row["comparison_status"] == "evaluated"]}

    def _best_entry(self, state):
        best = state["control"].get("best_so_far")
        if best is None:
            return None
        for entry in state["layout_refinement"]["rounds"]:
            snapshot = entry["snapshot"]
            payload = {key: value for key, value in snapshot.items() if key != "sha256"}
            if snapshot["sha256"] == best["sha256"] == digest(payload) and all(
                    best.get(key) == value for key, value in snapshot.items()):
                return entry
        raise ValueError("Best Post-Sim snapshot does not match the refinement ledger")

    def _locked_best(self, state, card):
        best = self._best_entry(state)
        control = state["control"]
        details = self._artifact_json(card["details"])
        if (best is None or control["best_so_far"]["locked"] is not True
                or details["best_so_far"] != control["best_so_far"]
                or details["waivable_margins"] != best["violations"]):
            raise StageConflict("The Post-Sim decision no longer owns a locked snapshot")
        for name in ("layout_rev", "gds", "dspf", "post_report"):
            self._artifact(best["snapshot"][name])
        return best

    def _post_round(self, state, ctx, job, report_ref, report, *, gate2_passed):
        loop = state.get("layout_refinement")
        control, record = state["control"], state["record"]
        if not loop or not record["observed_corners"] or (scored := self._post_margins(state, job, report)) is None:
            return None
        margins, violations = scored
        if gate2_passed == bool(violations):
            return None
        pex = self._pex_manifest(record["refs"]["pex_manifest"])
        layout = self._publication(state["publications"]["layout"])["outputs"]
        lvs = self._artifact_json(pex["request"]["lvs_receipt"])
        layout_doc = {"layout_rev": self._artifact_json(layout["layout_rev"])}
        if (pex["request"]["gds"] != layout["gds"] or lvs["layout"] != self._revision(layout_doc, "layout_rev")
                or layout_doc["layout_rev"].get("gds", layout["gds"]) != layout["gds"]):
            raise ValueError("Refinement evidence does not identify the published layout revision")
        domain = digest([pex["request"]["design"], record["profile"], job["arguments"].get("specs"),
                         {role: ref for role, ref in record["refs"].items() if role != "pex_manifest"}])
        snapshot = {"iteration": len(loop["rounds"]) + 1, "worst_margin": min(margins.values()),
                    "margins": margins, **layout, "dspf": pex["netlist"], "post_report": report_ref,
                    "comparison_sha256": domain}
        snapshot["sha256"] = digest(snapshot)
        prior = self._best_entry(state)
        if prior and (prior["snapshot"]["comparison_sha256"] != domain or set(prior["snapshot"]["margins"]) != set(margins)):
            raise ValueError("Post-Sim rounds do not share one frozen measurement domain")
        entry = {"snapshot": snapshot, "violations": violations, "publications": dict(state["publications"]),
                 "input_roles": {role: ref for role, ref in record["refs"].items() if role in ARTIFACT_NAMES},
                 "corners": record["observed_corners"]}
        loop["rounds"].append(entry)
        if not prior or snapshot["worst_margin"] > prior["snapshot"]["worst_margin"] or gate2_passed:
            prior = entry
        best = prior["snapshot"]
        control["best_so_far"] = {**best, "locked": False}
        if gate2_passed:
            return None
        rounds = [row["snapshot"] for row in loop["rounds"][loop["cycle_start"]:]]
        can_refine = self._can_refine_layout(state)
        reason = _layout_breaker(rounds, loop["limit"]) if can_refine else "layout_refinement_unavailable"
        if reason is None:
            return self._change(state, **self._rewind(state, "layout"), corners=record["observed_corners"],
                                reasons=["post_sim_layout_refinement"],
                                post_sim_feedback=self._post_feedback(snapshot))
        control["best_so_far"]["locked"] = True
        details = {"stop_reason": reason, "round_limit": loop["limit"], "best_so_far": control["best_so_far"],
                   "waivable_margins": prior["violations"], "feedback": self._post_feedback(best),
                   "rounds": [{"iteration": row["iteration"], "worst_margin": row["worst_margin"],
                               "sha256": row["sha256"]} for row in rounds]}
        ref = self._write_record(ctx, "stage_card", "post-sim-tradeoff.json", details)
        choices = ["accept_best_so_far", "retry_layout_bounded" if can_refine else "stop_keep_evidence"]
        if self._sizing_stage(state):
            choices.append("reopen_schematic_sizing")
        card = self._card_v1(state, "post_sim_tradeoff", ref, choices,
                             "Post-Sim stopped with measured margins outside the frozen limits. How should the run proceed?",
                             header="Post-Sim tradeoff")
        record["tradeoff_card"] = card
        return self._change(state, status="awaiting_tradeoff", card=card, active_job_id=None,
                            stage_execution_status="succeeded", reasons=["gate2_failed", reason],
                            corners=record["observed_corners"])

    def _finish_stage(self, ctx):
        with self._transaction():
            state = self._load(ctx.run_id)
            control, record = state["control"], state["record"]
            if record["cancel_requested"] or ctx.cancelled():
                return self._change(state, status="cancelled", stage_execution_status="cancelled",
                                    active_job_id=None, card=None, reasons=[])
            if record["draft"]:
                if record["draft"]["job_id"] != ctx.job_id:
                    record["draft"] = self._recover_matching_publication(record["draft"], ctx)
                return self._publish(state)
            stage = control["stage"]
            try:
                jobs = [self._readback_job(job_id) for job_id in record["jobs"]]
                if record["external"]:
                    external = record["external"]
                    jobs = [self._readback_job(external["job_id"])]
                    self.engine.verify_evidence(external["job_id"])
                    outputs, evidence = {"pex_manifest": external}, [external]
                else:
                    outputs, evidence = self._collect_outputs(state, jobs)
                export = self._export_call(state, jobs, outputs)
                if export is not None:
                    self._check_call(state, export, ctx.principal)
                    record.setdefault("run_calls", list(record["calls"])).append(export)
                    self._save(state)
                else:
                    return self._finish_outputs(state, ctx, jobs, outputs, evidence)
            except (OSError, KeyError, TypeError, ValueError, ValidationError) as exc:
                ctx.emit("stage_evidence_rejected", {"reason": str(exc)[:400]})
                return self._change(state, status="stage_failed", stage_execution_status="succeeded",
                                    active_job_id=None, reasons=["stage_output_invalid"])
        return self._drive(ctx)

    def _verified_prior_route_job(self, current_jobs, revision):
        """Return a prior succeeded VXL route job matching the exact cryptographic layout revision."""
        if not revision or not current_jobs:
            return None
        ref_args = current_jobs[-1].get("arguments", {})
        lib, cell = ref_args.get("lib"), ref_args.get("cell")
        if not (isinstance(lib, str) and isinstance(cell, str)):
            return None
        layout_view = ref_args.get("layout_view", "layout")
        for candidate in self.engine.state.jobs_with_arguments(
            "virtuoso_vxl", {"action": "route", "lib": lib, "cell": cell}
        ):
            if candidate.get("status") != "succeeded":
                continue
            if candidate.get("arguments", {}).get("layout_view", "layout") != layout_view:
                continue
            obs = candidate.get("observation") or {}
            if obs.get("execution_status") != "succeeded":
                continue
            route = (obs.get("data") or {}).get("route_summary")
            if not isinstance(route, dict):
                continue
            if (route.get("route_status") == "verified"
                    and route.get("layout_revision") == revision
                    and route.get("binding_ok") is True
                    and isinstance(route.get("routed_nets"), list)
                    and route.get("unrouted_nets") == []
                    and all(type(route.get(key)) is int and route[key] == 0 for key in ("opens", "shorts"))):
                if self.engine.verify_evidence(candidate["id"]):
                    return candidate
        return None

    def _layout_status(self, state, jobs, revision=None):
        superseded = _superseded_jobs(state["record"])
        current_jobs = [job for job in jobs if job["id"] not in superseded]
        acceptance = _layout_acceptance(_stage_options(state, "layout"), current_jobs, revision,
                                        published=state["publications"])
        if (not acceptance["route_verified"]
                and acceptance["completion_target"] == "routed"
                and acceptance["route_status"] == "not_run"
                and revision
                and not any(job["arguments"].get("action") == "route" for job in current_jobs)):
            prior_route = self._verified_prior_route_job(current_jobs, revision)
            if prior_route is not None:
                acceptance = _layout_acceptance(_stage_options(state, "layout"), [prior_route, *current_jobs],
                                                revision, published=state["publications"])
        return acceptance

    def _reject_layout(self, state, acceptance, execution, reason):
        record = state["record"]
        record["gates"] = {"gate1": _make_gate([False], []),
                           "gate2": _make_gate([], [], acceptance["reason_codes"])}
        record["layout_acceptance"] = {**acceptance, "verification_status": "partial", "gate2_status": "partial"}
        return self._change(state, status="stage_failed", stage_execution_status=execution, active_job_id=None,
                            reasons=[reason, "gate2_failed", *acceptance["reason_codes"]],
                            layout_acceptance=record["layout_acceptance"])

    def _matching_output(self, state, ctx, job, design):
        stage, record = state["control"]["stage"], state["record"]
        if stage == "schematic":
            args = job["arguments"]
            if job["tool"] != "virtuoso_schematic_draw" or not args.get("devices"):
                return None  # legacy/patch-only publication has no frozen terminal graph
            contract = build_matching_contract(args, design)
        else:
            ref = record["refs"].get(MATCHING_ROLE)
            if not ref:
                return None
            before = self._revision({"schematic_rev": self._artifact_json(record["refs"]["schematic_rev"])}, "schematic_rev")
            prior = validate_matching_contract(self._artifact_json(ref), before)
            if design == before:
                return ref
            sizing = job["observation"]["data"].get("sizing_result", {})
            commit = sizing.get("commit") or {}
            if job["tool"] != "virtuoso_pre_sim_size" or commit.get("state") != "committed":
                raise ValueError("Updated matching contract requires checked sizing readback")
            patch = self._artifact_json(commit["patch_receipt"])
            writer = self._artifact_json(record["refs"]["test_plan"])["writer"]
            contract = refresh_matching_contract(prior, before, design, patch, writer,
                                                 record["calls"][0]["arguments"]["bindings"])
        return self._write_record(ctx, MATCHING_ROLE, "design_matching_contract.json", contract)

    def _finish_outputs(self, state, ctx, jobs, outputs, evidence):
        control, record = state["control"], state["record"]
        stage = control["stage"]
        if set(outputs) != set(state["specs"][stage]["emitted_roles"]) - {MATCHING_ROLE}:
            if stage == "layout":
                acceptance = self._layout_status(state, jobs)
                if acceptance["reason_codes"]:
                    return self._reject_layout(state, acceptance, "succeeded", "required_outputs_missing")
            detail = next((error for job in reversed(jobs) for error in job["observation"].get("errors", ()) if error), None)
            return self._change(state, status="stage_failed", stage_execution_status="succeeded",
                                active_job_id=None, reasons=["required_outputs_missing"],
                                **({"reason_detail": str(detail)[:400]} if detail else {}))
        for ref in record["refs"].values():
            self._artifact(ref)
        self._verify_outputs(state, outputs, jobs)
        gate_job = next(job for job in reversed(jobs) if not self._is_export(job))
        output_docs = {role: self._artifact_json(ref) for role, ref in outputs.items() if role not in {"gds", "cdl"}}
        if not evidence:
            evidence = list(outputs.values())
        layout = None
        if stage == "layout":
            revision = self._revision(output_docs, "layout_rev")["revision_sha256"]
            layout = self._layout_status(state, jobs, revision)
        gate1, gate2 = self._checks(state, gate_job, evidence, output_docs, layout)
        record["gates"] = {"gate1": gate1, "gate2": gate2}
        reasons = [f"gate{index}_failed" for index, passed in enumerate(
            (_passed_gate(gate1), _passed_gate(gate2, allow_not_applicable=stage == "pre_sim")), 1) if not passed]
        if layout:
            verification = "partial" if layout["reason_codes"] else "failed" if reasons else "passed"
            record["layout_acceptance"] = {**layout, "verification_status": verification, "gate2_status": gate2["status"]}
            reasons.extend(layout["reason_codes"])
        if stage == "pre_sim" and _passed_gate(gate1):
            if gate_job["tool"] == "virtuoso_pre_sim_size":
                points = record["calls"][0]["arguments"].get("expected_points", [])
            else:
                points = [point for point in gate_job["observation"]["data"].get("points", []) if point.get("ok") is True]
            record["observed_corners"] = _point_corners(points)
        if stage == "post_sim" and _passed_gate(gate1):
            report = output_docs["post_report"]
            simulations = report.get("simulations")
            points = ([sim["point"] for sim in simulations if sim["representation"] == "extracted"]
                      if simulations is not None else report.get("points", gate_job["observation"]["data"].get("points", [])))
            record["observed_corners"] = _point_corners(points)
            record["candidate_post_report"] = outputs["post_report"]
            result = self._post_round(state, ctx, gate_job, outputs["post_report"], report, gate2_passed=not reasons)
            if result is not None:
                return result
        if reasons:
            # A successful write with rejected outputs needs a corrected revision,
            # so it cannot be retried based solely on a failed acceptance check.
            return self._change(state, status="stage_failed", stage_execution_status="succeeded",
                                active_job_id=None, reasons=reasons,
                                **({"layout_acceptance": record["layout_acceptance"]} if layout else {}),
                                **({"corners": record["observed_corners"]} if record.get("observed_corners") else {}))
        if MATCHING_ROLE in state["specs"][stage]["emitted_roles"]:
            if matching := self._matching_output(state, ctx, gate_job, self._revision(output_docs, "schematic_rev")):
                outputs[MATCHING_ROLE] = matching
        producer = {"stage": stage, "input_sha256": record["input_sha256"], "execution_phase": "completed",
                    "job_ids": [job["id"] for job in jobs], "evidence": evidence, "outputs": outputs}
        publication = {"schema_version": 1, "run_id": ctx.run_id, "stage": stage, "attempt": control["attempt"],
                       "plan_sha256": control["plan_sha256"], "input_sha256": record["input_sha256"],
                       "producer": producer, "gate1": gate1, "gate2": gate2, "outputs": outputs}
        validate_contract("StagePublication", publication)
        record["draft"] = self._write_record(ctx, "stage_publication", "publication.json", publication)
        self._save(state)
        return self._publish(state)

    def _publish(self, state):
        control, record = state["control"], state["record"]
        ref = record["draft"]
        publication = self._publication(ref)
        stage = control["stage"]
        if ((publication["stage"], publication["attempt"], publication["plan_sha256"], publication["input_sha256"])
                != (stage, control["attempt"], control["plan_sha256"], record["input_sha256"])):
            raise StageConflict("Draft publication belongs to another stage attempt")
        for artifact in [*record["refs"].values(), *publication["outputs"].values(), *publication["producer"]["evidence"]]:
            # The controller seals its derived document alongside this publication.
            # Its job manifest becomes available to consumers when advance returns.
            own_matching = (artifact == publication["outputs"].get(MATCHING_ROLE)
                            and artifact["kind"] == MATCHING_ROLE and artifact["job_id"] == ref["job_id"]
                            and artifact["run_id"] == ref["run_id"] and artifact["path"] == "stage-evidence/design_matching_contract.json")
            self._artifact(artifact, ledger=not own_matching)
        superseded = _superseded_jobs(record)
        for job_id in publication["producer"]["job_ids"]:
            if job_id not in superseded:
                self.engine.verify_evidence(job_id)
        state["publications"][stage] = ref
        if stage == "pre_sim":
            if "runtime_test_plan" in record:
                state["stage_test_plan"] = record["runtime_test_plan"]
            else:
                state.pop("stage_test_plan", None)
        state["history"].append({"stage": stage, "attempt": control["attempt"], "record": record,
                                 "approval": state.get("approval")})
        state["cursor"] += 1
        state["record"] = None
        state["stage_retries"] = 0
        state.pop("require_stage_approval", None)
        state.pop("retry_input_sha256", None)
        if "observed_corners" in record and not record["observed_corners"]:
            control.pop("corners", None)
        stages = state["plan"]["stages"]
        next_stage = stages[state["cursor"]] if state["cursor"] < len(stages) else None
        terminal_status = ("completed" if state["plan"].get("start_stage") is not None
                           or state["plan"].get("stop_stage") is not None else "plan_completed")
        after_sch_sha = control.get("after_sch_sha256")
        if schematic_ref := publication["outputs"].get("schematic_rev"):
            try:
                after_sch_sha = self._revision({"schematic_rev": self._artifact_json(schematic_ref)},
                                               "schematic_rev")["revision_sha256"]
            except (OSError, KeyError, TypeError, ValueError, ValidationError):
                after_sch_sha = control.get("after_sch_sha256")
        return self._change(state, stage=next_stage, attempt=self._next_attempt(state, next_stage),
                            status="entry_pending" if next_stage else terminal_status,
                            stage_execution_status="not_run" if next_stage else "succeeded",
                            publication=ref, published_outputs=publication["outputs"], card=None, reasons=[], active_job_id=None,
                            **_stage_scope(stages, state["publications"]),
                            **({"after_sch_sha256": after_sch_sha} if after_sch_sha else {}),
                            **({"layout_acceptance": record["layout_acceptance"]} if "layout_acceptance" in record else {}),
                            **({"corners": record["observed_corners"]} if record.get("observed_corners") else {}))


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--native-evidence":
    try:
        print(json.dumps(_native_evidence_worker(json.load(sys.stdin), Path(sys.argv[2]))))
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
