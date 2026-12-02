"""Post-Sim extracted simulation execution and report publication."""
from __future__ import annotations
from typing import Any, Mapping
from . import StageHandler
from .. import engine as _engine
from .. import gates
from ...post_sim import prepare_isolated_post_sim, run_isolated_post_sim


class PostSimHandler(StageHandler):
    stage_id = "post_sim"

    def extract_evidence(self, job_or_observation):
        evidence = super().extract_evidence(job_or_observation)
        data = evidence.get("data", evidence)
        return {"state": data.get("state", {}), "simulations": data.get("simulations", []),
                "checks": data.get("checks", {}), "metrics": evidence.get("metrics", {}),
                "raw": evidence}

    def delta_checks(self, metrics, baseline, specs):
        return gates.post_sim_delta_checks(metrics, baseline, specs)

    def prepare_isolated(self, testbench, dspf, run_dir, **kwargs):
        return prepare_isolated_post_sim(testbench, dspf, run_dir, **kwargs)

    def run_isolated(self, testbench, dspf, run_dir, **kwargs):
        return run_isolated_post_sim(testbench, dspf, run_dir, **kwargs)

    def publish(self, outputs: Mapping[str, Any]):
        return {"post_report": dict(outputs.get("post_report", outputs))}

    def verification(self, options: Mapping[str, Any], data: Mapping[str, Any] | None = None,
                    *, settings=None, output_dir=None):
        """Run configured offline post-sim checks and optional review export."""
        return _engine.run_v15_stage_checks(options, data or {}, settings=settings, output_dir=output_dir)


Handler = PostSimHandler
PostSimStageHandler = PostSimHandler


def build_calls(stage, options, refs):
    return _engine._tool_calls(stage, options, refs)


def extract_evidence(job_or_observation):
    return PostSimHandler().extract_evidence(job_or_observation)


def publish_outputs(outputs):
    return PostSimHandler().publish(outputs)


def run_verification(options, data=None, **kwargs):
    return PostSimHandler().verification(options, data, **kwargs)
