"""agent-friend · LLM Provider 适配层。

详见 README.md 与 docs/requirements/001-foundation-chat-and-memory/design.md §4.1。
"""

import os
import sys
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

from .catalog import (
    CATALOG_REVISION,
    DEEPSEEK_API_BASE,
    DEEPSEEK_PROVIDER_ID,
    DEEPSEEK_VISION_LITELLM_MODEL,
    DEEPSEEK_VISION_MODEL_ID,
    KIMI_API_KEY,
    KIMI_PROVIDER_ID,
    OPENROUTER_API_KEY,
    OPENROUTER_PROVIDER_ID,
    ModelPurpose,
    ModelReasoningDefinition,
    ModelRouteCapabilities,
    ModelRuntimeConfig,
    ProviderDefinition,
    ProviderModel,
    ReasoningControl,
    ReasoningPresetDefinition,
    ReasoningReplayScope,
    all_model_ids,
    build_provider_spec,
    default_model_for_provider,
    default_model_runtime_config,
    infer_provider_id_from_model,
    minimum_model_runtime_config,
    model_belongs_to_provider,
    model_capabilities,
    model_processing_profile,
    model_reasoning,
    normalize_provider_id,
    provider_definition,
    public_model_catalog,
    public_provider_models,
    replace_spec_model,
    validate_model_runtime_config,
)
from .credential_validation import (
    CredentialValidationResult,
    classify_credential_validation_error,
    validate_provider_credential,
)
from .errors import (
    LLMAuthError,
    LLMBadRequestError,
    LLMContentPolicyError,
    LLMContextWindowError,
    LLMEmptyResponseError,
    LLMError,
    LLMModelMetadataError,
    LLMModelUnavailableError,
    LLMNetworkError,
    LLMOutputBudgetExhaustedError,
    LLMPaymentRequiredError,
    LLMPermissionError,
    LLMProviderError,
    LLMRateLimitError,
    LLMStreamInterruptedAfterOutputError,
    LLMStreamTimeoutError,
    LLMTransientProviderError,
    LLMUnsupportedParameterError,
    ModelSamplingInterrupted,
)
from .factory import create_language_model
from .final_result import final_response_text
from .multimodal import MultimodalInputAdapter
from .prompt_cache_lineage import OperationLineageBinding, OperationRequestLineageTracker
from .prompt_cache_observation import (
    PROMPT_CACHE_OBSERVATION_LOG_PREFIX,
    PROMPT_CACHE_OBSERVATION_SCHEMA,
    PROMPT_CACHE_OBSERVATION_SCHEMA_REVISION,
    PROMPT_CACHE_OPERATION_CONTRIBUTORS,
    build_prompt_cache_observation,
    classify_prompt_cache_result,
)
from .protocol import (
    LanguageModel,
    LanguageModelCapabilities,
    LanguageModelFactory,
    ModelCallControl,
    ModelCallTraceContext,
    ModelRequest,
    ModelResponse,
    get_model_capabilities,
)
from .reasoning import (
    ProviderReasoningState,
    ReasoningStateFormat,
    render_provider_reasoning_state,
)
from .request_witness import ProviderRequestRelation, ProviderRequestWitness
from .spec import ProviderConfig, ProviderSpec
from .stream_events import (
    LLMActivity,
    LLMAssistantItemDone,
    LLMAssistantItemStart,
    LLMResponseDiagnostics,
    LLMRetryScheduled,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTransportDiagnostic,
    LLMTurnDone,
    LLMUsage,
    ProviderAssistantItem,
    ProviderAssistantTurn,
    ProviderToolCall,
)
from .timeouts import ModelCallDeadlineExceeded, ModelTimeoutPolicy


def _needs_eager_client() -> bool:
    # Keep the original import failure for missing SDKs. In DEV mode LiteLLM
    # can also load .env before settings are read. Never move that side effect
    # onto a later worker or change the process's dotenv or metadata policy.
    sdk = find_spec("litellm")
    if sdk is None:
        raise ModuleNotFoundError("No module named 'litellm'", name="litellm")
    if find_spec("openai") is None:
        raise ModuleNotFoundError("No module named 'openai'", name="openai")
    if os.environ.get("LITELLM_MODE", "DEV") != "DEV":
        return False
    try:
        roots = [Path.cwd()]
        if not getattr(sys, "frozen", False):
            if not sdk.origin:
                return True
            roots.append(Path(sdk.origin).absolute().parent)
        paths = {path for root in roots for path in (root, *root.parents)}
        return any((path / ".env").exists() for path in paths)
    except OSError:
        return True


