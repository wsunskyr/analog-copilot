"""Bounded tool execution with durable evidence and typed acceptance outcomes."""
import hashlib
import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import MappingProxyType

from jsonschema import Draft202012Validator

from .contracts import Observation, ToolContext
from .stage_contracts import StageGrant, compose_example, schema_for, schema_issues
from .state import State, TERMINAL, atomic_json
from .tool_policy import ToolPolicy


class Engine:
    def __init__(self, settings, definitions=(), policy=None):
        self.settings = settings
        self.state = State(settings.data_dir)
        self._tools = {}
        self._registry_lock = threading.RLock()
        self.policy = policy or ToolPolicy()
        self.stage_composer = None
        self.pool = ThreadPoolExecutor(max_workers=settings.max_parallel_jobs, thread_name_prefix="eda-job")
        self.read_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="eda-control")
        self._closed = False
        self._lock = threading.Lock()
        self.implementation_hashes = {str(path.relative_to(settings.root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted((settings.root / "edastack").glob("*.py"))}
        for tool in definitions:
            self.register(tool)

    def register(self, tool):
        self.install_tools(tool.owner, [tool])

    @property
    def tools(self):
        """An immutable registry snapshot; callers cannot race a dictionary update."""
        with self._registry_lock:
            return MappingProxyType({name: replace(tool, input_schema=copy.deepcopy(tool.input_schema))
                                     for name, tool in self._tools.items()})

    def install_tools(self, owner, definitions, replace_owner=False):
        """Validate an entire generation before one atomic registry publication."""
        pending = {}
        for original in definitions:
            tool = replace(original, owner=owner, input_schema=copy.deepcopy(original.input_schema))
            if tool.name in pending:
                raise ValueError("Duplicate tool: " + tool.name)
            Draft202012Validator.check_schema(tool.input_schema)
            pending[tool.name] = tool
        if replace_owner and not owner:
            raise ValueError("Replacing tools requires a nonempty owner")
        with self._registry_lock:
            updated = {name: tool for name, tool in self._tools.items()
                       if not (replace_owner and tool.owner == owner)}
            collisions = updated.keys() & pending.keys()
            if collisions:
                raise ValueError("Duplicate tool: " + sorted(collisions)[0])
            updated.update(pending)
            self._tools = updated

    def unregister_owner(self, owner):
        if not owner:
            raise ValueError("Unregistering tools requires a nonempty owner")
        with self._registry_lock:
            self._tools = {name: tool for name, tool in self._tools.items() if tool.owner != owner}

    def schemas(self, principal=None, *, include_internal: bool = False):
        with self._registry_lock:
            return [copy.deepcopy(tool.schema()) for tool in self._tools.values()
                    if (include_internal or tool.public) and self.policy.permits(tool, principal)]

    def _snapshot(self, name, args, principal=None, acquire=False):
        with self._registry_lock:
            if name not in self._tools:
                raise KeyError("Unknown tool: " + name)
            tool = self._tools[name]
            self._validate_arguments(tool, args)
            self.policy.authorize(tool, args, principal)
            release = tool.acquire() if acquire and tool.acquire else lambda: None
            return tool, release

    @staticmethod
    def _validate_arguments(tool, args):
        if tool.name == "workflow_stage" and isinstance(args, dict) and args.get("op") == "compose":
            issues = schema_issues(Draft202012Validator(schema_for("ComposeArgs")), args)
            if issues:
                paths = ", ".join(f"{issue['path']}: {issue['message']}" for issue in issues)
                raise ValueError(f"{paths}. Canonical example: {json.dumps(compose_example())}")
        errors = sorted(Draft202012Validator(tool.input_schema).iter_errors(args), key=lambda e: str(e.path))
        if errors:
            raise ValueError("; ".join(e.message for e in errors[:5]))

    def validate(self, name, args, principal=None):
        self._snapshot(name, args, principal)

    def submit(self, name, args, run_id=None, idempotency_key=None, *, principal=None):
        # Admission binds the handler, schema and plugin lease before queueing.
        tool, release = self._snapshot(name, args, principal, acquire=True)
        handed_off = False
        try:
            self._admit_stage(tool, args, run_id)
            with self._lock:
                if self._closed:
                    raise RuntimeError("Engine is shutting down")
                job, created = self.state.create_job(name, args, run_id, idempotency_key=idempotency_key)
                if created:
                    stage_control = name == "workflow_stage" and args.get("op") in {"status", "cancel"}
                    pool = self.read_pool if tool.mutability in ("read", "control") or stage_control else self.pool
                    pool.submit(self._execute, job, tool=tool, release=release, principal=principal)
                    handed_off = True
            return job
        finally:
            if not handed_off:
                release()

    def _admit_stage(self, tool, args, run_id, grant=None, *, parent_job_id=None, child_job_id=None):
        if self.stage_composer is not None:
            return self.stage_composer.admit_dispatch(
                tool.name, args, run_id, grant, parent_job_id=parent_job_id,
                child_job_id=child_job_id, mutability=tool.mutability,
            )
        elif (grant is not None or tool.name == "virtuoso_export_stage_artifacts"
              or tool.name == "virtuoso_vxl" and args.get("action") == "export_gds"):
            raise ValueError("This tool requires a server-issued stage grant")

    def inline(self, name, args, parent_context, before_execute=None, *, principal=None,
               stage_grant: StageGrant | None = None):
        principal = principal if principal is not None else getattr(parent_context, "principal", None)
        tool, release = self._snapshot(name, args, principal, acquire=True)
        try:
            self._admit_stage(tool, args, parent_context.run_id, stage_grant,
                              parent_job_id=parent_context.job_id)
            key = stage_grant.operation_id if stage_grant is not None else None
            job, created = self.state.create_job(name, args, parent_context.run_id, parent_context.job_id,
                                                 idempotency_key=key)
            if not created:
                raise ValueError("The original stage operation must be reconciled before replay")
            if before_execute:
                before_execute(job)
            self._execute(job, parent_context.cancelled, tool=tool, principal=principal, stage_grant=stage_grant)
            return self.state.job(job["id"])
        finally:
            release()

    def _execute(self, job, parent_cancelled=lambda: False, *, tool=None, release=lambda: None, principal=None,
                 stage_grant=None):
        try:
            self._execute_job(job, parent_cancelled, tool=tool, principal=principal, stage_grant=stage_grant)
        except Exception as exc:
            # Persistence can fail after a tool has already acted. Keep an explicit
            # uncertain terminal state instead of leaving a silent running future.
            self.state.update(job["id"], "interrupted", Observation(
                execution_status="unknown", summary="Job evidence could not be finalized; reconcile before retrying",
                errors=[f"{type(exc).__name__}: {exc}"], data={"evidence_incomplete": True},
                evidence_level="administrative").model_dump())
        finally:
            release()

    def _execute_job(self, job, parent_cancelled=lambda: False, *, tool, principal=None, stage_grant=None):
        directory = self.state.work_dir(job)
        atomic_json(directory / "request.json", dict(job, tool_snapshot=tool.identity()))
        cancel = lambda: parent_cancelled() or self.state.job(job["id"])["status"] == "cancel_requested"
        if cancel():
            self.state.update(job["id"], "cancelled", Observation(execution_status="cancelled", summary="Cancelled before execution").model_dump())
            return
        if not self.state.claim(job["id"]):
            self.state.update(job["id"], "cancelled", Observation(execution_status="cancelled", summary="Cancelled before execution").model_dump())
            return
        self.state.event(job["id"], "status", {"status": "running"})
        self.state.event(job["id"], "tool_snapshot", tool.identity())
        context = ToolContext(job["run_id"], job["id"], directory, self.settings, cancel,
                              lambda kind, payload: self.state.event(job["id"], kind, payload), principal,
                              artifact_job=self.state.job,
                              stage_inputs=copy.deepcopy(dict(stage_grant.inputs)) if stage_grant else None,
                              expected_layout_revision=stage_grant.expected_layout_revision if stage_grant else None)
        try:
            self.policy.authorize(tool, job["arguments"], principal)
        except Exception as exc:
            observation = self._handler_failure(exc)
        else:
            observation = self._admitted_handler(tool, job, context, principal, stage_grant)
            if stage_grant and stage_grant.stage == "pre_sim" and self.stage_composer is not None:
                observation = self.stage_composer.finish_child(job, observation, context)
        if cancel() and observation.execution_status != "cancelled":
            # Only the executor can attest that its owned remote process stopped.
            observation.data["cancellation_requested"] = True
        self._save_job_evidence(job, tool, directory, observation)

    def _admitted_handler(self, tool, job, context, principal, stage_grant):
        try:
            context.dialog_recovery = self._admit_stage(
                tool, job["arguments"], job["run_id"], stage_grant,
                parent_job_id=job["parent_id"], child_job_id=job["id"])
        except (ValueError, PermissionError) as exc:
            return Observation(execution_status="not_run", summary=str(exc),
                               errors=[str(exc)], evidence_level="administrative")
        try:
            return Observation.model_validate(tool.handler(job["arguments"], context))
        except Exception as exc:
            return self._handler_failure(exc)

    @staticmethod
    def _handler_failure(exc):
        return Observation(execution_status="failed", summary=f"{type(exc).__name__}: {exc}",
                           errors=[str(exc)], evidence_level="administrative")

    def _save_job_evidence(self, job, tool, directory, observation):
        for artifact in observation.artifacts:
            if artifact.get("path"):
                target = (self.settings.data_dir / artifact["path"]).resolve()
                if target.is_relative_to(self.settings.data_dir):
                    artifact["path"] = str(target.relative_to(self.settings.data_dir))
        atomic_json(directory / "observation.json", observation.model_dump())
        manifest = []
        declared = []
        for artifact in observation.artifacts:
            raw = artifact.get("path")
            if raw:
                target = (self.settings.data_dir / raw).resolve()
                if any(target.is_relative_to(self.settings.data_dir / scope) for scope in ("runs", "designs")) and target.is_file():
                    declared.append(target)
        for path in sorted(set(directory.rglob("*")) | set(declared)):
            if not path.is_file() or path.is_symlink() or path.name == "manifest.json":
                continue
            sha = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    sha.update(chunk)
            manifest.append({"path": str(path.relative_to(self.settings.data_dir)), "sha256": sha.hexdigest(), "bytes": path.stat().st_size})
        atomic_json(directory / "manifest.json", {"input_hash": job["input_hash"], "implementation_hashes": self.implementation_hashes,
                                                  "tool_snapshot": tool.identity(), "files": manifest})
        observation.artifacts.append({"path": str((directory / "manifest.json").relative_to(self.settings.data_dir)), "kind": "manifest"})
        status = "interrupted" if observation.execution_status == "unknown" else "cancelled" if observation.execution_status == "cancelled" else (
            "succeeded" if observation.execution_status == "succeeded" else "failed")
        self.state.update(job["id"], status, observation.model_dump())

    def verify_evidence(self, job_id):
        import json
        job = self.state.job(job_id)
        manifest = json.loads((self.state.work_dir(job) / "manifest.json").read_text())
        if manifest["input_hash"] != job["input_hash"]:
            raise ValueError("Job evidence input hash mismatch")
        for item in manifest["files"]:
            path = (self.settings.data_dir / item["path"]).resolve()
            if not any(path.is_relative_to(self.settings.data_dir / scope) for scope in ("runs", "designs")):
                raise ValueError("Evidence path escaped run directory")
            sha = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    sha.update(chunk)
            if sha.hexdigest() != item["sha256"]:
                raise ValueError("Evidence changed; reuse refused: " + item["path"])
        return True

    def wait(self, job_id, timeout=600):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.state.job(job_id)
            if job["status"] in TERMINAL:
                return job
            time.sleep(0.05)
        raise TimeoutError(f"Job still running: {job_id}")

    def close(self):
        with self._lock:
            self._closed = True
            for job in self.state.jobs(limit=10000):
                if job["status"] not in TERMINAL:
                    self.state.cancel(job["id"])
        self.pool.shutdown(wait=True, cancel_futures=False)
        self.read_pool.shutdown(wait=True, cancel_futures=False)
