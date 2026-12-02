"""Single local service for Analog Copilot jobs, evidence, retrieval, and MCP."""
import asyncio
import hmac
import os
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from .doc_registry import DocumentRegistry
from .engine import Engine
from .interaction_mode import (
    INTERACTION_MODES,
    bind_http_interaction_mode,
    resolve_interaction_mode,
)
from .mcp_server import make_server, manager
from .settings import Settings
from .state_card import ActionRequiredStore, EngineeringStateCard
from .topology_library import TopologyConflict, TopologyLibrary, build_tools as topology_tools
from .v15_tools import build_tools as v15_tools


class Invocation(BaseModel):
    arguments: dict = Field(default_factory=dict)
    run_id: str | None = None
    idempotency_key: str | None = None


class TopologyOptions(BaseModel, extra="forbid"):
    family: str | None = None
    tags: list[str] = Field(default_factory=list)
    contract: dict | None = None


class TopologyImport(TopologyOptions):
    path: str = Field(alias="filename")
    content: bytes = Field(description="UTF-8 text of the netlist or OA schematic JSON export")
    subckt: str | None = None
    pdk: str | None = None
    preview_sha256: str | None = None
    approved_by: str | None = None
    notes: str = ""


class TopologyProposal(TopologyOptions):
    run_id: str
    base: str | None = None


class TopologyConfirmation(BaseModel, extra="forbid"):
    proposal_id: str
    approved_by: str
    notes: str = ""


class ActionPromptCreate(BaseModel, extra="forbid"):
    kind: str
    title: str
    summary: str = ""
    options: list[dict]
    context_snapshot: dict = Field(default_factory=dict)
    resume_tool: str | None = None
    resume_args_template: dict | None = None


class ActionPromptResolve(BaseModel, extra="forbid"):
    decision: str


