"""Project-owned language-model call contract.

Agent orchestration depends on these types instead of a concrete provider SDK or
transport implementation.  The contract intentionally mirrors the synchronous
runtime used by agent-friend today; transport adapters may bridge to async APIs
internally without leaking that concurrency detail upward.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from .request_witness import ProviderRequestWitness
from .stream_events import (
    LLMResponseDiagnostics,
    LLMStreamEvent,
    LLMTransportDiagnostic,
    LLMUsage,
)
from .timeouts import ModelTimeoutPolicy

if TYPE_CHECKING:
    from .catalog import ModelRuntimeConfig
    from .responses.session import ResponsesRun

DEFAULT_MODEL_RETRIES = 6


@dataclass(frozen=True)
class ModelCallTraceContext:
    """Content-free runtime identity attached to one logical model call."""

    operation: str = "unspecified"
    surface: str | None = None
    run_id: str | None = field(default=None, repr=False, compare=False)
    session_id: str | None = field(default=None, repr=False, compare=False)
    call_kind: str | None = None
    call_index: int | None = None
    turn_index: int | None = None
    recovery_attempt: int | None = None
    comparison_scope: str = "unavailable"
    comparison_precision: str = "unavailable"
    comparison: Mapping[str, Any] | None = field(default=None, repr=False, compare=False)
    adapter_trace: Mapping[str, Any] | None = field(default=None, repr=False, compare=False)
    # A diagnostic baseline is independent of the attempt used for transport retries.
    comparison_witness: ProviderRequestWitness | None = field(
        default=None, repr=False, compare=False
    )


@dataclass(frozen=True)
class ModelCallControl:
    """Non-provider control signals for one model request."""

    cancel_check: Callable[[], None] | None = None
    timeout_policy: ModelTimeoutPolicy | None = None
    deadline_monotonic: float | None = None
    allow_retries: bool = True
    # Only consumers that can retract uncommitted text may enable this. Spoken
    # audio and integrations without reset support retain the conservative default.
    allow_output_retries: bool = False
    # The orchestrator can share a budget with semantic/context repair requests.
    retry_limit: int | None = None
    retry_attempt_offset: int = 0
    diagnostic_callback: Callable[[LLMTransportDiagnostic], None] | None = None
    previous_request_witness: ProviderRequestWitness | None = None
    continuation_disposition: str = "baseline"
    rebase_reason: str | None = None
    trace_context: ModelCallTraceContext | None = None
    transcript_item_domains: tuple[str, ...] | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    responses_run: ResponsesRun | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ModelRequest:
    """Normalized request accepted by every language-model implementation."""

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None = None
    settings: Mapping[str, Any] = field(default_factory=dict)
    cache_key: str | None = None
    control: ModelCallControl = field(default_factory=ModelCallControl)


@dataclass(frozen=True)
class ModelResponse:
    """Provider-neutral result for a non-streaming model request."""

    text: str
    usage: LLMUsage | None = None
    diagnostics: LLMResponseDiagnostics | None = None


AssistantPhaseCapability = Literal["native", "unverified", "unavailable"]


@dataclass(frozen=True)
class LanguageModelCapabilities:
    """Bound model semantics, independent of vendor, endpoint and SDK.

    Native indicates positive evidence for phases, without guaranteeing a label
    on every item. Unverified routes can carry phases but lack that assurance.
    Unavailable covers transports without phases and undeclared model contracts.
    """

    assistant_message_phase: AssistantPhaseCapability = "unavailable"
    # Whether normalized prompt usage measures the full client-owned request.
    # Opaque/server-owned continuation requires provider-specific accounting.
    input_usage_scope: Literal["request", "opaque"] = "opaque"
    # Rebuilding a checkpoint may replace complete, settled provider groups;
    # it never permits stripping required state from a retained/open group.
    context_checkpoint_mode: Literal["replace_complete_groups", "unavailable"] = "unavailable"
    # Positive, independently known output ceiling; None means unavailable.
    # It must not be inferred from an input window or an ordinary call budget.
    max_output_tokens: int | None = None


class LanguageModel(Protocol):
    """Small model port consumed by Agent, Context and Memory."""

    @property
    def context_window(self) -> int:
        """Maximum input context for the bound product model."""

    def generate(self, request: ModelRequest) -> ModelResponse:
        """Return one complete response."""

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        """Yield normalized events for one model response."""


LanguageModelFactory = Callable[["ModelRuntimeConfig"], LanguageModel]


def get_model_capabilities(model: LanguageModel) -> LanguageModelCapabilities:
    """Query optional model semantics without expanding the existing model port.

    Older implementations remain valid LanguageModels and conservatively expose
    unavailable semantics. A declared capability must use the project-owned type.
    """
    capabilities = getattr(model, "capabilities", None)
    if isinstance(capabilities, LanguageModelCapabilities):
        return capabilities
    return LanguageModelCapabilities()


__all__ = [
    "LanguageModel",
    "LanguageModelCapabilities",
    "LanguageModelFactory",
    "ModelCallControl",
    "ModelCallTraceContext",
    "ModelRequest",
    "ModelResponse",
    "get_model_capabilities",
]
