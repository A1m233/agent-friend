"""Trusted routing and authorship of the last input adopted before dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..system_prompt.surfaces import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE

if TYPE_CHECKING:
    from ..sessions.events import Event
    from ..sessions.session import Session


def supports_owner_surface(surface: str | None) -> bool:
    return surface in (DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE)


def has_owner_route(surface: str | None, destination: str | None) -> bool:
    if not supports_owner_surface(surface):
        return False
    if surface == IM_QQ_SURFACE:
        return isinstance(destination, str) and bool(destination.strip())
    return destination in (None, "")


def _is_current_request(event: Event, run_id: str) -> bool:
    content = event.payload.get("content")
    return (
        bool(run_id)
        and event.meta.get("run_id") == run_id
        and "request_source" not in event.payload
        and isinstance(content, str)
        and bool(content.strip())
    )


def matches_owner_receipt(
    event: Event,
    *,
    run_id: str,
    surface: str,
    destination: str,
    binding_version: str | None = None,
) -> bool:
    """Check the original receipt, including fields omitted from the model projection."""
    route = event.meta.get("input_route")
    source = event.meta.get("input_source")
    if (
        event.type != "user_input_received"
        or not _is_current_request(event, run_id)
        or not has_owner_route(surface, destination)
        or not isinstance(route, dict)
        or route.get("surface") != surface
        or (route.get("interaction_destination_id") or "") != destination
        or not isinstance(source, dict)
    ):
        return False
    if surface == DESKTOP_CHAT_SURFACE:
        return not source.get("kind") and binding_version is None
    version = source.get("binding_version")
    return (
        source.get("kind") == "im"
        and source.get("platform") == "qq"
        and isinstance(version, str)
        and bool(version.strip())
        and (binding_version is None or binding_version == version)
    )


@dataclass(frozen=True, slots=True)
class InvocationOrigin:
    run_id: str
    surface: str
    destination: str
    owner_message_id: str | None = None

    @classmethod
    def capture(
        cls,
        session: Session,
        latest: Event | None,
        *,
        run_id: str | None,
        surface: str | None,
        destination: str | None,
    ) -> InvocationOrigin:
        # Never search backwards after a synthetic input or borrow a pending receipt.
        origin = cls(run_id or "", surface or "", destination or "")
        if (
            latest is None
            or latest.type != "user_message"
            or session.origin_kind == "inner_world"
            or not _is_current_request(latest, origin.run_id)
            or not has_owner_route(surface, destination)
        ):
            return origin
        raw = session.raw_event_by_id(latest.uuid)
        if raw is None or (
            raw.type != "user_message"
            and not matches_owner_receipt(
                raw, run_id=origin.run_id, surface=origin.surface, destination=origin.destination
            )
        ):
            return origin
        return cls(origin.run_id, origin.surface, origin.destination, latest.uuid)
