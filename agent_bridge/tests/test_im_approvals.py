from __future__ import annotations

import asyncio
import html
import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, Mock

import pytest
from agent.approvals import ApprovalBroker, CatastrophicActionPolicy
from agent.approvals.models import SessionApprovalMode
from agent.command_runtime.models import CommandApprovalDetails, PendingCommandApproval
from agent.desktop_applications import LaunchDesktopApplicationTool, NativeApplicationLauncher
from agent.desktop_applications.models import PendingApplicationApproval
from agent.filesystem import FilesystemService, ProtectedPathPolicy
from agent.filesystem.models import ApprovalItem, PendingFilesystemApproval
from agent.filesystem.tools import FilesystemOperationTool, RequestFilesystemAccessTool
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.tool_execution_evidence import ToolExecutionEvidenceStore
from agent.system_prompt import IM_QQ_SURFACE
from agent_bridge.protocols.im.approvals import IMApprovalService
from agent_bridge.protocols.im.approvals.rendering import approval_text, markdown_literal
from agent_bridge.protocols.im.approvals.service import PAGE_PAYLOAD
from agent_bridge.protocols.im.content import OutboundContent
from agent_bridge.protocols.im.event import InboundEvent, InboundInteraction
from agent_bridge.protocols.im.provider import IMProvider, OutboundSendResult
from agent_bridge.protocols.im.reply_segments import IMReplyTarget
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    Session,
    Tool,
    ToolRegistry,
)
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
)


class Provider:
    type = "qq"
    bind_id = "owner"

    def __init__(self) -> None:
        self.sent: list[OutboundContent] = []
        self.receipt = OutboundSendResult("delivered", "message", controls="accepted")
        self.block: asyncio.Event | None = None

    async def send(self, content: OutboundContent) -> OutboundSendResult:
        self.sent.append(content)
        if self.block is not None:
            await self.block.wait()
        return self.receipt


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.provider = Provider()
        self.typed_provider = cast(IMProvider, self.provider)
        self.created_at = datetime.now(UTC)
        self.state = IMStateStore(
            tmp_path / "im.json", session_created_at=lambda _sid: self.created_at
        )
        self.key = IMBindingKey("qq", "owner", "c2c", "owner")
        self.state.set_binding(self.key, "session")
        self.exists = True
        self.broker = ApprovalBroker(
            mode_store=SessionMetadataStore(tmp_path / "meta.json"),
            session_exists=lambda _sid: self.exists,
            risk_policy=CatastrophicActionPolicy(path_flavor="windows", home=Path("C:/Users/test")),
        )
        self.service = IMApprovalService(
            self.broker,
            self.state,
            session_title=lambda _sid: "测试会话",
            session_exists=lambda _sid: self.exists,
        )
        self.service.activate(self.typed_provider)
        self.event = InboundEvent(
            event_type="C2C_MESSAGE_CREATE",
            chat_scope="c2c",
            chat_id="owner",
            message_type=0,
            user_id="owner",
            message_id="inbound",
            content="test",
            timestamp=datetime.now(UTC).isoformat(),
        )

    def route(self) -> Any:
        return self.service.run_route(self.typed_provider, self.event, "session", "run")

    def target(self) -> IMReplyTarget:
        binding = self.state.get_binding(self.key)
        assert binding
        return IMReplyTarget(
            binding,
            self.provider,
            self.event,
            "first-input",
            ("qq-origin",),
            (),
            lambda: self.state.matches_binding(binding),
            asyncio.get_running_loop(),
        )

    async def click(self, payload: str) -> None:
        await self.service.handle(self.typed_provider, interaction(payload))

    def button(self, label: str) -> str:
        return button(self.provider.sent[-1], label)


def interaction(payload: str) -> InboundInteraction:
    return InboundInteraction(
        "click-event",
        "INTERACTION_CREATE",
        "c2c",
        "owner",
        "owner",
        payload,
        reply_event_id="dispatch-event",
    )


def button(content: OutboundContent, label: str) -> str:
    assert content.controls is not None, content.text
    return next(a.payload for row in content.controls.rows for a in row if a.label == label)


