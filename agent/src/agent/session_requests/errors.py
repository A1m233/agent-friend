"""Errors shared by request producers without depending on a trigger type."""

from dataclasses import dataclass


@dataclass
class SessionRequestError(Exception):
    kind: str
    message: str

    def __str__(self) -> str:
        return self.message

    @property
    def reason_code(self) -> str:
        return self.kind


class InputTargetChanged(SessionRequestError):
    """The startup input no longer addresses the selected conversation."""

    def __init__(self) -> None:
        super().__init__("input_target_changed", "原会话已不存在或已发生变化，请重新选择发送目标。")
