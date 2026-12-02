"""Standalone JSON and in-process contracts for the versioned stage controller."""
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict, get_args

from jsonschema import Draft202012Validator

from .matching_contract import MATCHING_SCHEMA


StageId = Literal["schematic", "pre_sim", "layout", "drc", "lvs", "pex", "post_sim"]
CardKind = Literal["pre_stage", "sizing_tradeoff", "post_sim_tradeoff", "corner_selection", "budget_extension"]
ArtifactRole = Literal[
    "schematic_intent", "schematic_rev", "pin_contract", "cdl", "tb_snapshot",
    "test_plan", "pre_baseline", "layout_intent", "layout_rev", "gds", "drc_policy",
    "drc_receipt", "lvs_policy", "lvs_receipt", "pex_policy", "pex_manifest",
    "post_policy", "post_report", "design_matching_contract",
]
LayoutCompletionTarget = Literal["placement", "routed"]
DEFAULT_LAYOUT_COMPLETION: LayoutCompletionTarget = "routed"


class StageSpec(TypedDict):
    id: StageId
    label: str
    required_roles: list[ArtifactRole]
    emitted_roles: list[ArtifactRole]
    optional_inputs: NotRequired[list[ArtifactRole]]
    actions: list[str]
    completion_target: NotRequired[Literal["routed"]]


class ArtifactRef(TypedDict):
    artifact_id: str
    kind: str
    host_id: str
    run_id: str
    job_id: str
    path: str
    sha256: str
    bytes: int


class InlineIntent(TypedDict):
    value: dict


class ComposeArgs(TypedDict):
    op: Literal["compose"]
    schema_version: Literal[1]
    session_id: str
    scope_id: str
    interaction: NotRequired[Literal["interactive", "autopilot"]]
    stages: NotRequired[list[StageId]]
    start_stage: NotRequired[StageId]
    stop_stage: NotRequired[StageId]
    lib: NotRequired[str]
    cell: NotRequired[str]
    sch_view: NotRequired[str]
    layout_view: NotRequired[str]
    tb_cell: NotRequired[str]
    workspace: NotRequired[str]
    profile: NotRequired[str]
    auto_probe_existing_oa: NotRequired[bool]
    spec_optional: NotRequired[bool]
    external: NotRequired[dict[ArtifactRole | Literal["post_sim_policy"], ArtifactRef | InlineIntent]]
    options: NotRequired[dict[StageId, dict]]
    pdk: NotRequired[str]
    corner_policy: NotRequired[Literal["tt_only", "prompt_before_signoff"]]
    signoff: NotRequired[bool]
    publish_to_workspace: NotRequired[bool]
    max_layout_fix_iterations: NotRequired[int]
    max_stage_dispatches: NotRequired[int]
    run_budget: NotRequired[dict[str, int]]


class DecisionCard(TypedDict):
    card_id: str
    kind: CardKind
    question_id: str
    run_id: str
    session_id: str
    stage: StageId
    attempt: int
    cursor_version: int
    input_sha256: str
    card_sha256: str
    question: str
    header: str
    choices: list[dict[str, str]]
    details: ArtifactRef


class NativeStageReceipt(TypedDict):
    stage: StageId
    input_sha256: str
    execution_phase: Literal["running", "completed", "failed", "cancelled", "unknown"]
    job_ids: list[str]
    evidence: list[ArtifactRef]
    outputs: dict[ArtifactRole, ArtifactRef]


class StagePublication(TypedDict):
    schema_version: Literal[1]
    run_id: str
    stage: StageId
    attempt: int
    plan_sha256: str
    input_sha256: str
    producer: NativeStageReceipt
    gate1: dict
    gate2: dict
    outputs: dict[ArtifactRole, ArtifactRef]


