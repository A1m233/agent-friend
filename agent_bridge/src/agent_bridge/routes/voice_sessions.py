"""Conditional voice controls. Never send these requests to a legacy mutation route."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime
from uuid import UUID, uuid4

from agent.runtime import SessionBusyError
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from agent import PersonaAmbiguousError, PersonaNotFoundError, SessionNotFoundError

from ..assembly import BridgeRuntime


class VoiceTarget(BaseModel):
    call_id: UUID
    session_id: str
    expected_session_created_at: datetime


class VoiceDial(BaseModel):
    call_id: UUID
    session_id: str | None = None
    expected_session_created_at: datetime | None = None
    persona: str | None = None
    model: str | None = None


def register_voice_session_routes(router: APIRouter, runtime: BridgeRuntime) -> None:
    manager = runtime.persistent_session_manager
    owners = runtime.voice_calls

    @contextmanager
    def reserve(sid: str) -> Iterator[None]:
        try:
            with ExitStack() as stack:
                if runtime.agent_runtime is not None:
                    stack.enter_context(
                        runtime.agent_runtime.try_reserve_session_mutation(sid, cancel_queued=False)
                    )
                stack.enter_context(runtime.turn_coordinator.try_hold(sid))
                yield
        except SessionBusyError as exc:
            raise HTTPException(409, detail="session_busy") from exc
        except SessionNotFoundError as exc:
            raise HTTPException(404, detail="session_not_found") from exc

    def require_owner(body: VoiceTarget) -> None:
        if not owners.matches(body.session_id, body.expected_session_created_at, str(body.call_id)):
            raise HTTPException(409, detail="voice_call_changed")
        if manager.reader.identity(body.session_id).created_at != body.expected_session_created_at:
            raise HTTPException(409, detail="voice_session_changed")

    @router.post("/voice/sessions/bind")
    def bind(body: VoiceDial) -> dict[str, str | None]:
        if (body.session_id is None) != (body.expected_session_created_at is None):
            raise HTTPException(422, detail="voice_target_required")
        sid = str(uuid4()) if body.session_id is None else body.session_id
        with reserve(sid):
            if body.session_id is None:
                try:
                    persona = runtime.catalog.find_by_name(body.persona or runtime.default_persona)
                    session = manager.create(
                        persona=persona.name,
                        persona_id=persona.id,
                        model=body.model or runtime.default_model,
                        channel="voice",
                        session_id=sid,
                    )
                except (PersonaNotFoundError, PersonaAmbiguousError, ValueError) as exc:
                    raise HTTPException(400, detail=str(exc)) from exc
            else:
                if manager.reader.identity(sid).created_at != body.expected_session_created_at:
                    raise HTTPException(409, detail="voice_session_changed")
                session = manager.open_for_execution(sid)
                if session.created_at != body.expected_session_created_at:
                    raise HTTPException(409, detail="voice_session_changed")
                manager.start_conversation(session).switch_channel("voice")
            owners.bind(sid, session.created_at, str(body.call_id))
            return {
                "call_id": str(body.call_id),
                "session_id": sid,
                "session_created_at": session.created_at.isoformat(),
                "creation_identity": (
                    str(session.creation_identity)
                    if body.session_id is None and session.creation_identity
                    else None
                ),
            }

    @router.post("/voice/sessions/check")
    def check(body: VoiceTarget) -> dict[str, str]:
        with reserve(body.session_id):
            require_owner(body)
            return {"call_id": str(body.call_id)}

    @router.post("/voice/sessions/release")
    def release(body: VoiceTarget) -> dict[str, str]:
        try:
            with reserve(body.session_id):
                require_owner(body)
                session = manager.open_for_execution(body.session_id)
                if session.created_at != body.expected_session_created_at:
                    raise HTTPException(409, detail="voice_session_changed")
                manager.start_conversation(session).switch_channel("text")
                return {"call_id": str(body.call_id)}
        finally:
            owners.end(body.session_id, body.expected_session_created_at, str(body.call_id))
