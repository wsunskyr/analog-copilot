"""Versioned design intent and artifacts: explicit checkpoints for agent collaboration."""
import json
from pathlib import PurePosixPath

from .contracts import Observation, ToolDefinition
from .state import atomic_json, digest, identifier


def build_tools(settings):
    def save(args, ctx):
        name = identifier(args["design"])
        content = args["content"]
        kind = args["kind"]
        if kind == "spec":
            required = {"domain", "requirements", "interfaces", "acceptance"}
            if not required <= set(content) or not content["requirements"] or not content["acceptance"]:
                raise ValueError("Spec needs domain, nonempty requirements, interfaces and measurable acceptance")
            if content["domain"] not in ("digital", "analog", "mixed-signal"):
                raise ValueError("Unknown design domain")
            ids = [req["id"] for req in content["requirements"]]
            if len(ids) != len(set(ids)):
                raise ValueError("Requirement IDs must be unique")
        elif kind == "files":
            if not content or sum(len(str(v).encode()) for v in content.values()) > 2_000_000:
                raise ValueError("File bundle must be nonempty and at most 2 MB")
            for filename, text in content.items():
                path = PurePosixPath(filename)
                if path.is_absolute() or ".." in path.parts or not isinstance(text, str):
                    raise ValueError("File bundle needs relative paths and text contents")
        sha = digest(content)
        path = settings.data_dir / "designs" / name / kind / (sha + ".json")
        if not path.exists():
            atomic_json(path, {"design": name, "kind": kind, "sha256": sha, "content": content,
                               "origin_run_id": ctx.run_id, "origin_job_id": ctx.job_id})
        return Observation(summary=f"Saved immutable {kind} revision for {name}", verification_status="not_evaluated",
                           data={"design": name, "kind": kind, "sha256": sha},
                           artifacts=[{"path": str(path.relative_to(settings.data_dir)), "sha256": sha}],
                           evidence_level="administrative")

    def read(args, ctx):
        name, kind, sha = map(identifier, (args["design"], args["kind"], args["sha256"]))
        path = settings.data_dir / "designs" / name / kind / (sha + ".json")
        revision = json.loads(path.read_text())
        if revision.get("sha256") != sha or digest(revision["content"]) != sha:
            raise ValueError("Design revision hash mismatch")
        return Observation(summary="Immutable design revision", data=revision, evidence_level="administrative")

    def listing(args, ctx):
        name = identifier(args["design"])
        folder = settings.data_dir / "designs" / name
        revisions = [{"kind": p.parent.name, "sha256": p.stem} for p in sorted(folder.glob("*/*.json"))]
        return Observation(summary=f"{len(revisions)} saved design revisions", data={"design": name, "revisions": revisions}, evidence_level="administrative")

    return [ToolDefinition("design_list", "List immutable revision IDs for a design before a continuation; returns empty if no revision exists",
        {"type": "object", "properties": {"design": {"type": "string"}}, "required": ["design"], "additionalProperties": False}, listing, public=False),
        ToolDefinition("design_save", "Save a versioned specification, mental model, files, or review. Acceptance is not implied by saving.",
        {"type": "object", "properties": {"design": {"type": "string"}, "kind": {"enum": ["spec", "mental_model", "files", "review"]},
         "content": {"type": "object", "description": "spec: domain, requirements array of objects with id, interfaces, acceptance array. files: map relative filenames directly to text strings, no nested metadata."}},
         "required": ["design", "kind", "content"], "additionalProperties": False,
         "allOf": [
             {"if": {"properties": {"kind": {"const": "spec"}}}, "then": {"properties": {"content": {
                 "required": ["domain", "requirements", "interfaces", "acceptance"],
                 "properties": {"domain": {"enum": ["digital", "analog", "mixed-signal"]},
                     "requirements": {"type": "array", "minItems": 1, "items": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
                     "acceptance": {"type": "array", "minItems": 1}}}}}},
             {"if": {"properties": {"kind": {"const": "files"}}}, "then": {"properties": {"content": {
                 "minProperties": 1, "additionalProperties": {"type": "string"}}}}}
         ]}, save, "write", public=False),
        ToolDefinition("design_read", "Read an exact design revision for isolated agent roles; pass the SHA returned by design_save.",
        {"type": "object", "properties": {"design": {"type": "string"}, "kind": {"type": "string"}, "sha256": {"type": "string"}},
         "required": ["design", "kind", "sha256"], "additionalProperties": False}, read, public=False)]
