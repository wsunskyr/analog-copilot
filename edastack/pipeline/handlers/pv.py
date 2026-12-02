"""Physical-verification stage execution and receipt handlers."""
from __future__ import annotations
from typing import Any, Mapping
from . import StageHandler
from .. import engine as _engine
from .. import gates


class PVHandler(StageHandler):
    stage_id = "drc"

    def __init__(self, *, engine=None, stage_id=None):
        super().__init__(engine=engine)
        if stage_id is not None:
            self.stage_id = stage_id

    def extract_evidence(self, job_or_observation):
        evidence = super().extract_evidence(job_or_observation)
        data = evidence.get("data", evidence)
        stages = data.get("stages", {})
        completed = stages.get(self.stage_id, {}) if isinstance(stages, Mapping) else {}
        return {"stage": self.stage_id, "completed": completed.get("completed"),
                "report": completed.get("report", {}), "raw": evidence}

    def accept_lvs_for_pex(self, receipt, *, sources=None, drc_report=None, drc_confirmed=False,
                           data_dir=None, settings=None, source_hashes=None, context_snapshot=None):
        return gates.lvs_to_pex(
            receipt, sources=sources, drc_report=drc_report, drc_confirmed=drc_confirmed,
            data_dir=data_dir, settings=settings, source_hashes=source_hashes,
            context_snapshot=context_snapshot,
        )

    def require_lvs_for_pex(self, receipt, *, sources=None, drc_report=None, drc_confirmed=False,
                             data_dir=None, settings=None, source_hashes=None, context_snapshot=None):
        """Return a hard gate result and never dispatch PEX on an LVS mismatch."""
        result = self.accept_lvs_for_pex(
            receipt, sources=sources, drc_report=drc_report, drc_confirmed=drc_confirmed,
            data_dir=data_dir, settings=settings, source_hashes=source_hashes,
            context_snapshot=context_snapshot,
        )
        if result["status"] != "passed":
            action = (result.get("reason_codes") or [result.get("action", "lvs_mismatch_blocks_pex")])[0]
            raise _engine.ActionRequired(action, result)
        return result

    def drc_warning(self, report, *, confirmed=False, data_dir=None, settings=None,
                    source_hashes=None, context_snapshot=None):
        return gates.drc_warning_confirmation(
            report, confirmed=confirmed, data_dir=data_dir, settings=settings,
            source_hashes=source_hashes, context_snapshot=context_snapshot,
        )

    def publish(self, outputs: Mapping[str, Any]):
        role = {"drc": "drc_receipt", "lvs": "lvs_receipt", "pex": "pex_manifest"}.get(self.stage_id)
        return {role: dict(outputs.get(role, outputs))}


class DRCHandler(PVHandler):
    stage_id = "drc"


class LVSHandler(PVHandler):
    stage_id = "lvs"


class PEXHandler(PVHandler):
    stage_id = "pex"


Handler = PVHandler
PVStageHandler = PVHandler
PhysicalVerificationHandler = PVHandler


def build_calls(stage, options, refs):
    return _engine._tool_calls(stage, options, refs)


def extract_evidence(job_or_observation, stage_id="drc"):
    return PVHandler(stage_id=stage_id).extract_evidence(job_or_observation)


def publish_outputs(outputs, stage_id="drc"):
    return PVHandler(stage_id=stage_id).publish(outputs)
