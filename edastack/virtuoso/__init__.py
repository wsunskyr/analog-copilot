"""Responsibility-oriented Virtuoso adapter modules.

The compatibility facade owns cross-module monkeypatch synchronisation.  Direct
imports from these modules remain available for new code that wants a narrow
responsibility boundary.
"""

from . import gui_attached, maestro_ops, managed_lifecycle, tools, transport

__all__ = ["transport", "managed_lifecycle", "gui_attached", "maestro_ops", "tools"]
