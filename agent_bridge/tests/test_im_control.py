from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from agent.sessions.navigation.index import NavigationIndex
from agent_bridge.model_connections.catalog import connection_model_catalog
from agent_bridge.model_connections.runtime import ConnectionRuntime
from agent_bridge.protocols.im.adapters.qq import QQAdapter
from agent_bridge.protocols.im.content import OutboundContent
from agent_bridge.protocols.im.control import MENU_PAYLOAD, IMControlService
from agent_bridge.protocols.im.coordinator import IMBindingCoordinator
from agent_bridge.protocols.im.credentials import ImCredential
from agent_bridge.protocols.im.event import InboundInteraction
from agent_bridge.protocols.im.provider import IMProvider, ProviderStatus
from agent_bridge.protocols.im.runtime import IMRuntime
from agent_bridge.protocols.im.state import ControlCapability, IMBindingKey, IMStateStore
from agent_bridge.session_models import SessionModelConflict, SessionModelService
from agent_bridge.session_turns import SessionTurnCoordinator
from llm_providers.connections import (
    ConnectionDefinition,
    CustomModel,
    ModelDirectory,
    model_reference,
)

from agent import SessionManager, SessionSummary
from llm_providers import (
    ModelRuntimeConfig,
    default_model_runtime_config,
    validate_model_runtime_config,
)


class FakeProvider:
    type = "qq"
    bind_id = "OPENID-USER"

    def __init__(self) -> None:
        self.sent: list[OutboundContent] = []

    def start(self, on_inbound: Any, on_interaction: Any = None) -> None:
        pass

    async def send(self, content: OutboundContent) -> None:
        self.sent.append(content)

    async def stop(self) -> None:
        pass

    def status(self) -> ProviderStatus:
        return "active"

    def controls_capability(self) -> ControlCapability:
        return "supported"


class FakeSessions:
    directory = None

    def is_archived(self, session_id: str) -> bool:
        return False

    def __init__(self) -> None:
        self.reader = self
        now = datetime.now(UTC)
        self.sessions = {
            "SESSION-A": SimpleNamespace(
                session_id="SESSION-A",
                origin_kind=None,
                created_at=now,
                initial_title="Alpha",
                current_model="deepseek/deepseek-flash",
                current_model_config=ModelRuntimeConfig(
                    "deepseek/deepseek-flash",
                    "high",
                ),
                messages=[],
            ),
            "SESSION-B": SimpleNamespace(
                session_id="SESSION-B",
                origin_kind=None,
                created_at=now,
                initial_title="Beta",
                current_model="kimi/kimi-k2.6",
                current_model_config=ModelRuntimeConfig("kimi/kimi-k2.6", "on"),
                messages=[SimpleNamespace(role="assistant", content="最近一条回复")],
            ),
        }
        self.summaries = [
            SimpleNamespace(session_id="SESSION-A", title="Alpha", updated_at=now, created_at=now),
            SimpleNamespace(session_id="SESSION-B", title="Beta", updated_at=now, created_at=now),
        ]

    def state(self, session_id: str) -> Any:
        return self.sessions[session_id]

    def latest(self, session_id: str, kind: str) -> Any:
        messages = self.sessions[session_id].messages
        return SimpleNamespace(payload={"content": messages[-1].content}) if messages else None

    def summary(self, session_id: str) -> Any:
        return next((s for s in self.summaries if s.session_id == session_id), None)

    def list(self, *, archived: bool = False) -> list[Any]:
        return [] if archived else self.summaries


class FakeModels:
    def __init__(self, sessions: FakeSessions) -> None:
        self._sessions = sessions
        self.calls: list[dict[str, str | None]] = []

    def update(
        self,
        session_id: str,
        *,
        model: str | None = None,
        reasoning_preset: str | None = None,
        expected_created_at: datetime | None = None,
        can_apply: Callable[[], bool] | None = None,
    ) -> ModelRuntimeConfig:
        if can_apply is not None and not can_apply():
            raise SessionModelConflict(session_id)
        assert self._sessions.state(session_id).created_at == expected_created_at
        self.calls.append(
            {
                "session_id": session_id,
                "model": model,
                "reasoning_preset": reasoning_preset,
            }
        )
        session = self._sessions.sessions[session_id]
        current = session.current_model_config
        if model is not None:
            target = (
                ModelRuntimeConfig(model, reasoning_preset)
                if reasoning_preset is not None
                else default_model_runtime_config(model)
            )
        else:
            assert reasoning_preset is not None
            target = ModelRuntimeConfig(current.model_id, reasoning_preset)
        target = validate_model_runtime_config(target)
        session.current_model = target.model_id
        session.current_model_config = target
        return target


