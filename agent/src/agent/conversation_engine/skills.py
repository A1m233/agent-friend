"""Skills available to one execution and their activation evidence."""

from __future__ import annotations

import html
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from ..conversation_events import (
    ConversationEvent,
    SkillActivationStatus,
)
from ..filesystem.tools import (
    RequestFilesystemAccessTool,
)
from ..messages import Message
from ..sessions import (
    Event,
    Session,
)
from ..sessions.mutations import append_to_session
from ..sessions.steering import events_at_application
from ..skills import (
    ActivatedSkill,
    SkillCatalogService,
    SkillSelection,
    SkillTurnSnapshot,
    render_activated_skill,
    render_activation_issue,
    render_runtime_capability_notice,
)
from ..skills.lifecycle import apply_skill_update
from ..tool_runtime import (
    ToolRunContext,
)
from ..tools import ToolResult
from ..tools.builtin.skills import (
    SKILL_READ_TOOL_NAME,
)

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..session_requests.user_input import UserInput
    from .run import RunScope


class SkillIntent:
    """Resolve explicit user choices without activating skills during a replay."""

    def __init__(self, session: Session, service: SkillCatalogService | None) -> None:
        self._session = session
        self._skill_service = service

    @staticmethod
    def normalize(
        selections: tuple[SkillSelection, ...],
    ) -> tuple[SkillSelection, ...]:
        seen: set[str] = set()
        normalized: list[SkillSelection] = []
        for selection in selections:
            if selection.id in seen:
                continue
            seen.add(selection.id)
            normalized.append(selection)
        return tuple(normalized)

    def resolve(
        self,
        user_input: str,
        selections: tuple[SkillSelection, ...],
        *,
        history_events: list[Event] | None,
    ) -> tuple[SkillSelection, ...]:
        structured = self.normalize(selections)
        if self._skill_service is None:
            return structured
        if history_events is None:
            history_events = self._session.active_events_of_type("assistant_message")
        prior_assistant_text = next(
            (
                str(event.payload.get("content", ""))
                for event in reversed(history_events)
                if event.type == "assistant_message"
                and not event.payload.get("partial", False)
                and str(event.payload.get("content", "")).strip()
            ),
            None,
        )
        inferred = self._skill_service.resolve_explicit_selections(
            user_input,
            prior_assistant_text=prior_assistant_text,
        )
        return self.normalize((*structured, *inferred))

    def persisted(self, user_event: Event) -> tuple[SkillSelection, ...]:
        if user_event.type == "user_input_received":
            return tuple(SkillSelection(**item) for item in user_event.payload.get("skills", ()))
        start = self._session.events.index(user_event) + 1
        selections: list[SkillSelection] = []
        for pos in range(start, len(self._session.events)):
            event = self._session.events[pos]
            if event.type != "skill_context":
                break
            raw_id = event.payload.get("selection_id")
            raw_version = event.payload.get("expected_version")
            if isinstance(raw_id, str):
                selections.append(
                    SkillSelection(
                        id=raw_id,
                        expected_version=raw_version if isinstance(raw_version, str) else None,
                    )
                )
        return tuple(selections)


