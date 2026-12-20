"""Only aggregate image rejections may tighten one model binding's history."""

from types import SimpleNamespace
from typing import Any

import pytest
from llm_providers.catalog import DEEPSEEK_VISION_CAPABILITIES
from llm_providers.error_normalization import map_provider_error
from llm_providers.errors import LLMError, LLMImageHistoryLimitError
from llm_providers.multimodal.tool_images import (
    ImageHistoryLimits,
    image_history_limits,
    record_image_rejection,
    supports_tool_images,
)

from llm_providers import LLMClient, ProviderSpec


def _client() -> LLMClient:
    return LLMClient(
        ProviderSpec(
            model="openai/fixture",
            api_key="fixture",
            attachment_capabilities=DEEPSEEK_VISION_CAPABILITIES,
        )
    )


def _reject(
    message: str,
    *,
    status: int | None = 400,
    source: str = "http",
    code: str = "invalid_request_error",
) -> LLMError:
    class Rejection(Exception):
        def __init__(self) -> None:
            super().__init__("private fixture")
            self.status_code = status
            self.error_source = source
            self.body = {"error": {"code": code, "message": message}}

    return map_provider_error(Rejection())


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Maximum number of images per request is 32.", ImageHistoryLimits(32)),
        ("At most 32 images per request", ImageHistoryLimits(32)),
        (
            "This model supports a maximum of 32 images in a single request. "
            "You have provided 36 images.",
            ImageHistoryLimits(32),
        ),
        ("Too many images: The request may contain at most 9 images.", ImageHistoryLimits(9)),
        ("单次请求最多支持 12 张图片。", ImageHistoryLimits(12)),
        (
            "Total image size per request must not exceed 20 MiB",
            ImageHistoryLimits(max_bytes=20 * 1024 * 1024),
        ),
        (
            "The maximum total size of all images per request is 10 MB.",
            ImageHistoryLimits(max_bytes=10_000_000),
        ),
        ("每次请求中的图片总大小不能超过 2000000 字节", ImageHistoryLimits(max_bytes=2_000_000)),
    ],
)
def test_normalized_limits_are_content_free(message: str, expected: ImageHistoryLimits) -> None:
    error = _reject(message)
    assert isinstance(error, LLMImageHistoryLimitError)
    assert error.limits == expected
    assert error.error_evidence and error.error_evidence.category == "image_history_limit"
    for private in (message, "private fixture"):
        assert private not in repr(error) and private not in repr(error.error_evidence)


@pytest.mark.parametrize(
    "message",
    [
        "Too many images",
        "Too many images: 20 > 10",
        "Maximum of 32 images per message",
        "Maximum number of images per batch is 12",
        "Maximum of 32 images per request when at least one image is larger than 2000px",
        "At most 0 images per request",
        "At most 1.5 images per request",
        "At most 8 images per turn",
        "Maximum image size per request is 2 MiB",
        "Total request size must not exceed 20 MiB",
        "The size of each image in the request must not exceed 20 MB",
        "Total image size per request must not exceed 10",
        "每条消息最多支持 32 张图片",
        "单张图片大小不能超过 20 MiB",
    ],
)
def test_ambiguous_rejection_does_not_change_limits(message: str) -> None:
    client = _client()
    assert not record_image_rejection(client, _reject(message))
    assert image_history_limits(client) == ImageHistoryLimits()
    assert supports_tool_images(client)


def test_only_explicit_provider_rejections_are_learned() -> None:
    message = "At most 32 images per request"
    for status in (None, 401, 403, 404, 408, 429, 500):
        assert not isinstance(_reject(message, status=status), LLMImageHistoryLimitError)
    for source in ("protocol", "sdk_validation"):
        assert not isinstance(_reject(message, source=source), LLMImageHistoryLimitError)
    for source in ("stream_error", "failed_terminal"):
        error = _reject(message, source=source, status=None)
        assert isinstance(error, LLMImageHistoryLimitError)
    assert not isinstance(map_provider_error(ConnectionError(message)), LLMImageHistoryLimitError)
    assert not isinstance(_reject(message, code="invalid_api_key"), LLMImageHistoryLimitError)
    assert not isinstance(_reject(message, code="content_filter"), LLMImageHistoryLimitError)


def test_binding_limits_only_tighten_and_follow_the_guard() -> None:
    base, other = _client(), _client()
    guard: Any = SimpleNamespace(spec=base.spec, tool_image_support=base.tool_image_support)
    count = _reject("At most 32 images per request", status=422)
    size = _reject("Total image size per request must not exceed 20 MiB", status=413, code="")
    assert record_image_rejection(guard, count)
    assert image_history_limits(base) == ImageHistoryLimits(max_count=32)
    assert not record_image_rejection(base, count)
    assert not record_image_rejection(base, _reject("At most 40 images per request"))
    assert record_image_rejection(base, size)
    assert not record_image_rejection(guard, size)
    assert record_image_rejection(guard, _reject("At most 16 images per request"))
    assert image_history_limits(guard) == ImageHistoryLimits(16, 20 * 1024 * 1024)
    assert supports_tool_images(guard) and supports_tool_images(base)
    assert image_history_limits(other) == ImageHistoryLimits()
