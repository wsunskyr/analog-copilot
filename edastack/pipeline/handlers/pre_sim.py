"""Pre-Sim stage execution, measured evidence, and baseline publication."""
from __future__ import annotations
from typing import Any, Mapping
from . import StageHandler
from .. import engine as _engine
from ...maestro_waveform import summarize_waveform_for_context


class PreSimHandler(StageHandler):
    stage_id = "pre_sim"

    def extract_evidence(self, job_or_observation):
        evidence = super().extract_evidence(job_or_observation)
        data = evidence.get("data", evidence)
        waveform = data.get("waveform") or data.get("waveforms")
        waveform_summary = (summarize_waveform_for_context(waveform)
                            if isinstance(waveform, Mapping) else data.get("context_summary"))
        sanitized_data = {key: value for key, value in data.items() if key not in {"waveform", "waveforms"}}
        if waveform_summary:
            sanitized_data["waveform_summary"] = waveform_summary
        return {"points": data.get("points", []), "oppoints": data.get("oppoints", {}),
                "spec_summary": data.get("spec_summary", {}), "metrics": evidence.get("metrics", {}),
                "waveform_summary": waveform_summary,
                "raw": {**evidence, "data": sanitized_data}}

    def publish(self, outputs: Mapping[str, Any]):
        return {"pre_baseline": dict(outputs.get("pre_baseline", outputs))}

    def verification(self, options: Mapping[str, Any], data: Mapping[str, Any] | None = None,
                    *, settings=None, output_dir=None):
        """Run configured offline PVT/MC/DC OP/AMS checks for Pre-Sim."""
        return _engine.run_v15_stage_checks(options, data or {}, settings=settings, output_dir=output_dir)


Handler = PreSimHandler
PreSimStageHandler = PreSimHandler


def build_calls(stage, options, refs):
    return _engine._tool_calls(stage, options, refs)


def extract_evidence(job_or_observation):
    return PreSimHandler().extract_evidence(job_or_observation)


def publish_outputs(outputs):
    return PreSimHandler().publish(outputs)


def run_verification(options, data=None, **kwargs):
    return PreSimHandler().verification(options, data, **kwargs)
