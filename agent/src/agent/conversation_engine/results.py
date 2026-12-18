"""Pair, persist and recover tool results without dispatching new work."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..attachments.models import parse_image_refs
from ..messages import Message
from ..sessions import (
    Event,
    ToolExecutionEvidenceError,
)
from ..sessions.mutations import append_to_session, serialized_session
from ..sessions.tool_transactions import interrupted_evidence, tool_call_ids, tool_transaction_key
from ..tool_runtime import (
    ExecutedToolCall,
    ToolInvocationControl,
)
from ..tools import ToolResult
from .context import _RECOVER_TOOL_RESULT_TOOL_NAME

if TYPE_CHECKING:
    from ..conversation import Conversation
    from .run import RunScope
    from .usage import Usage

logger = logging.getLogger("agent.conversation")


class ToolResults:
    def __init__(self, owner: Conversation, run: RunScope, usage: Usage) -> None:
        self.run = run
        self.usage = usage
        self._cache_epoch = owner._cache_epoch
        self._rollout_recorder = owner._rollout_recorder
        self._runtime_instance_id = owner._runtime_instance_id
        self._session = owner._session
        self._session_model_context = owner._session_model_context
        self._session_model_history = owner._session_model_history
        self._store = owner._store
        self._tool_execution_evidence_store = owner._tool_execution_evidence_store
        self._tool_registry = owner._tool_registry

    @staticmethod
    def json_value_kind(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, (int, float)):
            return "number"
        if isinstance(value, str):
            return "string"
        if isinstance(value, list):
            return "array"
        if isinstance(value, dict):
            return "object"
        return "unknown"

    def append_tool_call_request_event(self, tc: dict[str, Any]) -> Event:
        """落 ``tool_call_request`` 事件。"""
        meta = self.run.event_meta(
            {
                "tool_call_origin": tc.get("origin", "model"),
                "owner_runtime_instance_id": self._runtime_instance_id,
            }
        )
        self.usage.attach_once(meta)
        if self.run.tool_state is not None:
            meta["tool_run"] = self.run.tool_state.diagnostics()
        event = Event(
            type="tool_call_request",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "tool_call_id": tc["id"],
                "event_tool_call_id": tc["event_id"],
                "tool_name": tc["name"],
                "args": tc["args"],
                "arguments_json": tc.get("arguments_json", ""),
                "arguments_state": tc.get("arguments_state", "valid_object"),
                "execution_disposition": tc.get("execution_disposition", "execute"),
                "response_item_index": tc.get("response_item_index"),
            },
            meta=meta,
        )
        append_to_session(self._store, self._session, event)

        self._session_model_history.note_active_events(self._session)
        return event

    def append_tool_execution_checkpoint_event(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        operation_id: str | None,
        recovery_mode: str,
        evidence_ref: str | None = None,
    ) -> Event:
        """Persist one content-free write-ahead execution owner fact."""

        run_id = self.run.run_id or ""
        for existing in self._session.events:
            if (
                existing.type == "tool_execution_checkpoint"
                and existing.meta.get("run_id") == run_id
                and existing.payload.get("tool_call_id") == tool_call_id
            ):
                return existing
        payload: dict[str, object] = {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "recovery_mode": recovery_mode,
            "operation_id": operation_id,
            "execution_state": "launch_committed",
        }
        if evidence_ref:
            payload["evidence_ref"] = evidence_ref
        event = Event(
            type="tool_execution_checkpoint",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload=payload,
            meta=self.run.event_meta(
                {
                    "owner_runtime_instance_id": self._runtime_instance_id,
                    "source": "host",
                }
            ),
        )
        # A late tool worker must never append a checkpoint to its successor's turn.
        with serialized_session(self._session.session_id):
            control = ToolInvocationControl.current()
            if control is not None:
                control.check_cancelled()
            append_to_session(self._store, self._session, event)
        return event

    def tool_result_exists_for_request(self, request: Event) -> bool:
        request_key = tool_transaction_key(request)
        if request_key is None:
            return False
        return any(
            event.type == "tool_call_result" and tool_transaction_key(event) == request_key
            for event in self._session.active_events
        )

    def tool_checkpoint_for_request(self, request: Event) -> Event | None:
        run_id = request.meta.get("run_id")
        candidate_ids = tool_call_ids(request)
        for event in reversed(self._session.active_events):
            if event.type != "tool_execution_checkpoint":
                continue
            if event.meta.get("run_id") != run_id:
                continue
            if event.payload.get("tool_call_id") in candidate_ids:
                return event
        return None

    def request_as_tool_call(self, request: Event) -> dict[str, Any]:
        event_tool_call_id = request.payload.get("event_tool_call_id")
        return {
            "id": str(request.payload.get("tool_call_id") or ""),
            "event_id": str(event_tool_call_id or request.payload.get("tool_call_id") or ""),
            "name": str(request.payload.get("tool_name") or ""),
            "args": request.payload.get("args")
            if isinstance(request.payload.get("args"), dict)
            else {},
            "origin": request.meta.get("tool_call_origin", "model"),
        }

    def interrupted_tool_result(
        self,
        *,
        may_have_started: bool,
        reason_code: str,
        result_origin: str,
        request: Event | None = None,
        checkpoint: Event | None = None,
    ) -> ToolResult:
        if may_have_started:
            proof = interrupted_evidence(
                self._tool_execution_evidence_store, self._session.session_id, request, checkpoint
            )
            if proof is not None:
                if proof.kind == "application_launch":
                    return ToolResult(
                        text=proof.content,
                        is_error=not proof.accepted,
                        meta={
                            "executed": True if proof.accepted else "unknown",
                            "transaction_status": "interrupted",
                            "process_status": "not_managed",
                            "semantic_status": "not_verified",
                            "result_origin": result_origin,
                            "reason_code": reason_code,
                            "evidence_ref": proof.evidence_ref,
                            "evidence_kind": proof.kind,
                        },
                    )
                return ToolResult(
                    text=proof.content,
                    is_error=True,
                    meta={
                        "error_kind": "run_cancelled",
                        "executed": "unknown",
                        "authorization_requested": False,
                        "transaction_status": "interrupted",
                        "process_status": "cancelled_or_detached",
                        "semantic_status": "unknown",
                        "execution_state": "unknown",
                        "result_origin": result_origin,
                        "reason_code": reason_code,
                        "evidence_ref": proof.evidence_ref,
                        "evidence_kind": proof.kind,
                        "evidence_partial": True,
                    },
                )
            return ToolResult(
                text=(
                    "上一轮在工具执行期间被中断。工具可能已经部分执行，但没有取得可靠结果；"
                    "重试前请先核实实际状态。"
                ),
                is_error=True,
                meta={
                    "error_kind": "run_cancelled",
                    "executed": "unknown",
                    "authorization_requested": False,
                    "transaction_status": "interrupted",
                    "process_status": "cancelled_or_detached",
                    "semantic_status": "unknown",
                    "execution_state": "unknown",
                    "result_origin": result_origin,
                    "reason_code": reason_code,
                },
            )
        return ToolResult(
            text="上一轮在该工具开始执行前被中断；该工具没有执行。",
            is_error=True,
            meta={
                "error_kind": "run_cancelled",
                "executed": False,
                "authorization_requested": False,
                "transaction_status": "interrupted",
                "process_status": "not_started",
                "semantic_status": "not_started",
                "execution_state": "not_started",
                "result_origin": result_origin,
                "reason_code": reason_code,
            },
        )

    def finalize_interrupted_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        *,
        allowed: list[dict[str, Any]],
        confirmed: list[ExecutedToolCall],
        reason_code: str,
        duration_seconds: float,
    ) -> None:
        confirmed_by_id = {item.call["event_id"]: item for item in confirmed}
        allowed_ids = {str(call.get("event_id") or call.get("id") or "") for call in allowed}
        run_id = self.run.run_id or ""
        requests_by_id = {
            str(
                event.payload.get("event_tool_call_id") or event.payload.get("tool_call_id") or ""
            ): event
            for event in self._session.active_events
            if event.type == "tool_call_request" and event.meta.get("run_id") == run_id
        }
        for tool_call in tool_calls:
            if not tool_call.get("bindable", True):
                continue
            event_id = str(tool_call.get("event_id") or tool_call.get("id") or "")
            request = requests_by_id.get(event_id)
            if request is None or self.tool_result_exists_for_request(request):
                continue
            item = confirmed_by_id.get(event_id)
            if item is not None:
                self.append_tool_call_result_event(
                    tool_call, item.result, item.duration_seconds, run_id=run_id
                )
                continue
            checkpoint = self.tool_checkpoint_for_request(request)
            may_have_started = event_id in allowed_ids or checkpoint is not None
            result = self.interrupted_tool_result(
                may_have_started=may_have_started,
                reason_code=reason_code,
                result_origin="runtime_cancellation",
                request=request,
                checkpoint=checkpoint,
            )
            self.append_tool_call_result_event(
                tool_call,
                result,
                duration_seconds,
                run_id=run_id,
            )

    def repair_incomplete_model_tool_transactions(self) -> None:
        missing_calls = list(self._session_model_history.unmatched_tool_calls())
        results_by_key = (
            {
                key: event
                for event in self._session.active_events_of_type("tool_call_result")
                if (key := tool_transaction_key(event)) is not None
            }
            if missing_calls
            else {}
        )
        candidate_requests = (
            [
                event
                for event in self._session.active_events_of_type("tool_call_request")
                if tool_transaction_key(event) is not None
            ]
            if missing_calls
            else []
        )
        repaired_runs: set[str] = set()
        for tool_call_id, tool_name, history_run_id in missing_calls:
            request = next(
                (
                    event
                    for event in candidate_requests
                    if event.payload.get("tool_call_id") == tool_call_id
                    and (not tool_name or event.payload.get("tool_name") == tool_name)
                    and (history_run_id is None or event.meta.get("run_id") == history_run_id)
                ),
                None,
            )
            if request is None:
                continue
            candidate_requests.remove(request)
            request_key = tool_transaction_key(request)
            existing_result = results_by_key.get(request_key) if request_key is not None else None
            checkpoint = self.tool_checkpoint_for_request(request)
            may_have_started = (
                request.payload.get("execution_disposition", "execute") == "execute"
                or checkpoint is not None
            )
            run_id = request.meta.get("run_id")
            stable_run_id = run_id if isinstance(run_id, str) else ""
            if existing_result is not None:
                self._session_model_history.insert_tool_result_after_call(
                    content=str(existing_result.payload.get("content") or ""),
                    images=parse_image_refs(existing_result.payload.get("images", [])),
                    tool_call_id=tool_call_id,
                    tool_name=str(request.payload.get("tool_name") or tool_name),
                    timestamp=existing_result.ts,
                    event_uuid=existing_result.uuid,
                    is_error=existing_result.payload.get("is_error") is True,
                    run_id=stable_run_id,
                )
                self._session_model_history.note_active_events(self._session)
                if self._rollout_recorder is not None:
                    self._rollout_recorder.commit(
                        history=self._session_model_history,
                        model_context=self._session_model_context,
                        cache_epoch=self._cache_epoch,
                        boundary="tool_result_completed",
                        turn_terminal=False,
                    )
            else:
                result = self.interrupted_tool_result(
                    may_have_started=may_have_started,
                    reason_code="history_preflight_repair",
                    result_origin="history_preflight_repair",
                    request=request,
                    checkpoint=checkpoint,
                )
                self.append_tool_call_result_event(
                    self.request_as_tool_call(request),
                    result,
                    0.0,
                    run_id=stable_run_id,
                    history_insert_after_call=True,
                )
            if stable_run_id:
                repaired_runs.add(stable_run_id)
        interrupted_run_reasons = {
            str(message.meta["run_id"]): str(message.meta.get("reason_code") or "interrupted")
            for message in self._session_model_history.items
            if message.meta.get("synthetic") == "turn_aborted"
            and isinstance(message.meta.get("run_id"), str)
            and message.meta["run_id"]
        }
        interrupted_run_reasons.update(
            {
                run_id: str(event.payload.get("reason_code") or "interrupted")
                for event in self._session.active_events_of_type("run_terminal")
                if event.payload.get("status") == "interrupted"
                and isinstance((run_id := event.payload.get("run_id")), str)
                and run_id
            }
        )
        interruption_changed = False
        for repaired_run_id in sorted(repaired_runs | interrupted_run_reasons.keys()):
            changed = self.append_turn_aborted_history_fact(
                run_id=repaired_run_id,
                reason_code=interrupted_run_reasons.get(
                    repaired_run_id, "history_preflight_repair"
                ),
                result_origin="history_preflight_repair",
                persist=False,
            )
            interruption_changed = interruption_changed or changed
        if interruption_changed and self._rollout_recorder is not None:
            # One preflight boundary, rather than a full transcript per old run.
            self._rollout_recorder.commit(
                history=self._session_model_history,
                model_context=self._session_model_context,
                cache_epoch=self._cache_epoch,
                boundary="tool_result_completed",
                turn_terminal=True,
            )

    def append_turn_aborted_history_fact(
        self,
        *,
        run_id: str,
        reason_code: str,
        result_origin: str,
        persist: bool = True,
    ) -> bool:
        active_events = self._session.active_events
        requests = [
            event
            for event in active_events
            if event.type == "tool_call_request" and event.meta.get("run_id") == run_id
        ]
        results_by_key = {
            tool_transaction_key(event): event
            for event in active_events
            if event.type == "tool_call_result" and tool_transaction_key(event) is not None
        }
        if any(tool_transaction_key(item) not in results_by_key for item in requests):
            return False
        from ..sessions.interruption import scope_interruption

        keys = {tool_transaction_key(item) for item in requests}
        results = [
            event
            for event in active_events
            if event.type == "tool_call_result" and tool_transaction_key(event) in keys
        ]
        scoped = scope_interruption(
            self._session_model_history.items,
            requests,
            results,
            run_id=run_id,
            reason_code=reason_code,
            result_origin=result_origin,
        )
        if scoped == self._session_model_history.items:
            return False
        self._session_model_history.adopt_prepared(
            scoped, stable_system_prompt="", reason="interruption_scope_repair"
        )
        self._session_model_history.note_active_events(self._session)
        if persist and self._rollout_recorder is not None:
            self._rollout_recorder.commit(
                history=self._session_model_history,
                model_context=self._session_model_context,
                cache_epoch=self._cache_epoch,
                boundary="tool_result_completed",
                turn_terminal=True,
            )
        return True

    def append_tool_call_result_event(
        self,
        tc: dict[str, Any],
        result: ToolResult,
        duration: float,
        *,
        run_id: str | None = None,
        history_insert_after_call: bool = False,
        image_event: Event | None = None,
    ) -> Event:
        """落 ``tool_call_result`` 事件。"""
        meta: dict[str, Any] = self.run.event_meta(
            {
                "duration_seconds": duration,
                "tool_call_origin": tc.get("origin", "model"),
            }
        )
        if run_id is not None:
            meta["run_id"] = run_id
        context_retention = "pinned"
        recovery_available = False
        if self._tool_registry is not None and tc["name"] in self._tool_registry:
            recovery_available = _RECOVER_TOOL_RESULT_TOOL_NAME in self._tool_registry
            context_retention = self._tool_registry.result_context_retention(tc["name"])
            if not recovery_available:
                context_retention = "pinned"
        if result.meta:
            diagnostic_extra = {
                key: value
                for key, value in result.meta.items()
                if key not in {"source_urls", "ephemeral_evidence"} and not key.startswith("_")
            }
            if diagnostic_extra:
                meta["extra"] = diagnostic_extra
        extra = meta.setdefault("extra", {})
        if isinstance(extra, dict):
            override = extra.get("context_retention")
            if override == "pinned":
                context_retention = "pinned"
            elif override == "recoverable" and recovery_available:
                context_retention = "recoverable"
            extra["context_retention"] = context_retention
        payload: dict[str, Any] = {
            "tool_call_id": tc["id"],
            "event_tool_call_id": tc["event_id"],
            "tool_name": tc["name"],
            "content": result.text,
            **({"images": [image.to_dict() for image in result.images]} if result.images else {}),
            "is_error": result.is_error,
            "executed": result.meta.get("executed", True),
            "authorization_requested": result.meta.get("authorization_requested", False),
            "error_code": result.meta.get("error_kind", ""),
        }
        for key in (
            "transaction_status",
            "process_status",
            "semantic_status",
            "execution_state",
            "result_origin",
            "reason_code",
            "evidence_ref",
        ):
            if key in result.meta:
                payload[key] = result.meta[key]
        event = Event(
            type="tool_call_result",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload=payload,
            meta=meta,
        )
        if image_event is None:
            append_to_session(self._store, self._session, event)
        else:
            append_to_session(self._store, self._session, [event, image_event])
        append_history_result = (
            self._session_model_history.insert_tool_result_after_call
            if history_insert_after_call
            else self._session_model_history.append_tool_result
        )
        append_history_result(
            content=result.text,
            images=result.images,
            tool_call_id=str(tc["id"]),
            tool_name=str(tc["name"]),
            timestamp=event.ts,
            event_uuid=event.uuid,
            is_error=result.is_error,
            run_id=run_id if run_id is not None else self.run.run_id,
        )
        self._session_model_history.note_active_events(self._session)
        if self._rollout_recorder is not None:
            self._rollout_recorder.commit(
                history=self._session_model_history,
                model_context=self._session_model_context,
                cache_epoch=self._cache_epoch,
                boundary="tool_result_completed",
                turn_terminal=False,
            )
        execution_evidence_ref = result.meta.get("_execution_evidence_ref")
        if (
            isinstance(execution_evidence_ref, str)
            and execution_evidence_ref
            and self._tool_execution_evidence_store is not None
        ):
            try:
                self._tool_execution_evidence_store.delete(
                    self._session.session_id,
                    execution_evidence_ref,
                )
            except ToolExecutionEvidenceError:
                logger.warning(
                    "completed command evidence cleanup failed session_id=%s evidence_ref=%s",
                    self._session.session_id,
                    execution_evidence_ref,
                    exc_info=True,
                )
        return event

    def append_model_output_rejection_event(self, tc: dict[str, Any]) -> None:
        """Persist an unbindable model output without inventing a tool transaction."""

        meta = self.run.event_meta({"model": self.run.model_id()})
        self.usage.attach_once(meta)
        if self.run.tool_state is not None:
            meta["tool_run"] = self.run.tool_state.diagnostics()
        args = tc.get("args")
        safe_argument_shape = {
            "state": tc.get("arguments_state", "missing"),
            "payload_chars": len(str(tc.get("arguments_json") or "")),
            "fields": sorted(args) if isinstance(args, dict) else [],
            "field_types": (
                {key: self.json_value_kind(value) for key, value in args.items()}
                if isinstance(args, dict)
                else {}
            ),
        }
        event = Event(
            type="model_output_rejection",
            uuid=tc["event_id"],
            ts=datetime.now(UTC),
            payload={
                "response_item_id": tc["event_id"],
                "response_item_index": tc.get("response_item_index", 0),
                "provider_call_id": tc.get("id") or None,
                "tool_name": tc.get("name") or None,
                "arguments_json": tc.get("arguments_json") or None,
                "arguments_state": tc.get("arguments_state", "missing"),
                "error_code": tc.get("error_code") or "model_output_rejected",
                "model_message": tc.get("validation_reason") or "模型输出无法组成可靠工具调用。",
                "safe_argument_shape": safe_argument_shape,
            },
            meta=meta,
        )
        append_to_session(self._store, self._session, event)
        self._session_model_history.append(
            [
                Message(
                    role="system",
                    content=(
                        "<model_output_rejection>\n"
                        f"error_code={event.payload['error_code']}\n"
                        f"{event.payload['model_message']}\n"
                        "宿主没有执行工具，也没有请求授权。请根据当前工具 schema "
                        "重新生成合法调用，或选择其它安全路线。\n"
                        "</model_output_rejection>"
                    ),
                    timestamp=event.ts,
                    meta={**event.meta, "synthetic": "model_output_rejection"},
                    uuid=event.uuid,
                )
            ]
        )
        self._session_model_history.note_active_events(self._session)
        if self._rollout_recorder is not None:
            self._rollout_recorder.commit(
                history=self._session_model_history,
                model_context=self._session_model_context,
                cache_epoch=self._cache_epoch,
                boundary="model_output_rejected",
                turn_terminal=False,
            )
