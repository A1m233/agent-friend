from __future__ import annotations

import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event as Signal

from agent.sessions.residency import SessionResidency

from agent import Event, Session


def test_unresolved_tool_transactions_remain_protected_until_paired() -> None:
    session = Session.new("t", "default", "m")
    for run in ("old", "new"):
        session.append(
            Event(
                type="tool_call_request",
                uuid=f"request-{run}",
                ts=session.created_at,
                payload={"tool_call_id": "same-provider-id", "event_tool_call_id": run},
                meta={"run_id": run},
            )
        )
    session.append(
        Event(
            type="tool_call_result",
            uuid="old-result",
            ts=session.created_at,
            payload={"tool_call_id": "same-provider-id", "event_tool_call_id": "old"},
            meta={"run_id": "old"},
        )
    )
    assert session.has_unresolved_tool_transactions()
    session.append(
        Event(
            type="tool_call_result",
            uuid="new-result",
            ts=session.created_at,
            payload={"tool_call_id": "same-provider-id"},
            meta={"run_id": "new"},
        )
    )
    assert not session.has_unresolved_tool_transactions()


def test_current_and_running_sessions_are_excluded_from_all_idle_limits() -> None:
    now = [0.0]
    policy = SessionResidency(max_bytes=1, max_entries=0, idle_seconds=1, clock=lambda: now[0])
    residents = {key: object() for key in ("current", "loading", "running", "idle")}
    released: list[str] = []

    def release(sid: str, expected: object) -> bool:
        assert residents[sid] is expected
        residents.pop(sid)
        released.append(sid)
        return True

    def sweep() -> None:
        policy.sweep(
            dict(residents),
            protected=lambda sid: sid == "running",
            size=lambda _: 1024,
            release=release,
        )

    with policy.using("current"), policy.using("loading"):
        sweep()
        now[0] = 1000
        sweep()
        assert released == ["idle"]
    sweep()
    assert set(released) == {"idle", "current", "loading"}
    assert "running" in residents


def test_multiple_holders_and_late_close_do_not_release_new_user() -> None:
    policy = SessionResidency(max_entries=0)
    state = object()
    released = []

    def release(sid: str, _: object) -> bool:
        released.append(sid)
        return True

    def sweep() -> None:
        policy.sweep(
            {"a": state},
            protected=lambda _: False,
            size=lambda _: 1,
            release=release,
        )

    with ExitStack() as old:
        old.enter_context(policy.using("a"))
        with policy.using("a"):
            old.close()
            sweep()
            assert not released
        sweep()
    assert released == ["a"]


def test_activity_between_sweeps_resets_deadline_and_size() -> None:
    now = [0.0]
    generation = [1]
    policy = SessionResidency(max_bytes=10, idle_seconds=10, clock=lambda: now[0])
    state = object()

    def sweep() -> tuple[str, ...]:
        return policy.sweep(
            {"a": state},
            protected=lambda _: False,
            size=lambda _: generation[0],
            release=lambda *_: True,
            revision=lambda _: generation[0],
        )

    assert not sweep()
    now[0], generation[0] = 9, 2
    assert not sweep()
    now[0] = 11
    assert not sweep()
    generation[0] = 20
    assert sweep() == ("a",)


def test_backend_race_cancels_eviction_and_restarts_idle_interval() -> None:
    now = [0.0]
    policy = SessionResidency(idle_seconds=10, clock=lambda: now[0])
    state = object()

    def sweep(release: bool) -> tuple[str, ...]:
        return policy.sweep(
            {"a": state}, protected=lambda _: False, size=lambda _: 1, release=lambda *_: release
        )

    assert not sweep(True)
    now[0] = 11
    assert not sweep(False)
    now[0] = 12
    assert not sweep(True)
    now[0] = 23
    assert sweep(True) == ("a",)


def test_draft_expiration_and_late_disconnect_do_not_cancel_another_window() -> None:
    now = [0.0]
    policy = SessionResidency(max_entries=0, clock=lambda: now[0])
    state = object()

    def sweep() -> tuple[str, ...]:
        return policy.sweep(
            {"s": state}, protected=lambda _: False, size=lambda _: 1, release=lambda *_: True
        )

    with ExitStack() as old:
        old.enter_context(policy.using("s", draft=True))
        now[0] = 60
        with policy.using("s", draft=True):
            now[0] = 90
            assert not sweep()
            old.close()
            assert not sweep()
            with policy.using("s"):
                now[0] = 1_000
                assert not sweep()
            assert sweep() == ("s",)


def test_charges_caches_and_drops_retired_first_without_pinning_deleted_states() -> None:
    class State:
        pass

    policy = SessionResidency(max_bytes=10)
    oldest, retired = State(), State()
    states = {"old": oldest, "retired": retired}
    assert policy.sweep(
        states,
        extra_bytes=5,
        retire=lambda state: state is retired,
        protected=lambda _: False,
        size=lambda _: 5,
        release=lambda *_: True,
    ) == ("retired",)
    weak = weakref.ref(oldest)
    del oldest
    states.clear()
    assert weak() is None
    assert policy.sweep(
        {"new": State()},
        extra_bytes=6,
        protected=lambda _: False,
        size=lambda _: 5,
        release=lambda *_: True,
    ) == ("new",)


def test_revision_changing_while_estimating_cancels_reclamation() -> None:
    policy = SessionResidency(max_entries=0)
    generation = [1]

    def measure(_: object) -> int:
        generation[0] += 1
        return 1

    def unexpected_release(*_: object) -> bool:
        raise AssertionError("state changed during sweep")

    assert not policy.sweep(
        {"s": object()},
        protected=lambda _: False,
        size=measure,
        revision=lambda _: generation[0],
        release=unexpected_release,
    )


def test_real_input_preempts_an_in_progress_size_estimate() -> None:
    policy = SessionResidency(max_entries=0)
    entered, resume = Signal(), Signal()

    def measure(_: object) -> int:
        entered.set()
        assert resume.wait(4)
        return 1

    with ThreadPoolExecutor(1) as worker:
        result = worker.submit(
            policy.sweep,
            {"s": object()},
            protected=lambda _: False,
            size=measure,
            release=lambda *_: True,
        )
        assert entered.wait(3)
        with policy.using("s", draft=True):
            resume.set()
        assert not result.result(timeout=2)