def request(kind: str = "filesystem") -> Any:
    if kind == "desktop_application":
        return PendingApplicationApproval.create(
            session_id="session",
            run_id="run",
            tool_call_id="call",
            reason="打开测试编辑器",
            details=CommandApprovalDetails(
                cmd="",
                argv=(r"C:\Apps\[test]\editor.exe", "--open", "测试 1", ""),
                workdir=r"C:\work files",
                cwd_source="explicit",
                mode="buffered",
                timeout_seconds=12,
                filesystem_access="unrestricted",
                additional_roots=(),
                host_derived_roots=(),
                network_access="unrestricted",
                interactive=False,
                execution="host_user",
            ),
        )
    if kind == "command":
        return PendingCommandApproval.create(
            session_id="session",
            run_id="run",
            tool_call_id="call",
            reason="读取测试信息",
            details=CommandApprovalDetails(
                cmd="echo test",
                argv=("echo", "test"),
                workdir="C:/work",
                cwd_source="explicit",
                mode="buffered",
                timeout_seconds=10,
                filesystem_access="read_only",
                additional_roots=(),
                host_derived_roots=(),
                network_access="disabled",
                interactive=False,
            ),
        )
    return PendingFilesystemApproval.create(
        session_id="session",
        run_id="run",
        tool_call_id="call",
        reason="读取测试文件",
        items=(ApprovalItem("file", Path("C:/work/test.txt"), "file", frozenset({"read_text"})),),
        actions=(),
    )


