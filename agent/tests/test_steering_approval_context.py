"""A pending input is not retroactive evidence authorizing an existing action."""

from datetime import UTC, datetime

from agent.approvals.reviewer import visible_review_transcript
from agent.sessions import Event
from agent.sessions.steering import applied_input_event, received_input_event


def test_approval_context_only_sees_applied_input_at_its_model_boundary() -> None:
    first = Event("user_message", "original", datetime.now(UTC), {"content": "Read the file."})
    received = received_input_event(
        "followup",
        "run",
        {"content": "You may replace the file."},
        request_fingerprint="fixture",
        source={},
    )
    tool_result = Event(
        "tool_call_result",
        "result",
        datetime.now(UTC),
        {"result": "original result"},
    )
    events = [first, received, tool_result]
    frozen = visible_review_transcript(events)
    assert [item["event_id"] for item in frozen] == ["original", "result"]

    events.append(applied_input_event("run", 1, ["followup"]))
    current = visible_review_transcript(events)
    assert [item["event_id"] for item in current] == ["original", "result", "followup"]
    assert current[-1]["event_type"] == "user_message"
    assert current[-1]["content"] == {"content": "You may replace the file."}
    # Existing proposals retain the snapshot taken at invocation time.
    assert [item["event_id"] for item in frozen] == ["original", "result"]
