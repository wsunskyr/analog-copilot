"""Backward-compatible Virtuoso adapter facade.

Implementation is split by responsibility under :mod:`edastack.virtuoso`.
This module intentionally keeps the historical import path stable, including
private helpers used by existing offline tests and integrations.  Assignments
made by monkeypatch (and normal callers) are mirrored into every implementation
module so legacy patch points retain their behaviour.
"""
from __future__ import annotations

import json
import importlib.util
from pathlib import Path
import sys
from types import ModuleType

# The bridge's stdio helper is launched with ``python -S`` and only the
# upstream bridge runtime installed.  Keep this branch dependency-light so the
# compatibility facade can still serve that helper without importing pydantic.
if __package__ in (None, ""):
    _project_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(_project_root))
    __package__ = "edastack"


def _standalone_server(path):
    spec = importlib.util.spec_from_file_location("_edastack_virtuoso_mcp", path)
    server = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = server
    sys.path.insert(0, str(Path(path).parent))
    spec.loader.exec_module(server)
    return server.main()


def _standalone_snapshot(snapshot, argv):
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.cli import main

    acquire = VirtuosoClient.from_env

    def client(*args, **kwargs):
        selected = acquire(*args, **kwargs)
        tunnel = selected._tunnel
        try:
            identity = selected.requests.endpoint_identity(timeout=5)
        except Exception:
            identity = {}
        endpoint = {"profile": getattr(tunnel, "_profile", None),
                    "daemon_host": getattr(tunnel, "daemon_host", None),
                    "local": tunnel.ssh_runner is None}
        port = getattr(selected, "port", None)
        if type(port) is int and 1 <= port <= 65535:
            endpoint["port"] = port
        for key in ("daemon_instance", "virtuoso_pid"):
            if identity.get(key) is not None:
                endpoint[key] = identity[key]
        path = Path(snapshot)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"endpoint": endpoint}, indent=2), encoding="utf-8")
        return selected

    VirtuosoClient.from_env = staticmethod(client)
    return main(argv)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--mcp-server":
    raise SystemExit(_standalone_server(sys.argv[2]))
if __name__ == "__main__" and len(sys.argv) >= 4 and sys.argv[1] == "--mcp-snapshot":
    raise SystemExit(_standalone_snapshot(sys.argv[2], sys.argv[3:]))

from .virtuoso import gui_attached, maestro_ops, managed_lifecycle, tools, transport

_MODULES = (transport, managed_lifecycle, gui_attached, maestro_ops, tools)
_CONTROL = {"_MODULES", "_CONTROL", "_MODULE_NAMES", "__all__", "_PATCH_BASE", "_MISSING"}
_MODULE_NAMES = frozenset(name for module in _MODULES for name in vars(module) if not name.startswith("__"))
_MISSING = object()
_PATCH_BASE = {}

# Make every implementation namespace see the historical collaborators.  This
# keeps calls between split modules patchable even when a legacy test patches a
# symbol on the facade before entering a different responsibility module.
for _name in _MODULE_NAMES:
    _source = next((module for module in _MODULES if _name in vars(module)), None)
    if _source is None:
        continue
    _value = vars(_source)[_name]
    for _module in _MODULES:
        vars(_module).setdefault(_name, _value)
del _name, _source, _value, _module


class _FacadeModule(ModuleType):
    """Module proxy that keeps historical monkeypatch seams bidirectional."""

    def __getattr__(self, name):
        for module in object.__getattribute__(self, "_MODULES"):
            try:
                return getattr(module, name)
            except AttributeError:
                continue
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name not in _CONTROL:
            bases = _PATCH_BASE.setdefault(name, {
                module: vars(module).get(name, _MISSING)
                for module in object.__getattribute__(self, "_MODULES")
            })
            del bases
            for module in object.__getattribute__(self, "_MODULES"):
                setattr(module, name, value)
        ModuleType.__setattr__(self, name, value)

    def __delattr__(self, name):
        ModuleType.__delattr__(self, name)
        if name in _CONTROL:
            return
        bases = _PATCH_BASE.pop(name, None)
        for module in object.__getattribute__(self, "_MODULES"):
            original = _MISSING if bases is None else bases.get(module, _MISSING)
            if original is _MISSING:
                vars(module).pop(name, None)
            else:
                setattr(module, name, original)

    def __dir__(self):
        names = set(ModuleType.__dir__(self))
        names.update(object.__getattribute__(self, "_MODULE_NAMES"))
        return sorted(names)


_facade = sys.modules[__name__]
_facade.__class__ = _FacadeModule
__all__ = sorted(_MODULE_NAMES)

# The legacy module was also executable as the bridge's stdio helper.  Keep
# that entry point while the implementation now lives in transport.py.
if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--mcp-server":
        transport._serve_mcp_bridge(sys.argv[2])
        raise SystemExit(0)
    if len(sys.argv) >= 4 and sys.argv[1] == "--mcp-snapshot":
        raise SystemExit(transport._mcp_snapshot_child(sys.argv[2], sys.argv[3:]))
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        tools._run_worker_cli(sys.argv[2])
        raise SystemExit(0)
    raise SystemExit("Use the registered tools, or --worker EVIDENCE_DIRECTORY")