async def card(harness: Harness) -> OutboundContent:
    async with asyncio.timeout(3):
        while True:
            for message in harness.provider.sent:
                if message.controls is not None and "等待授权" in message.text:
                    # Let the send receipt activate its token before returning.
                    await asyncio.sleep(0.01)
                    return message
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_qq_computer_grant_targets_this_run_and_can_only_be_issued_once(
    tmp_path: Path,
) -> None:
    from agent.computer_use.approval import request_approval
    from agent.tool_runtime.control import ToolInvocationControl

    h = Harness(tmp_path)

    def propose() -> Any:
        return request_approval(
            h.broker,
            ToolInvocationControl(),
            session_id="session",
            run_id="run",
            tool_call_id="call",
            surface="im:qq",
            review_context=None,
            reason="编辑文档",
            application_id="trusted-id",
            application="Editor",
            window_title="测试窗口",
            operation="act",
            foreground=True,
            screenshot=True,
            actions=[{"type": "click", "x": 5, "y": 8}, {"type": "type_text", "text": "春天"}],
        )

    with h.route():
        waiting = asyncio.create_task(asyncio.to_thread(propose))
        content = await card(h)
        assert "春天" in content.text and "click" in content.text
        assert "会占用前台" in content.text and "测试窗口" in content.text
        assert "trusted-id" not in content.text
        payload = button(content, "本次任务允许同类操作")
        await h.click(payload)
        request = await waiting
        assert h.broker.decision_current(request)
        assert request.decision_source == "user_turn"
        await h.click(payload)
        assert "失效" in h.provider.sent[-1].text
        assert (await asyncio.to_thread(propose)).decision_source == "user_turn"
    assert not h.broker.decision_current(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_lost", [False, True])
async def test_shared_run_proposal_keeps_original_qq_owner_after_desktop_input(
    tmp_path: Path, binding_lost: bool
) -> None:
    h = Harness(tmp_path)
    h.service.set_reply_target("session", "run", h.target())
    proposal = request("command")
    waiting = asyncio.create_task(
        asyncio.to_thread(h.broker.request, proposal, timeout_seconds=2, surface="im:qq")
    )
    initial_card = await card(h)
    allow = button(initial_card, "仅本次允许")
    h.service.set_reply_target("session", "run", None)
    assert h.broker.pending(session_id="session", run_id="run") == (proposal,)
    assert not h.broker.surface_available("session", "run", "im:qq")
    if binding_lost:
        h.state.set_binding(h.key, "another-session")
    await h.click(allow)
    assert (await waiting).approved is (not binding_lost)
    assert proposal.status == ("cancelled" if binding_lost else "approved")


@pytest.mark.asyncio
async def test_qq_route_switched_before_first_notice_cannot_receive_old_request(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    first = h.target()
    later = replace(first, event=replace(h.event, message_id="next"))
    broker = ApprovalBroker()

    def switch(snapshot: dict[str, object]) -> None:
        if snapshot["status"] == "pending":
            service.set_reply_target("session", "run", later)

    broker.add_listener(switch)
    service = IMApprovalService(
        broker, h.state, session_title=lambda _: "测试会话", session_exists=lambda _: True
    )
    service.activate(h.typed_provider)
    service.set_reply_target("session", "run", first)
    req = request("desktop_application")
    result = await asyncio.to_thread(broker.request, req, timeout_seconds=1, surface="im:qq")
    assert not result.approved and req.status == "cancelled"
    assert not h.provider.sent
    assert broker.surface_available("session", "run", "im:qq")
    service.finish_shared_run("session", "run")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["desktop", "next_qq", "unbind", "desktop_to_qq"])
async def test_manual_fallback_uses_original_route_after_interruption(
    tmp_path: Path, change: str
) -> None:
    from agent.approvals.automatic import AutomaticApprovals

    reviewing = threading.Event()
    resume = threading.Event()

    def broken(*_args: object) -> Any:
        reviewing.set()
        resume.wait(3)
        raise ValueError("invalid review")

    h = Harness(tmp_path)
    h.broker.set_session_mode("session", mode="auto_review", expected_version=0)
    h.broker.automatic = AutomaticApprovals(policy=lambda: ("auto_review", 1), review=broken)
    req = request("desktop_application")
    surface = "desktop_chat" if change == "desktop_to_qq" else "im:qq"
    if surface == "im:qq":
        h.service.set_reply_target("session", "run", h.target())
    waiting = asyncio.create_task(
        asyncio.to_thread(h.broker.request, req, timeout_seconds=3, surface=surface)
    )
    try:
        assert await asyncio.to_thread(reviewing.wait, 2)
        assert not h.provider.sent
        if change in {"next_qq", "desktop_to_qq"}:
            target = replace(h.target(), event=replace(h.event, message_id="next"))
            h.service.set_reply_target("session", "run", target)
        else:
            h.service.set_reply_target("session", "run", None)
        if change == "unbind":
            h.state.delete_provider("qq", "owner")
    finally:
        resume.set()
    if change == "unbind":
        assert not (await waiting).approved
        assert not h.provider.sent
    elif change == "desktop_to_qq":
        async with asyncio.timeout(2):
            while req.status != "pending":
                await asyncio.sleep(0.01)
        assert h.broker.decide(
            req.request_id,
            req.cancelled_decision(),
            session_id="session",
            run_id="run",
            expected_kind=req.kind,
            expected_version=req.version,
        )
        assert not (await waiting).approved
        assert not h.provider.sent
    else:
        content = await card(h)
        assert content.reply_to_message_id == "inbound"
        await h.click(button(content, "仅本次允许"))
        assert (await waiting).approved
        assert h.broker.decision_current(req)
        if change == "next_qq":
            h.provider.sent.clear()
            second = asyncio.create_task(
                asyncio.to_thread(h.broker.request, request(), timeout_seconds=2, surface="im:qq")
            )
            next_card = await card(h)
            assert next_card.reply_to_message_id == "next" and next_card.reply_to_event_id is None
            await h.click(button(next_card, "拒绝"))
            assert not (await second).approved
        h.state.delete_provider("qq", "owner")
        assert not h.broker.decision_current(req)
    h.service.finish_shared_run("session", "run")
    assert not h.service.pending_for_update()


@pytest.mark.asyncio
async def test_continuation_only_uses_live_own_binding_and_sends_proactively(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    loop = asyncio.get_running_loop()
    binding = h.state.get_binding(h.key)
    assert binding
    resume = h.service.continuation_route
    with resume(h.typed_provider, binding, "run", loop) as active:
        assert active
        with resume(h.typed_provider, binding, "run", loop) as duplicate:
            assert not duplicate
        waiting = asyncio.create_task(
            asyncio.to_thread(
                h.broker.request, request("desktop_application"), timeout_seconds=2, surface="im:qq"
            )
        )
        content = await card(h)
        assert content.reply_to_message_id is None and content.reply_to_event_id is None
        await h.click(button(content, "仅本次允许"))
        assert (await waiting).approved
    assert not h.broker.surface_available("session", "run", "im:qq")
    other = h.state.set_binding(replace(h.key, chat_id="other"), "session")
    with resume(h.typed_provider, other, "run", loop) as active:
        assert not active
    h.exists = False
    with resume(h.typed_provider, binding, "run", loop) as active:
        assert not active
    h.exists = True
    h.state.set_binding(h.key, "second")
    current = h.state.set_binding(h.key, "session")
    with resume(h.typed_provider, binding, "run", loop) as active:
        assert not active
    h.service.deactivate(h.typed_provider)
    with resume(h.typed_provider, current, "run", loop) as active:
        assert not active


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["filesystem", "command", "desktop_application"])
@pytest.mark.parametrize("approved", [True, False])
async def test_auto_review_error_uses_existing_qq_manual_buttons(
    tmp_path: Path, kind: str, approved: bool
) -> None:
    from agent.approvals.automatic import AutomaticApprovals

    def broken(*_args: object) -> Any:
        raise ValueError("invalid review")

    h = Harness(tmp_path)
    h.broker.set_session_mode("session", mode="auto_review", expected_version=0)
    h.broker.automatic = AutomaticApprovals(policy=lambda: ("auto_review", 1), review=broken)
    req = request(kind)
    with h.route():
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=2, surface="im:qq")
        )
        content = await card(h)
        assert "自动审批出错，请你确认本次操作" in html.unescape(content.text)
        assert not waiting.done()
        payload = button(content, "仅本次允许" if approved else "拒绝")
        await h.click(payload)
        assert (await waiting).approved is approved
        assert req.decision_source == "user_once"
        assert h.broker.mode_state("session").mode == "auto_review"
        await h.click(payload)
        assert "失效" in h.provider.sent[-1].text


