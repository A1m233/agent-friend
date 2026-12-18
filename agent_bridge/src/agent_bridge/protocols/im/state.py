"""Persistent non-secret IM routing and capability state."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from agent.sessions.errors import SessionHistoryChanged

from agent import SessionNotFoundError

__all__ = [
    "ControlCapability",
    "IMBindingKey",
    "IMControlCapabilityState",
    "IMSessionBinding",
    "IMStateReadError",
    "IMStateStore",
]

ControlCapability = Literal["unknown", "supported", "unsupported"]
_SCHEMA_VERSION = 1


class IMStateReadError(RuntimeError):
    """The persisted routing state is inaccessible or invalid."""


@dataclass(frozen=True)
class IMBindingKey:
    im_type: str
    provider_bind_id: str
    chat_scope: str
    chat_id: str


@dataclass(frozen=True)
class IMSessionBinding:
    key: IMBindingKey
    session_id: str
    updated_at: datetime
    last_interaction_at: datetime | None = None
    binding_id: str = ""
    session_created_at: datetime | None = None


@dataclass(frozen=True)
class IMControlCapabilityState:
    im_type: str
    provider_bind_id: str
    status: ControlCapability = "unknown"
    checked_at: datetime | None = None


class IMStateStore:
    """Atomic JSON store for IM session bindings and observed controls capability."""

    def __init__(
        self, path: Path, *, session_created_at: Callable[[str], datetime] | None = None
    ) -> None:
        self._path = Path(path)
        self._session_created_at = session_created_at
        self._lock = threading.RLock()
        self._binding_listeners: list[Callable[[IMBindingKey], None]] = []

    def add_binding_listener(self, listener: Callable[[IMBindingKey], None]) -> None:
        with self._lock:
            self._binding_listeners.append(listener)

    @contextmanager
    def binding_guard(self, expected: IMSessionBinding) -> Iterator[bool]:
        """Serialize a short decision with binding writes, never network I/O."""
        # Read the immutable session header outside the binding lock. A transient
        # I/O error must propagate rather than authorizing a different session.
        if not self.session_matches(expected):
            yield False
            return
        with self._lock:
            current = self._stored_binding(expected.key)
            yield bool(
                current is not None
                and current.binding_id == expected.binding_id
                and current.session_id == expected.session_id
                and current.updated_at == expected.updated_at
                and (
                    current.session_created_at is None
                    or current.session_created_at == expected.session_created_at
                )
            )

    def session_matches(self, binding: IMSessionBinding) -> bool:
        """Check the frozen creation time without re-reading a binding snapshot."""
        if self._session_created_at is None:
            return binding.session_created_at is None
        return (
            binding.session_created_at is not None
            and self._creation(binding.session_id) == binding.session_created_at
        )

    def _creation(self, session_id: str) -> datetime | None:
        if self._session_created_at is None:
            return None
        # Windows may deny even a first-line read during a concurrent append.
        # Bound pure reads tightly; never use a cached SID to bypass an ACL.
        delays = iter((0.001, 0.002, 0.004))
        while True:
            try:
                return self._session_created_at(session_id)
            except SessionNotFoundError:
                return None
            except (SessionHistoryChanged, PermissionError):
                delay = next(delays, None)
                if delay is None:
                    raise
                time.sleep(delay)

    def _with_creation(self, binding: IMSessionBinding) -> IMSessionBinding:
        """A legacy route may only refer to a session that existed when bound."""
        if binding.session_created_at is not None or self._session_created_at is None:
            return binding
        created = self._creation(binding.session_id)
        if created is None or binding.updated_at.tzinfo is None or created > binding.updated_at:
            return binding
        return replace(binding, session_created_at=created)

    def _stored_binding(self, key: IMBindingKey) -> IMSessionBinding | None:
        with self._lock:
            payload = self._load()
            for raw in payload["bindings"]:
                binding = _binding_from_dict(raw)
                if binding.key == key:
                    return binding
        return None

    def get_binding(self, key: IMBindingKey) -> IMSessionBinding | None:
        binding = self._stored_binding(key)
        return self._with_creation(binding) if binding is not None else None

    def matches_binding(self, expected: IMSessionBinding) -> bool:
        with self.binding_guard(expected) as matches:
            return matches

    def set_binding(
        self, key: IMBindingKey, session_id: str, *, expected_created_at: datetime | None = None
    ) -> IMSessionBinding:
        created = self._creation(session_id)
        if self._session_created_at is not None and (
            created is None or (expected_created_at is not None and created != expected_created_at)
        ):
            raise SessionNotFoundError(session_id)
        with self._lock:
            payload = self._load()
            for raw in payload["bindings"]:
                current = _binding_from_dict(raw)
                if current.key != key or current.session_id != session_id:
                    continue
                if current.session_created_at == created:
                    return current
                if (
                    current.session_created_at is None
                    and created is not None
                    and current.updated_at.tzinfo is not None
                    and created <= current.updated_at
                ):
                    # Selecting an existing legacy binding only confirms its identity.
                    current = replace(current, session_created_at=created)
                    raw.update(_binding_to_dict(current))
                    self._save(payload)
                    return current
            binding = IMSessionBinding(
                key=key,
                session_id=session_id,
                updated_at=datetime.now(UTC),
                binding_id=uuid4().hex,
                session_created_at=created,
            )
            payload["bindings"] = [
                raw for raw in payload["bindings"] if _binding_from_dict(raw).key != key
            ]
            payload["bindings"].append(_binding_to_dict(binding))
            self._save(payload)
        return binding

    def list_bindings(self) -> tuple[IMSessionBinding, ...]:
        with self._lock:
            bindings = self._load()["bindings"]
        return tuple(self._with_creation(_binding_from_dict(raw)) for raw in bindings)

    def record_interaction(
        self,
        key: IMBindingKey,
        observed_at: datetime,
    ) -> IMSessionBinding | None:
        if observed_at.tzinfo is None:
            raise ValueError("IM interaction timestamp must include timezone")
        normalized = observed_at.astimezone(UTC)
        with self._lock:
            payload = self._load()
            updated: IMSessionBinding | None = None
            next_bindings: list[dict[str, Any]] = []
            for raw in payload["bindings"]:
                binding = _binding_from_dict(raw)
                if binding.key == key:
                    current = binding.last_interaction_at
                    if current is None or normalized >= current.astimezone(UTC):
                        binding = replace(binding, last_interaction_at=normalized)
                    updated = binding
                next_bindings.append(_binding_to_dict(binding))
            if updated is None:
                return None
            payload["bindings"] = next_bindings
            self._save(payload)
            return updated

    def delete_binding(self, key: IMBindingKey) -> None:
        with self._lock:
            payload = self._load()
            next_bindings = [
                raw for raw in payload["bindings"] if _binding_from_dict(raw).key != key
            ]
            if len(next_bindings) == len(payload["bindings"]):
                return
            payload["bindings"] = next_bindings
            self._save(payload)

    def capability(self, im_type: str, provider_bind_id: str) -> IMControlCapabilityState:
        with self._lock:
            payload = self._load()
            for raw in payload["capabilities"]:
                state = _capability_from_dict(raw)
                if state.im_type == im_type and state.provider_bind_id == provider_bind_id:
                    return state
        return IMControlCapabilityState(im_type=im_type, provider_bind_id=provider_bind_id)

    def set_capability(
        self,
        im_type: str,
        provider_bind_id: str,
        status: ControlCapability,
    ) -> IMControlCapabilityState:
        state = IMControlCapabilityState(
            im_type=im_type,
            provider_bind_id=provider_bind_id,
            status=status,
            checked_at=datetime.now(UTC),
        )
        with self._lock:
            payload = self._load()
            payload["capabilities"] = [
                raw
                for raw in payload["capabilities"]
                if not (
                    str(raw.get("im_type", "")) == im_type
                    and str(raw.get("provider_bind_id", "")) == provider_bind_id
                )
            ]
            payload["capabilities"].append(_capability_to_dict(state))
            self._save(payload)
        return state

    def delete_provider(self, im_type: str, provider_bind_id: str) -> None:
        with self._lock:
            payload = self._load()
            bindings = [
                raw
                for raw in payload["bindings"]
                if not (
                    str(raw.get("im_type", "")) == im_type
                    and str(raw.get("provider_bind_id", "")) == provider_bind_id
                )
            ]
            capabilities = [
                raw
                for raw in payload["capabilities"]
                if not (
                    str(raw.get("im_type", "")) == im_type
                    and str(raw.get("provider_bind_id", "")) == provider_bind_id
                )
            ]
            if bindings == payload["bindings"] and capabilities == payload["capabilities"]:
                return
            payload["bindings"] = bindings
            payload["capabilities"] = capabilities
            self._save(payload)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return cast(dict[str, Any], json.loads(json.dumps(self._load())))

    def replace(self, payload: dict[str, Any]) -> None:
        normalized = _normalize_payload(payload)
        with self._lock:
            self._save(normalized)

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            return _normalize_payload(raw)
        except FileNotFoundError:
            return _empty_payload()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise IMStateReadError("Cannot read IM state") from exc

    def _save(self, payload: dict[str, Any]) -> None:
        old = {
            binding.key: (binding.session_id, binding.updated_at, binding.binding_id)
            for binding in (_binding_from_dict(raw) for raw in self._load()["bindings"])
        }
        new = {
            binding.key: (binding.session_id, binding.updated_at, binding.binding_id)
            for binding in (_binding_from_dict(raw) for raw in payload["bindings"])
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._path.with_suffix(self._path.suffix + ".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temp.replace(self._path)
        for key in old.keys() | new.keys():
            if old.get(key) != new.get(key):
                for listener in tuple(self._binding_listeners):
                    listener(key)


def _empty_payload() -> dict[str, Any]:
    return {"schema_version": _SCHEMA_VERSION, "bindings": [], "capabilities": []}


def _normalize_payload(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("IM state root must be an object")
    version = raw.get("schema_version")
    if str(version) != str(_SCHEMA_VERSION):
        raise ValueError("unsupported IM state schema")
    bindings = raw.get("bindings")
    capabilities = raw.get("capabilities", [])
    if not isinstance(bindings, list) or not isinstance(capabilities, list):
        raise ValueError("IM state collections must be lists")
    for binding in bindings:
        _binding_from_dict(binding)
    for capability in capabilities:
        _capability_from_dict(capability)
    if not isinstance(raw.get("legacy_lookup_disabled", False), bool):
        raise ValueError("invalid legacy lookup flag")
    return {
        "schema_version": _SCHEMA_VERSION,
        "bindings": bindings,
        "capabilities": capabilities,
        **({"legacy_lookup_disabled": True} if raw.get("legacy_lookup_disabled") else {}),
    }


def imported_binding_id(operation: str, original_id: str) -> str:
    return uuid5(NAMESPACE_URL, f"agent-friend/import/{operation}/{original_id}").hex


def imported_routes(
    payload: dict[str, Any] | None, *, operation: str, activated: datetime
) -> dict[str, Any]:
    """Rotate previously proven routes only. A missing legacy identity cannot be inferred
    from a same-named session in the replacement files.
    """
    state = _normalize_payload(payload) if payload is not None else _empty_payload()
    fresh = []
    keys: set[IMBindingKey] = set()
    for raw in state["bindings"]:
        route = _binding_from_dict(raw)
        if route.key in keys:
            raise ValueError("ambiguous imported IM binding")
        keys.add(route.key)
        if route.session_created_at is None or route.updated_at.tzinfo is None:
            continue
        fresh.append(
            _binding_to_dict(
                replace(
                    route,
                    binding_id=imported_binding_id(operation, route.binding_id),
                    updated_at=activated,
                    last_interaction_at=None,
                )
            )
        )
    return {**state, "bindings": fresh, "legacy_lookup_disabled": True}


def _binding_to_dict(binding: IMSessionBinding) -> dict[str, Any]:
    return {
        **asdict(binding.key),
        "session_id": binding.session_id,
        "binding_id": binding.binding_id,
        "session_created_at": (
            binding.session_created_at.isoformat() if binding.session_created_at else None
        ),
        "updated_at": binding.updated_at.isoformat(),
        "last_interaction_at": (
            binding.last_interaction_at.isoformat() if binding.last_interaction_at else None
        ),
    }


def _binding_from_dict(raw: object) -> IMSessionBinding:
    if not isinstance(raw, dict):
        raise ValueError("binding must be an object")
    key = IMBindingKey(
        im_type=str(raw["im_type"]),
        provider_bind_id=str(raw["provider_bind_id"]),
        chat_scope=str(raw["chat_scope"]),
        chat_id=str(raw["chat_id"]),
    )
    session_id = str(raw["session_id"])
    updated_at = datetime.fromisoformat(str(raw["updated_at"]))
    if "binding_id" in raw:
        binding_id = UUID(str(raw["binding_id"])).hex
    else:
        # v1 routes originally carried only the timestamp. Keep reads stable
        # across restarts without rewriting the user's file on a read.
        identity = json.dumps([asdict(key), session_id, updated_at.isoformat()], sort_keys=True)
        binding_id = uuid5(NAMESPACE_URL, f"agent-friend/im-binding/{identity}").hex
    created = raw.get("session_created_at")
    created_at = datetime.fromisoformat(str(created)) if created is not None else None
    if created_at is not None and created_at.tzinfo is None:
        raise ValueError("binding session creation must include timezone")
    return IMSessionBinding(
        key=key,
        session_id=session_id,
        updated_at=updated_at,
        binding_id=binding_id,
        session_created_at=created_at,
        last_interaction_at=(
            datetime.fromisoformat(str(raw["last_interaction_at"]))
            if raw.get("last_interaction_at") is not None
            else None
        ),
    )


def _capability_to_dict(state: IMControlCapabilityState) -> dict[str, Any]:
    return {
        "im_type": state.im_type,
        "provider_bind_id": state.provider_bind_id,
        "status": state.status,
        "checked_at": state.checked_at.isoformat() if state.checked_at else None,
    }


def _capability_from_dict(raw: object) -> IMControlCapabilityState:
    if not isinstance(raw, dict):
        raise ValueError("capability must be an object")
    status = str(raw.get("status", "unknown"))
    if status not in ("unknown", "supported", "unsupported"):
        raise ValueError(f"invalid control capability: {status}")
    checked_raw = raw.get("checked_at")
    return IMControlCapabilityState(
        im_type=str(raw["im_type"]),
        provider_bind_id=str(raw["provider_bind_id"]),
        status=status,  # type: ignore[arg-type]
        checked_at=datetime.fromisoformat(str(checked_raw)) if checked_raw else None,
    )
