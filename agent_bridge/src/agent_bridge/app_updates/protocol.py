"""Authenticated host-to-Bridge wire format. No installer or credentials cross it."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class UpdateEvent(_WireModel):
    kind: Literal["available", "installed", "failed"]
    version: str
    fromVersion: str | None = None
    notes: str
    url: str | None = None
    reason: str | None = None


class ManualRequest(_WireModel):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    version: str
    state: Literal[
        "awaiting_reply",
        "downloading",
        "waiting",
        "paused",
        "preparing",
        "installing",
        "cancelled",
        "expired",
        "failed",
        "superseded",
    ]
    reason: str | None = None


class Snapshot(_WireModel):
    revision: int = Field(ge=0)
    supported: bool
    currentVersion: str | None = None
    targetVersion: str | None = None
    size: int | None = Field(default=None, ge=0)
    downloaded: int = Field(ge=0)
    notes: str
    url: str | None = None
    phase: Literal[
        "unsupported",
        "idle",
        "checking",
        "available",
        "downloading",
        "ready",
        "waiting",
        "preparing",
        "installing",
        "failed",
        "installed",
    ]
    reason: str | None = None
    lastCheckedAt: str | None = None
    autoUpdate: bool
    notify: bool
    events: list[UpdateEvent]
    lastResult: UpdateEvent | None = None
    manualPending: bool = False
    manualRequest: ManualRequest | None = None


class Instance(_WireModel):
    instanceId: str


class SnapshotRequest(Instance):
    snapshot: Snapshot


class Completion(SnapshotRequest):
    id: str
    error: str | None = None


class InstallStatusRequest(Instance):
    id: str
