"""Schematic stage execution and publication handler."""
from __future__ import annotations
from typing import Any, Mapping
from . import StageHandler
from .. import engine as _engine


class SchematicHandler(StageHandler):
    stage_id = "schematic"

    def extract_evidence(self, job_or_observation):
        evidence = super().extract_evidence(job_or_observation)
        data = evidence.get("data", evidence)
        return {"saved": data.get("saved"), "check_errors": data.get("check_errors"),
                "mismatches": data.get("mismatches", []), "raw": evidence}

    def publish(self, outputs: Mapping[str, Any]):
        return {"schematic_rev": dict(outputs.get("schematic_rev", outputs))}


Handler = SchematicHandler
SchematicStageHandler = SchematicHandler


def build_calls(stage, options, refs):
    return _engine._tool_calls(stage, options, refs)


def extract_evidence(job_or_observation):
    return SchematicHandler().extract_evidence(job_or_observation)


def publish_outputs(outputs):
    return SchematicHandler().publish(outputs)
