"""Prepare Responses WebSocket frames without changing AF's local history."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib.metadata import version
from typing import Any

from ..request_witness import ProviderRequestWitness, has_prompt_cache_key, witness_from_body
from ..spec import ProviderSpec


def _encode(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _replay_item(raw: Any) -> dict[str, Any] | None:
    """Match the shape emitted by convert_messages, retaining output order and block boundaries."""
    if not isinstance(raw, dict) or raw.get("status") not in (None, "completed"):
        return None
    kind = raw.get("type")
    if kind == "reasoning":
        # Native reasoning is replayed verbatim, including encrypted data and item identity.
        return raw
    item = {k: v for k, v in raw.items() if k not in ("id", "status")}
    if kind == "function_call":
        if set(item) != {"type", "name", "arguments", "call_id"}:
            return None
        return item
    if kind != "message" or item.get("role") != "assistant":
        return None
    if item.get("phase") is None:
        item.pop("phase", None)
    if set(item) - {"type", "role", "phase", "content"}:
        return None
    content = item.get("content")
    if not isinstance(content, list) or not content:
        return None
    parts = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "output_text":
            return None
        if set(part) - {"type", "text", "annotations", "logprobs"}:
            return None
        if part.get("annotations") not in (None, []) or part.get("logprobs") not in (None, []):
            return None
        if not isinstance(part.get("text"), str):
            return None
        parts.append({"type": "output_text", "text": part["text"]})
    return {**item, "content": parts}


@dataclass(frozen=True, slots=True, repr=False)
class Checkpoint:
    """Only the response reference and content-free identities survive a call."""

    response_id: str
    envelope_digest: str
    prefix_digests: tuple[str, ...]

    def mismatch(self, witness: ProviderRequestWitness) -> str | None:
        if self.envelope_digest != witness.envelope_digest:
            return "request_changed"
        items = witness.transcript_item_digests
        if items[: len(self.prefix_digests)] != self.prefix_digests:
            return "history_changed"
        if len(items) == len(self.prefix_digests):
            return "no_new_items"
        return None


@dataclass(frozen=True, slots=True)
class PreparedFrame:
    payload: bytes = field(repr=False)
    witness: ProviderRequestWitness
    reason: str | None
    cache_key_in_frame: bool

    @property
    def incremental(self) -> bool:
        return self.reason is None

    def checkpoint(self, response: dict[str, Any]) -> Checkpoint | None:
        """Build a candidate only. The caller publishes it after the history commit."""
        response_id = response.get("id")
        output = response.get("output")
        if (
            response.get("status") != "completed"
            or not isinstance(response_id, str)
            or not response_id.strip()
            or not isinstance(output, list)
            or not output
            or self.witness.envelope_digest is None
        ):
            return None
        items = []
        for raw in output:
            item = _replay_item(raw)
            if item is None:
                return None
            items.append(item)
        # Use the same canonical per-item digest as the full request. Never re-encode
        # the potentially large input images to extend this baseline.
        reply = witness_from_body(
            _encode({"input": items}),
            provider_id=self.witness.provider_id,
            transport=self.witness.transport,
            transform_identity=self.witness.transform_identity,
        )
        return Checkpoint(
            response_id,
            self.witness.envelope_digest,
            self.witness.transcript_item_digests + reply.transcript_item_digests,
        )


def prepare_frame(
    spec: ProviderSpec, request: dict[str, Any], previous: Checkpoint | None
) -> PreparedFrame:
    """Project the full logical request to one response.create frame."""
    assert spec.responses is not None
    # The HTTP SDK emits top-level arguments in name order. Keep its full stream
    # witness for cache diagnostics regardless of how much this frame sends.
    logical = {
        k: request[k]
        for k in sorted(request)
        if k not in ("timeout", "type", "previous_response_id", "background")
    }
    witness = witness_from_body(
        _encode(logical),
        provider_id=spec.provider_id or "custom",
        transport="responses",
        transform_identity=f"openai:{version('openai')}:{spec.responses.model}",
    )
    logical.pop("stream", None)
    reason = previous.mismatch(witness) if previous is not None else "no_checkpoint"
    if previous is not None and reason is None:
        logical["input"] = logical["input"][len(previous.prefix_digests) :]
        logical["previous_response_id"] = previous.response_id
    frame = {"type": "response.create", **logical}
    return PreparedFrame(_encode(frame), witness, reason, has_prompt_cache_key(frame))
