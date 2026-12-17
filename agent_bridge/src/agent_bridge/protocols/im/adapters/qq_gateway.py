"""Keep recoverable QQ input ahead of the gateway's resume cursor."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from qqbot_agent_sdk.dto import EventType, OPCode, parse_ws_payload
from qqbot_agent_sdk.event_parser import EventParser
from qqbot_agent_sdk.websocket import QQWebSocket as SDKWebSocket
from qqbot_agent_sdk.websocket import WSCallbacks

from ..event import InboundEvent

DISPATCH_EVENT_ID = "_af_dispatch_event_id"
logger = logging.getLogger(__name__)


@dataclass(kw_only=True)
class GatewayCallbacks(WSCallbacks):
    current: Callable[[], bool]
    persist: Callable[[InboundEvent], None] | None


class QQWebSocket(SDKWebSocket):
    # Accessed only on the SDK's listener thread. An exception leaves the read
    # loop immediately, so at most one event needs to survive the reconnect.
    _unconfirmed: InboundEvent | None = None

    def _dispatch_payload(self, raw: dict[str, Any]) -> None:
        callbacks = self._cb
        if isinstance(callbacks, GatewayCallbacks):
            if not callbacks.current():
                return
            if callbacks.persist is not None:
                self._accept_before_cursor(raw, callbacks.persist)
                if not callbacks.current():
                    return

        # d.id identifies the interaction for ACK; outer id identifies the event
        # for a message reply. Keep both without changing the SDK parser or ACK.
        if raw.get("op") == 0 and raw.get("t") == "INTERACTION_CREATE":
            data = raw.get("d")
            if isinstance(data, dict):
                data = dict(data)
                data.pop(DISPATCH_EVENT_ID, None)
                event_id = raw.get("id")
                if isinstance(event_id, str) and event_id:
                    data[DISPATCH_EVENT_ID] = event_id
                raw = {**raw, "d": data}
        super()._dispatch_payload(raw)

    def _accept_before_cursor(
        self, raw: dict[str, Any], persist: Callable[[InboundEvent], None]
    ) -> None:
        # The SDK persists 's' before _handle_dispatch and deduplicates before
        # on_message_event. Neither step can be undone by an async callback.
        if self._unconfirmed is not None:
            self._persist(self._unconfirmed, persist)
        payload = parse_ws_payload(raw)
        if payload.op != OPCode.DISPATCH or payload.t != EventType.C2C_MESSAGE_CREATE:
            return
        try:
            event = EventParser.parse(payload.t, payload.d or {})
        except (TypeError, ValueError, AttributeError, OverflowError):
            logger.warning("QQ C2C malformed event ignored")
            return
        if event is not None:
            self._persist(event, persist)

    def _persist(self, event: InboundEvent, persist: Callable[[InboundEvent], None]) -> None:
        try:
            persist(event)
        except Exception as exc:
            self._unconfirmed = event
            # _listen_loop reconnects after a reader exception. Never include
            # message text, URLs or the storage exception in SDK diagnostics.
            raise RuntimeError(f"QQ input not saved ({type(exc).__name__})") from None
        self._unconfirmed = None

    def _handle_dispatch(self, event_type: str, data: dict[str, Any]) -> None:
        if (
            event_type == EventType.C2C_MESSAGE_CREATE
            and isinstance(self._cb, GatewayCallbacks)
            and self._cb.persist is not None
        ):
            # The inbox already owns delivery, including deduplication.
            return
        super()._handle_dispatch(event_type, data)
