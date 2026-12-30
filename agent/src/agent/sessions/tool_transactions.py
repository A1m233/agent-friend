"""Identify tool calls and read evidence without deciding whether a run can resume."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from .events import Event
from .tool_execution_evidence import (
    ToolExecutionEvidenceError,
    ToolExecutionEvidenceStore,
    render_interrupted_evidence,
)
from .tool_pairing import stable_tool_key

logger = logging.getLogger(__name__)


def tool_reply_owner(request: Event) -> dict[str, str]:
    """The result belongs to the proposal, even across command interjections or restart."""
    return {
        key: value
        for key in ("assistant_segment_id", "reply_to_user_message_id")
        if isinstance((value := request.meta.get(key)), str)
    }


def tool_transaction_key(event: Event) -> tuple[str, str] | None:
    """Prefer the event ID. Old records and checkpoints can carry just tool_call_id."""
    stable = stable_tool_key(event)
    if stable is not None:
        return stable[0] or "", stable[1]
    call_id = event.payload.get("tool_call_id")
    if not isinstance(call_id, str) or not call_id:
        return None
    run_id = event.meta.get("run_id")
    return run_id if isinstance(run_id, str) else "", call_id


def tool_call_ids(request: Event) -> set[str]:
    """Accepted spellings of one request's ID in a checkpoint or evidence record."""
    return {
        value
        for key in ("event_tool_call_id", "tool_call_id")
        if isinstance((value := request.payload.get(key)), str) and value
    }


@dataclass(frozen=True)
class InterruptedEvidence:
    """Only a desktop launch can record acceptance. Command output remains partial."""

    evidence_ref: str
    kind: str
    content: str
    accepted: bool


def interrupted_evidence(
    store: ToolExecutionEvidenceStore | None,
    session_id: str,
    request: Event | None,
    checkpoint: Event | None,
) -> InterruptedEvidence | None:
    """Check the original operation. Its owner decides how to handle missing evidence."""
    if store is None or request is None or checkpoint is None:
        return None
    request_key = tool_transaction_key(request)
    checkpoint_key = tool_transaction_key(checkpoint)
    call_ids = tool_call_ids(request)
    tool_name = request.payload.get("tool_name")
    evidence_ref = checkpoint.payload.get("evidence_ref")
    operation_id = checkpoint.payload.get("operation_id")
    if (
        request_key is None
        or not request_key[0]
        or checkpoint_key is None
        or checkpoint_key[0] != request_key[0]
        or checkpoint_key[1] not in call_ids
        or not isinstance(tool_name, str)
        or tool_name not in {"exec_command", "host_process_start", "launch_desktop_application"}
        or checkpoint.payload.get("tool_name", tool_name) != tool_name
        or not isinstance(evidence_ref, str)
        or not isinstance(operation_id, str)
        or not operation_id
    ):
        return None
    try:
        evidence = store.load_for_transaction(
            session_id=session_id,
            evidence_ref=evidence_ref,
            run_id=request_key[0],
            tool_call_ids=call_ids,
            operation_id=operation_id,
            tool_name=tool_name,
        )
    except ToolExecutionEvidenceError:
        logger.warning(
            "interrupted tool evidence rejected session_id=%s run_id=%s "
            "tool_call_id=%s evidence_ref=%s",
            session_id,
            request_key[0],
            request_key[1],
            evidence_ref,
            exc_info=True,
        )
        return None
    launch = tool_name == "launch_desktop_application"
    if evidence is None or evidence.kind != ("application_launch" if launch else "command_output"):
        return None
    content = render_interrupted_evidence(evidence)
    if content is None:
        return None
    return InterruptedEvidence(
        evidence_ref=evidence_ref,
        kind=evidence.kind,
        content=content,
        accepted=launch and json.loads(content).get("status") == "accepted",
    )
