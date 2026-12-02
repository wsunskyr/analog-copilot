"""Layout stage execution, binding evidence, and acceptance publication."""
from __future__ import annotations
from typing import Any, Mapping
from . import StageHandler
from .. import engine as _engine
from .. import gates


class LayoutHandler(StageHandler):
    stage_id = "layout"

    def extract_evidence(self, job_or_observation):
        evidence = super().extract_evidence(job_or_observation)
        data = evidence.get("data", evidence)
        return {"binding_ok": data.get("binding_ok"), "route_summary": data.get("route_summary", {}),
                "missing": {key: data.get(key, []) for key in ("missing_instances", "missing_pins",
                                                                 "missing_pin_labels", "missing_nets")},
                "raw": evidence}

    def accept(self, options, jobs, revision, *, published=()):
        return gates.layout_acceptance(options, jobs, revision, published=published)

    def publish(self, outputs: Mapping[str, Any]):
        return {"layout_rev": dict(outputs.get("layout_rev", outputs))}


Handler = LayoutHandler
LayoutStageHandler = LayoutHandler


def build_calls(stage, options, refs):
    return _engine._tool_calls(stage, options, refs)


def extract_evidence(job_or_observation):
    return LayoutHandler().extract_evidence(job_or_observation)


def publish_outputs(outputs):
    return LayoutHandler().publish(outputs)
