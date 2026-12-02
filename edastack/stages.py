"""Backward-compatible facade for the analog stage pipeline.

Historically all stage planning and execution lived in this module.  The
implementation now resides in :mod:`edastack.pipeline.engine`, while this
facade deliberately re-exports the complete legacy namespace.  Keeping the
single compatibility surface is important because existing callers and tests
monkeypatch helpers on ``edastack.stages``.
"""
from __future__ import annotations
import sys
import types
from .pipeline import engine as _engine

# Re-export public and underscore-prefixed names, excluding only interpreter
# bookkeeping names.  This preserves imports that predate the module split.
for _name in dir(_engine):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_engine, _name)


class _FacadeModule(types.ModuleType):
    """Mirror compatibility patches into the implementation module."""

    def __setattr__(self, name, value):
        if name not in {"__name__", "__loader__", "__package__", "__spec__", "__class__"}:
            setattr(_engine, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _FacadeModule

if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--native-evidence":
    import json
    from pathlib import Path

    try:
        print(json.dumps(_engine._native_evidence_worker(json.load(sys.stdin), Path(sys.argv[2]))))
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
