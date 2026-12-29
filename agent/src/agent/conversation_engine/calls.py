"""Validate proposed tool calls and bind their trusted invocation context."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from llm_providers.multimodal.tool_images import supports_tool_images

from llm_providers import (
    LLMToolCallDelta,
)
from memory import (
    ConversationFragment,
)

from ..command_runtime.tools import (
    COMMAND_EXECUTION_CHECKPOINT_ARG,
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SKILL_SNAPSHOT_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from ..filesystem.tools import (
    FILESYSTEM_LEDGER_ARG,
    FILESYSTEM_RUN_ID_ARG,
    FILESYSTEM_SESSION_ID_ARG,
    FILESYSTEM_SURFACE_ARG,
    FILESYSTEM_TOOL_CALL_ID_ARG,
    FILESYSTEM_TOOL_NAMES,
)
from ..system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE
from ..tool_runtime import (
    ToolRunContext,
)
from ..tools import ToolResult
from ..tools.builtin.skills import (
    SKILL_CATALOG_SNAPSHOT_ARG,
    SKILL_READ_TOOL_NAME,
    SKILL_RUN_CONTEXT_ARG,
    SKILL_RUNTIME_CAPABILITIES_ARG,
)
from ..tools.protocol import IMAGE_INPUT_SUPPORTED_ARG
from .context import _RECOVER_TOOL_RESULT_TOOL_NAME

if TYPE_CHECKING:
    from ..conversation import Conversation
    from .context import ContextBuilder
    from .inputs import TurnInputs
    from .results import ToolResults
    from .run import RunScope
    from .skills import TurnSkills

_RECALL_PAST_CHATS_TOOL_NAME = "recall_past_chats"


_CURRENT_SESSION_ID_ARG = "__agent_friend_current_session_id"


_CURRENT_URL_AUTHORIZATIONS_ARG = "__agent_friend_url_authorizations"


_CURRENT_TURN_START_INDEX_ARG = "__agent_friend_current_turn_start_index"


_CURRENT_TURN_START_EVENT_UUID_ARG = "__agent_friend_current_turn_start_event_uuid"


_CURRENT_PERSONA_ID_ARG = "__agent_friend_current_persona_id"


_RUNTIME_NOW_ARG = "__agent_friend_runtime_now"


class ToolProposals:
    def __init__(
        self,
        owner: Conversation,
        run: RunScope,
        skills: TurnSkills,
        inputs: TurnInputs,
        context: ContextBuilder,
        results: ToolResults,
    ) -> None:
        self.run = run
        self.skills = skills
        self.inputs = inputs
        self.context = context
        self.results = results
        self._memory = owner._memory
        self._message_renderer = owner._message_renderer
        self._session = owner._session
        self._tool_hook_invoker = owner._tool_hook_invoker
        self._tool_pre_hook = owner._tool_pre_hook
        self._tool_post_hook = owner._tool_post_hook
        self._tool_registry = owner._tool_registry

    def accumulate_tool_call_delta(
        self,
        acc: dict[int, dict[str, Any]],
        delta: LLMToolCallDelta,
    ) -> None:
        """把 :class:`LLMToolCallDelta` 增量累积到 ``acc`` 字典里（按 index 分组）。"""
        slot = acc.setdefault(
            delta.index,
            {"id": "", "name": "", "args_json": ""},
        )
        if delta.tool_call_id:
            slot["id"] = delta.tool_call_id
        if delta.tool_name:
            slot["name"] = delta.tool_name
        slot["args_json"] += delta.args_json_delta

    def finalize_tool_calls(self, acc: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
        """Build every provider tool item independently.

        A model-correctable build or schema error becomes a rejected item instead
        of raising.  Only items marked ``execute`` may cross the invocation and
        approval boundary.
        """

        result: list[dict[str, Any]] = []
        seen_call_ids: set[str] = set()
        for idx in sorted(acc.keys()):
            slot = acc[idx]
            raw_call_id = slot.get("id")
            raw_name = slot.get("name")
            call_id = raw_call_id if isinstance(raw_call_id, str) else ""
            name = raw_name if isinstance(raw_name, str) else ""
            raw_args_json = slot.get("args_json")
            arguments_json = raw_args_json if isinstance(raw_args_json, str) else ""
            item: dict[str, Any] = {
                "id": call_id,
                "event_id": f"tool_{uuid4().hex}",
                "name": name,
                "args": {},
                "arguments_json": arguments_json,
                "arguments_state": "missing",
                "execution_disposition": "rejected_before_execution",
                "response_item_index": idx,
                "error_code": "",
                "validation_reason": "",
                "bindable": bool(call_id and name),
            }

            if not call_id or not name:
                item["error_code"] = "missing_tool_identity"
                missing_identity = (
                    "call id and tool name"
                    if not call_id and not name
                    else "call id"
                    if not call_id
                    else "tool name"
                )
                item["validation_reason"] = f"tool call {idx} is missing {missing_identity}"
                result.append(item)
                continue
            if call_id in seen_call_ids:
                item["bindable"] = False
                item["error_code"] = "duplicate_tool_call_id"
                item["validation_reason"] = (
                    f"tool call {idx} reuses call id {call_id!r}; generate a unique call id"
                )
                result.append(item)
                continue
            seen_call_ids.add(call_id)

            if not arguments_json:
                item["error_code"] = "missing_tool_arguments"
                item["validation_reason"] = f"{name}: tool arguments are missing"
                result.append(item)
                continue
            try:
                decoded_args = json.loads(arguments_json)
            except json.JSONDecodeError:
                item["arguments_state"] = "invalid_json"
                item["error_code"] = "invalid_tool_arguments_json"
                item["validation_reason"] = f"{name}: tool arguments are invalid JSON"
                result.append(item)
                continue
            if not isinstance(decoded_args, dict):
                item["arguments_state"] = "non_object"
                item["error_code"] = "invalid_tool_arguments_shape"
                item["validation_reason"] = f"{name}: tool arguments must be a JSON object"
                result.append(item)
                continue

            args = {
                key: value
                for key, value in decoded_args.items()
                if not key.startswith("__agent_friend_")
            }
            item["args"] = args
            item["arguments_state"] = "valid_object"
            try:
                validation_error = (
                    self._tool_registry.validate(name, args)
                    if self._tool_registry is not None
                    else None
                )
            except Exception as exc:
                item["error_code"] = "unknown_or_unavailable_tool"
                item["validation_reason"] = f"{name}: {exc}"
                result.append(item)
                continue
            if validation_error is not None:
                item["error_code"] = "invalid_tool_arguments"
                item["validation_reason"] = f"{name}: {validation_error.text}"
                result.append(item)
                continue

            item["execution_disposition"] = "execute"
            item["bindable"] = True
            result.append(item)
        return result

    def tool_call_shape_summary(
        self,
        acc: dict[int, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Summarize malformed arguments without logging model-provided values."""

        summaries: list[dict[str, Any]] = []
        for index in sorted(acc):
            slot = acc[index]
            raw_name = slot.get("name")
            tool_name = (
                raw_name
                if isinstance(raw_name, str)
                and raw_name
                and self._tool_registry is not None
                and raw_name in self._tool_registry
                else "unregistered_or_missing"
            )
            payload = slot.get("args_json")
            payload_text = payload if isinstance(payload, str) else ""
            summary: dict[str, Any] = {
                "index": index,
                "tool_name": tool_name,
                "tool_call_id_present": bool(slot.get("id")),
                "argument_payload_chars": len(payload_text),
            }
            if not payload_text:
                summary["argument_state"] = "missing"
                summaries.append(summary)
                continue
            try:
                decoded = json.loads(payload_text)
            except json.JSONDecodeError:
                summary["argument_state"] = "invalid_json"
                summaries.append(summary)
                continue
            if not isinstance(decoded, dict):
                summary["argument_state"] = "non_object"
                summary["argument_type"] = self.results.json_value_kind(decoded)
                summaries.append(summary)
                continue

            summary["argument_state"] = "object"
            summary["argument_field_count"] = len(decoded)
            if tool_name == "unregistered_or_missing" or self._tool_registry is None:
                summaries.append(summary)
                continue
            schema = self._tool_registry.get(tool_name).parameters_schema
            properties = schema.get("properties")
            known_fields = set(properties) if isinstance(properties, dict) else set()
            provided_known_fields = sorted(key for key in decoded if key in known_fields)
            summary["provided_known_fields"] = provided_known_fields
            summary["known_field_types"] = {
                key: self.results.json_value_kind(decoded[key]) for key in provided_known_fields
            }
            summary["unknown_field_count"] = sum(key not in known_fields for key in decoded)
            required = schema.get("required")
            if isinstance(required, list):
                summary["missing_root_required_fields"] = sorted(
                    key for key in required if isinstance(key, str) and key not in decoded
                )
            summaries.append(summary)
        return summaries

    @staticmethod
    def rejected_tool_result(tc: dict[str, Any]) -> ToolResult:
        """Return a stable model-visible failure without echoing argument values."""

        error_code = str(tc.get("error_code") or "tool_call_rejected")
        reason = str(tc.get("validation_reason") or "tool call was rejected")
        return ToolResult(
            text=json.dumps(
                {
                    "status": "rejected",
                    "error": {
                        "code": error_code,
                        "message": reason,
                        "retryable": True,
                    },
                    "executed": False,
                    "authorization_requested": False,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            is_error=True,
            meta={
                "error_kind": error_code,
                "executed": False,
                "authorization_requested": False,
            },
        )

    def invoke_tool_safely(
        self,
        name: str,
        args: dict[str, Any],
        *,
        current_turn_start_idx: int | None = None,
        tool_run_context: ToolRunContext | None = None,
        tool_call_id: str = "",
    ) -> ToolResult:
        """调一次工具，把所有异常转为 :class:`ToolResult` ``is_error=True``。

        014 起：如果构造时注入了 ``tool_hook_invoker``（AgentRuntime 装配时传入），
        实际执行走 invoker（让 PreToolUse / PostToolUse hook 能介入）；否则保留原行为。

        Note:
            :class:`agent.tools.errors.ToolNotFoundError` 也走这里——LLM 调了
            未注册的工具（拼写错误等）应转 error result 喂回 LLM 让它修正后续调用，
            而不是 raise 中断整个循环。
        """
        if self._tool_registry is None:
            return ToolResult(
                text=f"工具 {name!r} 不可用：当前会话未配置工具集",
                is_error=True,
            )

        registry = self._tool_registry

        def _default_invoke() -> ToolResult:
            try:
                invocation_args = self.tool_args_with_invocation_context(
                    name,
                    args,
                    current_turn_start_idx=current_turn_start_idx,
                    tool_run_context=tool_run_context,
                    tool_call_id=tool_call_id,
                )
                return registry.invoke(name, invocation_args)
            except Exception as exc:
                return ToolResult(
                    text=f"工具 {name!r} 执行出错: {exc}",
                    is_error=True,
                )

        if self._tool_pre_hook is not None or self._tool_post_hook is not None:
            blocked = self._tool_pre_hook(name, args) if self._tool_pre_hook else None
            result = blocked if blocked is not None else _default_invoke()
            if self._tool_post_hook is not None:
                self._tool_post_hook(name, args, result)
            return result
        if self._tool_hook_invoker is not None:
            return self._tool_hook_invoker(name, args, _default_invoke)
        return _default_invoke()

    def tool_args_with_invocation_context(
        self,
        name: str,
        args: dict[str, Any],
        *,
        current_turn_start_idx: int | None,
        tool_run_context: ToolRunContext | None = None,
        tool_call_id: str = "",
        read_action_input: Callable[[], ConversationFragment] | None = None,
    ) -> dict[str, Any]:
        """给内置工具补运行时隐藏上下文；不改变 LLM 原始 tool args。"""
        invocation_args = dict(args)
        from ..memory_maintenance.dispatch import INVOCATION_ARG, TOOL_NAMES

        if name in TOOL_NAMES:
            from ..approvals.reviewer import ReviewContext, visible_review_transcript
            from ..memory_maintenance.service import MaintenanceInvocation

            current_events = self.inputs.current_tool_user_events(current_turn_start_idx)
            user_event = next(
                (
                    event
                    for event in reversed(current_events)
                    if event.type == "user_message" and not event.payload.get("request_source")
                ),
                None,
            )
            user_ref = (
                f"{self._session.session_id}#{user_event.uuid}"
                if user_event is not None and self._session.origin_kind != "inner_world"
                else None
            )
            invocation_args[INVOCATION_ARG] = MaintenanceInvocation(
                session_id=self._session.session_id,
                run_id=self.run.run_id or "",
                tool_call_id=tool_call_id,
                surface=str(self.run.surface or ""),
                user_source_ref=user_ref,
                review_context=ReviewContext(
                    model=self.run.client(),
                    transcript=visible_review_transcript(self._session),
                ),
            )
        if name == "bilibili_reply":
            from ..memory_feed import CORE_MEMORY_BARRIER_ARG, project_core_action_input

            invocation_args[CORE_MEMORY_BARRIER_ARG] = None
            if self._memory is not None:
                action_fragment = (
                    read_action_input()
                    if read_action_input is not None
                    else project_core_action_input(
                        self._session.events[current_turn_start_idx:]
                        if current_turn_start_idx is not None
                        else [],
                        session_id=self._session.session_id,
                        session_creation_identity=self._session.created_at.isoformat(),
                        persona_id=self._session.current_persona_id or "",
                    )
                )
                action_memory = self._memory
                invocation_args[CORE_MEMORY_BARRIER_ARG] = lambda cancel_check: (
                    action_memory.ensure_core_profile(
                        action_fragment,
                        ("user.bilibili_uid",),
                        cancel_check=cancel_check,
                    )
                )
        if name in FILESYSTEM_TOOL_NAMES or name in {
            "exec_command",
            "host_process_start",
            "launch_desktop_application",
            "computer_observe",
            "computer_act",
            "bilibili_reply",
        }:
            from ..approvals.reviewer import (
                REVIEW_CONTEXT_ARG,
                ReviewContext,
                visible_review_transcript,
            )

            invocation_args[REVIEW_CONTEXT_ARG] = ReviewContext(
                model=self.run.client(),
                transcript=visible_review_transcript(self._session),
            )
        if (
            name in {"view_image", "computer_observe", "computer_act"}
            or (name == "exec_command" and "output_images" in args)
            or (name == "recover_tool_result" and args.get("mode") == "images")
        ):
            invocation_args[IMAGE_INPUT_SUPPORTED_ARG] = (
                self._message_renderer is not None and supports_tool_images(self.run.client())
            )
        action_time: tuple[datetime, str] | None = None
        if tool_run_context is not None and name in {
            "datetime_calculate",
            "todo_manage",
            "scheduled_task_manage",
            _RECALL_PAST_CHATS_TOOL_NAME,
        }:
            action_time = tool_run_context.read_action_time()
        if name in {
            "exec_command",
            "host_process_start",
            "write_stdin",
            "terminate_command",
            "launch_desktop_application",
            "computer_observe",
            "computer_act",
        }:
            invocation_args.update(
                {
                    COMMAND_SESSION_ID_ARG: self._session.session_id,
                    COMMAND_RUN_ID_ARG: self.run.run_id or "",
                    COMMAND_SURFACE_ARG: str(self.run.surface or ""),
                    COMMAND_TOOL_CALL_ID_ARG: tool_call_id,
                    COMMAND_RUN_CONTEXT_ARG: tool_run_context,
                    COMMAND_SKILL_SNAPSHOT_ARG: self.skills.snapshot,
                    COMMAND_EXECUTION_CHECKPOINT_ARG: (
                        lambda operation_id, recovery_mode, evidence_ref=None: (
                            self.results.append_tool_execution_checkpoint_event(
                                tool_call_id=tool_call_id,
                                tool_name=name,
                                operation_id=operation_id,
                                recovery_mode=recovery_mode,
                                evidence_ref=evidence_ref,
                            )
                        )
                    ),
                }
            )
        if name == "imagegen":
            from ..tools.builtin.image_gen.tool import (
                IMAGE_DUPLICATE_ARG,
                IMAGE_SPEC_ARG,
                image_request_already_handled,
            )

            invocation_args[IMAGE_SPEC_ARG] = self.context.current_images_spec()
            invocation_args[IMAGE_DUPLICATE_ARG] = image_request_already_handled(
                self._session.events[current_turn_start_idx:]
                if current_turn_start_idx is not None
                else (),
                tool_call_id,
                args,
            )
        if name in FILESYSTEM_TOOL_NAMES or name in {"view_image", "imagegen"}:
            invocation_args.update(
                {
                    FILESYSTEM_LEDGER_ARG: (
                        tool_run_context.filesystem_authorizations
                        if tool_run_context is not None
                        else None
                    ),
                    FILESYSTEM_SESSION_ID_ARG: self._session.session_id,
                    FILESYSTEM_RUN_ID_ARG: self.run.run_id or "",
                    FILESYSTEM_SURFACE_ARG: str(self.run.surface or ""),
                    FILESYSTEM_TOOL_CALL_ID_ARG: tool_call_id,
                }
            )
        if name == SKILL_READ_TOOL_NAME and self.skills.snapshot is not None:
            invocation_args[SKILL_CATALOG_SNAPSHOT_ARG] = self.skills.snapshot.catalog
            invocation_args[SKILL_RUN_CONTEXT_ARG] = tool_run_context
            invocation_args[SKILL_RUNTIME_CAPABILITIES_ARG] = (
                self.skills.skill_runtime_capability_notice()
            )
        if name == _RECALL_PAST_CHATS_TOOL_NAME and current_turn_start_idx is not None:
            invocation_args.update(
                {
                    _CURRENT_SESSION_ID_ARG: self._session.session_id,
                    _CURRENT_TURN_START_INDEX_ARG: current_turn_start_idx,
                    _CURRENT_PERSONA_ID_ARG: self._session.current_persona_id or "",
                }
            )
            if 0 <= current_turn_start_idx < len(self._session.events):
                invocation_args[_CURRENT_TURN_START_EVENT_UUID_ARG] = self._session.events[
                    current_turn_start_idx
                ].uuid
            if action_time is not None:
                invocation_args[_RUNTIME_NOW_ARG] = action_time[0].isoformat()
        if (
            name
            in {
                "datetime_calculate",
                "todo_manage",
                "scheduled_task_manage",
            }
            and action_time is not None
        ):
            invocation_args.update(
                {
                    "__agent_friend_runtime_now": action_time[0].isoformat(),
                    "__agent_friend_runtime_timezone": action_time[1],
                }
            )
        if name in {
            "todo_manage",
            "scheduled_task_manage",
            "list_conversations",
            "read_conversation",
        }:
            invocation_args[_CURRENT_SESSION_ID_ARG] = self._session.session_id
        if name in {
            _RECOVER_TOOL_RESULT_TOOL_NAME,
            "inspect_tool_calls",
            "session_files",
            "view_image",
            "bilibili_comments",
            "bilibili_interactions",
        }:
            invocation_args[_CURRENT_SESSION_ID_ARG] = self._session.session_id
        if name in {"send_conversation_message", "bilibili_reply", "manage_app_update"}:
            invocation_args.update(
                {
                    _CURRENT_SESSION_ID_ARG: self._session.session_id,
                    "__agent_friend_run_id": self.run.run_id or "",
                    "__agent_friend_tool_call_id": tool_call_id,
                    "__agent_friend_interaction_surface": str(self.run.surface or ""),
                }
            )
        if name == "manage_app_update":
            # The latest *applied* input wins. Never fall back to an earlier user
            # message when the latest input is a scheduled or synthetic request.
            current_events = self.inputs.current_tool_user_events(current_turn_start_idx)
            latest = current_events[-1] if current_events else None
            invocation_args.update(
                {
                    "__agent_friend_interaction_destination_id": self.run.destination or "",
                    "__agent_friend_user_event_id": latest.uuid if latest is not None else "",
                    "__agent_friend_user_initiated": (
                        self.run.surface in (DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE)
                        and self._session.origin_kind != "inner_world"
                        and latest is not None
                        and latest.type == "user_message"
                        and not latest.payload.get("request_source")
                        and bool(str(latest.payload.get("content") or "").strip())
                    ),
                }
            )
        if name in {"manage_companionship", "schedule_next_wake"}:
            current_events = self.inputs.current_tool_user_events(current_turn_start_idx)
            invocation_args.update(
                {
                    "__agent_friend_current_session_id": self._session.session_id,
                    "__agent_friend_run_id": self.run.run_id or "",
                    "__agent_friend_user_initiated": self._session.origin_kind != "inner_world"
                    and any(
                        event.type == "user_message" and not event.payload.get("request_source")
                        for event in current_events
                    ),
                }
            )
        if name in {"social_search", "social_read"}:
            invocation_args[_CURRENT_SESSION_ID_ARG] = self._session.session_id
        if name == "social_read":
            invocation_args[_CURRENT_URL_AUTHORIZATIONS_ARG] = [
                authorization.normalized_url
                for authorization in (
                    tool_run_context.url_authorizations.authorizations()
                    if tool_run_context is not None
                    else ()
                )
            ]
            evidence_ref = args.get("evidence_ref")
            if tool_run_context is not None and isinstance(evidence_ref, str):
                evidence = tool_run_context.resolve_evidence(evidence_ref)
                if evidence is not None:
                    invocation_args["__agent_friend_resolved_evidence_url"] = (
                        evidence.normalized_url
                    )
        if name == "request_social_auth":
            invocation_args.update(
                {
                    _CURRENT_SESSION_ID_ARG: self._session.session_id,
                    "__agent_friend_interaction_surface": str(self.run.surface or ""),
                }
            )
            if self.run.destination:
                invocation_args["__agent_friend_interaction_destination_id"] = self.run.destination
        if name == "web_fetch" and tool_run_context is not None:
            url = args.get("url")
            authorization = (
                tool_run_context.url_authorizations.authorize(url) if isinstance(url, str) else None
            )
            evidence_ref = args.get("evidence_ref")
            if authorization is None and isinstance(evidence_ref, str):
                evidence = tool_run_context.resolve_evidence(evidence_ref)
                if evidence is not None:
                    authorization = tool_run_context.url_authorizations.authorize(
                        evidence.normalized_url
                    )
                    invocation_args["__agent_friend_resolved_url"] = evidence.normalized_url
            if authorization is not None:
                invocation_args["__agent_friend_url_authorization"] = {
                    "normalized_url": authorization.normalized_url,
                    "source": authorization.source,
                    "source_call_id": authorization.source_call_id,
                    "evidence_ref": authorization.evidence_ref,
                }
        return invocation_args
