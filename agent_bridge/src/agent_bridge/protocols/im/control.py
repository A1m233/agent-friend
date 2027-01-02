"""IM-only menu interactions for session and model switching."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from weakref import ReferenceType, ref

from agent.sessions.navigation.index import DirectoryCursorError, DirectoryPage
from agent.sessions.reading import SessionState
from llm_providers.model_identity import is_custom_model_reference

from agent import SessionManager, SessionNotFoundError, SessionSummary
from llm_providers import ModelRuntimeConfig, public_model_catalog

from ...errors import map_exception
from ...session_models import SessionModelConflict, SessionModelService
from .approvals import IMApprovalService
from .approvals.service import PAGE_PAYLOAD
from .content import OutboundAction, OutboundContent, OutboundControls
from .coordinator import IMBindingBusyError, IMBindingCoordinator
from .dispatch_guard import dispatch_allowed, dispatch_guard
from .event import InboundInteraction
from .provider import IMProvider
from .state import IMBindingKey, IMSessionBinding, IMStateStore

__all__ = ["MENU_PAYLOAD", "IMControlService", "menu_controls"]

MENU_PAYLOAD = "af:menu:v1"
_TOKEN_PREFIX = "af:ctl:v1:"
_PAGE_SIZE = 4

ControlActionKind = Literal[
    "menu",
    "session_page",
    "model_page",
    "reasoning_page",
    "switch_session",
    "switch_model",
    "switch_reasoning",
]


@dataclass(frozen=True)
class _ControlAction:
    kind: ControlActionKind
    key: IMBindingKey
    target: str = ""
    page: int = 0
    cursor: str | None = None
    watermark: str | None = None
    binding: IMSessionBinding | None = None
    provider: ReferenceType[IMProvider] | None = None
    target_created_at: datetime | None = None
    expected_config: ModelRuntimeConfig | None = None


@dataclass(frozen=True)
class _TokenEntry:
    action: _ControlAction
    expires_at: float


class _ControlTokenRegistry:
    def __init__(self, *, ttl_seconds: float = 600.0, max_items: int = 4096) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_items = max_items
        self._entries: dict[str, _TokenEntry] = {}
        self._clicks: dict[tuple[IMBindingKey, str], float] = {}
        self._lock = threading.RLock()

    def issue(self, action: _ControlAction) -> str:
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            while len(self._entries) >= self._max_items:
                oldest = min(self._entries, key=lambda item: self._entries[item].expires_at)
                self._entries.pop(oldest, None)
            token = secrets.token_urlsafe(12)
            self._entries[token] = _TokenEntry(
                action=action,
                expires_at=now + self._ttl_seconds,
            )
        return f"{_TOKEN_PREFIX}{token}"

    def resolve(self, payload: str) -> _ControlAction | None:
        if not payload.startswith(_TOKEN_PREFIX):
            return None
        token = payload.removeprefix(_TOKEN_PREFIX)
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            entry = self._entries.get(token)
        if entry is None or entry.expires_at <= now:
            return None
        return entry.action

    def claim_click(self, key: IMBindingKey, interaction_id: str) -> bool:
        """Keep a mutation's event identity for at least the remaining token lifetime."""
        if not interaction_id:
            return False
        click = (key, interaction_id)
        with self._lock:
            now = time.monotonic()
            while self._clicks:
                oldest = next(iter(self._clicks))
                if self._clicks[oldest] > now:
                    break
                del self._clicks[oldest]
            if click in self._clicks or len(self._clicks) >= self._max_items:
                return False
            self._clicks[click] = now + self._ttl_seconds
            return True

    def _prune(self, now: float) -> None:
        expired = [token for token, entry in self._entries.items() if entry.expires_at <= now]
        for token in expired:
            self._entries.pop(token, None)