def interaction(payload: str) -> InboundInteraction:
    return InboundInteraction(
        interaction_id=uuid4().hex,
        event_type="INTERACTION_CREATE",
        chat_scope="c2c",
        chat_id="OPENID-USER",
        operator_id="OPENID-USER",
        payload=payload,
    )


def custom_catalog(service: IMControlService) -> list[ConnectionDefinition]:
    connections = [
        ConnectionDefinition(
            id=str(UUID(int=index)),
            name=f"连接{index}",
            base_url="https://example.com/v1",
            protocol="chat_completions",
            models=(CustomModel(str(UUID(int=100 + index)), "same-model", 100000),),
        )
        for index in range(1, 6)
    ]
    runtime = cast(
        ConnectionRuntime, SimpleNamespace(directory=lambda: ModelDirectory(connections))
    )
    service._catalog = lambda: connection_model_catalog(runtime)
    return connections


def button(content: OutboundContent, label: str) -> str:
    assert content.controls is not None
    return next(a.payload for row in content.controls.rows for a in row if a.label == label)


@pytest.mark.asyncio
async def test_custom_models_paginate_switch_and_refresh(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, models = make_service(tmp_path)
    connections = custom_catalog(service)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    await service.handle(
        cast(IMProvider, provider), interaction(button(provider.sent[-1], "切换模型"))
    )
    found: dict[str, str] = {}
    while True:
        page = provider.sent[-1]
        assert page.controls is not None
        found.update(
            {
                a.label: a.payload
                for row in page.controls.rows
                for a in row
                if "same-model" in a.label
            }
        )
        if not any(a.label == "下一页" for row in page.controls.rows for a in row):
            break
        await service.handle(cast(IMProvider, provider), interaction(button(page, "下一页")))
    assert set(found) == {f"连接{i} · same-model" for i in range(1, 6)}
    await service.handle(cast(IMProvider, provider), interaction(found["连接1 · same-model"]))
    reference = model_reference(connections[0].id, connections[0].models[0].id)
    assert models.calls[-1]["model"] == reference
    assert "模型：连接1 · same-model" in provider.sent[-1].text
    assert "推理强度：服务默认" in provider.sent[-1].text
    connections[0] = replace(connections[0], name="改名")
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    assert "改名 · same-model" in provider.sent[-1].text
    connections.clear()
    await service.handle(cast(IMProvider, provider), interaction(found["连接2 · same-model"]))
    assert "已不可用" in provider.sent[-1].text
    assert len(models.calls) == 1
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    assert "自定义模型（已不可用）" in provider.sent[-1].text
    assert reference not in provider.sent[-1].text


@pytest.mark.asyncio
async def test_custom_reasoning_and_session_notices(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, models = make_service(tmp_path)
    connections = custom_catalog(service)
    reference = model_reference(connections[0].id, connections[0].models[0].id)
    sessions = cast(Any, service._sessions)
    for session in sessions.sessions.values():
        session.current_model = reference
        session.current_model_config = ModelRuntimeConfig(reference, "effort:vendor-next")
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert "当前推理强度：vendor-next" in menu.text
    await service.handle(cast(IMProvider, provider), interaction(button(menu, "调整推理强度")))
    page = provider.sent[-1]
    assert "建议值" in page.text
    await service.handle(cast(IMProvider, provider), interaction(button(page, "下一页")))
    high = button(provider.sent[-1], "high")
    await service.handle(cast(IMProvider, provider), interaction(high))
    assert models.calls[-1]["reasoning_preset"] == "effort:high"
    assert "模型：连接1 · same-model" in provider.sent[-1].text
    assert "推理强度：high" in provider.sent[-1].text
    await service.handle(cast(IMProvider, provider), interaction(button(menu, "切换会话")))
    await service.handle(cast(IMProvider, provider), interaction(button(provider.sent[-1], "Beta")))
    assert "已切换会话" in provider.sent[-1].text
    assert "模型：连接1 · same-model" in provider.sent[-1].text
    assert reference not in provider.sent[-1].text
    await service.handle(cast(IMProvider, provider), interaction(high))
    assert "绑定会话已变化" in provider.sent[-1].text
    assert len(models.calls) == 1


def make_service(
    tmp_path: Path,
) -> tuple[
    IMControlService,
    FakeProvider,
    IMStateStore,
    IMBindingCoordinator,
    FakeModels,
]:
    sessions = FakeSessions()
    state = IMStateStore(
        tmp_path / "im_state.json", session_created_at=lambda sid: sessions.state(sid).created_at
    )
    state.set_binding(
        IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER"),
        "SESSION-A",
    )
    coordinator = IMBindingCoordinator()
    models = FakeModels(sessions)
    service = IMControlService(
        sessions=cast(SessionManager, sessions),
        state_store=state,
        coordinator=coordinator,
        model_service=cast(SessionModelService, models),
    )
    return service, FakeProvider(), state, coordinator, models


@pytest.mark.asyncio
async def test_menu_switches_future_session_without_routing_control_to_agent(
    tmp_path: Path,
) -> None:
    service, provider, state, _coordinator, _models = make_service(tmp_path)

    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.text == ("当前会话：Alpha\n当前模型：DeepSeek Flash\n当前推理强度：高")
    assert menu.text_format == "markdown"
    assert menu.controls is not None
    assert menu.controls.rows[0][0].click_limit is None
    assert [[action.label for action in row] for row in menu.controls.rows] == [
        ["切换模型", "调整推理强度"],
        ["切换会话"],
    ]
    session_menu_payload = menu.controls.rows[1][0].payload

    await service.handle(cast(IMProvider, provider), interaction(session_menu_payload))
    session_page = provider.sent[-1]
    assert session_page.controls is not None
    beta_payload = next(
        button.payload
        for row in session_page.controls.rows
        for button in row
        if "Beta" in button.label
    )
    await service.handle(cast(IMProvider, provider), interaction(beta_payload))

    key = IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER")
    assert state.get_binding(key).session_id == "SESSION-B"  # type: ignore[union-attr]
    assert provider.sent[-1].controls is None
    assert provider.sent[-1].text_format == "plain_text"
    assert "最近回复：最近一条回复" in provider.sent[-1].text


@pytest.mark.asyncio
async def test_dynamic_menu_button_can_be_reused_within_token_ttl(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, _models = make_service(tmp_path)

    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    session_menu_payload = menu.controls.rows[1][0].payload

    open_page = interaction(session_menu_payload)
    await service.handle(cast(IMProvider, provider), open_page)
    first_page = provider.sent[-1]
    await service.handle(cast(IMProvider, provider), open_page)
    second_page = provider.sent[-1]

    assert first_page.text == second_page.text == "选择会话（第 1/1 页）"
    assert second_page.controls is not None


@pytest.mark.asyncio
async def test_switch_replay_and_late_click_cannot_override_new_binding(tmp_path: Path) -> None:
    service, provider, state, _, _models = make_service(tmp_path)
    account = cast(IMProvider, provider)
    key = IMBindingKey("qq", provider.bind_id, "c2c", provider.bind_id)
    await service.handle(account, interaction(MENU_PAYLOAD))
    menu = button(provider.sent[-1], "切换会话")
    await service.handle(account, interaction(menu))
    first = interaction(button(provider.sent[-1], "Beta"))
    await service.handle(account, first)
    chosen = state.get_binding(key)
    assert chosen and chosen.session_id == "SESSION-B"
    count = len(provider.sent)
    await service.handle(account, first)
    assert len(provider.sent) == count
    assert state.get_binding(key) == chosen
    await service.handle(account, interaction(menu))
    await service.handle(account, interaction(button(provider.sent[-1], "Alpha")))
    returned = state.get_binding(key)
    assert returned and returned.session_id == "SESSION-A"
    await service.handle(account, first)
    await service.handle(account, interaction(first.payload))
    assert state.get_binding(key) == returned
    assert "绑定会话已变化" in provider.sent[-1].text


@pytest.mark.asyncio
async def test_session_button_rejects_recreated_destination(tmp_path: Path) -> None:
    service, provider, state, _, _models = make_service(tmp_path)
    account = cast(IMProvider, provider)
    key = IMBindingKey("qq", provider.bind_id, "c2c", provider.bind_id)
    before = state.get_binding(key)
    await service.handle(account, interaction(MENU_PAYLOAD))
    await service.handle(account, interaction(button(provider.sent[-1], "切换会话")))
    event = interaction(button(provider.sent[-1], "Beta"))
    cast(Any, service._sessions).sessions["SESSION-B"].created_at += timedelta(seconds=1)
    await service.handle(account, event)
    assert state.get_binding(key) == before
    assert "已经不存在" in provider.sent[-1].text


@pytest.mark.asyncio
async def test_model_click_is_once_and_bound_to_its_menu(tmp_path: Path) -> None:
    service, provider, state, _, models = make_service(tmp_path)
    account = cast(IMProvider, provider)
    key = IMBindingKey("qq", provider.bind_id, "c2c", provider.bind_id)
    await service.handle(account, interaction(MENU_PAYLOAD))
    await service.handle(account, interaction(button(provider.sent[-1], "切换模型")))
    page = provider.sent[-1]
    assert page.controls is not None
    first = interaction(page.controls.rows[0][0].payload)
    await service.handle(account, first)
    await service.handle(account, first)
    assert len(models.calls) == 1
    await service.handle(account, interaction(page.controls.rows[1][0].payload))
    assert "当前模型已变化" in provider.sent[-1].text
    state.set_binding(key, "SESSION-B")
    state.set_binding(key, "SESSION-A")
    await service.handle(account, interaction(first.payload))
    assert len(models.calls) == 1
    assert "绑定会话已变化" in provider.sent[-1].text


@pytest.mark.asyncio
async def test_deferred_model_switch_rechecks_route_under_reservation(tmp_path: Path) -> None:
    service, provider, state, _, _models = make_service(tmp_path)
    account = cast(IMProvider, provider)
    key = IMBindingKey("qq", provider.bind_id, "c2c", provider.bind_id)
    manager = MagicMock()
    runtime = MagicMock()
    runtime.try_reserve_session_mutation.return_value.__enter__.side_effect = lambda *_: (
        state.set_binding(key, "SESSION-B")
    )
    service._models = SessionModelService(manager, SessionTurnCoordinator(), runtime)
    await service.handle(account, interaction(MENU_PAYLOAD))
    await service.handle(account, interaction(button(provider.sent[-1], "切换模型")))
    page = provider.sent[-1]
    assert page.controls is not None
    await service.handle(account, interaction(page.controls.rows[0][0].payload))
    runtime.try_reserve_session_mutation.assert_called_once_with("SESSION-A")
    manager.update_model_config.assert_not_called()
    assert provider.sent[-1] is page


@pytest.mark.asyncio
async def test_inflight_ack_cannot_restore_unbound_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, fake, state, coordinator, _models = make_service(tmp_path)
    key = IMBindingKey("qq", fake.bind_id, "c2c", fake.bind_id)
    runtime = IMRuntime(
        router=MagicMock(),
        credentials=MagicMock(),
        resume_base_dir=tmp_path,
        coordinator=coordinator,
        state_store=state,
        control_service=service,
    )
    adapter = QQAdapter(ImCredential("qq", fake.bind_id, "app", "dummy"), tmp_path, state)
    monkeypatch.setattr(adapter, "send", fake.send)
    runtime._providers[("qq", fake.bind_id)] = adapter
    handler = runtime._make_interaction_cb(adapter)
    assert handler
    adapter._on_interaction = handler
    await handler(interaction(MENU_PAYLOAD))
    await handler(interaction(button(fake.sent[-1], "切换会话")))
    clicked = interaction(button(fake.sent[-1], "Beta"))
    started, finish = asyncio.Event(), asyncio.Event()

    async def acknowledge(*_args: object, **_kwargs: object) -> None:
        started.set()
        await finish.wait()

    api = MagicMock()
    api.acknowledge_interaction = AsyncMock(side_effect=acknowledge)
    adapter._api = api
    task = asyncio.create_task(
        adapter._on_interaction_event(
            "INTERACTION_CREATE",
            {
                "id": clicked.interaction_id,
                "type": 11,
                "chat_type": 2,
                "user_openid": fake.bind_id,
                "data": {"resolved": {"button_data": clicked.payload, "button_id": "beta"}},
            },
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    assert await runtime.unbind("qq", fake.bind_id)
    assert state.get_binding(key) is None
    finish.set()
    await task
    await handler(clicked)
    assert state.get_binding(key) is None
    assert state.snapshot()["capabilities"] == []
    assert len(fake.sent) == 2


@pytest.mark.asyncio
async def test_session_pagination_keeps_ids_unique_for_same_prefixes(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, _models = make_service(tmp_path)
    sessions = cast(Any, service._sessions)
    now = datetime.now(UTC)
    sessions.summaries = [
        SimpleNamespace(
            session_id=f"ordinary-{index}",
            title=f"Ordinary {index}",
            updated_at=now,
            created_at=now,
        )
        for index in range(8)
    ] + [
        SimpleNamespace(
            session_id=f"acceptance-059-{kind}-{index}",
            title=f"Acceptance {index}",
            created_at=now,
            updated_at=now,
        )
        for index, kind in enumerate(("image", "pdf", "txt", "image-extra"))
    ]

    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[1][0].payload))
    first_page = provider.sent[-1]
    assert first_page.controls is not None
    next_payload = next(
        action.payload
        for row in first_page.controls.rows
        for action in row
        if action.label == "下一页"
    )
    await service.handle(cast(IMProvider, provider), interaction(next_payload))
    second_page = provider.sent[-1]
    assert second_page.controls is not None
    next_payload = next(
        action.payload
        for row in second_page.controls.rows
        for action in row
        if action.label == "下一页"
    )
    await service.handle(cast(IMProvider, provider), interaction(next_payload))

    third_page = provider.sent[-1]
    assert third_page.text == "选择会话（第 3/3 页）"
    assert third_page.controls is not None
    ids = [action.id for row in third_page.controls.rows for action in row]
    assert len(ids) == len(set(ids))
    assert all(":" not in action_id for action_id in ids)


@pytest.mark.asyncio
async def test_indexed_menu_pages_use_short_lived_cursors_and_recheck_switch_permissions(
    tmp_path: Path,
) -> None:
    service, provider, state, _coordinator, _models = make_service(tmp_path)
    sessions = cast(Any, service._sessions)
    sessions.list = MagicMock(side_effect=AssertionError("must not load every session"))
    index = NavigationIndex(tmp_path)
    now = sessions.sessions["SESSION-B"].created_at
    for i in range(10):
        sid = "SESSION-B" if i == 0 else f"session-{i}"
        row = SessionSummary(
            sid, "Beta" if i == 0 else sid, now, now - timedelta(seconds=i), "default", "test"
        )
        index.upsert(row, tmp_path / f"{sid}.jsonl", None)
    page = MagicMock(wraps=index.page)
    sessions.directory = SimpleNamespace(ensure_current=MagicMock(), page=page)

    async def click(payload: str) -> OutboundContent:
        await service.handle(cast(IMProvider, provider), interaction(payload))
        return provider.sent[-1]

    menu = await click(MENU_PAYLOAD)
    first = await click(button(menu, "切换会话"))
    first_next = button(first, "下一页")
    second = await click(first_next)
    assert second.text == "选择会话（第 2/3 页）"
    assert button(second, "session-4")
    previous = await click(button(second, "上一页"))
    assert previous.text == "选择会话（第 1/3 页）"
    assert button(previous, "Beta")
    assert page.call_count == 3
    assert all(call.kwargs["limit"] == 4 for call in page.call_args_list)
    assert all(call.kwargs["cursor"] for call in page.call_args_list[1:])

    index.remove("session-9")
    changed = await click(first_next)
    assert changed.text == "选择会话（第 1/3 页）"
    assert button(changed, "Beta")
    sessions.is_archived = lambda sid: sid == "SESSION-B"
    rejected = await click(button(changed, "Beta"))
    assert "目标会话已经不存在" in rejected.text
    binding = state.get_binding(IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER"))
    assert binding and binding.session_id == "SESSION-A"


@pytest.mark.asyncio
async def test_session_switch_is_rejected_while_im_reply_is_running(tmp_path: Path) -> None:
    service, provider, state, coordinator, _models = make_service(tmp_path)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[1][0].payload))
    page = provider.sent[-1]
    assert page.controls is not None
    beta_payload = next(
        button.payload for row in page.controls.rows for button in row if "Beta" in button.label
    )
    key = IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER")

    async with coordinator.turn(key):
        await service.handle(cast(IMProvider, provider), interaction(beta_payload))

    assert state.get_binding(key).session_id == "SESSION-A"  # type: ignore[union-attr]
    assert provider.sent[-1].text == "请等待当前回复完成后再切换会话。"


@pytest.mark.asyncio
async def test_menu_switches_model_for_bound_session(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, models = make_service(tmp_path)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][0].payload))
    page = provider.sent[-1]
    assert page.controls is not None
    model_payload = page.controls.rows[0][0].payload

    await service.handle(cast(IMProvider, provider), interaction(model_payload))

    assert len(models.calls) == 1
    assert models.calls[0] == {
        "session_id": "SESSION-A",
        "model": "deepseek/deepseek-v4-pro",
        "reasoning_preset": None,
    }
    assert provider.sent[-1].text == (
        "配置已切换\n模型：deepseek/deepseek-v4-pro\n推理强度：关闭\n下一条回复开始生效。"
    )
    assert provider.sent[-1].controls is None


@pytest.mark.asyncio
async def test_stale_model_menu_cannot_mutate_a_new_binding(tmp_path: Path) -> None:
    service, provider, state, _coordinator, models = make_service(tmp_path)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][0].payload))
    page = provider.sent[-1]
    assert page.controls is not None
    model_payload = page.controls.rows[0][0].payload
    key = IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER")
    state.set_binding(key, "SESSION-B")

    await service.handle(cast(IMProvider, provider), interaction(model_payload))

    assert models.calls == []
    assert provider.sent[-1].text == "当前绑定会话已变化，请重新打开最新菜单。"