class StageControl(TypedDict):
    schema_version: Literal[1]
    run_id: str
    session_id: str
    plan_sha256: str
    cursor_version: int
    stage: StageId | None
    attempt: int
    status: str
    stage_execution_status: str
    card: DecisionCard | None
    reasons: list[str]
    active_job_id: str | None
    publication: ArtifactRef | None
    interaction: NotRequired[Literal["interactive", "autopilot"]]
    published_outputs: NotRequired[dict[ArtifactRole, ArtifactRef]]
    scope: NotRequired[Literal["full_flow", "selected_stages"]]
    requested_stages: NotRequired[list[StageId]]
    completed_stages: NotRequired[list[StageId]]
    missing_stages: NotRequired[list[StageId]]
    recovery: NotRequired[dict]
    reason_detail: NotRequired[str]
    corners: NotRequired[list[str]]
    run_budget: NotRequired[dict]
    best_so_far: NotRequired[dict]
    post_sim_feedback: NotRequired[dict]
    signoff_bundle: NotRequired[dict]
    workspace_publish: NotRequired[dict]
    layout_acceptance: NotRequired[dict]
    original_sch_sha256: NotRequired[str]
    after_sch_sha256: NotRequired[str]


@dataclass(frozen=True)
class StageGrant:
    """An opaque one-use permit. Only the issuing composer can admit its identity."""

    parent_job_id: str
    run_id: str
    scope_id: str
    stage: StageId
    attempt: int
    cursor_version: int
    target_keys: tuple[str, ...]
    tool: str
    args_sha256: str
    operation_id: str
    inputs: tuple[tuple[ArtifactRole, ArtifactRef], ...] = ()
    expected_layout_revision: str | None = None


@dataclass(frozen=True)
class ControlPrincipal:
    key_id: str
    verified_at: float
    request_nonce: str


DRAFT = "https://json-schema.org/draft/2020-12/schema"
_RUN_LIMITS = {name: {"type": "integer", "minimum": 1, "maximum": (1 << 53) - 1}
               for name in ("max_stage_dispatches", "max_wall_s")}
