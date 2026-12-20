from __future__ import annotations

import base64
import hashlib
from io import BytesIO
from pathlib import Path

import pytest
from agent.attachments import AttachmentRef
from agent.context import SummarizingContextManager
from agent.context.budget import TOOL_IMAGE_TOKENS
from agent.context.usage_anchor import RequestMeasurement, UsageAnchor, estimate_rendered_tokens
from agent.image_reading import service
from agent.messages import Message
from llm_providers.catalog import KIMI_MULTIMODAL_CAPABILITIES
from llm_providers.spec import ResponsesRoute
from PIL import Image

from llm_providers import LLMClient, LLMUsage, MultimodalInputAdapter, ProviderSpec

from .test_context_summarizing import _make_conversation


def _image_bytes(size: tuple[int, int], fmt: str) -> bytes:
    stream = BytesIO()
    with Image.new("RGB", size) as image:
        image.save(stream, format=fmt)
    return stream.getvalue()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
@pytest.mark.parametrize("side,tokens", [(64, 1536), (1025, 2178)])
def test_image_budget_needs_both_dimensions_and_capability(
    fmt: str, side: int, tokens: int
) -> None:
    data = _image_bytes((side, side), fmt)
    encoded = base64.b64encode(data).decode("ascii")
    value = {"url": f"data:image/{fmt.lower()};base64,{encoded}"}
    messages = [{"role": "tool", "content": [{"type": "image_url", "image_url": value}]}]
    assert estimate_rendered_tokens(messages) == TOOL_IMAGE_TOKENS
    assert estimate_rendered_tokens(messages, measure_images=True) == tokens


@pytest.mark.parametrize(
    "url",
    ["https://invalid.example/remote", "data:image/png;base64,!", "data:image/png;base64,AAAA"],
)
def test_unmeasurable_image_preserves_tool_allowance(url: str) -> None:
    content = [{"type": "image_url", "image_url": {"url": url}}]
    messages = [{"role": "tool", "content": content}]
    assert estimate_rendered_tokens(messages, measure_images=True) == TOOL_IMAGE_TOKENS


@pytest.mark.parametrize("native", [True, False])
def test_image_measurement_uses_only_new_blocks_and_keeps_wire_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    data = _image_bytes((1920, 1080), "PNG")
    sha = hashlib.sha256(data).hexdigest()
    ref = AttachmentRef(sha, "frame.png", "image", "image/png", len(data), sha)
    adapter = MultimodalInputAdapter(open_asset=lambda _: BytesIO(data))
    client = LLMClient(
        ProviderSpec(
            model="openai/kimi-k3",
            api_key="fixture",
            context_window=800000,
            attachment_capabilities=KIMI_MULTIMODAL_CAPABILITIES,
            responses=ResponsesRoute(model="fixture", api_base="https://unused.invalid")
            if native
            else None,
        )
    )
    conv, _, _ = _make_conversation(
        tmp_path, fake_llm=client, context_manager=SummarizingContextManager()
    )
    conv._message_budget_renderer = adapter.render_budget_message
    usage = conv.execution().usage
    previous = Message(role="tool", content="old", meta={"tool_call_id": "1"}, images=(ref,))
    current = Message(role="tool", content="new", meta={"tool_call_id": "2"}, images=(ref, ref))
    wire = [adapter.render_message(m, client) for m in (previous, current)]
    measurement = RequestMeasurement.capture(
        usage.project_image_transport(wire[:1]),
        usage.usage_scope(None),
        compatibility_scope=usage.usage_scope(None, compatibility_only=True),
    )
    anchor = UsageAnchor.from_usage(
        measurement, LLMUsage(prompt_tokens=50000, input_token_accounting="inclusive_total")
    )
    assert anchor is not None
    conv.measurements.usage_anchor = UsageAnchor.restore(anchor.payload())
    reads = 0
    original = service.image_header_size

    def measured(prefix: bytes) -> tuple[int, int] | None:
        nonlocal reads
        reads += 1
        assert len(prefix) <= 49152
        return original(prefix)

    monkeypatch.setattr(service, "image_header_size", measured)
    assess = usage.candidate_context_assessor(None)
    assert assess([previous]).tokens == 50000
    assert reads == 0
    candidate = assess([previous, current])
    assert candidate.mode == "usage_anchor" and candidate.anchor_tokens == 50000
    assert 2 * 4080 <= candidate.delta_tokens < 2 * 4080 + 100
    assert assess([previous, current]) == candidate
    assert reads == 1
    assert usage.estimate_rendered_input(wire, None) == candidate
    assert wire == [adapter.render_message(m, client) for m in (previous, current)]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("native", [False, True])