@pytest.mark.asyncio
async def test_menu_switches_reasoning_for_bound_session(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, models = make_service(tmp_path)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None

    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][1].payload))
    page = provider.sent[-1]
    assert page.text == "选择推理强度（DeepSeek Flash，第 1/1 页）"
    assert page.controls is not None
    labels = [action.label for row in page.controls.rows for action in row]
    assert labels == ["关闭", "低", "当前 · 高", "最高", "返回"]
    low_payload = next(
        action.payload for row in page.controls.rows for action in row if action.label == "低"
    )

    await service.handle(cast(IMProvider, provider), interaction(low_payload))

    assert models.calls[-1] == {
        "session_id": "SESSION-A",
        "model": None,
        "reasoning_preset": "low",
    }
    assert provider.sent[-1].text == (
        "推理强度已切换\n模型：DeepSeek Flash\n推理强度：低\n下一条回复开始生效。"
    )
    assert provider.sent[-1].controls is None


@pytest.mark.asyncio
async def test_reasoning_menu_paginates_catalog_presets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pagination is independent of which providers are publicly maintained.
    # Keep a six-preset catalog fixture; do not re-expose OpenRouter in production.
    monkeypatch.setattr(
        "agent_bridge.protocols.im.control.public_model_catalog",
        lambda: {
            "providers": [
                {
                    "models": [
                        {
                            "id": "openrouter/openai/gpt-5.6-luna",
                            "reasoning": {
                                "control": "effort",
                                "presets": [
                                    {"id": key, "label": label}
                                    for key, label in (
                                        ("none", "关闭"),
                                        ("low", "低"),
                                        ("medium", "中"),
                                        ("high", "高"),
                                        ("xhigh", "极高"),
                                        ("max", "最高"),
                                    )
                                ],
                            },
                        }
                    ]
                }
            ]
        },
    )
    service, provider, _state, _coordinator, _models = make_service(tmp_path)
    sessions = cast(Any, service._sessions)
    sessions.sessions["SESSION-A"].current_model = "openrouter/openai/gpt-5.6-luna"
    sessions.sessions["SESSION-A"].current_model_config = ModelRuntimeConfig(
        "openrouter/openai/gpt-5.6-luna",
        "medium",
    )

    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][1].payload))
    first_page = provider.sent[-1]
    assert first_page.text == "选择推理强度（openrouter/openai/gpt-5.6-luna，第 1/2 页）"
    assert first_page.controls is not None
    next_payload = next(
        action.payload
        for row in first_page.controls.rows
        for action in row
        if action.label == "下一页"
    )

    await service.handle(cast(IMProvider, provider), interaction(next_payload))

    second_page = provider.sent[-1]
    assert second_page.text == "选择推理强度（openrouter/openai/gpt-5.6-luna，第 2/2 页）"
    assert second_page.controls is not None
    labels = [action.label for row in second_page.controls.rows for action in row]
    assert labels == ["极高", "最高", "上一页", "返回"]


