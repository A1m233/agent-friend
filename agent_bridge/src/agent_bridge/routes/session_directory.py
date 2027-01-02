"""Bounded navigation reads. The legacy list is only for clients without this API."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated, Any, Literal

from agent.sessions.errors import SessionError, SessionHistoryChanged, SessionNotFoundError
from agent.sessions.navigation.index import DirectoryCursorError
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from agent.sessions.navigation.service import SessionDirectory

    from agent import SessionManager, SessionSummary


_SessionId = Annotated[str, Field(min_length=1)]


class DirectoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope: Literal["active", "archived", "all"] = "active"
    q: str = ""
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, min_length=1, max_length=8192)
    around_id: _SessionId | None = None
    ids: list[_SessionId] | None = Field(default=None, max_length=100)
    include_config: bool = False


@contextmanager
def _query(manager: SessionManager) -> Iterator[SessionDirectory]:
    try:
        directory = getattr(manager, "directory", None)
        if directory is None:
            # Only a missing capability may send clients back to the legacy full list.
            raise HTTPException(404, detail="session_directory_unsupported")
        yield directory
    except (DirectoryCursorError, SessionNotFoundError, SessionHistoryChanged) as exc:
        raise HTTPException(409, detail="session_directory_changed") from exc
    except ValueError as exc:
        raise HTTPException(400, detail="invalid_session_directory_query") from exc
    except (SessionError, sqlite3.Error, OSError, RuntimeError) as exc:
        raise HTTPException(503, detail="session_directory_unavailable") from exc


def register_session_directory_routes(
    router: APIRouter,
    manager: SessionManager,
    serialize: Callable[[SessionSummary], dict[str, Any]],
) -> None:
    def project(summary: SessionSummary, *, include_config: bool = False) -> dict[str, Any]:
        row = serialize(summary)
        # An index is never authoritative for approvals or the current model.
        row.pop("approval_mode", None)
        row.pop("approval_mode_version", None)
        if not include_config:
            row.pop("model", None)
            row.pop("reasoningPreset", None)
            return row

        # Preserve the title, ordering and archive state at the page watermark.
        # Do not splice in a different session's configuration after ID reuse.
        try:
            current = manager.composer_session(summary.session_id)
        except ValueError as exc:
            # The journal advanced while the composer was reading its configuration.
            raise DirectoryCursorError("session changed during configuration read") from exc
        if (
            current.session_id != summary.session_id
            or current.created_at != summary.created_at
            or current.origin_kind != summary.origin_kind
        ):
            raise DirectoryCursorError("different session at directory entry")
        config = current.current_model_config
        row["model"] = config.model_id
        row["reasoningPreset"] = config.reasoning_preset
        return row

    @router.post("/session-directory/page")
    def page(body: DirectoryQuery) -> dict[str, Any]:
        with _query(manager) as directory:
            result = directory.page(
                scope=body.scope,
                q=body.q,
                limit=body.limit,
                cursor=body.cursor,
                around_id=body.around_id,
                ids=body.ids,
            )
            return {
                "items": [
                    project(item, include_config=body.include_config) for item in result.items
                ],
                "next_cursor": result.next_cursor,
                "prev_cursor": result.prev_cursor,
                "watermark": result.watermark,
            }

    @router.get("/session-directory/changes")
    def changes(after: Annotated[str, Query(min_length=1, max_length=128)]) -> dict[str, Any]:
        with _query(manager) as directory:
            result = directory.changes(after)
            return {
                "items": [project(item) for item in result.items],
                "removed": result.removed,
                "reset": result.reset,
                "watermark": result.watermark,
            }
