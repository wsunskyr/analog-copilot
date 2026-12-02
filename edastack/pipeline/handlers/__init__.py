"""Stage-specific execution, evidence, and publication handler contracts."""
from __future__ import annotations

from typing import Any, Mapping

from .. import engine as _engine


class StageHandler:
    """Composable handler facade around the legacy tool and evidence helpers."""

    stage_id: str = ""

    def __init__(self, *, engine=None):
        self.engine = engine

    def _stage(self, stage=None):
        if stage is not None:
            return stage
        if self.engine is not None and hasattr(self.engine, "catalog"):
            return next(row for row in self.engine.catalog()["stages"] if row["id"] == self.stage_id)
        return {"id": self.stage_id, "planned_tools": []}

    def prepare(self, options: Mapping[str, Any], refs: Mapping[str, Any], *, stage=None):
        """Build the frozen tool calls for this stage."""
        return _engine._tool_calls(self._stage(stage), dict(options), dict(refs))

    def execute(self, calls, context):
        """Dispatch prepared calls through the supplied engine."""
        if self.engine is None:
            raise RuntimeError("a StageHandler needs an engine to execute calls")
        return [self.engine.inline(tool, args, context) for tool, args in calls]

    def extract_evidence(self, job_or_observation):
        """Extract a stable evidence payload from a job or Observation mapping."""
        if hasattr(job_or_observation, "model_dump"):
            return job_or_observation.model_dump()
        if isinstance(job_or_observation, Mapping) and "observation" in job_or_observation:
            return dict(job_or_observation["observation"] or {})
        return dict(job_or_observation or {})

    def publish(self, outputs: Mapping[str, Any]):
        """Return a shallow copy suitable for the artifact ledger."""
        return dict(outputs)

    def run(self, options, refs, context, *, stage=None):
        calls = self.prepare(options, refs, stage=stage)
        jobs = self.execute(calls, context)
        return {"calls": calls, "jobs": jobs,
                "evidence": [self.extract_evidence(job) for job in jobs]}


def handler_for(stage_id: str, *, engine=None):
    module_name = {
        "schematic": "schematic", "pre_sim": "pre_sim", "layout": "layout",
        "drc": "pv", "lvs": "pv", "pex": "pv", "post_sim": "post_sim",
    }.get(stage_id)
    if module_name is None:
        raise ValueError(f"Unknown analog stage: {stage_id}")
    module = __import__(f"edastack.pipeline.handlers.{module_name}", fromlist=["Handler"])
    cls = getattr(module, "Handler")
    return cls(engine=engine)


# Import concrete handlers after StageHandler is defined.  They are exported
# here as a convenience while their implementation remains stage-local.
from .schematic import SchematicHandler, SchematicStageHandler
from .pre_sim import PreSimHandler, PreSimStageHandler
from .layout import LayoutHandler, LayoutStageHandler
from .pv import PVHandler, PVStageHandler, PhysicalVerificationHandler, DRCHandler, LVSHandler, PEXHandler
from .post_sim import PostSimHandler, PostSimStageHandler

__all__ = [
    "StageHandler", "handler_for", "SchematicHandler", "SchematicStageHandler",
    "PreSimHandler", "PreSimStageHandler", "LayoutHandler", "LayoutStageHandler",
    "PVHandler", "PVStageHandler", "PhysicalVerificationHandler", "DRCHandler",
    "LVSHandler", "PEXHandler", "PostSimHandler", "PostSimStageHandler",
]