if TYPE_CHECKING or _needs_eager_client():
    from .client import LLMClient, ResolvedModelLimits
else:

    def __getattr__(name: str) -> object:
        if name in {"LLMClient", "ResolvedModelLimits"}:
            from .client import LLMClient, ResolvedModelLimits

            return LLMClient if name == "LLMClient" else ResolvedModelLimits
        raise AttributeError(name)

    def __dir__() -> list[str]:
        return sorted(set(globals()) | set(__all__))


__version__ = "0.1.0"

__all__ = [
    "CATALOG_REVISION",
    "DEEPSEEK_API_BASE",
    "DEEPSEEK_PROVIDER_ID",
    "DEEPSEEK_VISION_LITELLM_MODEL",
    "DEEPSEEK_VISION_MODEL_ID",
    "KIMI_API_KEY",
    "KIMI_PROVIDER_ID",
    "OPENROUTER_API_KEY",
    "OPENROUTER_PROVIDER_ID",
    "PROMPT_CACHE_OBSERVATION_LOG_PREFIX",
    "PROMPT_CACHE_OBSERVATION_SCHEMA",
    "PROMPT_CACHE_OBSERVATION_SCHEMA_REVISION",
    "PROMPT_CACHE_OPERATION_CONTRIBUTORS",
    "CredentialValidationResult",
    "LLMActivity",
    "LLMAssistantItemDone",
    "LLMAssistantItemStart",
    "LLMAuthError",
    "LLMBadRequestError",
    "LLMClient",
    "LLMContentPolicyError",
    "LLMContextWindowError",
    "LLMEmptyResponseError",
    "LLMError",
    "LLMModelMetadataError",
    "LLMModelUnavailableError",
    "LLMNetworkError",
    "LLMOutputBudgetExhaustedError",
    "LLMPaymentRequiredError",
    "LLMPermissionError",
    "LLMProviderError",
    "LLMRateLimitError",
    "LLMResponseDiagnostics",
    "LLMRetryScheduled",
    "LLMStreamEvent",
    "LLMStreamInterruptedAfterOutputError",
    "LLMStreamTimeoutError",
    "LLMTextDelta",
    "LLMToolCallDelta",
    "LLMTransientProviderError",
    "LLMTransportDiagnostic",
    "LLMTurnDone",
    "LLMUnsupportedParameterError",
    "LLMUsage",
    "LanguageModel",
    "LanguageModelCapabilities",
    "LanguageModelFactory",
    "ModelCallControl",
    "ModelCallDeadlineExceeded",
    "ModelCallTraceContext",
    "ModelPurpose",
    "ModelReasoningDefinition",
    "ModelRequest",
    "ModelResponse",
    "ModelRouteCapabilities",
    "ModelRuntimeConfig",
    "ModelSamplingInterrupted",
    "ModelTimeoutPolicy",
    "MultimodalInputAdapter",
    "OperationLineageBinding",
    "OperationRequestLineageTracker",
    "ProviderAssistantItem",
    "ProviderAssistantTurn",
    "ProviderConfig",
    "ProviderDefinition",
    "ProviderModel",
    "ProviderReasoningState",
    "ProviderRequestRelation",
    "ProviderRequestWitness",
    "ProviderSpec",
    "ProviderToolCall",
    "ReasoningControl",
    "ReasoningPresetDefinition",
    "ReasoningReplayScope",
    "ReasoningStateFormat",
    "ResolvedModelLimits",
    "all_model_ids",
    "build_prompt_cache_observation",
    "build_provider_spec",
    "classify_credential_validation_error",
    "classify_prompt_cache_result",
    "create_language_model",
    "default_model_for_provider",
    "default_model_runtime_config",
    "final_response_text",
    "get_model_capabilities",
    "infer_provider_id_from_model",
    "minimum_model_runtime_config",
    "model_belongs_to_provider",
    "model_capabilities",
    "model_processing_profile",
    "model_reasoning",
    "normalize_provider_id",
    "provider_definition",
    "public_model_catalog",
    "public_provider_models",
    "render_provider_reasoning_state",
    "replace_spec_model",
    "validate_model_runtime_config",
    "validate_provider_credential",
]