class TurnSkills:
    def __init__(self, owner: Conversation, run: RunScope) -> None:
        self.run = run
        self.intent = owner.skill_intent
        self._session = owner._session
        self._session_model_history = owner._session_model_history
        self._skill_service = owner._skill_service
        self._store = owner._store
        self._tool_registry = owner._tool_registry
        self._tool_run_context_factory = owner._tool_run_context_factory
        self._voice_latency_disable_tools = owner._voice_latency_disable_tools
        self.snapshot: SkillTurnSnapshot | None = None
        self.selections: tuple[SkillSelection, ...] = ()

    def begin(
        self,
        selections: tuple[SkillSelection, ...],
        skill_turn_snapshot: SkillTurnSnapshot | None,
        skill_enabled: bool,
    ) -> None:
        self.selections = selections
        self.snapshot = (
            skill_turn_snapshot
            if skill_turn_snapshot is not None
            else self._skill_service.begin_turn(
                self.selections,
                model_window=self.run.client().context_window,
                semantic_activation_available=self.skill_read_available(),
            )
            if skill_enabled and self._skill_service is not None
            else None
        )

    def adopt(self, message: UserInput, context: ToolRunContext) -> None:
        if self._skill_service is not None:
            selections = self.intent.resolve(message.text, message.skills, history_events=None)
            if not selections:
                return
            activations = self._skill_service.begin_turn(
                selections,
                model_window=self.run.client().context_window,
                semantic_activation_available=self.skill_read_available(),
            )
            for activation in activations.activations:
                context.bind_skill(activation)
            prior_selections = self.selections
            self.selections = selections
            self.snapshot = replace(
                activations, activations=tuple(context.skill_activations.values())
            )
            self.append_skill_context_events(message.message_id)
            self._session_model_history.append(self.skill_context_messages())
            self.selections = self.intent.normalize((*prior_selections, *selections))

    def skill_read_available(self) -> bool:
        return (
            not self._voice_latency_disable_tools
            and self._tool_registry is not None
            and SKILL_READ_TOOL_NAME in self._tool_registry
        )

    def skill_catalog_message(self) -> Message | None:
        snapshot = self.snapshot
        if snapshot is None:
            return None
        latest_fingerprint = next(
            (
                message.meta.get("skill_catalog_fingerprint")
                for message in reversed(self._session_model_history.snapshot())
                if message.meta.get("synthetic") == "skill_catalog_state"
            ),
            None,
        )
        if latest_fingerprint == snapshot.rendered_catalog.fingerprint:
            return None
        return Message(
            role="system",
            content=snapshot.rendered_catalog.content,
            meta={
                "synthetic": "skill_catalog_state",
                "model_only": True,
                "prompt_cache_domain": "runtime",
                "skill_catalog_fingerprint": snapshot.rendered_catalog.fingerprint,
            },
        )

    def skill_context_payloads(self) -> list[dict[str, Any]]:
        snapshot = self.snapshot
        if snapshot is None:
            return []
        activations = {item.record.id: item for item in snapshot.activations}
        issues = {item.skill_id: item for item in snapshot.activation_issues}
        runtime_capabilities = self.skill_runtime_capability_notice()
        payloads: list[dict[str, Any]] = []
        for order, selection in enumerate(self.selections):
            activation = activations.get(selection.id)
            if activation is not None:
                payloads.append(
                    {
                        "status": "activated",
                        "selection_id": selection.id,
                        "expected_version": selection.expected_version,
                        "order": order,
                        "skill_id": activation.record.id,
                        "name": activation.record.name,
                        "source": activation.record.source,
                        "path": str(activation.record.entry_path),
                        "version": activation.version,
                        "contents": activation.contents,
                        "rendered": render_activated_skill(
                            activation,
                            runtime_capabilities=runtime_capabilities,
                        ),
                    }
                )
                continue
            issue = issues.get(selection.id)
            if issue is not None:
                payloads.append(
                    {
                        "status": "error",
                        "selection_id": selection.id,
                        "expected_version": selection.expected_version,
                        "order": order,
                        "skill_id": issue.skill_id,
                        "error_code": issue.code,
                        "error_message": issue.message,
                        "rendered": render_activation_issue(
                            issue,
                            runtime_capabilities=runtime_capabilities,
                        ),
                    }
                )
        return payloads

    def filesystem_approval_available(self) -> bool:
        registry = self._tool_registry
        if registry is None or RequestFilesystemAccessTool.name not in registry:
            return False
        tool = registry.get(RequestFilesystemAccessTool.name)
        return isinstance(tool, RequestFilesystemAccessTool) and tool.approval_available(
            self._session.session_id,
            self.run.run_id or "",
            str(self.run.surface or ""),
        )

    def skill_runtime_capability_notice(self) -> str:
        tool_names = (
            tuple(tool.name for tool in self._tool_registry.all_tools())
            if self._tool_registry is not None and not self._voice_latency_disable_tools
            else ()
        )
        return render_runtime_capability_notice(
            tool_names,
            approval_available=self.filesystem_approval_available(),
        )

    def skill_context_messages(self) -> list[Message]:
        messages: list[Message] = []
        for payload in self.skill_context_payloads():
            messages.append(
                Message(
                    role="user",
                    content=str(payload["rendered"]),
                    meta={
                        "synthetic": "skill_instructions",
                        "model_only": True,
                        "trusted_host_context": True,
                        "prompt_cache_domain": "runtime",
                        "skill_activation_id": str(payload.get("skill_id", "")),
                        "skill_activation_version": str(payload.get("version", "")),
                        "skill_activation_state": "active",
                        "scope_lifetime": "current_user_turn",
                    },
                )
            )
        return messages

    @staticmethod
    def active_model_context_ids(
        history: list[Message],
        *,
        id_key: str,
        state_key: str,
        synthetic_values: set[str],
    ) -> tuple[str, ...]:
        """Return ids whose latest append-only model state is still active."""

        latest: dict[str, str] = {}
        for message in history:
            if message.meta.get("synthetic") not in synthetic_values:
                continue
            raw_ids = message.meta.get(id_key)
            ids = raw_ids if isinstance(raw_ids, list) else [raw_ids]
            state = str(message.meta.get(state_key, ""))
            for raw_id in ids:
                if isinstance(raw_id, str) and raw_id:
                    latest[raw_id] = state
        return tuple(sorted(item_id for item_id, state in latest.items() if state == "active"))

    def expired_model_context_delta_messages(
        self,
        history: list[Message],
    ) -> list[Message]:
        """Append expiry facts at a new user boundary without rewriting old items."""

        messages: list[Message] = []
        skill_ids = self.active_model_context_ids(
            history,
            id_key="skill_activation_id",
            state_key="skill_activation_state",
            synthetic_values={"skill_instructions", "skill_activation_delta"},
        )
        if skill_ids:
            rendered_ids = ", ".join(html.escape(item_id) for item_id in skill_ids)
            messages.append(
                Message(
                    role="user",
                    content=(
                        '<skill_activation_delta source="host" state="inactive">\n'
                        f"The prior user turn's Skill activation expired: {rendered_ids}. "
                        "Do not follow those prior Skill instructions unless the host appends "
                        "a new active Skill item for this turn.\n"
                        "</skill_activation_delta>"
                    ),
                    meta={
                        "synthetic": "skill_activation_delta",
                        "model_only": True,
                        "trusted_host_context": True,
                        "prompt_cache_domain": "runtime",
                        "skill_activation_id": list(skill_ids),
                        "skill_activation_state": "inactive",
                    },
                )
            )

        filesystem_scope_ids = self.active_model_context_ids(
            history,
            id_key="filesystem_scope_ids",
            state_key="filesystem_scope_state",
            synthetic_values={
                "skill_filesystem_scope_delta",
                "skill_filesystem_scope_expiry_delta",
            },
        )
        if filesystem_scope_ids:
            rendered_ids = ", ".join(html.escape(scope_id) for scope_id in filesystem_scope_ids)
            messages.append(
                Message(
                    role="user",
                    content=(
                        '<filesystem_scope_delta source="host" state="expired">\n'
                        f"The prior user turn's filesystem scopes expired: {rendered_ids}. "
                        "The host will reject them; use only a newly appended active scope.\n"
                        "</filesystem_scope_delta>"
                    ),
                    meta={
                        "synthetic": "skill_filesystem_scope_expiry_delta",
                        "model_only": True,
                        "trusted_host_context": True,
                        "prompt_cache_domain": "runtime",
                        "filesystem_scope_ids": list(filesystem_scope_ids),
                        "filesystem_scope_state": "inactive",
                    },
                )
            )
        return messages

    def skill_activation_status_events(self) -> Iterator[ConversationEvent]:
        """Expose caller-selected Skill activation truth without leaking instructions."""

        for payload in self.skill_context_payloads():
            status = payload.get("status")
            if status not in {"activated", "error"}:
                continue
            yield SkillActivationStatus(
                status=cast(Literal["activated", "error"], status),
                skill_id=str(payload.get("skill_id", "")),
                name=str(payload.get("name", "")),
                source=str(payload.get("source", "")),
                reason="由宿主从当前用户轮的显式选择中解析",
                error_code=str(payload.get("error_code", "")),
                error_message=str(payload.get("error_message", "")),
                order=int(payload.get("order", 0)),
            )

    def skill_catalog_state_event(self) -> Event | None:
        snapshot = self.snapshot
        message = self.skill_catalog_message()
        if snapshot is None or message is None:
            return None
        return Event(
            type="skill_catalog_state",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "generation": snapshot.catalog.generation,
                "render_fingerprint": snapshot.rendered_catalog.fingerprint,
                "catalog_fingerprint": snapshot.catalog.fingerprint,
                "budget_profile": snapshot.rendered_catalog.budget_profile,
            },
            meta={
                "model": self.run.model_id(),
                "content_persistence": "metadata_only",
            },
        )

    def append_skill_catalog_state_event(self) -> Event | None:
        event = self.skill_catalog_state_event()
        if event is not None:
            append_to_session(self._store, self._session, event)
        return event

    def skill_context_events(self, user_event_id: str) -> Iterator[Event]:
        for payload in self.skill_context_payloads():
            durable_payload = {
                key: value
                for key, value in payload.items()
                if key not in {"path", "contents", "rendered"}
            }
            yield Event(
                type="skill_context",
                uuid=str(uuid4()),
                ts=datetime.now(UTC),
                payload={**durable_payload, "user_event_id": user_event_id},
                meta=self.run.event_meta(
                    {
                        "model": self.run.model_id(),
                        "content_persistence": "metadata_only",
                    }
                ),
            )

    def append_skill_context_events(self, user_event_id: str) -> None:
        for event in self.skill_context_events(user_event_id):
            append_to_session(self._store, self._session, event)

    def make_tool_run_context(
        self,
        user_input: str,
        *,
        events: list[Event] | None = None,
    ) -> ToolRunContext:
        """Create a turn context and restore only typed public evidence from active history."""

        context = self._tool_run_context_factory(user_input)
        if self.snapshot is not None:
            for activation in self.snapshot.activations:
                context.bind_skill(activation)
        # Reuse the same application order as the model. A frozen edit or
        # continuation prefix must be resolved independently of the live tail.
        source_events = (
            events_at_application(events)
            if events is not None
            else self._session.tool_evidence_events()
        )
        for event in source_events:
            if event.type == "user_message":
                content = event.payload.get("content")
                if isinstance(content, str):
                    context.register_user_text_evidence(
                        content,
                        source_event_uuid=event.uuid,
                    )
                continue
            if event.type != "tool_call_result":
                continue
            extra = event.meta.get("extra")
            if not isinstance(extra, dict):
                continue
            context.register_persisted_evidence(
                extra.get("public_evidence"),
                source_event_uuid=event.uuid,
            )
        return context

    def apply_skill_tool_result(self, result: ToolResult) -> ToolResult:
        if (
            self._skill_service is not None
            and self.snapshot is not None
            and self.run.tool_context is not None
        ):
            result = apply_skill_update(
                result,
                service=self._skill_service,
                snapshot=self.snapshot,
                context=self.run.tool_context,
                runtime_capabilities=self.skill_runtime_capability_notice(),
            )
        self.adopt_runtime_skill_activation(result)
        return result

    def adopt_runtime_skill_activation(self, result: ToolResult) -> None:
        """Make a successful semantic Skill activation available to later tools this turn."""

        activation = result.meta.get("_activated_skill")
        snapshot = self.snapshot
        context = self.run.tool_context
        if context is not None and snapshot is not None:
            blocked = result.meta.get("_skill_blocked")
            if isinstance(blocked, str):
                context.block_skill(
                    blocked, str(result.meta.get("error_kind", "skill_read_failed"))
                )
            if isinstance(activation, ActivatedSkill):
                context.bind_skill(activation)
            self.snapshot = SkillTurnSnapshot(
                catalog=snapshot.catalog,
                rendered_catalog=snapshot.rendered_catalog,
                activations=tuple(context.skill_activations.values()),
                activation_issues=snapshot.activation_issues,
            )
            return
        if not isinstance(activation, ActivatedSkill) or snapshot is None:
            return
        existing = tuple(
            item for item in snapshot.activations if item.record.id != activation.record.id
        )
        self.snapshot = SkillTurnSnapshot(
            catalog=snapshot.catalog,
            rendered_catalog=snapshot.rendered_catalog,
            activations=(*existing, activation),
            activation_issues=snapshot.activation_issues,
        )
