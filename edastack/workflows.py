"""Editable workflow graphs: stage gates, on_fail repair edges with visit caps, review pauses and safe resumption."""
import hashlib
import json
import re
import threading
from pathlib import Path

from .contracts import Observation, ToolDefinition
from .local_overrides import iter_workflow_files, resolve_workflow_file
from .stage_contracts import workflow_stage_schema
from .stages import WORKFLOW_NAME, StageComposer
from .state import atomic_json, digest, identifier


END = "END"
DEFAULT_MAX_VISITS = 3


def resolve(value, inputs, results, failure=None):
    if isinstance(value, str) and value.startswith("$failure."):
        data = failure or {}
        for key in value[9:].split("."):
            data = data[key]
        return data
    if isinstance(value, str) and value.startswith("$input."):
        data = inputs
        for key in value[7:].split("."):
            data = data[key]
        return data
    if isinstance(value, str) and value.startswith("$result."):
        data = results
        for key in value[8:].split("."):
            data = data[key]
        return data
    if isinstance(value, dict):
        return {key: resolve(v, inputs, results, failure) for key, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, inputs, results, failure) for v in value]
    return value


def validate_graph(flow):
    """Index steps and reject dangling edges before any tool runs."""
    steps = {}
    for step in flow["steps"]:
        step_id = identifier(step["id"])
        if step_id in steps or step_id == END:
            raise ValueError("Duplicate or reserved workflow step id: " + step_id)
        steps[step_id] = step
    for step in steps.values():
        for edge in ("next", "on_fail"):
            target = step.get(edge)
            if target is not None and target != END and target not in steps:
                raise ValueError(f"Step {step['id']} {edge} points to unknown step {target}")
        cap = step.get("max_visits", DEFAULT_MAX_VISITS)
        if not isinstance(cap, int) or cap < 1:
            raise ValueError(f"Step {step['id']} max_visits must be a positive integer")
    if not steps:
        raise ValueError("Workflow has no steps")
    return steps


def successor(order, step, repair_only=frozenset()):
    """Explicit next wins; otherwise fall through in file order, skipping repair-only
    steps (on_fail targets), which are entered solely through a failure edge."""
    if step.get("next"):
        return step["next"]
    for candidate in order[order.index(step["id"]) + 1:]:
        if candidate not in repair_only:
            return candidate
    return END


def failure_context(step_id, job):
    """What a repair step needs from the failed attempt, analogous to a retry context."""
    obs = job["observation"]
    return {"step": step_id, "job_id": job["id"], "summary": obs.get("summary", ""), "errors": obs.get("errors", []),
            "verification_status": obs.get("verification_status"), "metrics": obs.get("metrics", {})}


def read_maestro_worker_record(path):
    """Read the receipt fields with bounded memory and hash the complete native file."""
    chunk_size = 64 * 1024
    with path.open("rb") as stream:
        raw = stream.read(chunk_size + 1)
        if len(raw) <= chunk_size:
            return json.loads(raw), hashlib.sha256(raw).hexdigest()

        # The adapter atomically writes two-space-indented JSON. Large records
        # can include every point and output; scan only its receipt fields.
        stream.seek(0)
        checksum = hashlib.sha256()
        record = {"data": {}}
        fields = {b'    "history": ': "history", b'    "marker": ': "marker", b'    "state": ': "state"}
        data_open = False
        data_seen = False
        continued = False
        last = b""
        first = stream.readline(chunk_size)
        if first.strip() != b"{":
            raise ValueError("Invalid native worker record envelope")
        checksum.update(first)
        while line := stream.readline(chunk_size):
            checksum.update(line)
            complete = line.endswith(b"\n") or len(line) < chunk_size
            if not continued and complete and line.strip():
                last = line.strip()
                if line.startswith(b'  "data": {') and last == b'"data": {':
                    data_open = data_seen = True
                elif data_open and line.rstrip() in (b"  }", b"  },"):
                    data_open = False
                elif line.startswith(b'  "execution_status": '):
                    record["execution_status"] = json.loads(last.split(b":", 1)[1].strip().removesuffix(b","))
                elif data_open:
                    for prefix, field in fields.items():
                        if line.startswith(prefix):
                            record["data"][field] = json.loads(line[len(prefix):].strip().removesuffix(b","))
                            break
            continued = not complete
        if data_open or not data_seen or last != b"}" or "execution_status" not in record:
            raise ValueError("Incomplete native worker record")
        return record, checksum.hexdigest()