@pytest.mark.asyncio
async def test_fixed_reasoning_menu_is_read_only(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, _models = make_service(tmp_path)
    sessions = cast(Any, service._sessions)
    sessions.sessions["SESSION-A"].current_model = "kimi/kimi-k2.7-code"
    sessions.sessions["SESSION-A"].current_model_config = ModelRuntimeConfig(
        "kimi/kimi-k2.7-code",
        "on",
    )

    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][1].payload))

    page = provider.sent[-1]
    assert page.text == ("当前模型：kimi-k2.7-code\n当前推理强度：固定开启\n固定开启，不可调整")
    assert page.controls is not None
    assert [[action.label for action in row] for row in page.controls.rows] == [["返回"]]


@pytest.mark.asyncio
async def test_reasoning_switch_is_rejected_while_im_reply_is_running(tmp_path: Path) -> None:
    service, provider, _state, coordinator, models = make_service(tmp_path)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][1].payload))
    page = provider.sent[-1]
    assert page.controls is not None
    low_payload = next(
        action.payload for row in page.controls.rows for action in row if action.label == "低"
    )
    key = IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER")

    async with coordinator.turn(key):
        await service.handle(cast(IMProvider, provider), interaction(low_payload))

    assert models.calls == []
    assert provider.sent[-1].text == "请等待当前回复完成后再调整推理强度。"