@pytest.mark.asyncio
async def test_mode_confirmation_cancel_replay_exit_and_persistence(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    await h.click(PAGE_PAYLOAD)
    assert h.provider.sent[-1].reply_to_event_id == "dispatch-event"
    await h.click(h.button("本会话免授权"))
    confirm = h.button("确认开启")
    assert "host_user" in h.provider.sent[-1].text
    assert "启动桌面应用" in h.provider.sent[-1].text
    assert h.broker.mode_state("session").mode == "per_request"
    await h.click(h.button("取消"))
    await h.click(confirm)
    assert h.broker.mode_state("session").mode == "per_request"
    await h.click(PAGE_PAYLOAD)
    await h.click(h.button("本会话免授权"))
    confirm = h.button("确认开启")
    await h.click(confirm)
    assert h.broker.mode_state("session").mode == "session_auto"
    assert (
        SessionMetadataStore(tmp_path / "meta.json").get("session").approval_mode == "session_auto"
    )
    assert h.broker.mode_state("new-session").mode == "per_request"
    await h.click(PAGE_PAYLOAD)
    await h.click(h.button("每次授权"))
    assert h.broker.mode_state("session").mode == "per_request"
    await h.click(confirm)
    assert h.broker.mode_state("session").mode == "per_request"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["filesystem", "command", "desktop_application"])
@pytest.mark.parametrize("allow", [True, False])
async def test_pending_approval_decision_and_replay(tmp_path: Path, kind: str, allow: bool) -> None:
    h = Harness(tmp_path)
    req = request(kind)
    with h.route():
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=2, surface="im:qq")
        )
        content = await card(h)
        assert content.text_format == "markdown"
        assert content.controls is not None
        assert [len(row) for row in content.controls.rows] == [2, 1]
        if kind == "desktop_application":
            text = html.unescape(content.text)
            assert "启动桌面应用等待授权" in text
            assert r"程序：C:\Apps\[test]\editor.exe" in text
            assert r"工作目录：C:\work files" in text
            assert '参数 1："--open"\n参数 2："测试 1"\n参数 3：""' in text
            assert "非沙箱" in text and "任务结束时不会自动关闭" in text
        payload = button(content, "仅本次允许" if allow else "拒绝")
        await h.click(payload)
        result = await waiting
        assert result.approved is allow
        await asyncio.sleep(0.01)
        notices = [message for message in h.provider.sent if message.controls is None]
        assert len(notices) == 1
        version = req.version
        await h.click(payload)
        assert req.version == version
        assert "失效" in h.provider.sent[-1].text
    assert not h.broker.surface_available("session", "run", "im:qq")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["per_request", "session_auto", "auto_review", "full_access"])
