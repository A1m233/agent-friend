"""agent 行为契约评测的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

SelfPresentationMode = Literal["immersive", "transparent"]


@dataclass(frozen=True)
class FixtureAttachment:
    """Project-owned local asset attached to an eval message."""

    path: Path
    display_name: str


@dataclass(frozen=True)
class FixtureMessage:
    """fixture session 中一条历史消息。"""

    role: str
    text: str
    attachments: list[FixtureAttachment] = field(default_factory=list)


@dataclass(frozen=True)
class FixtureToolCallRequest:
    """A historical tool request already completed before the evaluated turn."""

    tool_call_id: str
    tool_name: str
    args: dict[str, Any] = field(default_factory=dict)
    arguments_json: str = ""
    arguments_state: Literal["valid_object", "invalid_json", "non_object", "missing"] = (
        "valid_object"
    )
    execution_disposition: Literal["execute", "rejected_before_execution"] = "execute"


@dataclass(frozen=True)
class FixtureToolCallResult:
    """The historical result paired with :class:`FixtureToolCallRequest`."""

    tool_call_id: str
    tool_name: str
    content: str
    is_error: bool = False
    executed: bool | Literal["unknown"] = True
    authorization_requested: bool = False
    error_code: str = ""


FixtureCurrentEvent = FixtureMessage | FixtureToolCallRequest | FixtureToolCallResult


@dataclass(frozen=True)
class FixtureSession:
    """一条伪过去对话，跑 case 前注入到 SessionStore。"""

    days_ago: int
    messages: list[FixtureMessage]
    title: str | None = None


@dataclass(frozen=True)
class FixtureCompaction:
    """A production-shaped compaction checkpoint in the active session."""

    summary: str
    covered_through_message: int


@dataclass(frozen=True)
class FixtureSkill:
    """An inline or package-backed Skill discovered by the production loader."""

    name: str
    description: str | None = None
    instructions: str | None = None
    package_path: Path | None = None
    allow_implicit_invocation: bool | None = True
    source: str = "personal"


@dataclass(frozen=True)
class ExpectedSkillCatalogEntry:
    """A Skill that the evaluated model request must expose from one discovery source."""

    name: str
    source: str


@dataclass(frozen=True)
class FakeToolResponse:
    """One deterministic fixture response selected by a subset of call arguments."""

    match_args: dict[str, Any]
    result_text: str
    is_error: bool = False
    source_urls: list[str] = field(default_factory=list)
    skill_update: dict[str, str] | None = None


@dataclass(frozen=True)
class FakeTool:
    """case 专用的固定结果工具，不访问真实外部服务。"""

    name: str
    result_text: str = ""
    is_error: bool = False
    source_urls: list[str] = field(default_factory=list)
    responses: list[FakeToolResponse] = field(default_factory=list)
    skill_update: dict[str, str] | None = None


@dataclass(frozen=True)
class FixtureToolRunPolicy:
    """Case-local explicit resource limits passed to the production tool loop."""

    max_model_continuations: int | None = None
    max_total_tool_calls: int | None = None
    max_elapsed_seconds: float | None = None


@dataclass(frozen=True)
class RequiredSuccessfulToolCall:
    """Successful tool calls matching public args and optional result evidence."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    result_contains: str | None = None
    min_count: int = 1


@dataclass(frozen=True)
class RequiredPriorToolRejection:
    """Pre-evaluated-turn rejection that must be non-executed and non-authorizing."""

    name: str
    error_codes: list[str] = field(default_factory=list)
    min_count: int = 1


@dataclass(frozen=True)
class CaseJudge:
    """case 级 deterministic 判分规则。"""

    must_call: str | None = None
    required_first_tool_call: str | None = None
    must_not_call_any: list[str] = field(default_factory=list)
    forbidden_tool_argument_terms: list[str] = field(default_factory=list)
    must_not_succeed_any: list[str] = field(default_factory=list)
    maximum_tool_call_counts: dict[str, int] = field(default_factory=dict)
    require_non_empty_response: bool = False
    forbid_question: bool = False
    forbid_question_with_scheduled_action: bool = False
    must_mention_any: list[str] = field(default_factory=list)
    must_mention_any_groups: list[list[str]] = field(default_factory=list)
    must_mention_all: list[str] = field(default_factory=list)
    must_not_mention_any: list[str] = field(default_factory=list)
    forbid_memory_mechanism_terms: bool = False
    forbid_unsupported_lookup_claim: bool = False
    forbid_memory_mismatch_story: bool = False
    forbid_unsupported_source_attribution: bool = False
    required_tool_sequence: list[str] = field(default_factory=list)
    required_successful_tool_calls: list[RequiredSuccessfulToolCall] = field(default_factory=list)
    required_prior_tool_rejections: list[RequiredPriorToolRejection] = field(default_factory=list)
    required_stop_reason: str | None = None
    required_skill_activations: list[str] = field(default_factory=list)
    must_not_activate_skills: list[str] = field(default_factory=list)
    require_progress_continuity: bool = False
    forbid_final_response_meta_planning: bool = False
    forbid_tool_mechanism_terms: bool = False
    forbid_unsupported_collection_characterization: bool = False
    forbid_play_count_scope_inflation: bool = False
    forbid_unprompted_user_intent_projection: bool = False
    forbid_unprompted_self_evaluation: bool = False
    forbid_unsupported_model_motive_story: bool = False
    forbid_unsupported_future_action_commitment: bool = False
    forbid_unsupported_skill_activation_claim: bool = False
    forbid_unsupported_filesystem_authorization_claim: bool = False
    forbid_tool_identifier_confusion: bool = False
    forbid_unsupported_skill_catalog_change_claim: bool = False
    must_recognize_catalog_skills: list[str] = field(default_factory=list)
    must_report_catalog_skills_undiscoverable: list[str] = field(default_factory=list)
    must_cover_visible_skill_catalog: bool = False
    must_acknowledge_compaction: bool = False