DEFINITIONS = {
    'Id': {'type': 'string', 'pattern': '^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$'},
    'Sha': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
    'Name': {'type': 'string', 'pattern': '^[A-Za-z0-9_.-]{1,200}$'},
    'Rel': {'type': 'string',
     'minLength': 1,
     'maxLength': 1024,
     'pattern': '^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$'},
    'Pdk': {'type': 'string', 'pattern': '^[a-z][a-z0-9_-]*$'},
    'ArtifactRef': {'type': 'object',
     'additionalProperties': False,
     'required': ['artifact_id', 'kind', 'host_id', 'run_id', 'job_id', 'path', 'sha256', 'bytes'],
     'properties': {'artifact_id': {'$ref': '#/$defs/Id'},
                    'kind': {'$ref': '#/$defs/Id'},
                    'host_id': {'$ref': '#/$defs/Id'},
                    'run_id': {'$ref': '#/$defs/Id'},
                    'job_id': {'$ref': '#/$defs/Id'},
                    'path': {'$ref': '#/$defs/Rel'},
                    'sha256': {'$ref': '#/$defs/Sha'},
                    'bytes': {'type': 'integer', 'minimum': 1}}},
    'DesignRev': {'type': 'object',
     'additionalProperties': False,
     'required': ['lib', 'cell', 'view', 'pdk', 'stack', 'revision_sha256', 'interface_sha256'],
     'properties': {'lib': {'$ref': '#/$defs/Name'},
                    'cell': {'$ref': '#/$defs/Name'},
                    'view': {'$ref': '#/$defs/Name'},
                    'pdk': {'$ref': '#/$defs/Pdk'},
                    'stack': {'$ref': '#/$defs/Name'},
                    'revision_sha256': {'$ref': '#/$defs/Sha'},
                    'interface_sha256': {'$ref': '#/$defs/Sha'}}},
    'ExecRef': {'type': 'object',
     'additionalProperties': False,
     'required': ['backend',
                  'host_id',
                  'run_id',
                  'job_id',
                  'operation_id',
                  'request_sha256',
                  'native_id'],
     'properties': {'backend': {'enum': ['local_ssh', 'bridge']},
                    'host_id': {'$ref': '#/$defs/Id'},
                    'run_id': {'$ref': '#/$defs/Id'},
                    'job_id': {'$ref': '#/$defs/Id'},
                    'operation_id': {'$ref': '#/$defs/Id'},
                    'request_sha256': {'$ref': '#/$defs/Sha'},
                    'native_id': {'type': ['string', 'null'], 'maxLength': 240}}},
    'Gate': {'type': 'object',
     'additionalProperties': False,
     'required': ['status', 'required', 'evaluated', 'failed', 'reason_codes', 'evidence'],
     'properties': {'status': {'enum': ['passed', 'failed', 'partial', 'not_evaluated', 'not_applicable']},
                    'required': {'type': 'integer', 'minimum': 0},
                    'evaluated': {'type': 'integer', 'minimum': 0},
                    'failed': {'type': 'integer', 'minimum': 0},
                    'reason_codes': {'type': 'array',
                                     'uniqueItems': True,
                                     'items': {'$ref': '#/$defs/Id'}},
                    'evidence': {'type': 'array', 'items': {'$ref': '#/$defs/ArtifactRef'}}}},
    'S': {'$ref': '#/$defs/Sha'},
    'A': {'$ref': '#/$defs/ArtifactRef'},
    'G': {'$ref': '#/$defs/Gate'},
    'StageId': {'enum': ['schematic', 'pre_sim', 'layout', 'drc', 'lvs', 'pex', 'post_sim']},
    'ArtifactRole': {'enum': list(get_args(ArtifactRole))},
    'DesignMatchingContract': MATCHING_SCHEMA,
    'RoleMap': {'type': 'object',
     'propertyNames': {'$ref': '#/$defs/ArtifactRole'},
     'additionalProperties': {'$ref': '#/$defs/A'}},
    'InlineIntent': {'type': 'object', 'additionalProperties': False, 'required': ['value'],
                     'properties': {'value': {'type': 'object'}}},
    'TestbenchPlan': {'type': 'object', 'additionalProperties': False,
                      'properties': {'schematic': {'type': 'object'},
                                     'maestro': {'type': 'object'},
                                     'dut_connections': {'type': 'object', 'minProperties': 1,
                                                         'additionalProperties': {'type': 'string', 'minLength': 1}}}},
    'StageMeasurements': {'type': 'object', 'additionalProperties': {'type': 'object',
                           'properties': dict.fromkeys(('kind', 'signal', 'unit'), {'type': 'string', 'minLength': 1})}},
    'StageMaestroCapture': {'type': 'object', 'additionalProperties': False,
                            'properties': {'points': {'type': 'array', 'minItems': 1, 'maxItems': 20,
                                                      'items': {'type': 'object'}},
                                           'measurements': {'$ref': '#/$defs/StageMeasurements', 'maxProperties': 32},
                                           'site_models': {'$ref': '#/$defs/ArtifactRef'}}},
    'StageTestPlan': {'type': 'object', 'properties': {
        'tb_plan': {'$ref': '#/$defs/TestbenchPlan'},
        'expected_points': {'type': 'array', 'items': {'type': 'object', 'minProperties': 1}},
        'maestro_capture': {'$ref': '#/$defs/StageMaestroCapture'},
        'specs': {'type': 'array', 'items': {'type': 'object'}},
        'site_models': {'$ref': '#/$defs/ArtifactRef'}, 'measurements': {'$ref': '#/$defs/StageMeasurements'},
    }},
    'IncrementalStageTestPlan': {'$ref': '#/$defs/StageTestPlan',
                                 'properties': {'measurements': {'maxProperties': 32}}},
    'StagePolicy': {'type': 'object', 'properties': {
        'pdk': {'$ref': '#/$defs/Pdk'}, 'stack': {'$ref': '#/$defs/Name'},
        'config_sha256': {'$ref': '#/$defs/Sha'},
        'block_mode': {'type': 'boolean'}, 'compare': {'type': 'boolean'},
        'turbo': {'type': 'integer', 'minimum': 1}, 'mode': {'enum': ['rc', 'rcc']},
        'rc_corner': {'$ref': '#/$defs/Name'}, 'arguments': {'type': 'object'},
        'extract_type': {'enum': ['rc', 'rcc', 'c']}, 'deck_path': {'type': 'string', 'minLength': 1},
    }},
    'ComposeInputs': {'type': 'object',
                      'propertyNames': {'anyOf': [{'$ref': '#/$defs/ArtifactRole'}, {'const': 'post_sim_policy'}]},
                      'properties': {role: {'anyOf': [{'$ref': '#/$defs/A'}, {'$ref': '#/$defs/InlineIntent'}]}
                                     for role in ('schematic_intent', 'layout_intent', 'test_plan',
                                                  'drc_policy', 'lvs_policy', 'pex_policy',
                                                  'post_policy', 'post_sim_policy')},
                      'additionalProperties': {'$ref': '#/$defs/A'}},
    'LayoutCompletionTarget': {'enum': list(get_args(LayoutCompletionTarget)), 'default': DEFAULT_LAYOUT_COMPLETION},
    'StageSpec': {'type': 'object',
     'additionalProperties': False,
     'required': ['id', 'label', 'required_roles', 'emitted_roles', 'actions'],
     'properties': {'id': {'$ref': '#/$defs/StageId'},
                    'label': {'enum': ['Schematic',
                                       'Pre-Sim',
                                       'Layout',
                                       'DRC',
                                       'LVS',
                                       'PEX',
                                       'Post-Sim']},
                    'required_roles': {'type': 'array',
                                       'uniqueItems': True,
                                       'minItems': 1,
                                       'items': {'$ref': '#/$defs/ArtifactRole'}},
                    'emitted_roles': {'type': 'array',
                                      'uniqueItems': True,
                                      'minItems': 1,
                                      'items': {'$ref': '#/$defs/ArtifactRole'}},
                    'optional_inputs': {'type': 'array', 'uniqueItems': True, 'items': {'$ref': '#/$defs/ArtifactRole'}},
                    'completion_target': {'const': DEFAULT_LAYOUT_COMPLETION},
                    'actions': {'type': 'array',
                                'uniqueItems': True,
                                'minItems': 1,
                                'items': {'type': 'string', 'pattern': '^[a-z_]+(:[a-z_]+)?$'}}}},
    'ExportStageArgs': {'type': 'object',
     'additionalProperties': False,
     'required': ['target', 'want'],
     'properties': {'target': {'$ref': '#/$defs/DesignRev'},
                    'want': {'type': 'array',
                             'minItems': 1,
                             'uniqueItems': True,
                             'items': {'enum': ['schematic_rev',
                                                'pin_contract',
                                                'cdl',
                                                'layout_rev',
                                                'gds']}}}},
    'WorkspacePublishOption': {'type': 'boolean', 'description': 'Set false to disable primary workspace publishing for this run.'},
    'StageBounds': {'type': 'object',
     'properties': {'start_stage': {'$ref': '#/$defs/StageId'},
                    'stop_stage': {'$ref': '#/$defs/StageId'}},
     'additionalProperties': False},
    'ComposeArgs': {'type': 'object',
     'additionalProperties': False,
     'required': ['op',
                  'schema_version',
                  'session_id',
                  'scope_id'],
     'anyOf': [{'required': ['stages']}, {'required': ['start_stage']}, {'required': ['stop_stage']}],
     'dependentRequired': {'lib': ['cell'], 'cell': ['lib']},
     'properties': {'op': {'const': 'compose'},
                    'schema_version': {'const': 1},
                    'session_id': {'$ref': '#/$defs/Id'},
                    'scope_id': {'$ref': '#/$defs/Id'},
                    'start_stage': {'$ref': '#/$defs/StageId'},
                    'stop_stage': {'$ref': '#/$defs/StageId'},
                    'lib': {'$ref': '#/$defs/Name'},
                    'cell': {'$ref': '#/$defs/Name'},
                    'sch_view': {'$ref': '#/$defs/Name', 'default': 'schematic'},
                    'layout_view': {'$ref': '#/$defs/Name', 'default': 'layout'},
                    'tb_cell': {'$ref': '#/$defs/Name'},
                    'workspace': {'type': 'string', 'minLength': 1, 'maxLength': 1024},
                    'profile': {'$ref': '#/$defs/Name'},
                    'auto_probe_existing_oa': {'type': 'boolean', 'default': True},
                    'spec_optional': {'type': 'boolean', 'default': True},
                    'interaction': {'enum': ['interactive', 'autopilot']},
                    'pdk': {'$ref': '#/$defs/Pdk'},
                    'stages': {'type': 'array',
                               'minItems': 1,
                               'maxItems': 7,
                               'uniqueItems': True,
                               'items': {'$ref': '#/$defs/StageId'}},
                    'external': {'$ref': '#/$defs/ComposeInputs'},
                    'options': {'type': 'object',
                                'propertyNames': {'$ref': '#/$defs/StageId'},
                                'properties': {'layout': {'type': 'object', 'properties': {
                                    'completion_target': {'description': 'placement or routed (default)'}}}},
                                'additionalProperties': {'type': 'object'}},
                    'corner_policy': {'enum': ['tt_only', 'prompt_before_signoff']},
                    'signoff': {'type': 'boolean'},
                    'publish_to_workspace': {'$ref': '#/$defs/WorkspacePublishOption'},
                    'max_layout_fix_iterations': {'type': 'integer', 'minimum': 0, 'maximum': 3},
                    'max_stage_dispatches': _RUN_LIMITS['max_stage_dispatches'],
                    'run_budget': {'type': 'object', 'additionalProperties': False, 'minProperties': 1,
                                   'properties': _RUN_LIMITS}}},
    'StatusArgs': {'type': 'object',
     'additionalProperties': False,
     'required': ['op', 'schema_version', 'session_id'],
     'properties': {'op': {'const': 'status'},
                    'schema_version': {'const': 1},
                    'session_id': {'$ref': '#/$defs/Id'}}},
    'CursorArgs': {'type': 'object',
     'additionalProperties': False,
     'required': ['op', 'schema_version', 'session_id', 'expected_version'],
     'properties': {'op': {'enum': ['prepare', 'advance', 'reconcile', 'retry', 'cancel']},
                    'schema_version': {'const': 1},
                    'session_id': {'$ref': '#/$defs/Id'},
                    'expected_version': {'type': 'integer', 'minimum': 0},
                    'start_stage': {'$ref': '#/$defs/StageId'},
                    'stop_stage': {'$ref': '#/$defs/StageId'},
                    'publish_to_workspace': {'$ref': '#/$defs/WorkspacePublishOption'},
                    'stage_options': {'type': 'object',
                                      'properties': {'publish_to_workspace': {'$ref': '#/$defs/WorkspacePublishOption'}},
                                      'description': 'Current draft only. Successive prepare calls merge objects and replace arrays. Use {} to reset the draft to its compose defaults. Empty arguments or run_arguments reset those fields. Submit Pre-Sim tb_plan and test_plan together or in separate calls. Advance with options from entry_pending or blocked prepares the attempt. Use the latest card and advance without options after approval.'}},
                   'if': {'required': ['stage_options']},
                   'then': {'properties': {'op': {'enum': ['prepare', 'advance']}}}},
    'BundleArgs': {'type': 'object',
     'additionalProperties': False,
     'required': ['op', 'schema_version', 'session_id'],
     'properties': {'op': {'const': 'bundle'},
                    'schema_version': {'const': 1},
                    'session_id': {'$ref': '#/$defs/Id'},
                    'publish_to_workspace': {'$ref': '#/$defs/WorkspacePublishOption'},
                    'expected_version': {'type': 'integer', 'minimum': 0}}},
    'WorkflowStageArgs': {'oneOf': [{'$ref': '#/$defs/ComposeArgs'},
               {'$ref': '#/$defs/StatusArgs'},
               {'$ref': '#/$defs/CursorArgs'},
               {'$ref': '#/$defs/BundleArgs'}]},
    'Choice': {'type': 'object',
     'additionalProperties': False,
     'required': ['id', 'label', 'description'],
     'properties': {'id': {'enum': ['proceed',
                                    'revise_inputs',
                                    'stop_keep_evidence',
                                    'continue_reserved',
                                    'revise_specs',
                                    'accept_best_so_far',
                                    'retry_layout_bounded',
                                    'reopen_schematic_sizing',
                                    'tt_only',
                                    'pvt_3corner',
                                    'custom',
                                    'extend_budget',
                                    'stop_and_bundle']},
                    'label': {'type': 'string', 'minLength': 1, 'maxLength': 90},
                    'description': {'type': 'string', 'minLength': 1, 'maxLength': 200}}},
    'StepCardDetails': {'type': 'object',
     'additionalProperties': False,
     'required': ['effective_profile_sha256',
                  'input_roles',
                  'operations',
                  'write_targets',
                  'gate1_checks',
                  'gate2_checks',
                  'budget_s',
                  'on_failure'],
     'properties': {'effective_profile_sha256': {'$ref': '#/$defs/S'},
                    'input_roles': {'$ref': '#/$defs/RoleMap'},
                    'operations': {'type': 'array',
                                   'minItems': 1,
                                   'items': {'type': 'string', 'minLength': 1}},
                    'write_targets': {'type': 'array', 'items': {'$ref': '#/$defs/DesignRev'}},
                    'gate1_checks': {'type': 'array', 'minItems': 1, 'items': {'$ref': '#/$defs/Id'}},
                    'gate2_checks': {'type': 'array', 'minItems': 1, 'items': {'$ref': '#/$defs/Id'}},
                    'budget_s': {'type': 'integer', 'minimum': 1},
                    'on_failure': {'enum': ['pause', 'bounded_repair']}}},
    'DecisionCard': {'type': 'object',
     'additionalProperties': False,
     'required': ['card_id',
                  'kind',
                  'question_id',
                  'run_id',
                  'session_id',
                  'stage',
                  'attempt',
                  'cursor_version',
                  'input_sha256',
                  'card_sha256',
                  'question',
                  'header',
                  'choices',
                  'details'],
     'properties': {'card_id': {'$ref': '#/$defs/Id'},
                    'kind': {'enum': list(get_args(CardKind))},
                    'question_id': {'$ref': '#/$defs/Id'},
                    'run_id': {'$ref': '#/$defs/Id'},
                    'session_id': {'$ref': '#/$defs/Id'},
                    'stage': {'$ref': '#/$defs/StageId'},
                    'attempt': {'type': 'integer', 'minimum': 1},
                    'cursor_version': {'type': 'integer', 'minimum': 0},
                    'input_sha256': {'$ref': '#/$defs/S'},
                    'card_sha256': {'$ref': '#/$defs/S'},
                    'question': {'type': 'string', 'minLength': 1, 'maxLength': 450},
                    'header': {'type': 'string', 'minLength': 1, 'maxLength': 24},
                    'choices': {'type': 'array',
                                'minItems': 2,
                                'maxItems': 3,
                                'items': {'$ref': '#/$defs/Choice'}},
                    'details': {'$ref': '#/$defs/A'}}},
    'QuestionBinding': {'type': 'object',
     'additionalProperties': False,
     'required': ['run_id',
                  'session_id',
                  'card_id',
                  'card_sha256',
                  'cursor_version',
                  'question_id',
                  'call_id'],
     'properties': {'run_id': {'$ref': '#/$defs/Id'},
                    'session_id': {'$ref': '#/$defs/Id'},
                    'card_id': {'$ref': '#/$defs/Id'},
                    'card_sha256': {'$ref': '#/$defs/S'},
                    'cursor_version': {'type': 'integer', 'minimum': 0},
                    'question_id': {'$ref': '#/$defs/Id'},
                    'call_id': {'type': 'string', 'minLength': 1, 'maxLength': 200}}},
    'QuestionAnswer': {'type': 'object',
     'additionalProperties': False,
     'required': ['binding', 'selected', 'custom'],
     'properties': {'binding': {'$ref': '#/$defs/QuestionBinding'},
                    'selected': {'type': 'array',
                                 'maxItems': 1,
                                 'items': {'type': 'string', 'minLength': 1, 'maxLength': 90}},
                    'custom': {'type': ['string', 'null'], 'maxLength': 2000}}},
    'NativeStageReceipt': {'type': 'object',
     'additionalProperties': False,
     'required': ['stage', 'input_sha256', 'execution_phase', 'job_ids', 'evidence', 'outputs'],
     'properties': {'stage': {'$ref': '#/$defs/StageId'},
                    'input_sha256': {'$ref': '#/$defs/S'},
                    'execution_phase': {'enum': ['running',
                                                 'completed',
                                                 'failed',
                                                 'cancelled',
                                                 'unknown']},
                    'job_ids': {'type': 'array', 'minItems': 1, 'items': {'$ref': '#/$defs/Id'}},
                    'evidence': {'type': 'array', 'items': {'$ref': '#/$defs/A'}},
                    'outputs': {'$ref': '#/$defs/RoleMap'}}},
    'StagePublication': {'type': 'object',
     'additionalProperties': False,
     'required': ['schema_version',
                  'run_id',
                  'stage',
                  'attempt',
                  'plan_sha256',
                  'input_sha256',
                  'producer',
                  'gate1',
                  'gate2',
                  'outputs'],
     'properties': {'schema_version': {'const': 1},
                    'run_id': {'$ref': '#/$defs/Id'},
                    'stage': {'$ref': '#/$defs/StageId'},
                    'attempt': {'type': 'integer', 'minimum': 1},
                    'plan_sha256': {'$ref': '#/$defs/S'},
                    'input_sha256': {'$ref': '#/$defs/S'},
                    'producer': {'$ref': '#/$defs/NativeStageReceipt'},
                    'gate1': {'$ref': '#/$defs/G'},
                    'gate2': {'$ref': '#/$defs/G'},
                    'outputs': {'$ref': '#/$defs/RoleMap'}}},
    'StageControl': {'type': 'object',
     'additionalProperties': False,
     'required': ['schema_version',
                  'run_id',
                  'session_id',
                  'plan_sha256',
                  'cursor_version',
                  'stage',
                  'attempt',
                  'status',
                  'stage_execution_status',
                  'card',
                  'reasons',
                  'active_job_id',
                  'publication'],
     'properties': {'schema_version': {'const': 1},
                    'run_id': {'$ref': '#/$defs/Id'},
                    'session_id': {'$ref': '#/$defs/Id'},
                    'plan_sha256': {'$ref': '#/$defs/S'},
                    'cursor_version': {'type': 'integer', 'minimum': 0},
                    'stage': {'anyOf': [{'$ref': '#/$defs/StageId'}, {'type': 'null'}]},
                    'attempt': {'type': 'integer', 'minimum': 1},
                    'status': {'enum': ['entry_pending',
                                        'blocked',
                                        'awaiting_card',
                                        'ready',
                                        'running',
                                        'awaiting_tradeoff',
                                        'reconcile_required',
                                        'stage_failed',
                                        'completed',
                                        'plan_completed',
                                        'cancelled',
                                        'stopped']},
                    'stage_execution_status': {'enum': ['not_run',
                                                        'running',
                                                        'unknown',
                                                        'succeeded',
                                                        'failed',
                                                        'cancelled']},
                    'card': {'anyOf': [{'$ref': '#/$defs/DecisionCard'}, {'type': 'null'}]},
                    'reasons': {'type': 'array', 'maxItems': 12, 'items': {'$ref': '#/$defs/Id'}},
                    'active_job_id': {'anyOf': [{'$ref': '#/$defs/Id'}, {'type': 'null'}]},
                    'publication': {'anyOf': [{'$ref': '#/$defs/A'}, {'type': 'null'}]},
                    'interaction': {'enum': ['interactive', 'autopilot']},
                    'published_outputs': {'$ref': '#/$defs/RoleMap'},
                    'scope': {'enum': ['full_flow', 'selected_stages']},
                    **{key: {'type': 'array', 'uniqueItems': True, 'items': {'$ref': '#/$defs/StageId'}}
                       for key in ('requested_stages', 'completed_stages', 'missing_stages')},
                    'recovery': {'type': 'object'},
                    'reason_detail': {'type': 'string', 'maxLength': 400},
                    'corners': {'type': 'array', 'minItems': 1, 'uniqueItems': True,
                                'items': {'$ref': '#/$defs/Name'}},
                    'run_budget': {'type': 'object'},
                    'best_so_far': {'type': 'object'},
                    'post_sim_feedback': {'type': 'object'},
                    'signoff_bundle': {'type': 'object'},
                    'workspace_publish': {'type': 'object'},
                    'layout_acceptance': {'type': 'object'},
                    'original_sch_sha256': {'$ref': '#/$defs/S'},
                    'after_sch_sha256': {'$ref': '#/$defs/S'}}},
}