async def test_qq_application_approval_requires_registered_route(
    tmp_path: Path, mode: SessionApprovalMode
) -> None:
    from agent.approvals.automatic import AutomaticApprovals

    h = Harness(tmp_path)
    h.broker.automatic = AutomaticApprovals(
        policy=lambda: (mode, 1), review=lambda *_args: pytest.fail("no valid QQ route")
    )
    req = request("desktop_application")
    with h.broker.run_mode("session", "run", mode):
        result = await asyncio.to_thread(h.broker.request, req, timeout_seconds=1, surface="im:qq")
    assert not result.approved
    assert req.status == "cancelled"
    assert not h.provider.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("high_risk", [False, True])
async def test_qq_application_session_auto_uses_command_risk_without_buttons(
    tmp_path: Path, high_risk: bool
) -> None:
    h = Harness(tmp_path)
    h.broker.set_session_mode("session", mode="session_auto", expected_version=0)
    req = request("desktop_application")
    if high_risk:
        req.details = replace(req.details, argv=("format.com", "C:"))
    with h.route():
        result = await asyncio.to_thread(h.broker.request, req, timeout_seconds=1, surface="im:qq")
        assert result.approved is not high_risk
        assert req.decision_source == ("catastrophic_policy" if high_risk else "session_auto")
        assert not h.provider.sent


@pytest.mark.asyncio
async def test_qq_application_manual_card_identifies_destructive_request(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    req = request("desktop_application")
    req.details = replace(req.details, argv=("format.com", "C:"))
    with h.route():
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=2, surface="im:qq")
        )
        content = await card(h)
        assert "高危请求" in content.text and "格式化" in content.text
        await h.click(button(content, "拒绝"))
        assert not (await waiting).approved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipt",
    [
        OutboundSendResult("delivered", "text-only", controls="omitted"),
        OutboundSendResult("delivered", controls="accepted"),
        OutboundSendResult("unknown"),
        OutboundSendResult("failed"),
    ],
)
async def test_unconfirmed_qq_application_controls_leave_desktop_pending(
    tmp_path: Path, receipt: OutboundSendResult
) -> None:
    h = Harness(tmp_path)
    h.provider.receipt = receipt
    req = request("desktop_application")
    with h.route():
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=2, surface="im:qq")
        )
        content = await card(h)
        assert "桌面原会话" in h.provider.sent[-1].text and "5 分钟" in h.provider.sent[-1].text
        await h.click(button(content, "仅本次允许"))
        assert "失效" in h.provider.sent[-1].text
        assert req.status == "pending" and not waiting.done()
        assert h.broker.decide(
            req.request_id,
            req.cancelled_decision(),
            session_id="session",
            run_id="run",
            expected_kind=req.kind,
            expected_version=req.version,
        )
        assert not (await waiting).approved


@pytest.mark.asyncio
async def test_desktop_wins_and_old_qq_decision_cannot_change_result(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    req = request()
    with h.route():
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=2, surface="im:qq")
        )
        content = await card(h)
        assert h.broker.decide(
            req.request_id,
            req.cancelled_decision(),
            session_id="session",
            run_id="run",
            expected_kind=req.kind,
            expected_version=req.version,
        )
        await h.click(button(content, "仅本次允许"))
        assert not (await waiting).approved
        assert req.status == "denied"


@pytest.mark.asyncio
async def test_mode_switch_while_pending_unblocks_exact_request(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    req = request()
    with h.route():
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=2, surface="im:qq")
        )
        content = await card(h)
        await h.click(button(content, "授权设置"))
        await h.click(h.button("本会话免授权"))
        await h.click(h.button("确认开启"))
        assert (await waiting).approved
        assert req.decision_source == "session_auto"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rebind", "unbind", "replace", "cancel", "delete"])
