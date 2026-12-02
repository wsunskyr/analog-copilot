"""Backward-compatible facade for Layout XL and Calibre physical verification.

The implementation is split into :mod:`layout_vxl`, :mod:`layout_router`, and
:mod:`pv_calibre`.  Names from the historical module remain available here,
and calls synchronize facade attributes into the owning implementation module.
That synchronization is intentional. Existing callers patch collaborators such
as ``_skill_record``, ``subprocess`` and route budgets on this module.
"""
from __future__ import annotations

import functools
import inspect

from . import layout_router as _layout_router
from . import layout_vxl as _layout_vxl
from . import pv_calibre as _pv_calibre

_IMPLEMENTATIONS = (_layout_vxl, _layout_router, _pv_calibre)
_IMPLEMENTATION_NAMES = {module.__name__ for module in _IMPLEMENTATIONS}
_INTERNAL_NAMES = {
    "_IMPLEMENTATIONS", "_IMPLEMENTATION_NAMES", "_INTERNAL_NAMES", "_ORIGINALS",
    "_FACADE_NAMES", "_sync_implementation_globals", "_make_facade_function",
    "_layout_router", "_layout_vxl", "_pv_calibre", "functools", "inspect",
}

# Later modules intentionally win duplicate aliases.  The duplicate imports
# point at the same object for ordinary dependencies, while route and PV names
# remain owned by their focused module.
_FACADE_NAMES = set()
_ORIGINALS = {}
for _implementation in _IMPLEMENTATIONS:
    for _name, _value in vars(_implementation).items():
        if _name.startswith("__") or _name in _INTERNAL_NAMES:
            continue
        _FACADE_NAMES.add(_name)
        _ORIGINALS[_name] = _value


def _sync_implementation_globals() -> None:
    """Apply facade-level monkeypatches before entering an implementation call."""
    for _name in _FACADE_NAMES:
        if _name not in globals():
            continue
        _value = globals()[_name]
        for _implementation in _IMPLEMENTATIONS:
            if _name in vars(_implementation):
                vars(_implementation)[_name] = _value


def _make_facade_function(_name, _implementation, _original):
    @functools.wraps(_original)
    def _call(*args, **kwargs):
        _sync_implementation_globals()
        return _original(*args, **kwargs)

    return _call


# Preserve classes, constants, and imported helpers directly. Functions defined
# by one of the split modules use a small wrapper so every public entry point
# receives the compatibility synchronization above.
for _name in sorted(_FACADE_NAMES):
    _value = _ORIGINALS[_name]
    if inspect.isfunction(_value) and _value.__module__ in _IMPLEMENTATION_NAMES:
        globals()[_name] = _make_facade_function(_name, None, _value)
    else:
        globals()[_name] = _value

__all__ = sorted(_FACADE_NAMES)

# Mirror later monkeypatch assignments immediately as well as at call time. This
# covers callers that instantiate a re-exported class directly before invoking a
# wrapped function, and restores the original value when pytest undoes a patch.
import sys as _sys
import types as _types


class _FacadeModule(_types.ModuleType):
    def __setattr__(self, _name, _value):
        super().__setattr__(_name, _value)
        if _name in globals().get("_FACADE_NAMES", ()):
            for _implementation in globals().get("_IMPLEMENTATIONS", ()):
                if _name in vars(_implementation):
                    vars(_implementation)[_name] = _value

    def __delattr__(self, _name):
        super().__delattr__(_name)
        if _name in globals().get("_FACADE_NAMES", ()):
            for _implementation in globals().get("_IMPLEMENTATIONS", ()):
                vars(_implementation).pop(_name, None)


_sys.modules[__name__].__class__ = _FacadeModule