def menu_controls() -> OutboundControls:
    return OutboundControls(
        rows=(
            (
                OutboundAction(
                    id="agent-friend-menu",
                    label="☰ 菜单",
                    visited_label="菜单已打开",
                    payload=MENU_PAYLOAD,
                    style="default",
                ),
            ),
        )
    )


class IMControlService:
    def __init__(
        self,
        sessions: SessionManager,
        state_store: IMStateStore,
        coordinator: IMBindingCoordinator,
        model_service: SessionModelService,
        catalog: Callable[[], dict[str, Any]] | None = None,
        approvals: IMApprovalService | None = None,
    ) -> None:
        self._sessions = sessions
        self._state = state_store
        self._coordinator = coordinator
        self._models = model_service
        self._catalog = catalog or public_model_catalog
        self._tokens = _ControlTokenRegistry()
        self._approvals = approvals

    async def handle(self, provider: IMProvider, event: InboundInteraction) -> None:
        if self._approvals is not None and await self._approvals.handle(provider, event):
            return
        key = IMBindingKey(
            im_type=provider.type,
            provider_bind_id=provider.bind_id,
            chat_scope=event.chat_scope,
            chat_id=event.chat_id,
        )
        if (
            event.chat_scope != "c2c"
            or event.operator_id != event.chat_id
            or event.chat_id != provider.bind_id
            or not dispatch_allowed()
        ):
            return

        action = (
            _ControlAction("menu", key)
            if event.payload == MENU_PAYLOAD
            else self._tokens.resolve(event.payload)
        )
        if action is None or action.key != key:
            await self._send_text(
                provider,
                key,
                "这个菜单已经过期，请从最新回复重新打开。",
            )
            return

        if action.kind in {"switch_session", "switch_model", "switch_reasoning"}:
            binding = action.binding
            if action.provider is None or action.provider() is not provider:
                return
            if not self._tokens.claim_click(key, event.interaction_id):
                return
            if binding is None or not self._state.matches_binding(binding):
                await self._send_text(provider, key, "当前绑定会话已变化，请重新打开最新菜单。")
                return
            if action.kind == "switch_session":
                await self._switch_session(provider, binding, action)
            else:
                with dispatch_guard(lambda: self._state.matches_binding(binding)):
                    await self._switch_config(provider, binding, action)
            return

        # Browsing an old menu is allowed. The *new* page belongs to the
        # binding at this click, including any keyboard-free fallback.
        current = self._state.get_binding(key)
        if current is None or not self._state.matches_binding(current):
            await self._send_text(provider, key, "还没有选择会话，请先在桌面端完成选择。")
            return
        with dispatch_guard(lambda: self._state.matches_binding(current)):
            if action.kind == "menu":
                await self._send_main_menu(provider, current)
            elif action.kind == "session_page":
                await self._send_session_page(provider, current, action)
            elif action.kind == "model_page":
                await self._send_model_page(provider, current, action.page)
            elif action.kind == "reasoning_page":
                await self._send_reasoning_page(provider, current, action.page)

    async def _send_main_menu(self, provider: IMProvider, binding: IMSessionBinding) -> None:
        key = binding.key
        current = self._bound_session(binding)
        if current is None:
            await self._send_text(
                provider,
                key,
                "还没有选择会话，请先在 agent-friend 的“接入 IM”窗口完成选择。",
            )
            return
        catalog = self._catalog()
        title = self._display_title(current.session_id, current.initial_title)
        config = current.current_model_config
        reasoning_label = _reasoning_label(config.model_id, config.reasoning_preset, catalog)
        text = (
            f"当前会话：{title}\n当前模型：{_model_label(config.model_id, catalog)}\n"
            f"当前推理强度：{reasoning_label}"
        )
        approval_rows: tuple[tuple[OutboundAction, ...], ...] = ()
        if self._approvals is not None:
            text += f"\n当前授权：{self._approvals.mode_summary(current.session_id)}"
            approval_rows = (
                (
                    OutboundAction(
                        id="approval-settings",
                        label="授权设置",
                        visited_label="已打开",
                        payload=PAGE_PAYLOAD,
                    ),
                ),
            )
        controls = OutboundControls(
            rows=(
                (
                    self._token_button("switch-model", "切换模型", key, "model_page"),
                    self._token_button(
                        "switch-reasoning",
                        "调整推理强度",
                        key,
                        "reasoning_page",
                    ),
                ),
                (self._token_button("switch-session", "切换会话", key, "session_page"),),
                *approval_rows,
            )
        )
        await self._send(provider, key, text, controls)

    def _session_page(self, action: _ControlAction) -> tuple[int, DirectoryPage]:
        directory = self._sessions.directory
        if directory is not None:
            directory.ensure_current()
            if action.cursor:
                try:
                    page = directory.page(scope="active", limit=_PAGE_SIZE, cursor=action.cursor)
                    if page.watermark == action.watermark:
                        return action.page, page
                except DirectoryCursorError:
                    pass
            # A menu can outlive the directory generation or a reorder. Do not
            # show page numbers from the old view alongside a new selection.
            return 0, directory.page(scope="active", limit=_PAGE_SIZE)
        sessions = self._sessions.list(archived=False)
        number = min(max(action.page, 0), max(0, (len(sessions) - 1) // _PAGE_SIZE))
        start = number * _PAGE_SIZE
        return number, DirectoryPage(
            sessions[start : start + _PAGE_SIZE], None, None, "", len(sessions)
        )

    async def _send_session_page(
        self,
        provider: IMProvider,
        current: IMSessionBinding,
        action: _ControlAction,
    ) -> None:
        key = current.key
        page, sessions = await asyncio.to_thread(self._session_page, action)
        assert sessions.total is not None
        total_pages = max(1, (sessions.total + _PAGE_SIZE - 1) // _PAGE_SIZE)
        rows: list[tuple[OutboundAction, ...]] = []
        for summary in sessions.items:
            prefix = "当前 · " if current.session_id == summary.session_id else ""
            rows.append(
                (
                    self._token_button(
                        _session_button_id(summary.session_id),
                        _truncate(f"{prefix}{summary.title}", 28),
                        key,
                        "switch_session",
                        target=summary.session_id,
                        binding=current,
                        provider=provider,
                        target_created_at=summary.created_at,
                    ),
                )
            )
        nav: list[OutboundAction] = []
        if page > 0:
            nav.append(
                self._token_button(
                    "session-prev",
                    "上一页",
                    key,
                    "session_page",
                    page=page - 1,
                    cursor=sessions.prev_cursor,
                    watermark=sessions.watermark,
                )
            )
        if page + 1 < total_pages:
            nav.append(
                self._token_button(
                    "session-next",
                    "下一页",
                    key,
                    "session_page",
                    page=page + 1,
                    cursor=sessions.next_cursor,
                    watermark=sessions.watermark,
                )
            )
        nav.append(self._token_button("session-back", "返回", key, "menu"))
        rows.append(tuple(nav))
        await self._send(
            provider,
            key,
            f"选择会话（第 {page + 1}/{total_pages} 页）",
            OutboundControls(rows=tuple(rows)),
        )

    async def _send_model_page(
        self,
        provider: IMProvider,
        binding: IMSessionBinding,
        page: int,
    ) -> None:
        key = binding.key
        models = _model_options(self._catalog())
        total_pages = max(1, (len(models) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(max(page, 0), total_pages - 1)
        start = page * _PAGE_SIZE
        current = self._bound_session(binding)
        if current is None:
            await self._send_text(provider, key, "目标会话已经不存在，请重新打开菜单选择。")
            return
        rows: list[tuple[OutboundAction, ...]] = []
        for model_id, label in models[start : start + _PAGE_SIZE]:
            prefix = "当前 · " if current.current_model == model_id else ""
            rows.append(
                (
                    self._token_button(
                        f"model-{secrets.token_hex(4)}",
                        _truncate(f"{prefix}{label}", 28),
                        key,
                        "switch_model",
                        target=model_id,
                        binding=binding,
                        provider=provider,
                        expected_config=current.current_model_config,
                    ),
                )
            )
        nav: list[OutboundAction] = []
        if page > 0:
            nav.append(self._token_button("model-prev", "上一页", key, "model_page", page=page - 1))
        if page + 1 < total_pages:
            nav.append(self._token_button("model-next", "下一页", key, "model_page", page=page + 1))
        nav.append(self._token_button("model-back", "返回", key, "menu"))
        rows.append(tuple(nav))
        await self._send(
            provider,
            key,
            f"选择模型（第 {page + 1}/{total_pages} 页）",
            OutboundControls(rows=tuple(rows)),
        )

    async def _send_reasoning_page(
        self,
        provider: IMProvider,
        binding: IMSessionBinding,
        page: int,
    ) -> None:
        key = binding.key
        current = self._bound_session(binding)
        if current is None:
            await self._send_text(provider, key, "目标会话已经不存在，请重新打开菜单选择。")
            return
        config = current.current_model_config
        catalog = self._catalog()
        control, presets = _reasoning_options(config.model_id, catalog)
        current_label = _reasoning_label(config.model_id, config.reasoning_preset, catalog)
        if not any(reference == config.model_id for reference, _ in _model_options(catalog)):
            await self._send_text(provider, key, "当前模型已不可用，请重新选择模型。")
            return
        if control in {"fixed", "unsupported"}:
            state_text = "固定开启，不可调整" if control == "fixed" else "不支持调整"
            await self._send(
                provider,
                key,
                f"当前模型：{_model_label(config.model_id, catalog)}\n当前推理强度：{current_label}\n{state_text}",
                OutboundControls(
                    rows=((self._token_button("reasoning-back", "返回", key, "menu"),),)
                ),
            )
            return

        total_pages = max(1, (len(presets) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(max(page, 0), total_pages - 1)
        start = page * _PAGE_SIZE
        rows: list[tuple[OutboundAction, ...]] = []
        for preset_id, label in presets[start : start + _PAGE_SIZE]:
            prefix = "当前 · " if preset_id == config.reasoning_preset else ""
            rows.append(
                (
                    self._token_button(
                        f"reasoning-{secrets.token_hex(4)}",
                        _truncate(f"{prefix}{label}", 28),
                        key,
                        "switch_reasoning",
                        target=preset_id,
                        binding=binding,
                        provider=provider,
                        expected_config=config,
                    ),
                )
            )
        nav: list[OutboundAction] = []
        if page > 0:
            nav.append(
                self._token_button(
                    "reasoning-prev",
                    "上一页",
                    key,
                    "reasoning_page",
                    page=page - 1,
                )
            )
        if page + 1 < total_pages:
            nav.append(
                self._token_button(
                    "reasoning-next",
                    "下一页",
                    key,
                    "reasoning_page",
                    page=page + 1,
                )
            )
        nav.append(self._token_button("reasoning-back", "返回", key, "menu"))
        rows.append(tuple(nav))
        await self._send(
            provider,
            key,
            f"选择推理强度（{_model_label(config.model_id, catalog)}，第 {page + 1}/{total_pages} 页）"
            + (
                "\n以下为建议值，是否支持取决于服务；自由输入请在桌面端设置。"
                if is_custom_model_reference(config.model_id)
                else ""
            ),
            OutboundControls(rows=tuple(rows)),
        )

    async def _switch_session(
        self,
        provider: IMProvider,
        binding: IMSessionBinding,
        action: _ControlAction,
    ) -> None:
        key = binding.key
        session_id = action.target
        catalog = self._catalog()
        try:
            async with self._coordinator.try_mutation(key):
                session = self._sessions.reader.state(session_id)
                if (
                    session.created_at != action.target_created_at
                    or session.origin_kind in {"inner_world", "scheduled_task"}
                    or self._sessions.is_archived(session_id)
                ):
                    raise SessionNotFoundError(session_id)
                with self._state.binding_guard(binding) as matches:
                    if not matches or not dispatch_allowed():
                        return
                    selected = self._state.set_binding(
                        key, session_id, expected_created_at=action.target_created_at
                    )
        except IMBindingBusyError:
            await self._send_text(provider, key, "请等待当前回复完成后再切换会话。")
            return
        except SessionNotFoundError:
            await self._send_text(provider, key, "目标会话已经不存在，请重新打开菜单选择。")
            return

        summary = self._summary(session_id)
        title = summary.title if summary is not None else session.initial_title
        updated_at = (
            summary.updated_at.astimezone().strftime("%Y-%m-%d %H:%M") if summary else "暂无"
        )
        answer = self._sessions.reader.latest(session_id, "assistant_message")
        preview = _truncate(str(answer.payload.get("content", "")), 80) if answer else "暂无"
        with dispatch_guard(lambda: self._state.matches_binding(selected)):
            await self._send_text(
                provider,
                key,
                "已切换会话\n"
                f"标题：{title}\n"
                f"模型：{_model_label(session.current_model, catalog)}\n"
                f"最近活跃：{updated_at}\n"
                f"最近回复：{preview}",
            )

    async def _switch_config(
        self,
        provider: IMProvider,
        binding: IMSessionBinding,
        action: _ControlAction,
    ) -> None:
        key = binding.key
        reasoning = action.kind == "switch_reasoning"
        expected = action.expected_config
        if expected is None:
            return
        model_id = expected.model_id if reasoning else action.target
        catalog = self._catalog()
        if not any(reference == model_id for reference, _ in _model_options(catalog)):
            await self._send_text(provider, key, "所选模型已不可用，请重新打开菜单选择。")
            return

        def check_config() -> bool:
            # Called after session mutation reservation, before the model change.
            if not dispatch_allowed():
                return False
            current = self._sessions.reader.state(binding.session_id)
            return current.current_model_config == expected

        try:
            async with self._coordinator.try_mutation(key):
                config = await asyncio.to_thread(
                    self._models.update,
                    binding.session_id,
                    model=None if reasoning else action.target,
                    reasoning_preset=action.target if reasoning else None,
                    expected_created_at=binding.session_created_at,
                    can_apply=check_config,
                )
        except IMBindingBusyError:
            message = (
                "请等待当前回复完成后再调整推理强度。"
                if reasoning
                else "请等待当前回复完成后再切换模型。"
            )
            await self._send_text(provider, key, message)
            return
        except SessionModelConflict:
            message = (
                "当前模型已变化，请重新打开推理强度菜单。"
                if reasoning
                else "当前模型已变化，请重新打开模型菜单。"
            )
            await self._send_text(provider, key, message)
            return
        except Exception as exc:
            error = map_exception(exc)
            label = "推理强度" if reasoning else "模型"
            await self._send_text(provider, key, f"{label}没有切换：{error.message}")
            return
        switched = "推理强度已切换" if reasoning else "配置已切换"
        await self._send_text(
            provider,
            key,
            f"{switched}\n"
            f"模型：{_model_label(config.model_id, catalog)}\n"
            f"推理强度：{_reasoning_label(config.model_id, config.reasoning_preset, catalog)}\n"
            "下一条回复开始生效。",
        )

    def _token_button(
        self,
        action_id: str,
        label: str,
        key: IMBindingKey,
        kind: ControlActionKind,
        *,
        target: str = "",
        page: int = 0,
        cursor: str | None = None,
        watermark: str | None = None,
        binding: IMSessionBinding | None = None,
        provider: IMProvider | None = None,
        target_created_at: datetime | None = None,
        expected_config: ModelRuntimeConfig | None = None,
    ) -> OutboundAction:
        payload = self._tokens.issue(
            _ControlAction(
                kind=kind,
                key=key,
                target=target,
                page=page,
                cursor=cursor,
                watermark=watermark,
                binding=binding,
                provider=ref(provider) if provider is not None else None,
                target_created_at=target_created_at,
                expected_config=expected_config,
            )
        )
        return OutboundAction(
            id=action_id,
            label=label,
            visited_label="已选择",
            payload=payload,
            style=(
                "primary"
                if kind in ("switch_session", "switch_model", "switch_reasoning")
                else "default"
            ),
        )

    def _bound_session(self, binding: IMSessionBinding) -> SessionState | None:
        try:
            return self._sessions.reader.state(binding.session_id)
        except SessionNotFoundError:
            return None

    def _summary(self, session_id: str) -> SessionSummary | None:
        try:
            return self._sessions.summary(session_id)
        except SessionNotFoundError:
            return None

    def _display_title(self, session_id: str, fallback: str) -> str:
        summary = self._summary(session_id)
        return summary.title if summary is not None else fallback

    async def _send_text(self, provider: IMProvider, key: IMBindingKey, text: str) -> None:
        await self._send(provider, key, text, None)

    @staticmethod
    async def _send(
        provider: IMProvider,
        key: IMBindingKey,
        text: str,
        controls: OutboundControls | None,
    ) -> None:
        if not dispatch_allowed():
            return
        await provider.send(
            OutboundContent(
                chat_id=key.chat_id,
                chat_scope=key.chat_scope,
                text=text,
                # QQ only renders inline keyboards reliably on Markdown messages.
                # Keep control-free notices as plain text to preserve their literal text.
                text_format="markdown" if controls is not None else "plain_text",
                controls=controls,
            )
        )


def _model_options(catalog: dict[str, Any]) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for provider in catalog.get("providers", []):
        if not isinstance(provider, dict):
            continue
        for model in provider.get("models", []):
            if isinstance(model, dict):
                model_id = str(model.get("id", ""))
                if model_id:
                    result.append((model_id, str(model.get("label", model_id))))
    return result


def _model_label(model_id: str, catalog: dict[str, Any]) -> str:
    for reference, label in _model_options(catalog):
        if reference == model_id:
            return label
    return "自定义模型（已不可用）" if is_custom_model_reference(model_id) else model_id


def _reasoning_options(model_id: str, catalog: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    for provider in catalog.get("providers", []):
        if not isinstance(provider, dict):
            continue
        for model in provider.get("models", []):
            if not isinstance(model, dict) or str(model.get("id", "")) != model_id:
                continue
            reasoning = model.get("reasoning")
            if not isinstance(reasoning, dict):
                return "unsupported", []
            control = str(reasoning.get("control", "unsupported"))
            presets: list[tuple[str, str]] = []
            for preset in reasoning.get("presets", []):
                if not isinstance(preset, dict):
                    continue
                preset_id = str(preset.get("id", ""))
                if preset_id:
                    presets.append((preset_id, str(preset.get("label", preset_id))))
            return control, presets
    return "unsupported", []


def _reasoning_label(model_id: str, preset_id: str, catalog: dict[str, Any]) -> str:
    _control, presets = _reasoning_options(model_id, catalog)
    for candidate_id, label in presets:
        if candidate_id == preset_id:
            return label
    if is_custom_model_reference(model_id):
        return "服务默认" if preset_id == "none" else preset_id.removeprefix("effort:")
    return preset_id


def _session_button_id(session_id: str) -> str:
    """Build a QQ-safe stable ID without leaking or truncating the session ID."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    return f"session-{digest}"


def _truncate(value: str, limit: int) -> str:
    normalized = " ".join(value.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: max(0, limit - 1)] + "…"