async def test_route_revocation_and_pending_cleanup(tmp_path: Path, change: str) -> None:
    h = Harness(tmp_path)
    req = request()
    cancelled: list[bool] = []
    with h.route():
        h.service.attach_cancel("session", "run", lambda: cancelled.append(True))
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=0.5, surface="im:qq")
        )
        content = await card(h)
        if change == "rebind":
            h.state.set_binding(h.key, "second")
            h.state.set_binding(h.key, "session")
        elif change == "unbind":
            h.state.delete_provider("qq", "owner")
        elif change == "replace":
            h.service.activate(cast(IMProvider, Provider()))
        elif change == "cancel":
            h.broker.cancel_run("session", "run")
        else:
            h.exists = False
            h.broker.cancel_run("session", "run")
        await h.click(button(content, "仅本次允许"))
        result = await waiting
        assert result is None or not result.approved
        assert req.status in {"cancelled", "expired"}
        assert not h.broker.surface_available("session", "run", "im:qq")
    if change in {"rebind", "unbind", "replace"}:
        assert cancelled == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipt",
    [
        OutboundSendResult("delivered", "text-only", controls="omitted"),
        OutboundSendResult("unknown"),
        OutboundSendResult("failed"),
    ],
)
async def test_failed_controls_never_enable_mode(
    tmp_path: Path, receipt: OutboundSendResult
) -> None:
    h = Harness(tmp_path)
    h.provider.receipt = receipt
    await h.click(PAGE_PAYLOAD)
    payload = button(h.provider.sent[0], "本会话免授权")
    h.provider.receipt = OutboundSendResult("delivered", "ok", controls="accepted")
    await h.click(payload)
    assert h.broker.mode_state("session").mode == "per_request"
    assert not any(
        "确认开启" in a.label
        for msg in h.provider.sent
        if msg.controls
        for row in msg.controls.rows
        for a in row
    )


