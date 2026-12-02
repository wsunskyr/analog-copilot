"""Authenticated host mounts these administration routes; no separate listener."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ValidationError

from . import plugin_manager, mcp_client


class PluginLoad(BaseModel):
    manifest: str
    config: dict = Field(default_factory=dict)
    start: bool = True


class PluginReload(BaseModel):
    manifest: str | None = None
    config: dict | None = None


class Discover(BaseModel):
    roots: list[str]


class MCPConnect(BaseModel):
    configuration: mcp_client.MCPConnectionConfig
    replace: bool = False


def setup(settings, engine):
    """Initialize once. Host must drain engine before closing these managers."""
    plugins = plugin_manager.setup(settings, engine)
    try:
        connections = mcp_client.setup(settings, engine)
    except BaseException:
        plugins.close()
        raise
    return plugins, connections


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_input=False, include_context=False)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


def build_router(settings, engine):
    plugins, connections = setup(settings, engine)
    router = APIRouter(tags=["extensions"])

    @router.get("/api/plugins")
    def inventory():
        return plugins.inventory()

    @router.post("/api/plugins/discover")
    def discover(request: Discover):
        return {"plugins": _call(plugins.discover, request.roots)}

    @router.post("/api/plugins/load")
    def load(request: PluginLoad):
        return _call(plugins.load, request.manifest, request.config, request.start)

    @router.post("/api/plugins/{plugin_id}/start")
    def start(plugin_id: str):
        return _call(plugins.start, plugin_id)

    @router.post("/api/plugins/{plugin_id}/stop")
    def stop(plugin_id: str):
        return _call(plugins.stop, plugin_id)

    @router.post("/api/plugins/{plugin_id}/unload")
    def unload(plugin_id: str):
        return _call(plugins.unload, plugin_id)

    @router.post("/api/plugins/{plugin_id}/reload")
    def reload(plugin_id: str, request: PluginReload):
        return _call(plugins.reload, plugin_id, request.config, request.manifest)

    @router.get("/api/mcp/connections")
    def mcp_inventory():
        return connections.inventory()

    @router.post("/api/mcp/connect")
    def connect(request: MCPConnect):
        return _call(connections.connect, request.configuration, request.replace)

    @router.post("/api/mcp/{connection_id}/disconnect")
    def disconnect(connection_id: str):
        return _call(connections.disconnect, connection_id)

    @router.get("/api/tool-policy")
    def policy():
        describe = getattr(engine.policy, "describe", None)
        return describe() if describe else {"implementation": type(engine.policy).__name__}

    return router
