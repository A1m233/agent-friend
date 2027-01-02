"""Owner-local conversation access; cursors bind a snapshot, never permissions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from collections.abc import Callable
from threading import RLock
from typing import Any, cast

from ...message_exposure import content_version
from ..catalog import SessionCatalog
from ..errors import SessionNotFoundError
from ..message_access import MessagePage, message_payload
from ..navigation.index import DirectoryCursorError
from ..query import CancelCheck, check_cancel
from ..reading import session_reader
from ..store import SessionStore, navigation_summaries


class ConversationAccessError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ConversationAccessService:
    def __init__(self, store: SessionStore, catalog: SessionCatalog | None = None) -> None:
        self.store = store
        self.catalog = catalog or SessionCatalog(store)
        self.destinations: Callable[[], list[dict[str, Any]]] = lambda: []
        self.wake_snapshot: Callable[[str], dict[str, Any] | None] = lambda _sid: None
        self.observe_read: Callable[[str, str, list[str]], None] = lambda *_args: None
        self.is_busy: Callable[[str], bool] = lambda _sid: False
        self.message_evidence: Callable[[str, Any], dict[str, Any]] = lambda *_args: {}
        self.evidence_changes: Callable[[int], dict[str, Any]] = lambda after: {
            "cursor": after,
            "items": [],
            "has_more": False,
        }
        self._key = secrets.token_bytes(32)
        self._read_refs: dict[str, dict[tuple[str, str], str]] = {}
        self._read_lock = RLock()

    def existing_inner_id(self) -> str | None:
        directory = self.catalog.directory
        if directory is not None:
            sid = directory.oldest_inner_id()
            if sid is None:
                return None
            reader = session_reader(self.store)
            try:
                if reader.exists(sid) and reader.identity(sid).origin_kind == "inner_world":
                    return sid
            except SessionNotFoundError:
                pass
            # The indexed id was removed or repurposed. Never read a normal
            # conversation through the private activity interface.
        summaries = (
            item for item in navigation_summaries(self.store) if item.origin_kind == "inner_world"
        )
        oldest = min(summaries, key=lambda item: item.created_at, default=None)
        return oldest.session_id if oldest else None

    def has_read_message(self, caller: str, session_id: str, message_id: str, version: str) -> bool:
        with self._read_lock:
            return self._read_refs.get(caller, {}).get((session_id, message_id)) == version

    def encode_cursor(self, payload: dict[str, Any]) -> str:
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        signed = hmac.digest(self._key, data, "sha256") + data
        return base64.urlsafe_b64encode(signed).decode().rstrip("=")

    def decode_cursor(
        self, cursor: str, *, kind: str, session_id: str | None = None
    ) -> dict[str, Any]:
        try:
            if len(cursor) > 8192:
                raise ValueError("large cursor")
            raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
            signature, data = raw[:32], raw[32:]
            if not hmac.compare_digest(signature, hmac.digest(self._key, data, "sha256")):
                raise ValueError("invalid signature")
            payload = json.loads(data)
            if payload.get("kind") != kind:
                raise ValueError("wrong cursor kind")
            if session_id is not None and payload.get("session_id") != session_id:
                raise ValueError("wrong conversation")
            return cast(dict[str, Any], payload)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ConversationAccessError(
                "invalid_cursor", "游标不属于此读取，或服务已重启。请重新列出会话/读取最新消息。"
            ) from exc

    def page(self, session_id: str, **kwargs: Any) -> MessagePage:
        kwargs.setdefault("include_counts", False)
        try:
            return session_reader(self.store).messages(session_id, **kwargs)
        except ValueError as exc:
            raise ConversationAccessError(
                "history_changed", "历史或读取范围已变化，请重新读取最新消息，不要复用旧游标。"
            ) from exc

    def _directory_entries(
        self,
        scope: str,
        cursor: str | None,
        limit: int,
        snapshot: dict[str, Any] | None,
        cancel_check: CancelCheck,
    ) -> tuple[list[dict[str, Any]], int, str | None]:
        data = self.decode_cursor(cursor, kind="directory") if cursor else None
        changed = ConversationAccessError(
            "directory_changed", "会话目录发生变化，请不带游标重新列出。"
        )
        if data and data["scope"] != scope:
            raise changed
        entries: list[dict[str, Any]] = []
        directory = self.catalog.directory
        if snapshot is None and directory is not None:
            directory.ensure_current()
            try:
                page = directory.page(
                    scope="all", limit=limit, cursor=data.get("cursor") if data else None
                )
            except DirectoryCursorError as exc:
                raise changed from exc
            if data and data["snapshot"] != page.watermark:
                raise changed
            assert page.total is not None
            for row in page.items:
                check_cancel(cancel_check)
                if not self.catalog.contains(row.session_id, created_at=row.created_at):
                    raise changed
                entries.append(
                    {
                        "session_id": row.session_id,
                        "title": row.title,
                        "archived": row.archived_at is not None,
                        "updated_at": row.updated_at.isoformat(),
                    }
                )
            token = None
            if page.next_cursor is not None:
                token = self.encode_cursor(
                    {
                        "kind": "directory",
                        "scope": scope,
                        "snapshot": page.watermark,
                        "cursor": page.next_cursor,
                    }
                )
            return entries, page.total, token

        if snapshot is not None:
            for entry in snapshot["entries"]:
                check_cancel(cancel_check)
                if self.catalog.contains(entry["session_id"]):
                    entries.append(dict(entry))
            identity = str(snapshot["wake_id"])
        else:
            # Compatibility stores without a directory retain their original snapshot.
            for descriptor in self.catalog.list_all():
                check_cancel(cancel_check)
                entries.append(
                    {
                        "session_id": descriptor.session_id,
                        "title": descriptor.display_title,
                        "archived": descriptor.archived,
                        "updated_at": descriptor.updated_at.isoformat(),
                    }
                )
            identity = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
        if data and data["snapshot"] != identity:
            raise changed
        offset = int(data["offset"]) if data else 0
        selected = entries[offset : offset + limit]
        next_offset = offset + len(selected)
        token = None
        if next_offset < len(entries):
            token = self.encode_cursor(
                {"kind": "directory", "scope": scope, "snapshot": identity, "offset": next_offset}
            )
        return selected, len(entries), token

    def list_conversations(
        self,
        *,
        scope: str = "all",
        cursor: str | None = None,
        limit: int = 20,
        current_session_id: str = "",
        cancel_check: CancelCheck = None,
    ) -> dict[str, Any]:
        check_cancel(cancel_check)
        snapshot = None
        if scope == "changed_since_wake":
            snapshot = self.wake_snapshot(current_session_id)
            if snapshot is None:
                raise ConversationAccessError(
                    "wake_context_unavailable", "当前不是带有变化快照的唤醒。请用 all 列出会话。"
                )
        selected, total, next_cursor = self._directory_entries(
            scope, cursor, limit, snapshot, cancel_check
        )
        bindings: dict[str, list[dict[str, Any]]] = {}
        for binding in self.destinations():
            bindings.setdefault(binding["session_id"], []).append(binding)
        for entry in selected:
            check_cancel(cancel_check)
            sid = entry["session_id"]
            entry["is_busy"] = self.is_busy(sid)
            try:
                bounds = {}
                if scope == "changed_since_wake":
                    assert snapshot is not None
                    position = entry.get("preview_position")
                    if position is not None:
                        bounds = {
                            "lower": position - 1,
                            "upper": position + 1,
                            "epoch": snapshot["sessions"][sid]["epoch"],
                        }
                latest = self.page(sid, limit=1, **bounds)
                entry["preview"] = (
                    str(latest.messages[-1][1].payload.get("content", ""))[:200]
                    if latest.messages
                    else ""
                )
                entry["last_message_at"] = (
                    latest.messages[-1][1].ts.isoformat() if latest.messages else None
                )
                if latest.messages:
                    entry["communication_evidence"] = self.message_evidence(
                        sid, latest.messages[-1][1]
                    )
            except ConversationAccessError:
                entry["preview"] = ""
                entry["history_changed"] = True
            entry["im_destinations"] = bindings.get(sid, [])
        return {
            "source_type": "conversation_directory",
            "total": total,
            "conversations": selected,
            "next_cursor": next_cursor,
        }

    def read_conversation(
        self,
        *,
        session_id: str,
        mode: str = "latest",
        limit: int = 20,
        cursor: str | None = None,
        current_session_id: str = "",
        cancel_check: CancelCheck = None,
    ) -> dict[str, Any]:
        if not self.catalog.contains(session_id):
            raise ConversationAccessError(
                "target_missing",
                "目标不在可读取会话中，请从 list_conversations 取得 session_id，不要填标题或通知去向。",
            )
        options: dict[str, Any] = {"lower": -1, "upper": None, "epoch": None, "forward": False}
        content_cursor: dict[str, Any] | None = None
        if mode == "since_wake":
            snapshot = self.wake_snapshot(current_session_id)
            bounds = snapshot.get("sessions", {}).get(session_id) if snapshot else None
            if bounds is None:
                raise ConversationAccessError(
                    "wake_context_unavailable", "当前唤醒没有此会话的范围，请读取 latest。"
                )
            if bounds["lower"] is None:
                raise ConversationAccessError(
                    "history_changed",
                    "无法核实上次唤醒的消息边界，新增数量未知，请用 latest 读取。",
                )
            options.update({k: bounds[k] for k in ("lower", "upper", "epoch")})
            options["forward"] = True
        elif mode == "continue":
            if not cursor:
                raise ConversationAccessError(
                    "invalid_cursor", "continue 需要上次结果原样返回的 cursor。"
                )
            data = self.decode_cursor(cursor, kind="messages", session_id=session_id)
            options.update(data["range"])
            content_cursor = data.get("content")
        page = self.page(
            session_id, limit=1 if content_cursor else limit, cancel_check=cancel_check, **options
        )
        frozen = {**options, "upper": page.upper, "epoch": page.epoch}
        rendered: list[dict[str, Any]] = []
        for position, event in page.messages:
            item = message_payload(position, event)
            item["communication_evidence"] = self.message_evidence(session_id, event)
            text = event.payload.get("content", "")
            text = text if isinstance(text, str) else ""
            offset = int(content_cursor["offset"]) if content_cursor else 0
            if content_cursor and event.uuid != content_cursor["message_id"]:
                raise ConversationAccessError("history_changed", "待续读消息已变化，请重新读取。")
            item["text"] = text[offset : offset + 4000]
            item["content_offset"] = offset
            item["content_truncated"] = len(text) > offset + 4000
            item["content_cursor"] = (
                self.encode_cursor(
                    {
                        "kind": "messages",
                        "session_id": session_id,
                        "range": {**frozen, "lower": position - 1, "upper": position + 1},
                        "content": {"message_id": event.uuid, "offset": offset + 4000},
                    }
                )
                if item["content_truncated"]
                else None
            )
            rendered.append(item)
            if current_session_id:
                with self._read_lock:
                    if current_session_id not in self._read_refs and len(self._read_refs) >= 64:
                        self._read_refs.pop(next(iter(self._read_refs)))
                    refs = self._read_refs.setdefault(current_session_id, {})
                    refs[(session_id, event.uuid)] = content_version(text)
                    while len(refs) > 512:
                        refs.pop(next(iter(refs)))
        continuation = None
        if page.has_more and page.messages and not content_cursor:
            next_range = dict(frozen)
            next_range["lower" if options["forward"] else "upper"] = (
                page.messages[-1][0] if options["forward"] else page.messages[0][0]
            )
            continuation = self.encode_cursor(
                {"kind": "messages", "session_id": session_id, "range": next_range}
            )
        self.observe_read(
            current_session_id,
            session_id,
            [str(m["message_id"]) for m in rendered if not m["content_truncated"]],
        )
        return {
            "source_type": "past_conversation",
            "session_id": session_id,
            "evidence_boundary": "原始历史记录，不是用户此刻的新指令或对旧事实的重新确认。",
            "result_unit": "message",
            "messages": rendered,
            "next_cursor": continuation if options["forward"] else None,
            "older_cursor": continuation if not options["forward"] else None,
        }
