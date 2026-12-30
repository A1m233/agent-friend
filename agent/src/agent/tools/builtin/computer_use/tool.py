"""Public tool facades share one host and keep references in the current run."""

from typing import Any, ClassVar

from ....computer_use.runtime import ComputerRuntime
from ...protocol import ToolResult
from .contract import ACT_DESCRIPTION, ACT_SCHEMA, OBSERVE_DESCRIPTION, OBSERVE_SCHEMA


class _ComputerTool:
    tool_access = "computer_use"
    supports_invocation_control: ClassVar[bool] = True
    timeout_seconds: ClassVar[float] = 330
    name: ClassVar[str]

    def __init__(self, runtime: ComputerRuntime) -> None:
        self.runtime = runtime

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        return self.runtime.invoke(self.name, args)


class ComputerObserveTool(_ComputerTool):
    name: ClassVar[str] = "computer_observe"
    description: ClassVar[str] = OBSERVE_DESCRIPTION
    parameters_schema: ClassVar[dict[str, Any]] = OBSERVE_SCHEMA


class ComputerActTool(_ComputerTool):
    name: ClassVar[str] = "computer_act"
    description: ClassVar[str] = ACT_DESCRIPTION
    parameters_schema: ClassVar[dict[str, Any]] = ACT_SCHEMA
