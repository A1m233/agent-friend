"""Both live interruption and startup recovery read the same operation evidence."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    ToolExecutionEvidence,
    ToolExecutionEvidenceStore,
    ToolTransactionReconciler,
    render_interrupted_evidence,
)
from agent.sessions.tool_transactions import (
    interrupted_evidence,
    tool_call_ids,
    tool_transaction_key,
)


def _transaction(
    store: ToolExecutionEvidenceStore, tool: str = "exec_command"
) -> tuple[Event, Event, ToolExecutionEvidence]:
    now = datetime.now(UTC)
    request = Event(
        "tool_call_request",
        "request",
        now,
        {"tool_name": tool, "tool_call_id": "provider", "event_tool_call_id": "stable"},
        {"run_id": "run"},
    )
    evidence = ToolExecutionEvidence(
        evidence_ref=store.new_reference(),
        session_id="session",
        run_id="run",
        tool_call_id="stable",
        operation_id="operation",
        tool_name=tool,
        process_status="exited",
        output_seq=1,
        dropped_bytes=0,
        stdout="partial output",
    )
    checkpoint = Event(
        "tool_execution_checkpoint",
        "checkpoint",
        now,
        {
            "tool_name": tool,
            "tool_call_id": "stable",
            "operation_id": "operation",
            "evidence_ref": evidence.evidence_ref,
        },
        {"run_id": "run"},
    )
    return request, checkpoint, evidence


@pytest.mark.parametrize("call_id", ["stable", "provider"])
def test_command_evidence_preserves_original_identity_and_partial_output(
    tmp_path: Path, call_id: str
) -> None:
    store = ToolExecutionEvidenceStore(tmp_path)
    request, checkpoint, item = _transaction(store, "host_process_start")
    assert tool_transaction_key(request) == ("run", "stable")
    assert tool_call_ids(request) == {"stable", "provider"}
    legacy = replace(request, payload={"tool_call_id": "provider"})
    assert tool_transaction_key(legacy) == ("run", "provider")
    assert tool_transaction_key(replace(request, payload={})) is None
    checkpoint = replace(checkpoint, payload={**checkpoint.payload, "tool_call_id": call_id})
    item = replace(item, tool_call_id=call_id)
    store.write(item)

    proof = interrupted_evidence(store, "session", request, checkpoint)
    assert proof is not None and not proof.accepted
    assert proof.content == render_interrupted_evidence(item)
    assert json.loads(proof.content)["partial"] is True
    assert store.load("session", item.evidence_ref) == item


@pytest.mark.parametrize("status", ["accepted", "dispatching", "prepared"])
def test_launch_acceptance_only_confirms_the_original_system_request(
    tmp_path: Path, status: str
) -> None:
    store = ToolExecutionEvidenceStore(tmp_path)
    request, checkpoint, item = _transaction(store, "launch_desktop_application")
    item = replace(
        item,
        kind="application_launch",
        process_status=status,
        stdout=json.dumps({"status": status}),
    )
    store.write(item)
    proof = interrupted_evidence(store, "session", request, checkpoint)
    assert proof is not None and proof.kind == "application_launch"
    assert proof.accepted is (status == "accepted")
    assert proof.content == render_interrupted_evidence(item)
    assert json.loads(proof.content)["status"] == ("accepted" if proof.accepted else "unknown")


def test_mismatched_or_missing_evidence_cannot_confirm_an_operation(tmp_path: Path) -> None:
    store = ToolExecutionEvidenceStore(tmp_path)
    request, checkpoint, item = _transaction(store)
    assert interrupted_evidence(store, "session", request, checkpoint) is None
    store.write(item)
    assert interrupted_evidence(store, "session", request, checkpoint) is not None
    assert interrupted_evidence(store, "other", request, checkpoint) is None
    assert interrupted_evidence(store, "session", request, None) is None
    for wrong in (
        replace(checkpoint, meta={"run_id": "other"}),
        replace(checkpoint, payload={**checkpoint.payload, "tool_call_id": "other"}),
        replace(checkpoint, payload={**checkpoint.payload, "tool_name": "host_process_start"}),
        replace(checkpoint, payload={**checkpoint.payload, "operation_id": "other"}),
    ):
        assert interrupted_evidence(store, "session", request, wrong) is None
    for wrong_record in (
        replace(item, run_id="other"),
        replace(item, tool_call_id="other"),
        replace(item, tool_name="host_process_start"),
        replace(item, stdout=""),
        replace(item, kind="application_launch", stdout='{"status":"accepted"}'),
    ):
        store.write(wrong_record)
        assert interrupted_evidence(store, "session", request, checkpoint) is None


def test_partial_evidence_cannot_decide_owner_loss(tmp_path: Path) -> None:
    evidence = ToolExecutionEvidenceStore(tmp_path / "evidence")
    request, checkpoint, item = _transaction(evidence)
    evidence.write(item)
    sessions = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(title="test", persona="default", model="fake", session_id="session")
    sessions.create(session)
    for event in (request, checkpoint):
        sessions.append_event(
            session.session_id,
            replace(event, meta={**event.meta, "owner_runtime_instance_id": "original"}),
        )

    original = ToolTransactionReconciler(
        sessions, runtime_instance_id="original", tool_execution_evidence_store=evidence
    )
    pending = original.reconcile_session(session.session_id)
    assert pending.unknown_tool_calls == 1
    assert pending.appended_run_terminals == 0
    assert not pending.session.active_events_of_type("tool_call_result")

    replacement = ToolTransactionReconciler(
        sessions, runtime_instance_id="replacement", tool_execution_evidence_store=evidence
    )
    recovered = replacement.reconcile_session(session.session_id)
    assert recovered.interrupted_tool_calls == recovered.appended_run_terminals == 1
    (result,) = recovered.session.active_events_of_type("tool_call_result")
    assert tool_transaction_key(result) == tool_transaction_key(request)
    assert result.payload["content"] == render_interrupted_evidence(item)
    assert result.payload["process_status"] == "runtime_lost"
    assert result.payload["executed"] == "unknown"
