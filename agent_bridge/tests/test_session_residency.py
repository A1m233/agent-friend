from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agent.runtime import SessionBusyError
from agent.sessions.residency import SessionResidency
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.session_residency import sweep
from agent_bridge.session_turns import SessionTurnCoordinator

from agent import JsonlSessionStore
from llm_providers import LLMStreamEvent, LLMTextDelta, LLMTurnDone, ModelRequest


@pytest.mark.parametrize(
    "protection", ["queued", "approval", "command", "transaction", "reservation", "turn"]
)
def test_sweep_respects_backend_activity_and_mutation_boundaries(protection: str) -> None:
    released: list[str] = []
    state = object()

    def release(sid: str, expected: object, *, revision: object) -> bool:
        assert expected is state
        assert revision == 1
        released.append(sid)
        return True

    @contextmanager
    def reserve(sid: str) -> Iterator[None]:
        if protection == "reservation":
            raise SessionBusyError("busy")
        yield

    coordinator = SessionTurnCoordinator()
    runtime = cast(
        BridgeRuntime,
        SimpleNamespace(
            persistent_session_manager=SimpleNamespace(
                resident_states=lambda: {"s": state},
                resident_size=lambda _: 1024,
                resident_revision=lambda _: 1,
                trim_recovery_caches=lambda _: 0,
                retire_on_idle=lambda _: False,
                resident_is_background=lambda _: False,
                release_idle_runtime=release,
                has_unresolved_tool_transactions=lambda _: protection == "transaction",
            ),
            agent_runtime=SimpleNamespace(
                list_run_snapshots=lambda **_: [object()] if protection == "queued" else [],
                try_reserve_session_mutation=reserve,
            ),
            session_search_service=None,
            approval_broker=SimpleNamespace(
                pending_for_session=lambda _: [object()] if protection == "approval" else []
            ),
            command_runtime=SimpleNamespace(
                snapshots=lambda **_: (
                    [SimpleNamespace(terminal=lambda: False)] if protection == "command" else []
                )
            ),
            turn_coordinator=coordinator,
            session_residency=SessionResidency(max_entries=0),
        ),
    )
    if protection == "turn":
        with coordinator.hold("s"):
            assert sweep(runtime) == ()
    else:
        assert sweep(runtime) == ()
    assert not released


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.asyncio
async def test_usage_stream_holds_session_until_disconnect_or_draft_deadline(draft: bool) -> None:
    from agent_bridge.routes.runs import register_routes
    from fastapi import FastAPI

    now = [0.0]
    policy = SessionResidency(max_entries=0, clock=lambda: now[0])
    runtime = cast(BridgeRuntime, SimpleNamespace(session_residency=policy))
    app = FastAPI()
    register_routes(app, runtime)
    route = next(route for route in app.routes if getattr(route, "path", "").endswith("/usage"))

    response = await cast(Any, route).endpoint("s", draft=draft)
    stream = response.body_iterator
    assert await anext(stream) == b"data: ready\n\n"

    def reclaim() -> tuple[str, ...]:
        return policy.sweep(
            {"s": object()}, protected=lambda _: False, size=lambda _: 1, release=lambda *_: True
        )

    now[0] = 89
    assert reclaim() == ()
    now[0] = 90
    assert reclaim() == (("s",) if draft else ())
    await stream.aclose()
    assert reclaim() == ("s",)


def test_archive_and_delete_release_caches_without_interrupting_other_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_companionship_runtime import CompanionModel, isolated_runtime

    class OfflineModel(CompanionModel):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            self.requests.append(request)
            yield LLMTextDelta(text="offline reply")
            yield LLMTurnDone(stop_reason="end_turn")

    model = OfflineModel()
    runtime = isolated_runtime(tmp_path, monkeypatch, model)
    manager = runtime.persistent_session_manager
    search = runtime.session_search_service
    assert search is not None
    policy = runtime.session_residency
    sid = manager.create(runtime.default_persona, runtime.default_model).session_id

    def send(text: str) -> None:
        session = manager.open_for_execution(sid)
        conversation = manager.start_conversation(session)
        list(conversation.stream(text, surface=DESKTOP_CHAT_SURFACE))

    def populate_caches() -> None:
        manager.query(sid)
        assert search.search("first question").message_total == 1
        assert manager.trim_recovery_caches(policy.budget) > 0
        assert search.trim(policy.budget) > 0

    try:
        send("first question")
        populate_caches()
        with policy.using(sid):
            manager.archive(sid)
            assert manager.is_archived(sid)
            assert not sweep(runtime)
            assert sid in manager.resident_states()
            assert manager.trim_recovery_caches(policy.budget) == 0
            assert search.trim(policy.budget) == 0
        state = manager.resident_states()[sid]
        old_revision = manager.resident_revision(state)
        manager.unarchive(sid)
        assert not manager.release_idle_runtime(sid, state, revision=old_revision)
        assert not sweep(runtime)
        manager.archive(sid)
        assert sweep(runtime) == (sid,)
        assert sid not in manager.resident_states()
        JsonlSessionStore(runtime.settings.sessions_dir).acquire_writer_lease(sid).release()
        manager.unarchive(sid)
        send("after reopening")
        assert len(model.requests) == 2
        users = [item["content"] for item in model.requests[-1].messages if item["role"] == "user"]
        assert users.count("first question") == users.count("after reopening") == 1
        assert users.index("first question") < users.index("after reopening")
        assert any(item.get("content") == "offline reply" for item in model.requests[-1].messages)
        assert not manager.release_idle_runtime(sid, state)
        populate_caches()
        manager.delete(sid)
        assert sid not in manager.resident_states()
        assert manager.trim_recovery_caches(policy.budget) == 0
        assert search.trim(policy.budget) == 0
    finally:
        runtime.close()
