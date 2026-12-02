"""Shared contracts: infrastructure outcome is separate from engineering acceptance."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from pydantic import BaseModel, Field

EXECUTION_STATUSES = ("succeeded", "failed", "cancelled", "not_run", "unknown")
VERIFICATION_STATUSES = ("passed", "failed", "partial", "not_evaluated")
EVIDENCE_LEVELS = ("native", "behavioral", "structural", "synthetic", "administrative")
JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancel_requested", "cancelled", "interrupted")

CHILD_CONTEXT_SECTIONS = (
    "prior_findings",
    "plan_steer",
    "adjustment_notes",
    "peer_findings",
    "ctx_notes",
    "retry_context",
)

CITATION_REQUIRED_FIELDS = (
    "document_id",
    "source",
    "category",
    "document_hash",
    "chunk_hash",
    "document_index_version",
    "parent_id",
    "char_start",
    "char_end",
)

MENTAL_MODEL_PROVENANCE_FIELDS = (
    "tier",
    "source_files",
    "source_hash",
    "extraction",
    "engineering_acceptance",
)

HELP_TICKET_PREFIX = "help/"
HELP_REQUESTED_STATUS = "help_requested"


def validate_citation_dict(citation: Mapping[str, Any]) -> list[str]:
    """Return missing or invalid required citation fields (empty list when valid)."""
    problems: list[str] = []
    for key in CITATION_REQUIRED_FIELDS:
        if key not in citation or citation[key] is None or citation[key] == "":
            problems.append(f"missing citation field: {key}")
    start = citation.get("char_start")
    end = citation.get("char_end")
    if isinstance(start, int) and isinstance(end, int) and (start < 0 or end < start):
        problems.append(f"invalid citation span: {start}..{end}")
    return problems


def normalize_child_context_sections(sections: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return a dict preserving exact CHILD_CONTEXT_SECTIONS key order."""
    raw = sections or {}
    return {key: raw.get(key) for key in CHILD_CONTEXT_SECTIONS}


class Observation(BaseModel):
    execution_status: str = "succeeded"  # succeeded / failed / cancelled / not_run / unknown
    verification_status: str = "not_evaluated"  # passed / failed / not_evaluated / partial
    summary: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    evidence_level: str = "native"  # native / behavioral / structural / synthetic / administrative


@dataclass
class ToolContext:
    run_id: str
    job_id: str
    work_dir: Path
    settings: Any
    cancelled: Callable[[], bool] = lambda: False
    emit: Callable[[str, Any], None] = lambda kind, payload: None
    principal: Any = None
    artifact_job: Callable[[str], dict] | None = None
    stage_inputs: dict[str, dict] | None = None
    dialog_recovery: dict | None = None
    expected_layout_revision: str | None = None


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any], ToolContext], Observation]
    mutability: str = "read"  # read / run / write
    timeout_seconds: int = 600
    owner: str | None = None
    version: str | None = None
    generation: str | None = None
    config_hash: str | None = None
    source_hash: str | None = None
    permissions: tuple[str, ...] = ()
    replay_safe: bool | None = None
    destructive_hint: bool = False
    open_world_hint: bool | None = None
    # Acquired at admission, including time spent queued. The returned release
    # callback keeps a retired plugin generation alive until this call finishes.
    acquire: Callable[[], Callable[[], None]] | None = field(default=None, compare=False, repr=False)
    stage_outputs: tuple[str, ...] = ()  # Artifacts the handler can publish to a stage.
    public: bool = True  # Exposed in /api/tools and MCP tools/list; False keeps internal stage handlers registered.

    def schema(self) -> dict:
        annotations = {"readOnlyHint": self.mutability == "read", "destructiveHint": self.destructive_hint,
                       "idempotentHint": self.replay_safe if self.replay_safe is not None else self.mutability == "read"}
        if self.open_world_hint is not None:
            annotations["openWorldHint"] = self.open_world_hint
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema,
                "annotations": annotations,
                "_meta": {"edastack": self.identity()}}

    def identity(self):
        return {"owner": self.owner, "version": self.version, "generation": self.generation,
                "config_hash": self.config_hash, "source_hash": self.source_hash, "permissions": list(self.permissions),
                "replay_safe": self.replay_safe}
