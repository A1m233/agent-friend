"""One model attempt. Only the outer client can retry a sent request."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from typing import Any

from ..cancellable_stream import CancellableAsyncStream, StreamIdleTimeoutExceeded
from ..errors import (
    ErrorEvidence,
    LLMError,
    LLMNetworkError,
    LLMStreamInterruptedAfterOutputError,
    LLMTransientProviderError,
)
from ..spec import ProviderSpec
from ..timeouts import ModelTimeoutPolicy
from ..transport_health import TransportAttempt
from .continuation import PreparedFrame, prepare_frame
from .session import Continuation, ResponsesRun
from .socket_io import SocketChannel, SocketDisconnected, SocketHandshakeError

logger = logging.getLogger(__name__)


def _identity(spec: ProviderSpec) -> bytes:
    """Bind a live socket to the actual caller, including temporary overrides."""
    route = spec.responses
    assert route is not None
    values = (
        route.transport_key,
        spec.api_base or route.api_base,
        spec.provider_id,
        spec.product_model_id,
        route.model,
        spec.reasoning_preset,
        spec.api_key,
    )
    return hashlib.sha256(json.dumps(values).encode()).digest()


class ResponsesExchange:
    def __init__(self, run: ResponsesRun, spec: ProviderSpec) -> None:
        self.run = run
        self.spec = spec
        self.identity = _identity(spec)
        self.generation, self.previous = run.checkout()
        self.channel: SocketChannel | None = self.previous.channel if self.previous else None
        self.attempt: TransportAttempt | None = None
        self.frame: PreparedFrame | None = None
        self.mode = "http"
        self.reason: str | None = None
        self.sent_bytes: int | None = None
        self.external_action = False

    def guard(self, cancel_check: Callable[[], None] | None) -> Callable[[], None]:
        def check() -> None:
            if cancel_check is not None:
                cancel_check()
            self.run.check_current(self.generation)

        return check

    def _drop_socket(self) -> None:
        if self.channel is not None:
            self.channel.close()
        self.previous = None
        self.channel = None

    def close(self) -> None:
        self._drop_socket()
        if self.attempt is not None:
            self.attempt.cancel()
            self.attempt = None

    def _fallback(
        self, reason: str, *, unsupported: bool = False, retry_after: float | None = None
    ) -> None:
        assert self.attempt is not None
        self.reason = reason
        self.run.fallback(self.generation, self.identity, reason, self.attempt)
        self.attempt.failure(unsupported=unsupported, retry_after=retry_after)
        self.attempt = None  # Run owns confirmation until HTTP completes or the run ends.
        self._drop_socket()

    def open_websocket(
        self,
        request: dict[str, Any],
        cancel_check: Callable[[], None] | None,
        timeout_seconds: float,
        policy: ModelTimeoutPolicy,
    ) -> CancellableAsyncStream | None:
        """Return None only if the caller can still send the original HTTP request."""
        route = self.spec.responses
        assert route is not None
        if route.transport != "auto":
            self._drop_socket()
            return None

        self.mode = "http_fallback"
        self.reason = self.run.http_reason or self.run.next_http
        self.run.next_http = None
        if self.reason is not None:
            self._drop_socket()
            return None
        health = route.health or self.run.session.local_health
        self.attempt = health.acquire(route.transport_key or self.identity.hex())
        if self.attempt is None:
            self.reason = "remembered_or_checking"
            self._drop_socket()
            return None

        if self.previous is not None:
            if self.previous.identity != self.identity:
                self.reason = "binding_changed"
                self._drop_socket()
            elif not self.previous.channel.connected():
                self.reason = "connection_closed"
                self._drop_socket()

        # A peer can close an idle socket between connected() and the first write.
        # In that case only, replace it before sending anything.
        while True:
            previous = self.previous.checkpoint if self.previous is not None else None
            frame = prepare_frame(self.spec, request, previous)
            if not frame.incremental:
                self._drop_socket()
                self.channel = SocketChannel()
            assert self.channel is not None
            self.mode = "ws_incremental" if frame.incremental else "ws_full"
            self.reason = self.reason or frame.reason
            self.frame = frame
            if cancel_check:
                cancel_check()
            try:
                stream = self.channel.open(
                    self.spec,
                    frame.payload,
                    frame.witness,
                    cancel_check,
                    timeout_seconds,
                    policy,
                    frame.cache_key_in_frame,
                )
            except SocketHandshakeError as error:
                if error.stale and previous is not None:
                    self._drop_socket()
                    self.reason = "connection_closed"
                    continue
                if error.status_code in (401, 402, 403, 429):
                    raise
                self._fallback(
                    "upgrade_rejected" if error.status_code == 426 else "handshake_failed",
                    unsupported=error.status_code == 426,
                    retry_after=error.retry_after,
                )
                if error.status_code == 503 and error.retry_after:
                    # Let the shared retry budget honor the server's cooldown.
                    raise LLMTransientProviderError(
                        "Responses WebSocket temporarily unavailable",
                        status_code=503,
                        retry_after_seconds=error.retry_after,
                    ) from None
                self.mode = "http_fallback"
                return None
            self.sent_bytes = len(frame.payload)
            return stream

    def observe(self, event: dict[str, Any]) -> None:
        """Distinguish local tool proposals from effects the remote service may have started."""
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") not in (
            "message",
            "reasoning",
            "function_call",
            "custom_tool_call",
        ):
            self.external_action = True
        kind = event.get("type")
        if kind in {
            "response.image_generation_call.in_progress",
            "response.mcp_call.in_progress",
            "response.code_interpreter_call.in_progress",
        }:
            self.external_action = True
        if kind not in ("error", "response.failed"):
            return
        payload = event.get("response") if kind == "response.failed" else event
        if not isinstance(payload, dict):
            return
        error = payload.get("error")
        code = error.get("code") if isinstance(error, dict) else payload.get("code")
        if code == "previous_response_not_found" and self.mode == "ws_incremental":
            self.reason = "previous_response_not_found"
        elif code == "websocket_connection_limit_reached":
            self.reason = "connection_limit"
        else:
            return
        # The next attempt gets a new connection and a full input. Share the regular
        # retry budget, including the zero-retry contract of explicit model probes.
        raise LLMTransientProviderError(self.reason, retry_after_seconds=0)

    def failed(self, error: Exception) -> LLMError | None:
        if self.attempt is None:
            return None
        if isinstance(error, SocketDisconnected | StreamIdleTimeoutExceeded):
            if isinstance(error, SocketDisconnected) and error.close_code == 1009:
                self.reason = self.run.next_http = "message_too_large"
            else:
                self._fallback("websocket_disconnected")
            if isinstance(error, SocketDisconnected):
                failure = LLMNetworkError("Responses WebSocket disconnected")
                failure.error_evidence = ErrorEvidence(
                    source="transport", category="network", code=self.reason
                )
                return failure
        return None

    def check_replay(self, mapped: LLMError) -> LLMError:
        if self.external_action and isinstance(mapped, LLMNetworkError | LLMTransientProviderError):
            stopped = LLMStreamInterruptedAfterOutputError("provider action may have started")
            stopped.error_evidence = mapped.error_evidence
            return stopped
        return mapped

    def completed(self, response: dict[str, Any], *, skipped: bool) -> None:
        if self.channel is None:
            self.run.confirm_http(self.generation, self.identity)
            return
        assert self.frame is not None and self.attempt is not None
        checkpoint = None if skipped else self.frame.checkpoint(response)
        if checkpoint is not None:
            self.run.stage(self.generation, Continuation(self.channel, self.identity, checkpoint))
            self.channel = None  # Only the assistant history commit can publish this socket.
        else:
            logger.info(
                "responses_continuation_unavailable reason=%s",
                "skipped_event" if skipped else "unverified_output",
            )
        self.attempt.success()
        self.attempt = None
