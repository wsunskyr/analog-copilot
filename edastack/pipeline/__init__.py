"""Deep modules for the analog stage pipeline.

The public compatibility entry point remains :mod:`edastack.stages`.  New
code can import the state machine, gates, and stage handlers from this
package without depending on the legacy module's large surface.
"""
from .engine import (
    ActionRequired,
    ArtifactLedger,
    StageCursor,
    StageComposer,
    StageConflict,
    ComposeIntentError,
    EntryBlocked,
)

__all__ = [
    "ActionRequired",
    "ArtifactLedger",
    "StageCursor",
    "StageComposer",
    "StageConflict",
    "ComposeIntentError",
    "EntryBlocked",
]

from . import gates
from . import handlers
from .handlers import (
    StageHandler, SchematicHandler, PreSimHandler, LayoutHandler, PVHandler, DRCHandler,
    LVSHandler, PEXHandler, PostSimHandler, handler_for,
)
__all__ += [
    "StageHandler", "SchematicHandler", "PreSimHandler", "LayoutHandler", "PVHandler",
    "DRCHandler", "LVSHandler", "PEXHandler", "PostSimHandler", "handler_for",
]
