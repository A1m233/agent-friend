"""Host-only policy for a tool or its mixed-access operations."""

from __future__ import annotations

from enum import StrEnum

from ..approvals.models import APPROVAL_KINDS
from .protocol import Tool


class ToolAccess(StrEnum):
    QUERY = "query"
    SCOPED = "scoped"
    SERVICE = "service"
    OWNER = "owner"
    INTERACTION = "interaction"
    COMMAND = "command"
    FILESYSTEM = "filesystem"
    DESKTOP_APPLICATION = "desktop_application"
    COMPUTER_USE = "computer_use"
    MEMORY_MAINTENANCE = "memory_maintenance"
    SOCIAL_COMMENT = "social_comment"

    @property
    def approval_kind(self) -> str | None:
        return self.value if self.value in APPROVAL_KINDS else None

    @property
    def requires_owner(self) -> bool:
        return self in (ToolAccess.OWNER, ToolAccess.MEMORY_MAINTENANCE)


AccessPolicy = ToolAccess | tuple[str, dict[str, ToolAccess]]


def access_policy(tool: Tool) -> AccessPolicy:
    """Copy the declaration at registration. Only mixed tools need a selector."""

    def resolve(value: str, action: str = "") -> ToolAccess:
        try:
            return ToolAccess(value)
        except ValueError as exc:
            raise ValueError(f"{tool.name} {action}: unknown tool_access {value!r}") from exc

    declared = getattr(tool, "tool_access", None)
    if isinstance(declared, str):
        return resolve(declared)
    if not isinstance(declared, dict) or not declared:
        raise ValueError(f"{tool.name}: missing tool_access")
    schema = tool.parameters_schema
    selectors = [
        key
        for key in ("action", "operation")
        if key in schema.get("required", []) and key in schema.get("properties", {})
    ]
    if len(selectors) != 1:
        raise ValueError(f"{tool.name}: tool_access needs one required action or operation")
    key = selectors[0]
    choices = schema["properties"][key].get("enum", [])
    mismatch = declared.keys() ^ set(choices)
    if mismatch:
        raise ValueError(f"{tool.name}: tool_access mismatch for {key}: {sorted(mismatch)}")
    return key, {value: resolve(access, value) for value, access in declared.items()}