def maestro_worker_records(engine, job, names=("result.json", "worker_result.json")):
    # Recovery can precede the ledger observation, even when the bridge worker
    # already persisted a response for the same submitted request.
    job_dir = engine.state.work_dir(job).resolve()
    for event in engine.state.events(job["id"]):
        data = event["payload"]
        if event["kind"] != "virtuoso_request" or data.get("operation") != "maestro":
            continue
        try:
            directory = Path(data["evidence_dir"]).resolve()
            if directory.parent != job_dir or not directory.name.startswith("virtuoso-"):
                continue
            receipt = json.loads((directory / "input_identity.json").read_text())
            request = json.loads((directory / "request.json").read_text())
            sha = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if receipt != {"sha256": sha, "run_id": job["run_id"], "job_id": job["id"]} or sha != data["input_sha256"]:
                continue
            fields = ("action", "lib", "cell", "history", "marker")
            if lease := request.get("_lease"):
                if (lease.get("job_id") != job["id"] or lease.get("instance") != request.get("_instance", {}).get("ref")
                        or "profile" in job["arguments"] and request.get("profile") != job["arguments"]["profile"]):
                    continue
            else:
                fields += ("profile",)
            if request.get("operation") != "maestro" or any(request.get(key) != job["arguments"].get(key) for key in fields):
                continue
            for name in names:
                path = directory / name
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    record, sha256 = read_maestro_worker_record(path)
                except (OSError, ValueError):
                    continue
                if isinstance(record, dict):
                    yield record, {"path": str(path), "sha256": sha256}
        except (OSError, KeyError, TypeError, ValueError):
            continue


def maestro_run_identity(engine, job):
    def identity(data):
        history, marker = data.get("history"), data.get("marker")
        if isinstance(history, str) and history and isinstance(marker, str) and re.fullmatch(r"/tmp/eda_mae_[0-9a-f]{8}", marker):
            return history, marker
        return None

    original = (job["observation"] or {}).get("data", {})
    if bound := identity(original):
        return bound
    if job["arguments"].get("action") == "results":
        return identity(job["arguments"])
    for result, _ in maestro_worker_records(engine, job):
        if bound := identity(result.get("data", {})):
            return bound
    return None


def maestro_start_binding(engine, job):
    from .virtuoso_adapter import _validate

    if job["arguments"].get("action") != "run":
        return None
    for record, proof in maestro_worker_records(engine, job, ("maestro_start.json",)):
        data = record.get("data", {})
        handle, marker = data.get("request_handle"), data.get("marker")
        if not isinstance(marker, str) or not re.fullmatch(r"/tmp/eda_mae_[0-9a-f]{8}", marker):
            continue
        try:
            _validate("receipt", {"request_handle": handle})
        except ValueError:
            continue
        return {"source_job_id": job["id"], "request_handle": handle, "marker": marker, "journal": proof}
    return None


