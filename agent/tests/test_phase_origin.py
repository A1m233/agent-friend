"""Stage provenance belongs to the product journal, never the model history."""

from pathlib import Path

import pytest
from agent.sessions.reading.turns import RecoveredEvents, completed_reply
from llm_providers.responses.stream import ResponsesState
from llm_providers.stream_events import LLMResponseDiagnostics

from agent import JsonlSessionStore
from llm_providers import LLMTextDelta, LLMTurnDone, build_provider_spec

from .test_assistant_phase import NativeModel, _make_conversation, items


@pytest.mark.parametrize(
    ("initial", "final", "origin", "expected"),
    [
        (None, None, "absent", "answer"),
        ("commentary", None, "withdrawn", ""),
        ("partial_answer", None, "unrecognized", ""),
        (None, "future", "unrecognized", ""),
        ("commentary", "final_answer", None, "answer"),
    ],
)
def test_completed_phase_evidence_through_conversation(
    tmp_path: Path, initial: str | None, final: str | None, origin: str | None, expected: str
) -> None:
    parser = ResponsesState(build_provider_spec(provider_id="deepseek", api_key="fixture"))
    item = {"type": "message", "id": "answer", "role": "assistant"}
    events = parser.feed(
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "phase": initial, "content": [], "status": "in_progress"},
        }
    )
    completed = {
        **item,
        "phase": final,
        "status": "completed",
        "content": [{"type": "output_text", "text": "answer", "annotations": []}],
    }
    events.extend(
        parser.feed(
            {
                "type": "response.completed",
                "response": {"id": "r", "status": "completed", "output": [completed]},
            }
        )
    )
    events.append(parser.finish(LLMResponseDiagnostics(transport="responses")))
    model = NativeModel(script=[events, items()])
    conv = _make_conversation(tmp_path, fake_llm=model)
    list(conv.stream("hi", run_id="run"))
    saved = JsonlSessionStore(tmp_path / "sessions").load(conv.session.session_id)
    (answer,) = [e for e in saved.active_events if e.type == "assistant_message"]
    assert answer.payload.get("phase_origin") == origin
    history = RecoveredEvents.for_run(saved.active_events, "run")
    assert completed_reply(history, "run") == expected
    list(conv.stream("next", run_id="next"))
    (wire,) = [m for m in model.received[-1] if m.get("role") == "assistant"]
    assert wire.get("phase") == ("final_answer" if final == "final_answer" else None)
    assert "phase_origin" not in wire


def test_unlabelled_text_stream_is_explicitly_absent(tmp_path: Path) -> None:
    model = NativeModel(script=[[LLMTextDelta("answer"), LLMTurnDone("end_turn")]])
    conv = _make_conversation(tmp_path, fake_llm=model)
    list(conv.stream("hi", run_id="run"))
    (answer,) = [e for e in conv.session.active_events if e.type == "assistant_message"]
    assert answer.payload["phase_origin"] == "absent"
