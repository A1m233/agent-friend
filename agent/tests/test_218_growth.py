"""Long append/reopen regression with synthetic model turns, no external providers."""

from __future__ import annotations

import os
from pathlib import Path

from agent.context.checkpoints import summary_message
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    restore_rollout,
)


def test_repeated_rollovers_preserve_window_and_interruption_after_reopen(tmp_path: Path) -> None:
    """Set AGENT_FRIEND_218_STRESS=1 for the 1,000-turn run with the real disk codec."""
    stress = os.environ.get("AGENT_FRIEND_218_STRESS") == "1"
    rounds, interval = (1_000, 50) if stress else (20, 5)
    cycle = 2 * interval
    store = JsonlSessionStore(tmp_path)
    session = Session.new("stress", "default", "fake")
    session.use_committed_history()
    store.create(session)
    sid = session.session_id
    history = SessionModelHistory.from_session(session)
    epoch = SessionCacheEpoch()
    context = SessionModelContext()
    writer = SessionRolloutRecorder(store, session)
    source = tmp_path / f"{sid}.jsonl"
    previous = source.stat().st_size
    appended: list[int] = []
    restored = None

    for turn in range(1, rounds + 1):
        context_events: list[Event] = []
        if turn > 1 and turn % interval == 1:
            # A deterministic accepted summary keeps the last pair of messages.
            uid = f"summary-{turn}"
            text = f"through {turn - 2}"
            context_events.append(
                Event(
                    "compaction",
                    uid,
                    session.created_at,
                    {"summary": text, "covered_through_uuid": history.items[-3].uuid},
                )
            )
            history.items = [summary_message(text, f"item-{turn}", uid), *history.items[-2:]]
            history.generation += 1
            history.last_relation = "rewrite"
            epoch.advance("compaction")

        interrupted = turn % cycle == interval
        history.append(
            [
                Message(role="user", content=f"question-{turn}"),
                Message(role="assistant", content=f"reply-{turn}"),
            ]
        )
        writer.commit(
            history=history,
            model_context=context,
            cache_epoch=epoch,
            boundary="assistant_interrupted" if interrupted else "assistant_completed",
            turn_terminal=not interrupted,
            context_events=context_events,
        )
        if context_events:
            history.active_event_uuids = session.model_event_uuids()
        size = source.stat().st_size
        appended.append(size - previous)
        previous = size
        if turn % interval:
            continue

        # The new store must recover the same model window from disk alone.
        store = JsonlSessionStore(tmp_path)
        session = store.load_execution(sid)
        restored = session.restored_rollout
        assert restored is not None and restored.commit is not None
        assert restored.commit.commit_id == writer.commit_id
        assert restored.history.items == history.items
        assert restored.history.active_event_uuids == history.active_event_uuids
        assert restored.commit.turn_terminal == (not interrupted)
        assert restored.exact_continuation_candidate == (not interrupted)
        if interrupted:
            assert restored.reason == "interrupted_turn"
        assert len(restored.history.items) <= 2 * interval + 3
        history = restored.history
        epoch = restored.cache_epoch
        context = restored.model_context
        writer = SessionRolloutRecorder(store, session, restored=restored.commit)

    replay = restore_rollout(store.load(sid))
    assert restored is not None
    assert replay.commit == restored.commit
    assert replay.history.items == history.items
    assert replay.history.generation == rounds // interval - 1
    assert replay.history.items[-1].content == f"reply-{rounds}"
    # Each cycle contains one interrupted and one completed boundary.
    assert sum(appended[-cycle:]) < 1.2 * sum(appended[:cycle])
    assert not list((tmp_path / ".execution").glob("*"))