def reconcile_maestro_start(engine, job, ctx):
    """Recover the original maeRunSimulation history from its authenticated request."""
    from .maestro_setup import _HISTORY

    binding = maestro_start_binding(engine, job)
    if not binding or "maestro_receipt" not in engine.tools:
        return None
    handle = binding["request_handle"]
    args = {"request_handle": handle}
    if "profile" in job["arguments"]:
        args["profile"] = job["arguments"]["profile"]
    try:
        receipt = engine.inline("maestro_receipt", args, ctx)
        observation = receipt["observation"] or {}
        raw = observation.get("data", {}).get("bridge_result", {})
        metadata = raw.get("metadata", {})
        if (receipt["status"] != "succeeded" or observation.get("execution_status") != "succeeded"
                or metadata.get("request_state") != "completed" or metadata.get("request_handle") != handle):
            return None
        # Start was wrapped in list(...); accept exactly one native history name.
        output = raw.get("output")
        row = re.fullmatch(r'\s*\(\s*"([^"]+)"\s*\)\s*', output) if isinstance(output, str) else None
        if row and _HISTORY.fullmatch(row[1]) and engine.verify_evidence(receipt["id"]):
            ctx.emit("maestro_start_receipt", {"source_job_id": job["id"], "receipt_job_id": receipt["id"],
                                               "journal": binding["journal"]})
            return row[1], binding["marker"]
    except (KeyError, OSError, ValueError):
        return None
    return None


def confirmed_reconciliation(engine, job):
    job_id = job["id"]
    evidence_error = None

    def verify(receipt):
        nonlocal evidence_error
        try:
            return engine.verify_evidence(receipt["id"])
        except (OSError, ValueError, KeyError) as exc:
            evidence_error = exc
            return False

    for receipt in engine.state.jobs_with_arguments("job_reconcile", {"job_id": job_id}):
        obs = receipt["observation"] or {}
        data = obs.get("data", {})
        receipts = data.get("receipts")
        if (receipt["status"] == obs.get("execution_status") == "succeeded" and obs.get("verification_status") == "passed"
                and data.get("job_id") == job_id and data.get("all_terminated") is True
                and isinstance(receipts, list) and receipts
                and all(isinstance(r, dict) and r.get("termination_verified") is True
                        # Older empty-journal receipts did not fence the original runner.
                        and r.get("reason") != "no_virtuoso_request_submitted"
                        and r.get("state") in {"completed", "failed", "cancelled", "timed_out", "not_run"} for r in receipts)
                and verify(receipt)):
            return receipt["id"], None
    # A completed bridge RPC can precede Spectre termination. Require the
    # results call that verified the original Maestro history and marker.
    if job["tool"] == "virtuoso_maestro" and (original := maestro_run_identity(engine, job)):
        history, marker = original
        arguments = job["arguments"]
        candidates = engine.state.jobs_with_arguments("virtuoso_maestro", {
            "action": "results", "history": history, "marker": marker,
            **{key: arguments.get(key) for key in ("lib", "cell", "profile")},
        })
        for receipt in candidates:
            if receipt["status"] == "interrupted":
                for result, proof in maestro_worker_records(engine, receipt):
                    data = result.get("data", {})
                    if (result.get("execution_status") in {"succeeded", "failed"}
                            and data.get("state") == "completed" and data.get("history") == history):
                        return receipt["id"], proof
            if receipt["status"] not in {"succeeded", "failed"}:
                continue
            obs = receipt["observation"] or {}
            data = obs.get("data", {})
            if (obs.get("execution_status") == receipt["status"] and data.get("state") == "completed"
                    and data.get("history") == history and verify(receipt)):
                return receipt["id"], None
    if evidence_error:
        raise evidence_error
    raise ValueError(f"Interrupted step requires a confirmed job_reconcile receipt for {job_id} "
                     "or completed results for its original Maestro history and marker before retry")


def accepted_job(step, job, obs):
    return (job["status"] == "succeeded" and obs.get("execution_status") == "succeeded"
            and (not step.get("require_verification", True) or obs.get("verification_status") == "passed"))


def load_workflow_catalog(root=None):
    """Load editable JSON workflow graphs with layered local overrides."""
    flows = {}
    for path in iter_workflow_files(root, suffixes=(".json",)):
        flows[path.stem] = json.loads(path.read_text(encoding="utf-8"))
    return flows