@pytest.mark.asyncio
async def test_recreated_session_cannot_inherit_old_confirmation(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    await h.click(PAGE_PAYLOAD)
    await h.click(h.button("本会话免授权"))
    confirm = h.button("确认开启")
    h.created_at += timedelta(seconds=1)
    await h.click(confirm)
    assert h.broker.mode_state("session").mode == "per_request"
    h.state.set_binding(h.key, "session")
    await h.click(confirm)
    assert h.broker.mode_state("session").mode == "per_request"
    await h.click(PAGE_PAYLOAD)
    await h.click(h.button("本会话免授权"))
    await h.click(h.button("确认开启"))
    assert h.broker.mode_state("session").mode == "session_auto"


@pytest.mark.asyncio
async def test_callback_before_receipt_and_binding_change_during_send(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    block = asyncio.Event()
    h.provider.block = block
    sending = asyncio.create_task(h.click(PAGE_PAYLOAD))
    while not h.provider.sent:
        await asyncio.sleep(0)
    payload = button(h.provider.sent[0], "本会话免授权")
    assert h.service._tokens.resolve(payload) is None
    h.state.set_binding(h.key, "second")
    h.state.set_binding(h.key, "session")
    block.set()
    await sending
    await h.click(payload)
    assert h.broker.mode_state("session").mode == "per_request"


@pytest.mark.asyncio
async def test_mode_version_conflict_and_wrong_operator(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    await h.click(PAGE_PAYLOAD)
    await h.click(h.button("本会话免授权"))
    payload = h.button("确认开启")
    await h.service.handle(h.typed_provider, replace(interaction(payload), operator_id="other"))
    assert h.broker.mode_state("session").mode == "per_request"
    h.broker.set_session_mode("session", mode="session_auto", expected_version=0)
    h.broker.set_session_mode("session", mode="per_request", expected_version=1)
    await h.click(payload)
    assert h.broker.mode_state("session").mode == "per_request"
    assert "已经变化" in h.provider.sent[-1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["command", "desktop_application"])
async def test_long_request_keeps_desktop_pending_without_qq_allow(
    tmp_path: Path, kind: str
) -> None:
    h = Harness(tmp_path)
    req = request(kind)
    req.details = replace(req.details, argv=(*req.details.argv, "x" * 2000))
    with h.route():
        waiting = asyncio.create_task(
            asyncio.to_thread(h.broker.request, req, timeout_seconds=0.15, surface="im:qq")
        )
        assert await waiting is None
        assert req.status == "expired"
    assert h.provider.sent
    assert all(msg.controls is None for msg in h.provider.sent)
    assert "完整详情" in h.provider.sent[0].text


def test_rendering_is_lossless_and_rejects_ambiguous_controls() -> None:
    snapshot = request("command").to_dict()
    encoded = approval_text(snapshot, "[会话](url)")
    text = html.unescape(encoded)
    assert "echo test" in text and "C:/work" in text
    assert "[会话](url)" in text
    assert "文件权限：只读" in text and "网络权限：关闭" in text
    assert '"argv"' not in text and "\\[" not in text
    assert "\\[" not in encoded and "\\(" not in encoded
    literal = r"C:\Temp\[a](b)\test.txt & <tag> $`*_~!"
    assert html.unescape(markdown_literal(literal)) == literal
    assert "\\[" not in markdown_literal(literal)
    with pytest.raises(ValueError):
        markdown_literal("echo\u202etest")
    with pytest.raises(ValueError):
        approval_text(request().to_dict(), "x" * 2000)


@pytest.mark.parametrize(
    "invalid",
    [
        {"arguments": "one string"},
        {"arguments": ["\u202e"]},
        {"working_directory": ""},
        {"sandboxed": True},
        {"lifecycle": "unknown"},
        {"other_option": "hidden"},
    ],
)
def test_qq_application_disallows_incomplete_display(invalid: dict[str, object]) -> None:
    snapshot = request("desktop_application").to_dict()
    snapshot["details"].update(invalid)
    with pytest.raises(ValueError):
        approval_text(snapshot, "应用")


class FileWorkflowLLM:
    context_window = 128_000

    def __init__(self, target: Path) -> None:
        self.target = target
        self.calls = 0

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("only streaming is expected")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.calls += 1
        if self.calls == 1:
            assert "Use request_filesystem_access for the exact file" in str(request.messages)
            assert "This surface cannot grant" not in str(request.messages)
            args = {
                "reason": "创建临时验收文件",
                "items": [
                    {
                        "item_id": "test",
                        "locator": {"kind": "path", "path": str(self.target.parent)},
                        "root_kind": "directory",
                        "permissions": ["create"],
                    }
                ],
            }
            name = "request_filesystem_access"
        elif self.calls == 2:
            result = next(item for item in reversed(request.messages) if item.get("role") == "tool")
            payload = json.loads(result["content"])
            if payload.get("status") != "granted":
                yield LLMTextDelta("未获授权，不执行。")
                yield LLMTurnDone(stop_reason="end_turn")
                return
            args = {
                "filesystem_scope_id": payload["scopes"][0]["filesystem_scope_id"],
                "relative_path": self.target.name,
                "content": "approved exact write",
            }
            name = "filesystem_write_text"
        else:
            yield LLMTextDelta("已完成测试文件写入。")
            yield LLMTurnDone(stop_reason="end_turn")
            return
        yield LLMToolCallDelta(
            index=0,
            tool_call_id=f"call-{self.calls}",
            tool_name=name,
            args_json_delta=json.dumps(args),
        )
        yield LLMTurnDone(stop_reason="tool_use")


def qq_conversation(
    h: Harness, tmp_path: Path, llm: LanguageModel, tools: list[Tool]
) -> Conversation:
    session = Session.new(
        title="QQ test",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store = JsonlSessionStore(tmp_path / "sessions")
    store.create(session)
    h.state.set_binding(h.key, session.session_id)
    catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    return Conversation(
        session=session,
        store=store,
        llm_client=llm,
        context_manager=NaiveContextManager(),
        catalog=catalog,
        prompt_builder=MarkdownPromptBuilder(
            persona_id=BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
        ),
        prompt_builder_factory=lambda persona_id: MarkdownPromptBuilder(
            persona_id=persona_id, catalog=catalog
        ),
        tool_registry=ToolRegistry(tools),
    )


def start_qq_turn(h: Harness, conversation: Conversation, text: str) -> asyncio.Task[None]:
    destination = h.target().destination_id

    def run() -> None:
        list(
            conversation.stream(
                text, surface=IM_QQ_SURFACE, interaction_destination_id=destination, run_id="run"
            )
        )

    return asyncio.create_task(asyncio.to_thread(run))


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["session_auto", "allow", "deny"])
async def test_qq_conversation_launches_exact_application_only_after_approval(
    tmp_path: Path, decision: str
) -> None:
    h = Harness(tmp_path)
    executable = tmp_path / "Test Editor.exe"
    executable.write_bytes(b"fixture")
    workdir = tmp_path / "work files"
    workdir.mkdir()
    target = {
        "executable_path": str(executable.resolve()),
        "arguments": ["--open", "测试 1", ""],
        "working_directory": str(workdir.resolve()),
    }
    launcher = Mock(spec=NativeApplicationLauncher)
    launcher.validate.return_value = None
    launcher.launch.return_value = {"status": "accepted"}
    evidence = ToolExecutionEvidenceStore(tmp_path / "evidence")
    tool = LaunchDesktopApplicationTool(launcher, h.broker, evidence)
    llm = Mock(spec=LanguageModel)
    llm.context_window = 128_000
    llm.stream.side_effect = [
        iter(
            [
                LLMToolCallDelta(
                    index=0,
                    tool_call_id="launch-1",
                    tool_name=tool.name,
                    args_json_delta=json.dumps({**target, "reason": "打开测试编辑器"}),
                ),
                LLMTurnDone(stop_reason="tool_use"),
            ]
        ),
        iter([LLMTextDelta("已收到处理结果。"), LLMTurnDone(stop_reason="end_turn")]),
    ]
    conversation = qq_conversation(h, tmp_path, llm, [tool])
    session = conversation.session
    if decision == "session_auto":
        h.broker.set_session_mode(session.session_id, mode="session_auto", expected_version=0)
    with h.service.run_route(h.typed_provider, h.event, session.session_id, "run") as active:
        assert active
        waiting = start_qq_turn(h, conversation, "打开测试编辑器")
        if decision != "session_auto":
            content = await card(h)
            text = html.unescape(content.text)
            assert str(executable.resolve()) in text and str(workdir.resolve()) in text
            assert '参数 2："测试 1"' in text and '参数 3：""' in text
            launcher.launch.assert_not_called()
            await h.click(button(content, "仅本次允许" if decision == "allow" else "拒绝"))
        await asyncio.wait_for(waiting, 5)
    if decision == "session_auto":
        assert not h.provider.sent
    (result,) = [event.payload for event in session.events if event.type == "tool_call_result"]
    receipt = json.loads(result["content"])
    assert result["executed"] is (decision != "deny")
    if decision == "deny":
        assert receipt["error_code"] == "approval_denied"
        launcher.launch.assert_not_called()
        return
    launcher.launch.assert_called_once_with(target, ANY)
    assert receipt["status"] == "accepted" and receipt["readiness"] == "not_verified"
    assert receipt["approval_source"] == ("user_once" if decision == "allow" else "session_auto")
    saved = evidence.load(session.session_id, receipt["evidence_ref"])
    assert saved is not None and saved.operation_id == receipt["launch_id"]
    assert json.loads(saved.stdout)["status"] == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.parametrize("automatic", [True, False])
async def test_real_conversation_file_tool_roundtrip_via_qq_control(
    tmp_path: Path, allow: bool, automatic: bool
) -> None:
    h = Harness(tmp_path)
    policy = ProtectedPathPolicy(
        product_roots=((tmp_path / "product").resolve(),), personal_skill_roots=()
    )
    target = tmp_path / "write-test.txt"
    conversation = qq_conversation(
        h,
        tmp_path,
        FileWorkflowLLM(target),
        [
            RequestFilesystemAccessTool(h.broker, policy),
            cast(Tool, FilesystemOperationTool("filesystem_write_text", FilesystemService(policy))),
        ],
    )
    session = conversation.session
    if automatic:
        from agent.approvals.automatic import AutomaticApprovals

        def broken(*_args: object) -> Any:
            raise ValueError("invalid review")

        h.broker.set_session_mode(session.session_id, mode="auto_review", expected_version=0)
        h.broker.automatic = AutomaticApprovals(policy=lambda: ("auto_review", 1), review=broken)
    with h.service.run_route(h.typed_provider, h.event, session.session_id, "run"):
        waiting = start_qq_turn(h, conversation, "创建测试文件")
        content = await card(h)
        assert "新建" in content.text
        assert not target.exists()
        if automatic:
            assert "自动审批出错" in content.text
        await h.click(button(content, "仅本次允许" if allow else "拒绝"))
        await asyncio.wait_for(waiting, 5)
    assert target.exists() is allow
    if allow:
        assert target.read_text(encoding="utf-8") == "approved exact write"
    results = [event for event in session.events if event.type == "tool_call_result"]
    assert len(results) == (2 if allow else 1)
    assert results[0].payload["is_error"] is not allow
    if automatic:
        assert h.broker.mode_state(session.session_id).mode == "auto_review"