@contextmanager
def _topology_request():
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except TopologyConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@contextmanager
def _service_lock(data_dir):
    import fcntl
    from .settings import ensure_private_data_dir

    data_dir = ensure_private_data_dir(data_dir)
    with (data_dir / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another service already owns this data directory") from exc
        yield


PDK_SETUP_HINT = (
    "No PDK profiles loaded. Place your PDK profile JSON in ~/.analog-copilot/pdk/ "
    "or run 'analog-copilot bootstrap'."
)


def _available_pdk_ids(settings: Settings) -> list[str]:
    explicit_dir = os.environ.get("EDASTACK_PDK_CONFIG_DIR") or None
    try:
        from .local_overrides import list_pdk_ids

        return list_pdk_ids(settings.root, explicit_dir=explicit_dir)
    except Exception:
        directory = (
            Path(explicit_dir).expanduser().resolve()
            if explicit_dir
            else settings.root / "configs" / "pdk"
        )
        if not directory.is_dir():
            return []
        return sorted(
            path.stem for path in directory.glob("*.json")
            if not path.name.startswith("schema_")
        )


def create_app(settings=None, definitions=None):
    from . import cadence_assets, control, designs, kb_engine, onboarding, skill_router, stage_control_api, workflows
    from .managed_bootstrap import materialize_managed_bridge
    from .skill_registry import SkillRegistry

    settings = settings or Settings.load()
    stage_control_api._configure_defaults(settings)
    engine = Engine(settings, definitions or [])
    for tool in v15_tools(settings, engine):
        if tool.name not in engine.tools:
            engine.register(tool)
    topologies = TopologyLibrary.from_settings(settings)
    skills = SkillRegistry([settings.root / "skills"])
    assets = cadence_assets.AssetStore(settings.root)
    doc_registry = DocumentRegistry(settings.root)
    doc_registry.settings = settings
    if definitions is None:
        from . import eda, knowledge, open_eda, virtuoso_adapter, virtuoso_context

        configure = getattr(knowledge, "configure_retrieval_backends", None)
        if configure is not None:
            settings.knowledge_embedding_backend, settings.reranker = configure(settings) or (None, None)
            if not hasattr(settings, "knowledge_backend_warnings"):
                settings.knowledge_backend_warnings = ()
        else:
            if settings.embedding_backend:
                if settings.embedding_backend != "fastembed":
                    raise ValueError("Unsupported embedding backend; select fastembed or leave null for lexical retrieval")
                from .embeddings import FastEmbedBackend

                settings.knowledge_embedding_backend = FastEmbedBackend(settings)
            if settings.reranker_backend:
                from .reranking import build_reranker

                settings.reranker = build_reranker(settings)
        for module in (eda, designs, virtuoso_adapter, virtuoso_context, open_eda):
            for tool in module.build_tools(settings):
                engine.register(tool)
    for tool in kb_engine.build_kb_tools(settings, doc_registry=doc_registry, asset_store=assets):
        if tool.name not in engine.tools:
            engine.register(tool)
    for tool in workflows.build_tools(settings, engine):
        engine.register(tool)
    for tool in topology_tools(topologies, settings):
        engine.register(tool)
    for tool in control.build_tools(settings, engine):
        engine.register(tool)
    for tool in skill_router.build_tools(settings, registry=skills, store=assets):
        engine.register(tool)
    for tool in cadence_assets.build_tools(settings, registry=skills, store=assets):
        engine.register(tool)
    from . import plugin_api

    with (_service_lock(settings.data_dir) if settings.managed_bridge_dir is not None else nullcontext()):
        materialize_managed_bridge(settings)
        plugin_router = plugin_api.build_router(settings, engine)
        plugins, external_mcp = plugin_api.setup(settings, engine)
    execution_manager = manager(make_server(engine, registry=doc_registry))
    knowledge_manager = manager(make_server(engine, knowledge_only=True, registry=doc_registry))

    @asynccontextmanager
    async def lifespan(app):
        with _service_lock(settings.data_dir):
            try:
                materialize_managed_bridge(settings)
                engine.state.recover()
                topologies.ensure_seeded()
                async with AsyncExitStack() as stack:
                    await stack.enter_async_context(execution_manager.run())
                    await stack.enter_async_context(knowledge_manager.run())
                    yield
            finally:
                await asyncio.to_thread(engine.close)
                await asyncio.to_thread(plugins.close)
                await asyncio.to_thread(external_mcp.close)

    app = FastAPI(title="Analog Copilot", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    app.state.settings = settings
    app.state.plugins = plugins
    app.state.external_mcp = external_mcp
    app.state.skills = skills
    app.state.cadence_assets = assets
    app.state.doc_registry = doc_registry
    app.state.topology_library = topologies
    app.state.action_prompts = ActionRequiredStore(settings.data_dir / "state.sqlite3")
    app.include_router(plugin_router)
    app.include_router(stage_control_api.build_router(settings, engine, skills=skills))
    if create_onboarding_router := getattr(onboarding, "create_router", None):
        app.include_router(create_onboarding_router(settings, topologies))

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        if request.url.path not in ("/health/live", "/api/health"):
            expected = "Bearer " + settings.api_token
            if not hmac.compare_digest(request.headers.get("Authorization", ""), expected):
                return JSONResponse({"error": "Invalid or missing bearer token"}, status_code=401)
        raw_header_mode = request.headers.get("X-Analog-Copilot-Interaction-Mode")
        if raw_header_mode is not None and raw_header_mode.strip():
            normalized = raw_header_mode.strip().casefold()
            if normalized not in INTERACTION_MODES:
                return JSONResponse(
                    {"error": f"Invalid X-Analog-Copilot-Interaction-Mode: {raw_header_mode!r}"},
                    status_code=422,
                )
            with bind_http_interaction_mode(normalized):
                return await call_next(request)
        return await call_next(request)

    @app.get("/health/live")
    @app.get("/api/health")
    def health():
        mode_info = resolve_interaction_mode(data_dir=settings.data_dir, settings=settings)
        pdk_profiles = _available_pdk_ids(settings)
        payload = {
            "status": "alive",
            "service": "analog-copilot",
            "version": __version__,
            "deployment_mode": settings.resolved_deployment_mode,
            "execution_backend": settings.execution_backend,
            "host_id": settings.effective_host_id,
            "interaction_mode": mode_info["interaction_mode"],
            "interaction_mode_source": mode_info["source"],
            "suppress_user_prompt": mode_info["suppress_user_prompt"],
            "public_tools": len(engine.schemas()),
            "pdk_profiles": pdk_profiles,
        }
        if not pdk_profiles:
            payload["pdk_setup_hint"] = PDK_SETUP_HINT
        return payload

    def current_state_card() -> EngineeringStateCard:
        return EngineeringStateCard.from_data_dir(
            settings.data_dir,
            security_profile=settings.security_profile,
            root=settings.root,
            workspace_target={
                "project_dir": settings.workspace_publish_project_dir,
                "cds_lib": settings.workspace_publish_cds_lib,
            },
        )

    @app.get("/api/state-card")
    def state_card(run_id: str | None = None):
        """Return the fresh lossless state projection used by every harness."""
        from .v15_tools import read_engineering_state_card

        return read_engineering_state_card(settings.data_dir, settings=settings, run_id=run_id)

    @app.post("/api/prompts")
    def create_prompt(request: ActionPromptCreate):
        return app.state.action_prompts.create_action_prompt(**request.model_dump())

    @app.get("/api/prompts/{prompt_id}")
    def get_prompt(prompt_id: str):
        try:
            return {"status": "action_required", "action_required": app.state.action_prompts.get(prompt_id)}
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/prompts/{prompt_id}")
    def resolve_prompt(prompt_id: str, request: ActionPromptResolve):
        card = current_state_card()
        live_snapshot_fn = card.live_snapshot_for_prompt
        try:
            return app.state.action_prompts.resolve_action_prompt(
                prompt_id, request.decision, live_snapshot_fn=live_snapshot_fn,
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/tools")
    def tools():
        return {"tools": engine.schemas()}

    @app.get("/api/topologies")
    def list_topologies(query: str = "", pdk: str | None = None, family: str | None = None,
                        source_kind: str | None = None):
        with _topology_request():
            return {"topologies": topologies.search(query, pdk=pdk, family=family, source_kind=source_kind)}

    @app.get("/api/topology-library/v2/skeletons")
    def list_skeletons(query: str = "", family: str | None = None, pdk: str | None = None,
                       cursor: str | None = None, limit: int = Query(10, ge=1, le=100)):
        with _topology_request():
            return topologies.list_skeletons(query=query, family=family, pdk=pdk, cursor=cursor, limit=limit, compact=True)

    @app.get("/api/topology-library/v2/skeletons/{skeleton_id}/resolve")
    def resolve_skeleton(skeleton_id: str, pdk: str | None = None, stack: str | None = None,
                         vdd_v: float | None = Query(None, gt=0, allow_inf_nan=False), snapshot_id: str | None = None):
        target_pdk = pdk or settings.default_pdk or ""
        with _topology_request():
            return topologies.resolve_for_process(skeleton_id, target_pdk, stack, vdd_v, snapshot_id)

    @app.get("/api/topologies/{topology_id}")
    def get_topology(topology_id: str):
        with _topology_request():
            topology = topologies.get(topology_id)
        if topology is None:
            raise HTTPException(404, "Topology not found")
        return topology

    @app.post("/api/topologies/import")
    def import_topology(request: TopologyImport):
        with _topology_request():
            return topologies.import_user_design(**request.model_dump())

    @app.post("/api/topologies/learn/propose")
    def propose_topology(request: TopologyProposal):
        with _topology_request():
            return topologies.propose_learn_from_run(**request.model_dump())

    @app.post("/api/topologies/learn/confirm")
    def confirm_topology(request: TopologyConfirmation):
        with _topology_request():
            return topologies.confirm_learn_from_run(**request.model_dump())

    @app.get("/api/capabilities")
    def capabilities():
        return {
            "service": "analog-copilot",
            "version": __version__,
            "harnesses": ["codex", "antigravity", "gemini", "claude", "opencode"],
            "primary_harness": "mcp",
            "tool_count": len(engine.schemas()),
            "plugins": plugins.inventory(),
            "external_mcp": external_mcp.inventory(),
            "private_vendor_service_required": False,
            "eda_adapters": ["cadence-local-or-ssh", "virtuoso-dual-bridge", "ngspice"],
            "scope": "Configured analog IC modules; installed tools and licenses require runtime preflight",
        }

    @app.get("/api/observability")
    def observability():
        from collections import Counter

        jobs = engine.state.jobs(limit=10000)
        return {
            "job_states": dict(Counter(j["status"] for j in jobs)),
            "jobs_examined": len(jobs),
            "limit": 10000,
            "traces": "/api/jobs/{job_id}/events",
        }

    @app.post("/api/tools/{name}")
    def invoke(name: str, invocation: Invocation, request: Request):
        try:
            arguments = dict(invocation.arguments)
            if name == "eda_state_card" and invocation.run_id and "run_id" not in arguments:
                arguments["run_id"] = invocation.run_id
            header_mode = request.headers.get("X-Analog-Copilot-Interaction-Mode")
            if header_mode and header_mode.strip() and "interaction_mode" not in arguments and name in engine.tools:
                schema = engine.tools[name].input_schema
                if "interaction_mode" in schema.get("properties", {}) or schema.get("additionalProperties", False):
                    arguments["interaction_mode"] = header_mode.strip().casefold()
            job = engine.submit(name, arguments, invocation.run_id, invocation.idempotency_key)
            return {"job_id": job["id"], "run_id": job["run_id"], "status": job["status"]}
        except KeyError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.get("/api/jobs")
    def jobs(run_id: str | None = None):
        return {"jobs": engine.state.jobs(run_id)}

    @app.get("/api/jobs/{job_id}")
    def job(job_id: str):
        try:
            return engine.state.job(job_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc))

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: str):
        try:
            return engine.state.cancel(job_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc))

    @app.get("/api/jobs/{job_id}/events")
    def events(job_id: str, after: int = 0):
        return {"events": engine.state.events(job_id, after)}

    @app.get("/api/artifacts/{path:path}")
    def artifact(path: str, offset: int = 0, limit: int = 64000):
        target = (settings.data_dir / path).resolve()
        allowed = any(target.is_relative_to(settings.data_dir / scope) for scope in ("runs", "designs"))
        if not allowed or not target.is_file():
            raise HTTPException(404, "Artifact not found")
        if offset < 0 or not 1 <= limit <= settings.max_output_bytes:
            raise HTTPException(422, "Invalid bounded read range")
        with target.open("rb") as stream:
            stream.seek(offset)
            body = stream.read(limit)
        return Response(body, media_type="application/octet-stream", headers={"X-Artifact-Bytes": str(target.stat().st_size)})

    def _v15_call(name, body):
        from .v15_tools import call_v15 as call

        try:
            observation = call(name, body or {}, settings)
            return observation.model_dump() if hasattr(observation, "model_dump") else observation
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/v15/architecture/select")
    def architecture_select(body: dict):
        return _v15_call("eda_architecture_select", body)

    @app.post("/api/v15/verification/pvt")
    def verification_pvt(body: dict):
        return _v15_call("verification_pvt", body)

    @app.get("/api/v15/verification/pvt")
    def verification_pvt_default():
        return _v15_call("verification_pvt", {})

    @app.post("/api/v15/verification/mc")
    def verification_mc(body: dict):
        return _v15_call("verification_mc", body)

    @app.post("/api/v15/verification/dcop")
    def verification_dcop(body: dict):
        return _v15_call("verification_dcop", body)

    @app.post("/api/v15/ams/bind")
    def ams_bind(body: dict):
        return _v15_call("ams_bind", body)

    @app.post("/api/v15/ams/smoke")
    def ams_smoke(body: dict):
        return _v15_call("ams_smoke", body)

    @app.post("/api/v15/design-review/export")
    def design_review_export(body: dict):
        return _v15_call("design_review_export", body)

    if definitions is None:
        from . import knowledge

        app.include_router(knowledge.create_router(settings))
    app.mount("/mcp", execution_manager.handle_request)
    app.mount("/api/aai/mcp", knowledge_manager.handle_request)
    return app