@pytest.mark.asyncio
async def test_reasoning_switch_is_rejected_while_im_attachment_turn_is_pending(
    tmp_path: Path,
) -> None:
    service, provider, _state, coordinator, models = make_service(tmp_path)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][1].payload))
    page = provider.sent[-1]
    assert page.controls is not None
    low_payload = next(
        action.payload for row in page.controls.rows for action in row if action.label == "低"
    )
    key = IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER")
    reservation = coordinator.reserve_pending_turn(key)

    await service.handle(cast(IMProvider, provider), interaction(low_payload))

    assert models.calls == []
    assert provider.sent[-1].text == "请等待当前回复完成后再调整推理强度。"
    assert coordinator.release_pending_turn(reservation)
    assert not coordinator.release_pending_turn(reservation)


@pytest.mark.asyncio
async def test_stale_reasoning_menu_cannot_mutate_a_new_model(tmp_path: Path) -> None:
    service, provider, _state, _coordinator, models = make_service(tmp_path)
    sessions = cast(Any, service._sessions)
    await service.handle(cast(IMProvider, provider), interaction(MENU_PAYLOAD))
    menu = provider.sent[-1]
    assert menu.controls is not None
    await service.handle(cast(IMProvider, provider), interaction(menu.controls.rows[0][1].payload))
    page = provider.sent[-1]
    assert page.controls is not None
    low_payload = next(
        action.payload for row in page.controls.rows for action in row if action.label == "低"
    )
    sessions.sessions["SESSION-A"].current_model = "openrouter/google/gemini-3.7-flash"
    sessions.sessions["SESSION-A"].current_model_config = ModelRuntimeConfig(
        "openrouter/google/gemini-3.7-flash",
        "medium",
    )

    await service.handle(cast(IMProvider, provider), interaction(low_payload))

    assert models.calls == []
    assert provider.sent[-1].text == "当前模型已变化，请重新打开推理强度菜单。"


def test_state_snapshot_round_trip_preserves_binding_and_capability(tmp_path: Path) -> None:
    key = IMBindingKey("qq", "OPENID-USER", "c2c", "OPENID-USER")
    source = IMStateStore(tmp_path / "source.json")
    source.set_binding(key, "SESSION-A")
    interaction_at = datetime(2026, 8, 23, 1, 2, tzinfo=UTC)
    source.record_interaction(key, interaction_at)
    source.set_capability("qq", "OPENID-USER", "supported")

    restored = IMStateStore(tmp_path / "restored.json")
    restored.replace(source.snapshot())

    binding = restored.get_binding(key)
    assert binding is not None
    assert binding.session_id == "SESSION-A"
    assert binding.last_interaction_at == interaction_at
    assert restored.capability("qq", "OPENID-USER").status == "supported"