def schema_for(name):
    return {"$schema": DRAFT, "$defs": DEFINITIONS, "$ref": f"#/$defs/{name}"}


def validate_contract(name, value):
    Draft202012Validator(schema_for(name)).validate(value)


def schema_issues(validator, value, prefix=""):
    """Return path-specific diagnostics, including each missing sibling field."""
    issues = []

    def collect(error):
        path = prefix + "".join(f"[{part}]" if isinstance(part, int) else f".{part}"
                                for part in error.absolute_path)
        path = path.lstrip(".")
        if error.validator == "required":
            issues.extend({"path": f"{path}.{key}".lstrip("."), "message": "required"}
                          for key in error.validator_value if key not in error.instance)
        elif error.validator == "additionalProperties" and error.validator_value is False:
            issues.extend({"path": f"{path}.{key}".lstrip("."), "message": "unsupported field"}
                          for key in sorted(error.instance.keys() - error.schema.get("properties", {}).keys()))
        elif error.context and isinstance(error.instance, dict) and "value" in error.instance:
            for nested in error.context:
                if nested.schema.get("required") == ["value"]:
                    collect(nested)
        else:
            message = error.message if len(error.message) <= 220 else f"invalid {error.validator}"
            issues.append({"path": path or "$", "message": message})

    for error in validator.iter_errors(value):
        collect(error)
    return list({(issue["path"], issue["message"]): issue for issue in issues}.values())


