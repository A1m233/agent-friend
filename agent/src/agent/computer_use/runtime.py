"""Computer input runs in the regular AF tool loop and approval system."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from ..approvals import ApprovalBroker
from ..approvals.reviewer import REVIEW_CONTEXT_ARG
from ..attachments import AttachmentError, AttachmentRef, AttachmentStore
from ..command_runtime.tools import (
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from ..image_reading.service import ImageReadingService
from ..tool_runtime.context import ToolRunContext
from ..tool_runtime.control import (
    TOOL_INVOCATION_CONTROL_ARG,
    ToolInvocationCancelled,
    ToolInvocationControl,
)
from ..tools.protocol import IMAGE_INPUT_SUPPORTED_ARG, ToolResult
from .approval import request_approval
from .observation import DesktopState, Observation
from .outcomes import BatchProgress, result
from .transport import CuaTransport, DriverError, DriverRefusal
from .vendor import driver_executable
from .win32 import list_windows
from .windows import Frame, WindowsDriver, driver_tool, preflight_action

_FOREGROUND = Lock()


@contextmanager
def _exclusive(lock: Lock, code: str) -> Iterator[None]:
    if not lock.acquire(blocking=False):
        raise DriverError(code)
    try:
        yield
    finally:
        lock.release()


def _state(args: dict[str, Any]) -> DesktopState:
    run = args.get(COMMAND_RUN_CONTEXT_ARG)
    if not isinstance(run, ToolRunContext):
        raise DriverError("invalid_context")
    session_id = args.get(COMMAND_SESSION_ID_ARG)
    run_id = args.get(COMMAND_RUN_ID_ARG)
    if not session_id or not run_id or not args.get(COMMAND_TOOL_CALL_ID_ARG):
        raise DriverError("invalid_context")
    key = f"computer:{session_id}:{run_id}"
    state = DesktopState()
    current = run.register_command_resource(key, state, state.close)
    if not isinstance(current, DesktopState) or current.closed:
        raise DriverError("invalid_context")
    return current


def _preflight(
    latest: Observation, actions: list[dict[str, Any]], foreground: bool
) -> list[dict[str, Any]]:
    """ToolRegistry validates the schema. Resolve every target before any input or approval."""
    if not actions:
        raise DriverError("invalid_action")
    details = []
    for action in actions:
        preflight_action(action)
        latest.resolve(action, latest.frame, foreground=foreground)
        item = action.copy()
        if "element_id" in action:
            element = latest.element(action["element_id"])
            item.update(target_role=element.role, target_label=element.label)
        details.append(item)
    return details


class ComputerRuntime:
    def __init__(
        self,
        broker: ApprovalBroker,
        attachments: AttachmentStore | None,
        executable: Callable[[], Path | None] = driver_executable,
    ) -> None:
        self._broker = broker
        self._images = ImageReadingService(attachments) if attachments is not None else None
        self._executable = executable

    def invoke(self, name: str, args: dict[str, Any]) -> ToolResult:
        actions = deepcopy(args.get("actions", []))
        progress = BatchProgress(len(actions))
        try:
            control = args.get(TOOL_INVOCATION_CONTROL_ARG)
            if not isinstance(control, ToolInvocationControl):
                raise DriverError("invalid_context")
            control.set_interruption_result(progress.failure)
            control.check_cancelled()
            state = _state(args)
            with _exclusive(state.lock, "busy"):
                return self._run(name, args, actions, state, control, progress)
        except ToolInvocationCancelled:
            if control is not None and ToolInvocationControl.current() is control:
                raise
            return progress.failure("run_cancelled")
        except DriverError as exc:
            return progress.failure(exc.code)
        except (OSError, AttachmentError):
            return progress.failure("computer_io_error")

    def _run(
        self,
        name: str,
        args: dict[str, Any],
        actions: list[dict[str, Any]],
        state: DesktopState,
        control: ToolInvocationControl,
        progress: BatchProgress,
    ) -> ToolResult:
        operation: Literal["discover", "observe", "act"]
        latest = None
        foreground = args.get("foreground", False)
        if name == "computer_act":
            operation = "act"
            latest = state.require(args["observation_id"])
            ref = latest.window_ref
            screenshot = latest.frame.image is not None
            details = _preflight(latest, actions, foreground)
        else:
            ref = args.get("window_ref", "")
            operation = "observe" if ref else "discover"
            screenshot = bool(ref and args.get("screenshot"))
            details = []
        window = state.windows.get(ref) if ref else None
        if ref and window is None:
            raise DriverError("stale_window")
        if screenshot and (not args.get(IMAGE_INPUT_SUPPORTED_ARG) or self._images is None):
            raise DriverError("images_unsupported")
        request = request_approval(
            self._broker,
            control,
            session_id=args[COMMAND_SESSION_ID_ARG],
            run_id=args[COMMAND_RUN_ID_ARG],
            tool_call_id=args[COMMAND_TOOL_CALL_ID_ARG],
            surface=str(args.get(COMMAND_SURFACE_ARG) or ""),
            review_context=args.get(REVIEW_CONTEXT_ARG),
            reason=args["reason"],
            application_id=f"{window.pid}:{window.started}" if window else "",
            application=window.app if window else "",
            window_title=window.title if window else "",
            operation=operation,
            foreground=foreground,
            screenshot=screenshot,
            actions=details,
        )
        if request.status != "approved":
            raise DriverError(f"approval_{request.status}")

        def check() -> None:
            control.check_cancelled()
            if state.closed or not self._broker.decision_current(request):
                raise DriverError("approval_changed")

        check()
        if window is None:
            return result(state.discover(list_windows()))
        path = self._executable()
        if path is None:
            raise DriverError("driver_unavailable")

        def before_input() -> None:
            check()
            # The transport calls this immediately before writing the first byte.
            # A lost reply after this boundary must never make the input replayable.
            state.latest = None
            progress.sending()
            control.check_cancelled()

        with CuaTransport(
            path,
            pid=window.pid,
            window_id=window.window_id,
            actions=frozenset(driver_tool(item["type"]) for item in actions),
            before_input=before_input,
            before_activate=check if foreground else None,
        ) as transport:
            driver = WindowsDriver(transport)
            check()
            if latest is None:
                frame = driver.observe(window, screenshot=screenshot)
            else:
                frame = _dispatch(driver, latest, actions, foreground, check, progress)
        check()
        return self._publish(state, ref, frame, progress)

    def _publish(
        self, state: DesktopState, ref: str, frame: Frame, progress: BatchProgress
    ) -> ToolResult:
        obs = Observation(ref, frame)
        images: tuple[AttachmentRef, ...] = ()
        if frame.image is not None:
            if self._images is None:
                raise DriverError("images_unsupported")
            images = (self._images.snapshot(frame.image, display_name="window.png").image,)
        state.windows[ref] = frame.window
        state.latest = obs
        return result(
            {
                "status": "dispatched" if progress.total else "observed",
                **(progress.snapshot() if progress.total else {}),
                **obs.public(),
            },
            images=images,
        )


def _dispatch(
    driver: WindowsDriver,
    latest: Observation,
    actions: list[dict[str, Any]],
    foreground: bool,
    check: Callable[[], None],
    progress: BatchProgress,
) -> Frame:
    """Each step uses freshly issued driver tokens, never stale ones from the model."""
    window = latest.frame.window
    screenshot = latest.frame.image is not None
    with _exclusive(_FOREGROUND, "foreground_busy") if foreground else nullcontext():
        if foreground:
            check()
            driver.activate(window)
        for index, action in enumerate(actions):
            check()
            frame = driver.observe(window, screenshot="x" in action or "from_x" in action)
            if index == 0 and frame.window.title != window.title:
                raise DriverError("target_changed")
            resolved = latest.resolve(action, frame, foreground=foreground)
            check()
            try:
                effect = driver.act(frame, resolved, foreground=foreground)
            except DriverRefusal:
                # Only this input was refused. Never restore the consumed observation.
                progress.refused()
                raise
            progress.received(effect)
        check()
        return driver.observe(window, screenshot=screenshot)
