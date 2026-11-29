"""Host sampling control crosses real provider wrappers without a network request."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from llm_providers.cancellable_stream import open_cancellable_stream
from llm_providers.spec import ResponsesRoute

from llm_providers import (
    LLMClient,
    LLMTextDelta,
    ModelCallControl,
    ModelRequest,
    ModelSamplingInterrupted,
    ProviderSpec,
)


@pytest.mark.parametrize("route", ["chat", "kimi", "responses"])
def test_host_interruption_is_not_mapped_or_retried(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    route: str,
) -> None:
    caplog.set_level("INFO")
    interrupted = ModelSamplingInterrupted("new user input")
    attempts = 0
    spec = ProviderSpec(model="openai/gpt-4o", api_key="fixture", context_window=128000)
    if route == "responses":
        spec = ProviderSpec(
            model="openai/gpt-4o",
            api_key="fixture",
            context_window=128000,
            responses=ResponsesRoute(model="gpt-4o", api_base="https://fixture.invalid/v1"),
        )

    def open_interrupted(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise interrupted

    monkeypatch.setattr(
        "llm_providers.client.uses_kimi_stream_transport", lambda _: route == "kimi"
    )
    monkeypatch.setattr("llm_providers.client.open_cancellable_litellm_stream", open_interrupted)
    monkeypatch.setattr("llm_providers.client.open_cancellable_kimi_stream", open_interrupted)
    monkeypatch.setattr("llm_providers.responses.stream.open_responses_stream", open_interrupted)
    request = ModelRequest(
        messages=[{"role": "user", "content": "fixture"}],
        # A signal may have already been consumed. Exception identity still wins
        # even if a second control check is now a no-op.
        control=ModelCallControl(cancel_check=lambda: None),
    )
    with pytest.raises(ModelSamplingInterrupted) as caught:
        list(LLMClient(spec).stream(request))
    assert caught.value is interrupted
    assert attempts == 1
    observations = [
        json.loads(record.message.removeprefix("model_call_observation "))
        for record in caplog.records
        if record.message.startswith("model_call_observation ")
    ]
    assert len(observations) == 1
    assert observations[0]["stop_reason"] == "interrupted"
    assert observations[0]["retry_plans"] == 0


def test_interruption_after_visible_text_preserves_output_and_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = LLMClient(ProviderSpec(model="openai/gpt-4o", api_key="fixture"))
    attempts = 0

    def sample(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal attempts
        attempts += 1
        yield LLMTextDelta(text="already visible")
        raise ModelSamplingInterrupted

    monkeypatch.setattr(client, "_stream_once", sample)
    stream = client.stream(ModelRequest(messages=[{"role": "user", "content": "fixture"}]))
    assert next(stream) == LLMTextDelta(text="already visible")
    with pytest.raises(ModelSamplingInterrupted):
        next(stream)
    assert attempts == 1


@pytest.mark.parametrize("waiting_headers", [False, True])
def test_interruption_closes_owned_transport_even_without_a_new_token(
    waiting_headers: bool,
) -> None:
    closed = threading.Event()
    entered = threading.Event()
    interrupt = threading.Event()

    class Source:
        request_id: str | None = None

        async def open(self) -> AsyncIterator[object]:
            entered.set()
            if waiting_headers:
                await asyncio.Event().wait()

            async def chunks() -> AsyncIterator[object]:
                yield object()
                await asyncio.Event().wait()

            return chunks()

        async def close(self) -> None:
            closed.set()

    def check() -> None:
        if interrupt.is_set():
            raise ModelSamplingInterrupted

    result: list[BaseException] = []

    def consume() -> None:
        try:
            with_stream = open_cancellable_stream(Source(), check)
            try:
                list(with_stream)
            finally:
                with_stream.close()
        except BaseException as exc:
            result.append(exc)

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    assert entered.wait(2)
    interrupt.set()
    worker.join(2)
    assert not worker.is_alive()
    assert closed.is_set()
    assert len(result) == 1 and isinstance(result[0], ModelSamplingInterrupted)