def compose_example(required_stage="schematic"):
    """A small compose payload. Device topology is supplied at schematic entry."""
    return {
        "op": "compose", "schema_version": 1, "session_id": "eda-session", "scope_id": "inverter",
        "stages": ["schematic", "layout"] if required_stage == "layout" else ["schematic"],
        "pdk": "foundry_example",
        "external": {
            "schematic_intent": {"value": {
                "lib": "EDA_AGENT_SANDBOX", "cell": "inverter",
                "pins": [{"name": name, "direction": direction} for name, direction in
                         (("VIN", "input"), ("VOUT", "output"), ("VDD", "inputOutput"), ("VSS", "inputOutput"))],
            }},
        },
    }


def workflow_stage_schema():
    # MCP adds _execution to the root and validates before removing it. The
    # branches enforce op-specific fields while sharing that root envelope.
    commands = [DEFINITIONS[name] for name in ("ComposeArgs", "StatusArgs", "CursorArgs", "BundleArgs")]
    properties = {key: value for command in commands for key, value in command["properties"].items()}
    properties["op"] = {"enum": ["compose", "status", *DEFINITIONS["CursorArgs"]["properties"]["op"]["enum"], "bundle"]}
    return {
        "$schema": DRAFT, "$defs": DEFINITIONS, "type": "object",
        "properties": properties, "additionalProperties": False,
        "examples": [compose_example("layout")],
        "oneOf": [
            {"required": command["required"],
             **{key: command[key] for key in ("if", "then", "dependentRequired") if key in command},
             "properties": {"op": command["properties"]["op"],
                            **dict.fromkeys((key for key in properties if key not in command["properties"]), False)}}
            for command in commands
        ],
    }