def load_workflow_definition(name, root=None):
    """Resolve and load a single workflow JSON definition by name."""
    path = resolve_workflow_file(name, root=root, suffixes=(".json",))
    if path is None:
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def build_tools(settings, engine):
    locks = {}
    lock_guard = threading.Lock()
    composer = engine.stage_composer or StageComposer(settings, engine)
    engine.stage_composer = composer

    def graph_catalog():
        return load_workflow_catalog(settings.root)

    def catalog():
        return graph_catalog() | {WORKFLOW_NAME: composer.catalog()}

    def execute_flow(args, context):
        name = identifier(args["workflow"])
        if name == WORKFLOW_NAME:
            return composer.run(args["inputs"], context)
        flow = load_workflow_definition(name, settings.root)
        if not flow:
            raise ValueError("Unknown workflow: " + name)
        steps = validate_graph(flow)
        inputs = args.get("inputs", {})
        approvals = args.get("approvals", {})
        signature = digest({"workflow": flow, "inputs": inputs})
        checkpoint_path = settings.data_dir / "runs" / context.run_id / (name + ".checkpoint.json")
        checkpoint = {"signature": signature, "workflow": name, "inputs": inputs, "steps": {}}
        if args.get("resume") and not checkpoint_path.exists():
            raise ValueError("No checkpoint in this run_id; resume requires the exact original run_id")
        if checkpoint_path.exists():
            prior = json.loads(checkpoint_path.read_text())
            if args.get("resume"):
                if prior["signature"] != signature:
                    raise ValueError("Workflow or inputs changed; start a new run instead of reusing evidence")
                checkpoint = prior
            elif prior["steps"]:
                raise ValueError("Run already has a workflow checkpoint; use resume or a new run_id")
        atomic_json(checkpoint_path, checkpoint)
        results, decisions, visits = {}, [], {}
        failure = {}
        last_job_id = None
        order = [step["id"] for step in flow["steps"]]
        repair_only = frozenset(step["on_fail"] for step in steps.values() if step.get("on_fail") not in (None, END))
        step_id = order[0]

        def halt(failed_step, obs, summary, *, execution_status="succeeded", verification_status="failed",
                 recovery_job=None, **extra):
            if recovery_job is not None:
                child = {key: recovery_job[key] for key in ("id", "run_id", "tool")}
                if child["tool"] == "virtuoso_maestro":
                    child["arguments"] = {key: value for key, value in recovery_job["arguments"].items()
                                          if key in {"action", "lib", "cell", "profile", "history", "marker"}}
                extra["recovery_job"] = child
            return Observation(execution_status=execution_status, verification_status=verification_status, summary=summary,
                data={"steps": decisions, "failed_step": failed_step, "observation": obs, **extra},
                evidence_level=(obs or {}).get("evidence_level", "native"))

        while step_id != END:
            if context.cancelled():
                return Observation(execution_status="cancelled", summary="Workflow cancelled", data={"steps": decisions})
            step = steps[step_id]
            visit = visits[step_id] = visits.get(step_id, 0) + 1
            if visit > step.get("max_visits", DEFAULT_MAX_VISITS):
                decisions.append({"step": step_id, "visit": visit, "status": "attempt_cap"})
                return halt(step_id, results.get(step_id), f"Workflow stopped: {step_id} failed after {visit - 1} attempts",
                            reason="attempt_cap")
            # Only the first visit keeps the bare id, so pre-graph checkpoints still resume.
            key = step_id if visit == 1 else f"{step_id}#{visit}"
            if step.get("when_input") and not inputs.get(step["when_input"]):
                decisions.append({"step": step_id, "status": "not_run", "reason": "Optional scope not requested"})
                step_id = successor(order, step, repair_only)
                continue
            trace = {"step": step_id, "visit": visit}
            if "prior_job_id" in step:
                trace["prior_job_id"] = resolve(step["prior_job_id"], inputs, results, failure)
            elif (step_id in repair_only or visit > 1) and last_job_id:
                trace["prior_job_id"] = last_job_id
            previous = checkpoint["steps"].get(key)
            if previous:
                prior_job = engine.state.job(previous["job_id"])
                prior_obs = prior_job.get("observation") or {}
                interrupted = prior_job["status"] == "interrupted" or prior_obs.get("execution_status") == "unknown"
                if interrupted:
                    if not args.get("acknowledge_interrupted"):
                        raise ValueError("Interrupted step requires confirmed reconciliation and acknowledge_interrupted=true for explicit retry")
                    trace["interrupted_job_id"] = prior_job["id"]
                    trace["prior_job_id"], worker_evidence = confirmed_reconciliation(engine, prior_job)
                    if worker_evidence:
                        trace["reconciliation_worker_evidence"] = worker_evidence
                elif prior_job["status"] in ("queued", "running", "cancel_requested"):
                    decisions.append({**trace, "status": prior_job["status"], "job_id": prior_job["id"]})
                    return halt(step_id, prior_obs, f"Workflow job {prior_job['id']} is still active",
                                execution_status="unknown", verification_status="not_evaluated", reason="job_active",
                                recovery_job=prior_job)
                elif accepted_job(step, prior_job, prior_obs):
                    engine.verify_evidence(prior_job["id"])
                    last_job_id = prior_job["id"]
                    results[step_id] = prior_obs
                    decisions.append({**trace, "status": "reused", "job_id": last_job_id})
                    step_id = successor(order, step, repair_only)
                    continue
                elif step.get("on_fail") and prior_job["status"] in ("succeeded", "failed") and prior_obs:
                    # A routed failure is evidence the graph already acted on; replay it instead of rerunning.
                    engine.verify_evidence(prior_job["id"])
                    last_job_id = prior_job["id"]
                    results[step_id] = prior_obs
                    failure = failure_context(step_id, prior_job)
                    decisions.append({**trace, "status": "reused_failed", "job_id": last_job_id})
                    step_id = step["on_fail"]
                    continue
            if step.get("review") and approvals.get(step_id) is not True:
                decisions.append({**trace, "status": "awaiting_review"})
                return Observation(execution_status="not_run", verification_status="not_evaluated",
                    summary=f"Workflow paused before {step_id}: human review required. Resume with approvals.{step_id}=true",
                    data={"steps": decisions, "awaiting_review": step_id, "review": step["review"]},
                    evidence_level="administrative")
            context.emit("workflow_step", {**trace, "state": "starting"})
            def record_receipt(job, key=key):
                checkpoint["steps"][key] = {"job_id": job["id"], "accepted": False}
                atomic_json(checkpoint_path, checkpoint)
            arguments = resolve(step.get("arguments", {}), inputs, results, failure)
            # A recovered worker record proves termination, but the native
            # lineage API still rejects an interrupted ledger job as a parent.
            if trace.get("prior_job_id") is not None and "reconciliation_worker_evidence" not in trace:
                schema = engine.tools[step["tool"]].input_schema
                if ("prior_job_id" in schema.get("properties", {}) or
                        ("prior_job_id" in step and schema.get("additionalProperties", True) is not False)):
                    arguments = {**arguments, "prior_job_id": trace["prior_job_id"]}
            job = engine.inline(step["tool"], arguments, context, record_receipt)
            last_job_id = job["id"]
            obs = job["observation"]
            accepted = accepted_job(step, job, obs)
            checkpoint["steps"][key] = {"job_id": job["id"], "accepted": accepted}
            atomic_json(checkpoint_path, checkpoint)
            results[step_id] = obs
            if job["status"] == "interrupted" or obs.get("execution_status") == "unknown":
                decisions.append({**trace, "status": "interrupted", "job_id": job["id"]})
                return halt(step_id, obs, f"Workflow stopped at {step_id}. Reconcile job {job['id']} before retrying.",
                            execution_status="unknown", verification_status="not_evaluated", reason="interrupted",
                            recovery_job=job)
            decisions.append({**trace, "status": "passed" if accepted else "failed", "job_id": job["id"]})
            if accepted:
                step_id = successor(order, step, repair_only)
            elif job["status"] == "cancelled" or not step.get("on_fail"):
                return halt(step_id, obs, f"Workflow stopped at {step_id}; engineering gate not satisfied",
                            execution_status="cancelled" if job["status"] == "cancelled" else "succeeded")
            else:
                failure = failure_context(step_id, job)
                step_id = step["on_fail"]
        levels = {obs.get("evidence_level", "administrative") for obs in results.values()}
        level = next((level for level in ("synthetic", "structural", "behavioral", "native") if level in levels), "administrative")
        # Superseded failures inside a recovered loop do not decide the aggregate verdict.
        verdicts = {obs["verification_status"] for obs in results.values()}
        verdict = "failed" if "failed" in verdicts else "partial" if "partial" in verdicts else "passed" if "passed" in verdicts else "not_evaluated"
        return Observation(summary=f"Workflow {name} completed its requested stages; aggregate verification: {verdict}", verification_status=verdict,
                           data={"steps": decisions, "results": results, "workflow_hash": digest(flow)},
                           evidence_level=level)

    def run(args, context):
        with lock_guard:
            lock = locks.setdefault((context.run_id, args["workflow"]), threading.Lock())
        if not lock.acquire(blocking=False):
            raise ValueError("A workflow already owns this run; wait for it before resume")
        try:
            return execute_flow(args, context)
        finally:
            lock.release()

    return [ToolDefinition("workflow_stage",
                           "Compose or control a seven-stage analog plan. Reuse the original run_id and session_id. "
                           "Keep compose under 500 bytes with scope_id, pdk, stages and external.schematic_intent.value "
                           "{lib,cell,pins}. Put devices with terminal connections and optional symbol in "
                           "prepare.stage_options.arguments. For Pre-Sim use stage_options.tb_plan with schematic, "
                           "dut_connections and maestro, and stage_options.test_plan for native capture. "
                           "Successive prepare calls merge options before approval or dispatch. Keep each call under 1.5 KB. "
                           "Use the latest pre-stage card. Advance without stage_options once ready. "
                           "Upfront compose.options remains supported for existing API clients. "
                           "Copy published_outputs refs into later plans or pass them directly to artifact_read. "
                           "Optional compose limits include layout-fix rounds, corner selection and run budget. "
                           "Use op=bundle to archive verified stage evidence and signed decisions.",
                           workflow_stage_schema(), composer.invoke, mutability="run", timeout_seconds=14400, public=True),
            ToolDefinition("workflow_list", "List editable analog workflows and stage gates",
                           {"type": "object", "properties": {}, "additionalProperties": False},
                           lambda args, ctx: Observation(summary="Workflow catalog",
                               data={"workflows": catalog(), "stage_specs": list(composer.specs().values())},
                               evidence_level="administrative"),
                           public=False),
            ToolDefinition("workflow_run", "Execute or explicitly resume a versioned EDA workflow graph. Failed gates halt or follow the step on_fail edge (loops are capped by max_visits). Review steps pause until approvals.<step>=true. Reuse run_id to resume.",
                {"type": "object", "properties": {"workflow": {"type": "string"}, "inputs": {"type": "object"},
                 "resume": {"type": "boolean"}, "acknowledge_interrupted": {"type": "boolean"},
                 "approvals": {"type": "object", "additionalProperties": {"type": "boolean"}}}, "required": ["workflow", "inputs"], "additionalProperties": False},
                run, mutability="run", timeout_seconds=14400, public=False)]
