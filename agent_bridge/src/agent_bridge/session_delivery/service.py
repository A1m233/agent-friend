"""Prepared-message delivery using existing session writers and IM providers."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Any

from agent.attachments import AttachmentError
from agent.errors import AgentError
from agent.message_exposure import content_version
from agent.paths import session_delivery_db_path
from agent.runtime import SessionBusyError
from agent.session_delivery import SessionDeliveryStore
from agent.sessions.access.service import ConversationAccessError
from agent.sessions.errors import (
    SessionNotFoundError,
    SessionPersistError,
    SessionWriterConflictError,
)
from agent.sessions.manager import delivered_message_events
from agent.sessions.reading import EventFilter

from ..protocols.im.delivery.once import DeliveryAttempt, deliver_once
from ..protocols.im.state import IMStateReadError

if TYPE_CHECKING:
    from agent.sessions.events import Event

    from ..assembly import BridgeRuntime
    from ..presence import IMPresenceSnapshot
    from ..protocols.im.provider import OutboundSendResult

logger = logging.getLogger(__name__)
_DELIVERY_WORKERS = 4


class _ReceiptClosed(Exception):
    """Pending work changed while its target journal was being verified."""


class SessionDeliveryService:
    def __init__(self, runtime: BridgeRuntime) -> None:
        self.runtime = runtime
        self.store = SessionDeliveryStore(
            session_delivery_db_path(runtime.settings.sessions_dir.parent)
        )
        self.contact_allowed: Callable[[str], bool] = lambda _sid: True
        self.may_introduce: Callable[[str, str], bool] = lambda *_: False
        self.source_was_read: Callable[[str, str, str, str], bool] = lambda *_args: False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._im_thread: threading.Thread | None = None
        self._wake_receipts = threading.Event()
        self._wake_im = threading.Event()
        self._delivery_lock = threading.Lock()
        self.contact_lock = threading.RLock()

    def _presence(self) -> tuple[IMPresenceSnapshot, ...]:
        im = self.runtime.im_runtime
        if im is None:
            return ()
        try:
            return im.presence_snapshots()
        except IMStateReadError:
            logger.warning("Session delivery IM destinations are unavailable")
            return ()

    @staticmethod
    def _is_owner(p: IMPresenceSnapshot) -> bool:
        return p.im_type == "qq" and p.chat_scope == "c2c" and p.chat_id == p.provider_bind_id

    def destinations(self) -> list[dict[str, Any]]:
        return [
            {
                "destination_id": p.destination_id,
                "session_id": p.session_id,
                "channel": p.im_type,
                "recipient": "owner" if self._is_owner(p) else "unverified",
                "online": p.online,
                "proactive_supported": p.im_type == "qq" and p.chat_scope == "c2c",
                "last_user_interaction_at": p.last_interaction_at.isoformat()
                if p.last_interaction_at
                else None,
            }
            for p in self._presence()
        ]

    def submit(self, args: dict[str, Any]) -> dict[str, Any]:
        source = str(args.get("__agent_friend_current_session_id", ""))
        run_id = str(args.get("__agent_friend_run_id", ""))
        call_id = str(args.get("__agent_friend_tool_call_id", ""))
        if not source or not run_id or not call_id:
            raise ConversationAccessError("run_context_missing", "投递只能由当前有效运行发起。")
        if not self.contact_allowed(source):
            raise ConversationAccessError(
                "contact_paused", "自主联系已暂停，请安静结束，不要换通道重试。"
            )
        target = str(args.get("target_session_id", ""))
        if not target:
            if not self.may_introduce(source, run_id):
                raise ConversationAccessError(
                    "target_missing", "请选择 list_conversations 返回的目标会话。"
                )
            if (
                args.get("destination_id")
                or args.get("notify_im")
                or args.get("source_messages")
                or args.get("attachment_asset_ids")
            ):
                raise ConversationAccessError("invalid_intro", "首次招呼只发送问候正文。")
            request = {
                "first_contact": True,
                "source_session_id": source,
                "source_run_id": run_id,
                "target_session_id": "",
                "destination_id": None,
                "content": str(args["content"]),
                "auto_qq": "notify_im" not in args,
            }
            with self.contact_lock:
                if not self.contact_allowed(source):
                    raise ConversationAccessError("contact_paused", "自主联系已暂停。")
                row = self.store.submit(f"{source}:{run_id}:first-contact", request)
                self._wake_receipts.set()
                return self.receipt(row)
        if target == source:
            raise ConversationAccessError(
                "same_conversation", "当前会话直接回复即可，无需跨会话发送。"
            )
        sessions = self.runtime.persistent_session_manager
        if not sessions.exists(target) or sessions.is_archived(target) or sessions.is_inner(target):
            raise ConversationAccessError("target_missing", "目标已不可用，请重新列出会话。")
        if not sessions.exists(source):
            raise ConversationAccessError("source_missing", "来源会话已不存在，不能继续投递。")
        target_created_at = sessions.reader.identity(target).created_at
        destination = args.get("destination_id") if args.get("notify_im") else None
        selected = self._validate_destination(target, str(destination)) if destination else None
        attachments = []
        asset_ids = args.get("attachment_asset_ids", [])
        if asset_ids:
            with self.runtime.persistent_session_manager.reader.snapshot(source) as read:
                known = {asset_id for asset_id in asset_ids if read.has_asset(asset_id)}
            assets = self.runtime.attachment_store
            if assets is None or not set(asset_ids) <= known:
                raise ConversationAccessError(
                    "attachment_unavailable",
                    "只允许使用当前会话已经取得的附件引用，请先读取或生成实际素材。",
                )
            for asset_id in asset_ids:
                assets.verify(asset_id)
                attachments.append(assets.metadata(asset_id).to_dict())
            if destination and (len(attachments) != 1 or attachments[0]["kind"] != "image"):
                raise ConversationAccessError(
                    "im_attachment_unsupported", "IM 当前支持单张图片；请仅向会话投递其它附件。"
                )
        request = {
            "source_session_id": source,
            "source_run_id": run_id,
            "target_session_id": target,
            "content": str(args["content"]),
            "destination_id": destination,
            "attachments": attachments,
        }
        if refs := args.get("source_messages"):
            if not isinstance(refs, list) or len(refs) > 8:
                raise ConversationAccessError("invalid_sources", "最多关联八条已读取消息。")
            by_session: dict[str, list[str]] = {}
            for ref in refs:
                if not isinstance(ref, dict) or set(ref) != {"session_id", "message_id"}:
                    raise ConversationAccessError(
                        "invalid_sources", "来源需要精确session_id和message_id。"
                    )
                sid, mid = ref["session_id"], ref["message_id"]
                if not isinstance(sid, str) or not isinstance(mid, str) or not sessions.exists(sid):
                    raise ConversationAccessError("source_missing", "来源消息不可用，请重新读取。")
                by_session.setdefault(sid, []).append(mid)
            for sid, ids in by_session.items():
                with self.runtime.persistent_session_manager.reader.snapshot(sid) as read:
                    events = {
                        e.uuid: e for _, e in read.events(EventFilter(ids=tuple(ids)), limit=8)
                    }
                    for mid in ids:
                        event = events.get(mid)
                        if event is None or not self.source_was_read(
                            source, sid, mid, content_version(str(event.payload.get("content", "")))
                        ):
                            raise ConversationAccessError(
                                "source_not_read",
                                "来源未读取或已变化，请先用read_conversation读取原消息。",
                            )
            request["source_messages"] = refs
        if (
            "notify_im" not in args
            and sessions.is_inner(source)
            and (not attachments or (len(attachments) == 1 and attachments[0]["kind"] == "image"))
        ):
            request["auto_qq"] = True
            selected = self._preferred_qq(target)
            request["destination_id"] = selected.destination_id if selected else None
        with self._publishing_attachments(request):
            row = self.store.submit(
                f"{source}:{run_id}:{call_id}",
                request,
                im_binding_id=self._binding_id(selected, target_created_at),
                target_created_at=target_created_at,
            )
        self._wake_receipts.set()
        return self.receipt(row)

    @staticmethod
    def _binding_id(selected: IMPresenceSnapshot | None, created_at: datetime) -> str | None:
        if selected is None or selected.session_created_at != created_at:
            return None
        return selected.binding_id

    def _preferred_qq(self, target: str) -> IMPresenceSnapshot | None:
        return max(
            (p for p in self._presence() if p.session_id == target and self._is_owner(p)),
            key=lambda p: (
                p.online,
                p.last_interaction_at.isoformat() if p.last_interaction_at else "",
                p.destination_id,
            ),
            default=None,
        )

    @staticmethod
    def receipt(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row[k] for k in ("delivery_id", "conversation_state", "im_state", "error")}

    def _validate_destination(self, target: str, destination: str) -> IMPresenceSnapshot:
        found = next(
            (
                p
                for p in self._presence()
                if p.destination_id == destination and p.session_id == target
            ),
            None,
        )
        if not found or not self._is_owner(found):
            raise ConversationAccessError(
                "binding_changed", "通知去向不再属于此用户会话，请重新发现绑定；不要猜测接收者。"
            )
        return found

    def start(self) -> None:
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, args=(False,), daemon=True, name="SessionDelivery"
            )
            self._im_thread = threading.Thread(
                target=self._loop, args=(True,), daemon=True, name="SessionDeliveryIM"
            )
            self._thread.start()
            self._im_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake_receipts.set()
        self._wake_im.set()
        if self._thread:
            self._thread.join()
            self._thread = None
        if self._im_thread:
            self._im_thread.join()
            self._im_thread = None

    def _loop(self, send: bool) -> None:
        wake = self._wake_im if send else self._wake_receipts
        # Serialize writes per session and network I/O per destination. A slow cold
        # journal or a platform timeout occupies only one of the bounded workers.
        inflight: dict[str, Future[bool]] = {}
        after = 0

        def advance(row: dict[str, Any]) -> bool:
            self._deliver(row)
            saved = self.store.get(row["delivery_id"])
            if send:
                return bool(saved["im_state"] != "pending")
            return bool(saved["conversation_state"] != "queued")

        def wake_next(completed: Future[bool]) -> None:
            if completed.exception() is None and completed.result():
                wake.set()

        with ThreadPoolExecutor(
            max_workers=_DELIVERY_WORKERS, thread_name_prefix=threading.current_thread().name
        ) as pool:
            while not self._stop.is_set():
                wake.clear()
                for key in tuple(inflight):
                    if inflight[key].done():
                        try:
                            inflight.pop(key).result()
                        except Exception:
                            logger.exception("prepared delivery worker failed")
                try:
                    for row in self.store.ready_heads(
                        send=send, after=after, limit=_DELIVERY_WORKERS
                    ):
                        if self._stop.is_set() or len(inflight) == _DELIVERY_WORKERS:
                            break
                        request = row["request"]
                        key = request["destination_id"] if send else request["target_session_id"]
                        if key not in inflight:
                            after = row["sequence"]
                            inflight[key] = pool.submit(advance, row)
                            inflight[key].add_done_callback(wake_next)
                    if not send:
                        self._drain_feedback()
                except Exception:
                    logger.exception("prepared message delivery failed")
                wake.wait(1)

    def deliver_pending(self) -> None:
        if not self._delivery_lock.acquire(blocking=False):
            return
        try:
            self._drain(send=False)
            self._drain(send=True)
            self._drain_feedback()
        finally:
            self._delivery_lock.release()

    def _drain(self, *, send: bool) -> None:
        for row in self.store.pending_stage(send=send):
            if self._stop.is_set():
                return
            self._deliver(row)

    def _drain_feedback(self) -> None:
        for row in self.store.pending_feedback():
            if self._stop.is_set():
                return
            self._report_failure(row)

    def _deliver(self, row: dict[str, Any]) -> None:
        if row["conversation_state"] == "queued" and row["request"].get("first_contact"):
            with self.contact_lock:
                self._deliver_ready(row)
        else:
            self._deliver_ready(row)

    def _resolve_first_target(self, row: dict[str, Any]) -> bool:
        """Resolve at delivery time. A newly published conversation already contains its greeting."""
        manager = self.runtime.persistent_session_manager
        did = row["delivery_id"]
        request = row["request"]
        with manager.creation_lock:
            active = manager.list(navigation=True)
            # A crash may have published the greeting before the outbox pinned its target.
            if manager.exists(did):
                target = did
            elif active:
                target = active[0].session_id
            elif manager.list(archived=True, navigation=True):
                return False
            else:
                persona = self.runtime.catalog.find_by_name(self.runtime.default_persona)
                events = delivered_message_events(
                    did, request["content"], request["source_session_id"], request["source_run_id"]
                )
                target = manager.create(
                    persona.name,
                    self.runtime.default_model,
                    persona_id=persona.id,
                    session_id=did,
                    initial_events=tuple(events),
                ).session_id
            target_created_at = manager.reader.identity(target).created_at
            selected = self._preferred_qq(target) if request["auto_qq"] else None
            self.store.bind_first_target(
                did,
                target,
                selected.destination_id if selected else None,
                self._binding_id(selected, target_created_at),
                target_created_at,
            )
            return True

    def _deliver_ready(self, row: dict[str, Any]) -> None:
        expected = row["conversation_state"]
        row = self.store.get(row["delivery_id"], include_identity=True)
        if row["conversation_state"] != expected:
            return
        if row["conversation_state"] != "queued" and not (
            row["conversation_state"] == "committed" and row["im_state"] == "pending"
        ):
            return
        request = row["request"]
        did = row["delivery_id"]

        def close(reason: str, state: str) -> None:
            if expected == "queued":
                self._recover_receipt(row)
            current = self.store.get(did)
            self.store.update(
                did,
                expected_im_state=row["im_state"],
                conversation_state=state
                if current["conversation_state"] == "queued"
                else current["conversation_state"],
                im_state="cancelled" if current["im_state"] == "pending" else current["im_state"],
                error=reason,
            )

        repair = row["im_state"] in {"delivered", "unknown", "sending"}
        if not repair and not self.contact_allowed(request["source_session_id"]):
            close("contact_paused", "cancelled")
            return
        if not repair and not self.runtime.persistent_session_manager.exists(
            request["source_session_id"]
        ):
            close("source_missing", "cancelled")
            return
        # A possibly delivered IM still needs its eventual conversation copy.
        # Expiry bounds new external sends, not persistence of an existing send.
        if datetime.now(UTC) >= datetime.fromisoformat(row["expires_at"]) and row[
            "im_state"
        ] not in {"delivered", "unknown", "sending"}:
            close("delivery_expired", "expired")
            return
        runtime = self.runtime
        if request.get("first_contact") and not request["target_session_id"]:
            if runtime.agent_runtime is None:
                return
            if repair:
                if not runtime.persistent_session_manager.exists(did):
                    close("legacy_target_unresolved", "failed")
                    return
                self.store.bind_first_target(did, did, None)
            elif not self._resolve_first_target(row):
                close("only_archived_conversations", "cancelled")
                return
            row = self.store.get(did, include_identity=True)
            request = row["request"]
        target = request["target_session_id"]
        try:
            manager = runtime.persistent_session_manager
            if (
                not manager.exists(target)
                or manager.is_archived(target)
                or manager.is_inner(target)
            ):
                raise ConversationAccessError("target_missing", "目标会话已不可用。")
            if row["conversation_state"] == "queued":
                self._commit_conversation(row)
            else:
                self._deliver_im(row)
        except SessionPersistError:
            logger.warning("delivery_waiting_for_storage delivery_id=%s", did, exc_info=True)
        except (ConversationAccessError, SessionNotFoundError, AgentError, AttachmentError) as exc:
            close(str(exc), "failed")
        except ValueError as exc:
            if str(exc) != "history_changed":
                raise
            logger.debug("delivery_snapshot_changed delivery_id=%s", did)

    @contextmanager
    def _publishing_attachments(self, request: dict[str, Any]) -> Iterator[None]:
        refs = request.get("attachments", [])
        if not refs:
            yield
            return
        assets = self.runtime.attachment_store
        if assets is None:
            raise AttachmentError("attachment_unavailable", "附件原件不可用。")
        with assets.publishing(ref["asset_id"] for ref in refs):
            yield

    def _commit_conversation(self, row: dict[str, Any]) -> None:
        runtime = self.runtime
        if runtime.agent_runtime is None:
            return
        request = row["request"]
        did, target = row["delivery_id"], request["target_session_id"]

        @contextmanager
        def guard() -> Iterator[None]:
            with self.contact_lock:
                current = self.store.get(did)
                repair = current["im_state"] in {"delivered", "unknown", "sending"}
                if (
                    self._stop.is_set()
                    or current["conversation_state"] != "queued"
                    or (
                        not repair
                        and (
                            not self.contact_allowed(request["source_session_id"])
                            or datetime.now(UTC) >= datetime.fromisoformat(current["expires_at"])
                        )
                    )
                ):
                    raise _ReceiptClosed()
                manager = runtime.persistent_session_manager
                # The target writer already owns this session. Recheck inside that lease.
                if row["target_created_at"] and manager.reader.identity(target).created_at != (
                    datetime.fromisoformat(row["target_created_at"])
                ):
                    raise ConversationAccessError("target_missing", "目标会话已不可用。")
                if manager.is_archived(target):
                    raise ConversationAccessError("target_missing", "目标会话已归档。")
                yield
                if runtime.notification_service is not None:
                    runtime.notification_service.on_prepared_message(
                        target,
                        did,
                        request["content"],
                        datetime.fromisoformat(row["created_at"]),
                    )
                self.store.update(
                    did,
                    conversation_state="committed",
                    message_id=f"delivery-{did}",
                    error=current["error"] if repair else None,
                )

        def receive(*, active: bool) -> None:
            started = monotonic()
            try:
                with self._publishing_attachments(request):
                    runtime.persistent_session_manager.append_delivered_message(
                        target,
                        delivery_id=did,
                        content=request["content"],
                        source_session_id=request["source_session_id"],
                        source_run_id=request["source_run_id"],
                        attachments=request.get("attachments", []),
                        during_execution=active,
                        receipt_guard=guard,
                    )
            except _ReceiptClosed:
                return
            self._wake_receipts.set()
            self._wake_im.set()
            logger.info(
                "delivery_received delivery_id=%s target=%s active=%s duration_ms=%.1f queue_ms=%.1f",
                did,
                target,
                active,
                (monotonic() - started) * 1000,
                (datetime.now(UTC) - datetime.fromisoformat(row["created_at"])).total_seconds()
                * 1000,
            )

        def on_owner() -> None:
            try:
                receive(active=True)
            except Exception:
                # The durable row remains retryable. A receipt cannot fail the target run.
                logger.exception("delivery_owner_receipt_failed delivery_id=%s", did)

        try:
            with runtime.agent_runtime.try_reserve_session_mutation(target):
                receive(active=False)
        except SessionBusyError:
            if row["im_state"] not in {"delivered", "unknown", "sending"}:
                self.store.update(did, error="awaiting_session_writer")
            runtime.agent_runtime.offer_session_receipt(target, did, on_owner)
        except SessionWriterConflictError:
            self.store.update(did, error="awaiting_session_writer")

    def _received_message(self, row: dict[str, Any], *, active: bool) -> Event | None:
        request, did = row["request"], row["delivery_id"]
        manager = self.runtime.persistent_session_manager
        target = request["target_session_id"] or (did if request.get("first_contact") else "")
        if not target or not manager.exists(target):
            return None
        expected = delivered_message_events(
            did,
            request["content"],
            request["source_session_id"],
            request["source_run_id"],
            request.get("attachments"),
        )
        with manager.reader.snapshot(target) as read:
            for item in expected:
                fact = read.event(item.uuid, active=active)
                if (
                    fact is None
                    or fact.type != item.type
                    or fact.payload != item.payload
                    or fact.meta.get("message_source") != item.meta["message_source"]
                    or fact.meta.get("run_id") != item.meta["run_id"]
                ):
                    return None
        return fact

    def cancel_source(self, source: str) -> None:
        with self.contact_lock:
            for row in self.store.pending_stage(send=False):
                if row["request"]["source_session_id"] == source:
                    self._recover_receipt(row)
            self.store.cancel_source(source)

    def _recover_receipt(self, row: dict[str, Any]) -> None:
        fact = self._received_message(row, active=False)
        if fact is not None:
            did = row["delivery_id"]
            if not row["request"]["target_session_id"] and row["request"].get("first_contact"):
                self.store.bind_first_target(did, did, None)
            self.store.update(did, conversation_state="committed", message_id=fact.uuid)

    def _deliver_im(self, row: dict[str, Any]) -> None:
        from ..protocols.im.content import OutboundImage

        im = self.runtime.im_runtime
        if im is None or row["im_state"] != "pending" or row["conversation_state"] != "committed":
            return
        request, did = row["request"], row["delivery_id"]

        def reject(reason: str) -> None:
            self.store.update(did, expected_im_state="pending", im_state="failed", error=reason)

        fact = (
            self._received_message(row, active=True)
            if row["message_id"] == f"delivery-{did}"
            else None
        )
        if fact is None:
            reject("delivery_identity_mismatch")
            return
        binding_id = row["im_binding_id"]
        if not binding_id or not row["target_created_at"]:
            reject("binding_changed")
            return
        created_at = datetime.fromisoformat(row["target_created_at"])
        try:
            selected = self._validate_destination(
                request["target_session_id"], request["destination_id"]
            )
        except ConversationAccessError as exc:
            reject(exc.code)
            return
        if binding_id != self._binding_id(selected, created_at):
            reject("binding_changed")
            return
        if not selected.online:
            self.store.update(did, expected_im_state="pending", error="provider_unavailable")
            return

        def settle(result: OutboundSendResult) -> None:
            # These runtime preflight failures occur before the first provider send.
            # Partial sends and uncertain results remain terminal to avoid duplicates.
            retry = (
                result.outcome == "failed"
                and result.provider_message_id is None
                and result.error_kind in {"provider_unavailable", "runtime_stopped"}
            )
            with self.contact_lock:
                paused = retry and self.store.get(did)["error"] == "contact_paused"
                self.store.update(
                    did,
                    im_state=("cancelled" if paused else "pending") if retry else result.outcome,
                    provider_receipt=result.provider_message_id,
                    error="contact_paused" if paused else result.error_kind,
                )

        def claim() -> bool:
            with self.contact_lock:
                current = self.store.get(did)
                return (
                    self.contact_allowed(request["source_session_id"])
                    and datetime.now(UTC) < datetime.fromisoformat(current["expires_at"])
                    and self.store.claim_im(did)
                )

        started = monotonic()
        with self._publishing_attachments(request):
            refs = request.get("attachments", [])
            image = None
            if refs:
                if self.runtime.attachment_store is None:
                    raise AttachmentError("attachment_unavailable", "附件原件不可用。")
                image = OutboundImage(
                    self.runtime.attachment_store.verify(refs[0]["asset_id"]),
                    refs[0]["display_name"],
                )

            deliver_once(
                [DeliveryAttempt(claim, settle, retry_settlement=True)],
                lambda: im.send_proactive(
                    request["destination_id"],
                    fact.payload["content"],
                    text_format="markdown",
                    can_send=lambda: (
                        self.contact_allowed(request["source_session_id"])
                        and self.store.get(did)["error"] != "contact_paused"
                        and datetime.now(UTC) < datetime.fromisoformat(row["expires_at"])
                        and self.runtime.persistent_session_manager.exists(
                            request["target_session_id"]
                        )
                        and not self.runtime.persistent_session_manager.is_archived(
                            request["target_session_id"]
                        )
                    ),
                    image=image,
                    prepared_event_uuid=row["message_id"],
                    expected_binding_id=binding_id,
                    expected_created_at=created_at,
                ),
            )
        logger.info(
            "delivery_im_attempt delivery_id=%s duration_ms=%.1f",
            did,
            (monotonic() - started) * 1000,
        )

    def _report_failure(self, row: dict[str, Any]) -> None:
        if row["feedback_state"] != "pending" or self.runtime.agent_runtime is None:
            return
        request, did = row["request"], row["delivery_id"]
        source = request["source_session_id"]
        manager = self.runtime.persistent_session_manager
        if not manager.exists(source) or manager.is_archived(source) or manager.is_inner(source):
            # Inner activity already receives its receipts in the next wake snapshot.
            self.store.update(did, feedback_state="unavailable")
            return
        conversation = (
            "已写入目标会话" if row["conversation_state"] == "committed" else "未写入目标会话"
        )
        im_status = {
            "delivered": "IM 已发送",
            "unknown": "IM 发送结果未知，请先核实是否收到再决定重发",
            "not_requested": "未请求 IM 通知",
        }.get(row["im_state"], "IM 未发送")
        reason = {
            "delivery_expired": "等待投递已超过有效期",
            "binding_changed": "原来的通知绑定已变化",
            "interrupted_send": "发送过程中运行时中断，未取得确认",
            "send_timeout": "发送确认超时",
            "partial_delivery": "部分内容已发送，剩余内容未确认",
            "contact_paused": "主动联系已暂停",
        }.get(row["error"], row["error"] or "投递失败")
        content = (
            f"系统投递状态更新（{row['created_at']} 提交）\n\n"
            f"{conversation}；{im_status}。原因：{reason}。\n\n"
            f"原消息：{request['content'][:200]}"
        )
        feedback_id = f"{did}-feedback"
        try:
            with self.runtime.agent_runtime.try_reserve_session_mutation(source):
                manager.append_delivered_message(
                    source,
                    delivery_id=feedback_id,
                    content=content,
                    source_session_id=source,
                    source_run_id=request["source_run_id"],
                )
                if self.runtime.notification_service is not None:
                    self.runtime.notification_service.on_prepared_message(
                        source,
                        feedback_id,
                        content,
                        datetime.fromisoformat(row["created_at"]),
                    )
                self.store.update(did, feedback_state="delivered")
        except (SessionBusyError, SessionWriterConflictError):
            return
        except (SessionNotFoundError, AgentError):
            self.store.update(did, feedback_state="unavailable")
