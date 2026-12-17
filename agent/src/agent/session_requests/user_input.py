"""One normalized human message, independent of the run which will consume it."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from ..attachments.models import AttachmentRef
from ..message_references import QuotedTextReference
from ..skills.models import SkillSelection
from ..system_prompt.surfaces import InteractionSurfaceId


@dataclass(frozen=True)
class UserInput:
    message_id: str
    text: str
    attachments: tuple[AttachmentRef, ...] = ()
    references: tuple[QuotedTextReference, ...] = ()
    skills: tuple[SkillSelection, ...] = ()
    source: dict[str, Any] = field(default_factory=dict)
    surface: InteractionSurfaceId | None = None
    interaction_destination_id: str | None = None
    turn_context: str | None = None
    # A condition on the write, independent of the original platform fingerprint.
    expected_session_created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.message_id.strip():
            raise ValueError("message_id must not be empty")
        # Ingress adapters can reuse/mutate their metadata after admission.
        object.__setattr__(self, "source", deepcopy(self.source))

    def event_payload(self) -> dict[str, Any]:
        """Unique human-authored content. Trusted ingress identity belongs in event metadata."""
        return {
            "content": self.text,
            "attachments": [item.to_dict() for item in self.attachments],
            "references": [item.to_dict() for item in self.references],
            "skills": [asdict(item) for item in self.skills],
        }

    @property
    def fingerprint(self) -> str:
        """Hash the normalized content and trusted routing facts, never a run ID."""
        payload = {
            **self.event_payload(),
            "source": self.source,
            "surface": self.surface,
            "interaction_destination_id": self.interaction_destination_id,
            "turn_context": self.turn_context,
        }
        encoded = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class InputReceipt:
    session_id: str
    run_id: str
    message_id: str
    previous_event_id: str | None
    session_created_at: str | None = None