def test_local_image_candidate_reuses_usage_and_counts_only_new_images(
    tmp_path: Path, restart: bool, native: bool
) -> None:
    data = b"local immutable image"
    sha = hashlib.sha256(data).hexdigest()
    ref = AttachmentRef(sha, "game.png", "image", "image/png", len(data), sha)
    adapter = MultimodalInputAdapter(open_asset=lambda _: BytesIO(data))
    llm = LLMClient(
        ProviderSpec(
            model="openai/kimi-k3",
            api_key="fixture",
            context_window=800000,
            attachment_capabilities=KIMI_MULTIMODAL_CAPABILITIES,
            responses=ResponsesRoute(model="fixture", api_base="https://unused.invalid")
            if native
            else None,
        )
    )
    conv, _, _ = _make_conversation(
        tmp_path, fake_llm=llm, context_manager=SummarizingContextManager()
    )
    conv._message_budget_renderer = adapter.render_budget_message
    conv._message_renderer = lambda *_: pytest.fail("candidate invoked general renderer")
    messages = [
        Message(role="tool", content="page", meta={"tool_call_id": str(i)}, images=(ref,) * 5)
        for i in range(2)
    ]
    usage = conv.execution().usage
    rendered = usage.project_image_transport([adapter.render_message(m, llm) for m in messages])
    anchor = UsageAnchor.from_usage(
        RequestMeasurement.capture(
            rendered,
            usage.usage_scope(None),
            compatibility_scope=usage.usage_scope(None, compatibility_only=True),
        ),
        LLMUsage(prompt_tokens=146393, input_token_accounting="inclusive_total"),
    )
    assert anchor is not None
    conv.measurements.usage_anchor = UsageAnchor.restore(anchor.payload()) if restart else anchor
    estimate = usage.estimate_context_input(messages, None)
    assert estimate.tokens == 146393
    assert estimate.retained_components == 0
    candidate = [
        *messages,
        Message(role="tool", content="new", meta={"tool_call_id": "new"}, images=(ref,)),
    ]
    grown = usage.estimate_context_input(candidate, None)
    assert 1536 <= grown.tokens - estimate.tokens < 17000
    if native:
        assert grown.tokens - estimate.tokens >= 16384
    assert (
        grown.tokens
        == usage.estimate_rendered_input(
            [adapter.render_message(m, llm) for m in candidate],
            None,
            calibration_key=usage.input_calibration_key(candidate),
        ).tokens
    )


def test_budget_adapter_matches_missing_asset_and_unsupported_route() -> None:
    sha = "a" * 64
    message = Message(
        role="tool",
        content="look",
        meta={"tool_call_id": "call"},
        images=(AttachmentRef(sha, "a.png", "image", "image/png", 4, sha),),
    )

    def missing(_: str) -> BytesIO:
        raise FileNotFoundError

    adapter = MultimodalInputAdapter(open_asset=missing)
    for rejected in (False, True):
        client = LLMClient(
            ProviderSpec(
                model="openai/kimi-k3",
                api_key="fixture",
                context_window=800000,
                attachment_capabilities=KIMI_MULTIMODAL_CAPABILITIES,
            )
        )
        client.tool_images_rejected = rejected
        assert adapter.render_budget_message(message, client) == adapter.render_message(
            message, client
        )
