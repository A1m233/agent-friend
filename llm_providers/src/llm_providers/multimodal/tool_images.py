"""One route-level gate shared by tool execution and native image projection."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock

from ..catalog import ModelRouteCapabilities, model_capabilities
from ..errors import LLMImageHistoryLimitError, LLMImageInputUnsupportedError
from ..image_input import ImageHistoryLimits as ImageHistoryLimits
from ..protocol import LanguageModel
from ..spec import ProviderSpec


@dataclass
class ToolImageSupport:
    """Optional image transport state, shared by a bound model and its guards.

    Wrappers may forward this object without exposing an unguarded model call.
    Rejections belong to this binding, not to the wrapper or a global model ID.
    """

    rejected: bool = False
    limits: ImageHistoryLimits = field(default_factory=ImageHistoryLimits)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def tighten(self, cap: ImageHistoryLimits) -> bool:
        def lower(old: int | None, new: int | None) -> int | None:
            if new is None or new <= 0:
                return old
            return min(old, new) if old is not None else new

        with self._lock:
            merged = ImageHistoryLimits(
                max_count=lower(self.limits.max_count, cap.max_count),
                max_bytes=lower(self.limits.max_bytes, cap.max_bytes),
            )
            if merged == self.limits:
                return False
            self.limits = merged
            return True


def image_history_limits(client: LanguageModel) -> ImageHistoryLimits:
    support = getattr(client, "tool_image_support", None)
    return support.limits if isinstance(support, ToolImageSupport) else ImageHistoryLimits()


def tool_image_spec(client: LanguageModel) -> ProviderSpec | None:
    """Read the explicit optional contract; a spec alone does not opt a model in."""
    support = getattr(client, "tool_image_support", None)
    spec = getattr(client, "spec", None)
    if not isinstance(support, ToolImageSupport) or support.rejected:
        return None
    return spec if isinstance(spec, ProviderSpec) else None


def tool_image_capabilities(spec: ProviderSpec) -> ModelRouteCapabilities:
    return spec.attachment_capabilities or model_capabilities(spec.product_model_id or spec.model)


def supports_tool_images(client: LanguageModel) -> bool:
    spec = tool_image_spec(client)
    if spec is None:
        return False
    route = spec.responses
    capabilities = tool_image_capabilities(spec)
    return (
        capabilities.multimodal_tool_results
        and "image" in capabilities.input_modalities
        and (route is None or route.parameter_profile in {"openai", "deepseek"})
    )


def record_image_rejection(client: LanguageModel, error: Exception) -> bool:
    """Return whether reprojection can help. Limit errors never disable vision."""
    if not supports_tool_images(client):
        return False
    support = getattr(client, "tool_image_support", None)
    if not isinstance(support, ToolImageSupport):
        return False
    if isinstance(error, LLMImageHistoryLimitError):
        return support.tighten(error.limits)
    if not isinstance(error, LLMImageInputUnsupportedError):
        return False
    support.rejected = True
    return True
