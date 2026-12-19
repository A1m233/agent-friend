"""Restoring the last measurements must not rescan settled responses every turn."""

from typing import Any

import pytest
from agent.attachments.input_projection import INPUT_PROJECTION_VERSION
from agent.sessions.events import Event

from .test_session_request_history import NOW, _event, _measure, _session


def _usage(uid: str, **values: Any) -> Event:
    return Event("assistant_message", uid, NOW, {}, {"context_usage": values})


@pytest.mark.parametrize("size", [0, 1_000, 100_000])
def test_restoring_same_model_usage_visits_only_changed_rows(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session()
    for i in range(size):
        session.append(
            Event(
                "tool_call_request" if i % 2 else "assistant_message",
                f"old-{i}",
                NOW,
                {},
                {"context_usage": {"model": "fake", "prompt_tokens": i + 1}},
            )
        )
    session.append(_usage("before", model="fake", prompt_tokens=100))
    counts = _measure(monkeypatch)
    assert [e.uuid for e in session.latest_usage_events(reset_through=None)] == ["before"]
    assert counts["visits"] >= size
    counts.update(visits=0, copied=0)
    session.append(_usage("after", model="fake", prompt_tokens=42))
    assert [e.uuid for e in session.latest_usage_events(reset_through=None)] == ["after"]
    assert counts == {"visits": 2, "copied": 0}


def test_restores_distinct_usage_observations_and_invalidates_on_edits() -> None:
    session = _session()
    session.append(_usage("other", model="other", prompt_tokens=1))
    session.append(_usage("anchor", model="fake", input_anchor={"version": 4}))
    session.append(_usage("count", model="fake", prompt_tokens=11))
    calibration = {
        "calibration_key": "a" * 64,
        "calibration_factor": 1.25,
        "attachment_input_projection": INPUT_PROJECTION_VERSION,
    }
    session.append(_usage("factor", **calibration))
    session.append(_usage("obsolete", **{**calibration, "attachment_input_projection": "old"}))
    session.append(
        _usage(
            "trace",
            cache_diagnostics={"cache_namespace": "one", "cross_turn_lineage": {"version": 1}},
        )
    )
    session.append(_usage("new-cache", cache_diagnostics={"cache_namespace": "one"}))
    session.append(_usage("malformed", model="fake", prompt_tokens=0))
    session.append(_usage("new-count", model="fake", prompt_tokens=22))

    def selected(reset: str | None = None) -> list[str]:
        return [item.uuid for item in session.latest_usage_events(reset_through=reset)]

    assert selected() == ["new-count", "new-cache", "trace", "factor", "anchor", "other"]
    assert selected("factor") == ["new-count", "new-cache", "trace"]
    session.append(_event("turn_rewrite", "edit", inactive_event_uuids=["new-count", "factor"]))
    assert selected() == ["new-cache", "trace", "count", "anchor", "other"]
    assert selected("factor") == ["new-cache", "trace"]
    assert selected("unknown") == []
