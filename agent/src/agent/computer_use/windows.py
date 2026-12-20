"""Map one Windows window observation or input to the bounded Cua driver."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from ..attachments import AttachmentError
from ..image_reading.service import validate_image
from .transport import CuaTransport, DriverError, DriverReply
from .win32 import Window, is_foreground, physical_bounds, verify_foreground, verify_window

__all__ = ["Element", "Frame", "Window", "WindowsDriver", "preflight_action"]


@dataclass(frozen=True, slots=True)
class Element:
    token: str
    role: str
    label: str
    value: str
    automation_id: str
    status: str = ""
    bounds: tuple[int, ...] = ()
    _screen_rect: tuple[int, ...] = field(default=(), repr=False)

    @property
    def identity(self) -> tuple[str, str, str, tuple[int, ...]]:
        # The driver's token is single-snapshot. Compare the original UIA rectangle
        # across reads even if the second read requested no screenshot.
        return self.role, self.automation_id, self.label, self._screen_rect or self.bounds


@dataclass(frozen=True, slots=True)
class Frame:
    window: Window
    elements: tuple[Element, ...]
    revision: int
    image: bytes | None = field(default=None, repr=False)
    width: int = 0
    height: int = 0
    truncated: bool = False
    capture_id: str = ""
    enabled: bool = True
    owned_windows: tuple[int, ...] = ()
    window_bounds: tuple[int, ...] = ()


def _rect(value: object, *, window: bool = False) -> tuple[int, ...]:
    if not isinstance(value, dict):
        return ()
    fields: list[int] = []
    for key in ("x", "y", "width", "height") if window else ("x", "y", "w", "h"):
        component = value.get(key)
        if type(component) is not int:
            return ()
        fields.append(component)
    return tuple(fields)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _rows(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = data.get(key, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise DriverError("driver_protocol")
    return rows


def _elements(data: dict[str, Any], *, screenshot: bool) -> tuple[Element, ...]:
    result: list[Element] = []
    tokens: set[str] = set()
    for key in ("elements", "observations"):
        for row in _rows(data, key):
            token = _text(row.get("element_token")) if key == "elements" else ""
            if token:
                if (
                    token in tokens
                    or token != f"{data.get('snapshot_id')}:{row.get('element_index')}"
                ):
                    raise DriverError("driver_protocol")
                tokens.add(token)
            status: list[str] = []
            if row.get("enabled") is False:
                status.append("disabled")
                token = ""
            if isinstance(row.get("selected"), bool):
                status.append("selected" if row["selected"] else "unselected")
            private = row.get("is_password") is True
            if private:
                status.append("password")
            result.append(
                Element(
                    token=token,
                    role=_text(row.get("role")),
                    label="" if private else _text(row.get("label")),
                    value="" if private else _text(row.get("value")),
                    automation_id=_text(row.get("automation_id")),
                    status=" ".join(status),
                    bounds=_rect(row.get("screenshot_frame")) if screenshot else (),
                    _screen_rect=_rect(row.get("frame")),
                )
            )
    return tuple(result)


def _image_size(reply: DriverReply) -> tuple[int, int]:
    if (
        not reply.image
        or reply.mime_type != "image/png"
        or not reply.image.startswith(b"\x89PNG\r\n\x1a\n")
        or reply.data.get("screenshot_frame_valid") is False
    ):
        raise DriverError("screenshot_unavailable")
    try:
        size = validate_image(reply.image)
    except AttachmentError as exc:
        raise DriverError("screenshot_unavailable") from exc
    if size != (reply.data.get("screenshot_width"), reply.data.get("screenshot_height")):
        raise DriverError("driver_protocol")
    return size


def _frame(window: Window, reply: DriverReply, *, screenshot: bool) -> Frame:
    data = reply.data
    if data.get("pid") != window.pid or data.get("window_id") != window.window_id:
        raise DriverError("target_changed")
    revision = data.get("ui_tree_revision")
    if type(revision) is not int or revision < 0 or "elements" not in data:
        raise DriverError("driver_protocol")
    width, height = _image_size(reply) if screenshot else (0, 0)
    owned: list[int] = []
    for item in _rows(data, "owned_windows"):
        hwnd = item.get("window_id")
        if type(hwnd) is not int or hwnd <= 0:
            raise DriverError("driver_protocol")
        owned.append(hwnd)
    return Frame(
        window=replace(window, title=_text(data.get("window_title", window.title))),
        elements=_elements(data, screenshot=screenshot),
        revision=revision,
        image=reply.image if screenshot else None,
        width=width,
        height=height,
        truncated=bool(
            data.get("truncated")
            or data.get("observations_truncated")
            or data.get("degraded")
            or data.get("elements_complete") is False
        ),
        capture_id=_text(data.get("capture_id")) if screenshot else "",
        enabled=data.get("window_enabled") is not False,
        owned_windows=tuple(sorted(owned)),
        window_bounds=_rect(data.get("window_bounds"), window=True),
    )


_FIELDS = {
    "click": {"element_id", "element_token", "x", "y", "count", "button"},
    "type_text": {"element_id", "element_token", "text"},
    "press_key": {"key"},
    "hotkey": {"keys"},
    "drag": {"from_x", "from_y", "to_x", "to_y"},
    "scroll": {"x", "y", "direction", "amount"},
}
_MODIFIERS = {
    "control": "ctrl",
    "ctrl": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "win": "win",
    "windows": "win",
    "cmd": "win",
    "command": "win",
}
_NAMED_KEYS = {
    "enter",
    "return",
    "tab",
    "escape",
    "esc",
    "space",
    "backspace",
    "delete",
    "del",
    "insert",
    "ins",
    "home",
    "end",
    "pageup",
    "pgup",
    "pagedown",
    "pgdn",
    "up",
    "down",
    "left",
    "right",
    "capslock",
    "numlock",
    *(f"f{i}" for i in range(1, 13)),
}


def _valid_key(key: object, *, chord: bool) -> bool:
    if not isinstance(key, str):
        return False
    if len(key) == 1:
        return key.isprintable() and (not chord or key.isascii())
    return key.lower() in _NAMED_KEYS or (not chord and key.lower() in _MODIFIERS)


def preflight_action(action: dict[str, Any]) -> None:
    """Reject unsupported Windows inputs anywhere in a batch before sending the first one."""
    name = action.get("type")
    if not isinstance(name, str) or name not in _FIELDS or action.keys() - _FIELDS[name] - {"type"}:
        raise DriverError("invalid_action")
    refs = action.keys() & {"element_id", "element_token"}
    if refs:
        if len(refs) != 1 or not _text(action[next(iter(refs))]):
            raise DriverError("invalid_action")
        if {"x", "y", "count", "button"} & action.keys():
            raise DriverError("invalid_action")
    points = ("from_", "to_") if name == "drag" else ("",) if {"x", "y"} & action.keys() else ()
    for prefix in points:
        for axis in ("x", "y"):
            coord = action.get(prefix + axis)
            if type(coord) is not int or coord < 0:
                raise DriverError("invalid_action")
    if name == "click":
        count = action.get("count", 1)
        if not (points or refs) or type(count) is not int or not 1 <= count <= 3:
            raise DriverError("invalid_action")
        if action.get("button", "left") not in ("left", "right", "middle"):
            raise DriverError("invalid_action")
    elif name == "type_text":
        text = _text(action.get("text"))
        if not text or "\0" in text:
            raise DriverError("invalid_action")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise DriverError("invalid_action") from None
    elif name == "scroll":
        amount = action.get("amount")
        if type(amount) is not int or not 1 <= amount <= 50:
            raise DriverError("invalid_action")
        if action.get("direction") not in ("up", "down", "left", "right"):
            raise DriverError("invalid_action")
    elif name == "press_key":
        if not _valid_key(action.get("key"), chord=False):
            raise DriverError("invalid_action")
    elif name == "hotkey":
        # Cua takes only the LAST non-modifier, and an unknown key name can fall
        # back to its first character. Refuse both silently lossy conversions.
        keys = action.get("keys")
        if not isinstance(keys, list) or len(keys) < 2 or not _valid_key(keys[-1], chord=True):
            raise DriverError("invalid_action")
        modifiers = {_MODIFIERS.get(_text(key).lower()) for key in keys[:-1]}
        if None in modifiers or len(modifiers) != len(keys) - 1:
            raise DriverError("invalid_action")


def _check_point(frame: Frame, x: object, y: object) -> None:
    if not frame.image:
        raise DriverError("screenshot_unavailable")
    if (
        type(x) is not int
        or type(y) is not int
        or not (0 <= x < frame.width and 0 <= y < frame.height)
    ):
        raise DriverError("invalid_action")


def _physical_points(frame: Frame, name: str, args: dict[str, Any]) -> tuple[tuple[int, int], ...]:
    """Mirror the pinned driver's screen hit points, without rescaling its input arguments."""
    if name == "scroll" and "x" not in args:
        # The driver's fallback wheel path uses the native window center.
        left, top, width, height = physical_bounds(frame.window)
        return ((left + width // 2, top + height // 2),)
    if "x" not in args and name != "drag":
        # A foreground element click is centered and checked for coverage by Cua.
        return ()
    left, top, width, height = physical_bounds(frame.window)
    # Pixel actions use the DWM frame cropped by one physical pixel on each side.
    # An unexpected mapping or movement invalidates the observation before dispatch.
    if frame.window_bounds != (left + 1, top + 1, width - 2, height - 2):
        raise DriverError("foreground_unavailable")
    origin_x, origin_y, native_w, native_h = frame.window_bounds
    scale = native_w / frame.width
    if name == "click" and frame.capture_id:
        # Capture admission rounds each axis separately. The legacy pixel path
        # uses the width ratio for both axes and truncates, including scroll/drag.
        x = int(args["x"] * scale + 0.5)
        y = int(args["y"] * (native_h / frame.height) + 0.5)
        return ((origin_x + x, origin_y + y),)
    return tuple(
        (origin_x + int(args[p + "x"] * scale), origin_y + int(args[p + "y"] * scale))
        for p in (("from_", "to_") if name == "drag" else ("",))
    )


class WindowsDriver:
    def __init__(self, transport: CuaTransport) -> None:
        self.transport = transport
        self._activation_checked = False

    def _target(self, window: Window, *, for_input: bool = False) -> dict[str, Any]:
        if self.transport.pid != window.pid or self.transport.window_id != window.window_id:
            raise DriverError("target_changed")
        verify_window(window, for_input=for_input)
        return {"pid": window.pid, "window_id": window.window_id}

    def activate(self, window: Window) -> None:
        """One authorized foreground batch may request focus once, before observing."""
        target = self._target(window, for_input=True)
        first = not self._activation_checked
        self._activation_checked = True
        if is_foreground(window):
            return
        if not first:
            raise DriverError("foreground_unavailable")
        reply = self.transport.call("bring_to_front", target).data
        hwnd = hex(window.window_id)
        if (
            reply.get("landed_on_target") is not True
            or reply.get("target_hwnd") != hwnd
            or reply.get("now_fg_hwnd") != hwnd
        ):
            raise DriverError("foreground_unavailable")
        verify_window(window, for_input=True)
        verify_foreground(window, ())

    def observe(self, window: Window, *, screenshot: bool) -> Frame:
        args = self._target(window)
        args.update(tree_format="elements", include_screenshot=screenshot)
        if screenshot:
            # A 1400-pixel square fits even as uncompressed RGBA in the tool image limit.
            args["max_image_dimension"] = 1400
        reply = self.transport.call("get_window_state", args)
        verify_window(window)
        return _frame(window, reply, screenshot=screenshot)

    def act(self, frame: Frame, action: dict[str, Any], *, foreground: bool) -> str:
        if not frame.enabled:
            raise DriverError("window_blocked")
        preflight_action(action)
        if "element_id" in action:
            raise DriverError("stale_element_token")
        name = action["type"]
        args = {key: value for key, value in action.items() if key != "type"}
        if "element_token" in args and not any(
            item.token == args["element_token"] for item in frame.elements
        ):
            raise DriverError("stale_element_token")
        if name == "drag":
            _check_point(frame, args.get("from_x"), args.get("from_y"))
            _check_point(frame, args.get("to_x"), args.get("to_y"))
        elif "x" in args or "y" in args:
            _check_point(frame, args.get("x"), args.get("y"))
            if name == "click" and frame.capture_id:
                args["capture_id"] = frame.capture_id
            if name == "scroll" and not foreground:
                # The driver's background WM_VSCROLL ignores the requested point.
                raise DriverError("background_unavailable")
        if name == "type_text":
            args["literal"] = True
        args.update(self._target(frame.window, for_input=True))
        args.update(
            delivery_mode="foreground" if foreground else "background",
            ui_tree_revision=frame.revision,
        )
        if foreground:
            verify_foreground(frame.window, _physical_points(frame, name, args))
        reply = self.transport.call(name, args)
        effect = reply.data.get("effect")
        if effect == "refused":
            raise DriverError("driver_rejected")
        if effect == "partial":
            raise DriverError("partial_input")
        if effect == "suspected_noop":
            raise DriverError("suspected_noop")
        if effect not in ("confirmed", "unverifiable", None):
            raise DriverError("driver_protocol")
        # Some successful key routes return only a text receipt.
        return "confirmed" if effect == "confirmed" else "unverifiable"