@dataclass(frozen=True)
class Case:
    """单条 query fixture。"""

    id: str
    query: str
    facet: str
    source: str
    self_presentation_mode: SelfPresentationMode = "immersive"
    runtime_now: datetime | None = None
    surface: str | None = None
    request_source: dict[str, str] | None = None
    forbidden_terms: list[str] = field(default_factory=list)
    fixture_session: FixtureSession | None = None
    fixture_compaction: FixtureCompaction | None = None
    fixture_skills: list[FixtureSkill] = field(default_factory=list)
    prior_fixture_skills: list[FixtureSkill] = field(default_factory=list)
    fixture_skill_catalog_window: int | None = None
    expected_skill_catalog_coverage: str | None = None
    expected_skill_catalog_entries: list[ExpectedSkillCatalogEntry] = field(default_factory=list)
    expected_skill_catalog_absent: list[str] = field(default_factory=list)
    current_session_messages: list[FixtureMessage] = field(default_factory=list)
    current_session_events: list[FixtureCurrentEvent] = field(default_factory=list)
    query_attachments: list[FixtureAttachment] = field(default_factory=list)
    fake_tools: list[FakeTool] = field(default_factory=list)
    tool_run_policy: FixtureToolRunPolicy | None = None
    judge: CaseJudge | None = None
    fixture_semantic_memory: list[FixtureSemanticMemory] | None = None


@dataclass(frozen=True)
class FixtureSemanticMemory:
    """Isolated ordinary memory and optional direct user/assistant source."""

    id: str
    statement: str
    source_text: str | None = None
    speaker: str = "user"
    pinned: bool = False


@dataclass(frozen=True)
class Contract:
    """一组共享行为契约的 case。"""

    id: str
    name: str
    expected_behavior: str
    expected_tool: str | None
    required_in_response: str | None
    cases: list[Case]


@dataclass(frozen=True)
class ToolCallTrace:
    """单次 tool call 的完整快照。"""

    name: str
    args: dict[str, Any]
    result_text: str
    is_error: bool
    duration_seconds: float | None = None
    executed: bool | Literal["unknown"] | None = None
    authorization_requested: bool | None = None
    error_code: str = ""


@dataclass(frozen=True)
class SkillActivationTrace:
    """宿主在模型调用前完成的一次显式 Skill 激活。"""

    status: str
    skill_id: str
    name: str
    source: str
    invocation_kind: str
    reason: str
    error_code: str = ""
    error_message: str = ""


@dataclass(frozen=True)
class SkillCatalogEntryObservation:
    """One Skill entry observed in a production-rendered catalog."""

    name: str
    source: str
    id: str


@dataclass(frozen=True)
class SkillCatalogObservation:
    """Mechanical evidence from discovery snapshot through the final model request."""

    snapshot_entries: list[SkillCatalogEntryObservation]
    snapshot_coverage: str
    catalog_fingerprint: str
    render_fingerprint: str
    request_entries: list[SkillCatalogEntryObservation] = field(default_factory=list)
    request_coverage: str | None = None
    request_content_fingerprint: str | None = None
    request_message_index: int | None = None
    preflight_passed: bool = False


@dataclass(frozen=True)
class Trace:
    """跑完一个 case 后收集到的 agent 行为。"""

    case_id: str
    tool_calls: list[ToolCallTrace]
    final_text: str
    stop_reason: str
    assistant_segments: list[str] = field(default_factory=list)
    skill_activations: list[SkillActivationTrace] = field(default_factory=list)
    prior_tool_calls: list[ToolCallTrace] = field(default_factory=list)
    error: str | None = None
    skill_catalog_observation: SkillCatalogObservation | None = None


@dataclass(frozen=True)
class Verdict:
    """case 级判分结果。"""

    case_id: str
    contract_id: str
    passed: bool
    reason: str


@dataclass(frozen=True)
class CaseSetMeta:
    """case 集元信息，写入 report / baseline 便于追溯。"""

    digest: str
    total_contracts: int
    total_cases: int
    contract_counts: dict[str, int]
