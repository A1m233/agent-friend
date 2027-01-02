"""Synthetic HWNDs and pinned driver response shapes. Never enumerate the real desktop."""

from __future__ import annotations

import ctypes
import io
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from agent.computer_use import win32
from agent.computer_use.transport import CuaTransport, DriverError, DriverReply
from agent.computer_use.windows import Frame, Window, WindowsDriver, preflight_action
from PIL import Image

WINDOW = Window(71, 2**33 + 13, "草稿", "test.exe", 231)
TOKEN = "s0000002a:3"


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> Mock:
    api = Mock()
    api.identify.return_value = WINDOW
    api.enabled.return_value = True
    api.iconic.return_value = False
    api.foreground.return_value = WINDOW.window_id
    api.hit_test.return_value = 7
    api.ancestor.return_value = WINDOW.window_id

    def physical_bounds(hwnd: int, kind: int, rect: Any, size: int) -> int:
        assert hwnd == WINDOW.window_id and kind == 9
        rect._obj.left, rect._obj.top = -101, 99
        rect._obj.right, rect._obj.bottom = -79, 113
        return 0

    api.dwm_attribute.side_effect = physical_bounds
    monkeypatch.setattr(win32, "_api_set", lambda: api)
    return api


@pytest.fixture
def call(monkeypatch: pytest.MonkeyPatch, native: Mock) -> Mock:
    call = Mock()
    monkeypatch.setattr(CuaTransport, "call", call)
    return call


@pytest.fixture
def driver(call: Mock) -> WindowsDriver:
    return WindowsDriver(CuaTransport(Path("unused"), pid=WINDOW.pid, window_id=WINDOW.window_id))


def _state(**extra: Any) -> dict[str, Any]:
    return {
        "pid": WINDOW.pid,
        "window_id": WINDOW.window_id,
        "window_title": "草稿 *",
        "window_bounds": {"x": -100, "y": 100, "width": 20, "height": 12},
        "snapshot_id": "s0000002a",
        "ui_tree_revision": 5,
        "elements": [
            {
                "element_token": TOKEN,
                "element_index": 3,
                "role": "Edit",
                "automation_id": "Note",
                "label": "内容",
                "value": "中文",
                "selected": False,
                "frame": {"x": -120, "y": 150, "w": 10, "h": 4},
                "screenshot_frame": {"x": 1, "y": 2, "w": 5, "h": 2},
            },
        ],
        "observations": [{"role": "Text", "label": "就绪"}],
        **extra,
    }


def _pixels() -> DriverReply:
    content = io.BytesIO()
    Image.new("RGB", (10, 6)).save(content, "PNG")
    return DriverReply(
        _state(screenshot_width=10, screenshot_height=6, capture_id="shot"),
        content.getvalue(),
        "image/png",
    )


def test_identify_changed_windows_and_ignore_missing(native: Mock) -> None:
    native.callback.side_effect = lambda fn: fn
    native.enumerate.side_effect = lambda cb, _: cb(1, 0) and cb(WINDOW.window_id, 0)
    native.identify.side_effect = [None, WINDOW, replace(WINDOW, started=232), None]
    assert win32.list_windows() == [WINDOW]
    for _ in range(2):
        with pytest.raises(DriverError, match="target_changed"):
            win32.verify_window(WINDOW)
    native.enumerate.side_effect = None
    native.enumerate.return_value = False
    with pytest.raises(DriverError, match="driver_unavailable"):
        win32.list_windows()


def test_native_identity_rechecks_hwnd_and_closes_process_handle() -> None:
    api = Mock()
    api.open_process.return_value = 2**32 + 5
    pids = iter([WINDOW.pid, WINDOW.pid, WINDOW.pid, 99, WINDOW.pid])

    def owner(hwnd: int, pid: Any) -> bool:
        assert hwnd == WINDOW.window_id
        pid._obj.value = next(pids)
        return True

    def times(handle: int, created: Any, *_: Any) -> bool:
        created._obj.value = WINDOW.started
        return True

    def process(handle: int, flags: int, name: Any, size: Any) -> bool:
        name.value = r"C:\private\test.exe"
        return True

    def title(hwnd: int, text: Any, size: int) -> None:
        text.value = WINDOW.title

    api.owner.side_effect = owner
    api.times.side_effect = times
    api.process_name.side_effect = process
    api.title.side_effect = title
    assert win32._Win32.identify(api, WINDOW.window_id) == WINDOW
    assert win32._Win32.identify(api, WINDOW.window_id) is None
    api.times.side_effect = None
    api.times.return_value = False
    assert win32._Win32.identify(api, WINDOW.window_id) is None
    assert api.close.call_count == 3
    api.close.assert_called_with(api.open_process.return_value)


def test_observation_uses_scoped_controls_and_static_text(
    driver: WindowsDriver, call: Mock
) -> None:
    data = _state(owned_windows=[{"window_id": 12}], window_enabled=False, truncated=True)
    data["elements"].append({"role": "Edit", "is_password": True, "value": "secret"})
    data["elements"].append({"role": "Button", "enabled": False})
    call.return_value = DriverReply(data)
    frame = driver.observe(WINDOW, screenshot=False)
    call.assert_called_once_with(
        "get_window_state",
        {
            "pid": WINDOW.pid,
            "window_id": WINDOW.window_id,
            "tree_format": "elements",
            "include_screenshot": False,
        },
    )
    assert frame.window.title == "草稿 *" and frame.window.identity == WINDOW.identity
    assert frame.owned_windows == (12,) and not frame.enabled and frame.truncated
    edit, password, disabled, static = frame.elements
    assert edit.token == TOKEN and edit.bounds == ()
    assert edit.label == "内容" and edit.value == "中文" and edit.status == "unselected"
    assert password.status == "password" and password.value == ""
    assert disabled.status == "disabled" and not disabled.token
    assert static.label == "就绪" and not static.token
    with pytest.raises(DriverError, match="window_blocked"):
        driver.act(frame, {"type": "click", "element_token": TOKEN}, foreground=False)
    assert call.call_count == 1


def test_changed_or_disabled_window_stops_delivery(
    driver: WindowsDriver, call: Mock, native: Mock
) -> None:
    call.return_value = DriverReply(_state())
    native.identify.side_effect = [WINDOW, replace(WINDOW, pid=78)]
    with pytest.raises(DriverError, match="target_changed"):
        driver.observe(WINDOW, screenshot=False)
    native.identify.side_effect = None
    native.enabled.return_value = False
    with pytest.raises(DriverError, match="window_blocked"):
        driver.act(Frame(WINDOW, (), 1), {"type": "press_key", "key": "return"}, foreground=True)
    assert call.call_count == 1


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        ({"pid": 0}, "target_changed"),
        ({"window_id": 15}, "target_changed"),
        ({"ui_tree_revision": True}, "driver_protocol"),
        ({"elements": "bad"}, "driver_protocol"),
        ({"snapshot_id": "stale"}, "driver_protocol"),
        ({"owned_windows": [{}]}, "driver_protocol"),
    ],
)
def test_refuse_invalid_observation(
    driver: WindowsDriver, call: Mock, extra: dict[str, object], error: str
) -> None:
    call.return_value = DriverReply(_state(**extra))
    with pytest.raises(DriverError, match=error):
        driver.observe(WINDOW, screenshot=False)


def test_match_the_attached_image_not_the_desktop(
    driver: WindowsDriver, call: Mock, native: Mock
) -> None:
    call.side_effect = [DriverReply(_state()), _pixels(), DriverReply({"effect": "confirmed"})]
    text_frame = driver.observe(WINDOW, screenshot=False)
    frame = driver.observe(WINDOW, screenshot=True)
    assert frame.elements[0].identity == text_frame.elements[0].identity
    assert frame.elements[0].bounds == (1, 2, 5, 2)
    assert (frame.width, frame.height) == (10, 6)
    action = {"type": "click", "x": 9, "y": 5, "button": "left", "count": 2}
    assert driver.act(frame, action, foreground=True) == "confirmed"
    native.hit_test.assert_not_called()
    native.dwm_attribute.assert_not_called()
    call.assert_called_with(
        "click",
        {
            "pid": WINDOW.pid,
            "window_id": WINDOW.window_id,
            "capture_id": "shot",
            "delivery_mode": "foreground",
            "ui_tree_revision": 5,
            "x": 9,
            "y": 5,
            "button": "left",
            "count": 2,
        },
    )


def test_no_legacy_click_fallback_without_capture_id(driver: WindowsDriver, call: Mock) -> None:
    call.return_value = _pixels()
    frame = replace(driver.observe(WINDOW, screenshot=True), capture_id="")
    with pytest.raises(DriverError, match="screenshot_unavailable"):
        driver.act(frame, {"type": "click", "x": 1, "y": 1}, foreground=True)
    assert call.call_count == 1


def test_missing_or_mismatched_image_is_not_a_pixel_reference(
    driver: WindowsDriver, call: Mock
) -> None:
    wrong = _pixels()
    wrong.data["screenshot_width"] = 11
    call.side_effect = [
        DriverReply(_state()),
        replace(_pixels(), image=b"junk"),
        wrong,
    ]
    for reason in ("screenshot_unavailable", "screenshot_unavailable", "driver_protocol"):
        with pytest.raises(DriverError, match=reason):
            driver.observe(WINDOW, screenshot=True)


@pytest.mark.parametrize(
    "action",
    [
        {"type": "click", "element_token": TOKEN},
        {"type": "type_text", "element_token": TOKEN, "text": "春天 AF 206"},
        {"type": "press_key", "key": "return"},
        {"type": "hotkey", "keys": ["Control", "SHIFT", "s"]},
        {"type": "drag", "from_x": 0, "from_y": 0, "to_x": 9, "to_y": 5},
        {"type": "scroll", "direction": "down", "amount": 3},
    ],
)
def test_forward_one_action_without_retry(
    driver: WindowsDriver, call: Mock, action: dict[str, Any]
) -> None:
    call.side_effect = [_pixels(), DriverReply({})]
    frame = driver.observe(WINDOW, screenshot=True)
    assert driver.act(frame, action, foreground=False) == "unverifiable"
    forwarded = {k: v for k, v in action.items() if k != "type"}
    if action["type"] == "type_text":
        forwarded["literal"] = True
    elif action["type"] == "hotkey":
        forwarded = {"key": "s", "modifiers": ["ctrl", "shift"]}
    elif action["type"] == "drag":
        forwarded["capture_id"] = "shot"
    call.assert_called_with(
        "press_key" if action["type"] == "hotkey" else action["type"],
        {
            "pid": WINDOW.pid,
            "window_id": WINDOW.window_id,
            "delivery_mode": "background",
            "ui_tree_revision": 5,
            **forwarded,
        },
    )
    assert call.call_count == 2


@pytest.mark.parametrize(
    ("action", "error"),
    [
        ({"type": "click", "element_token": "stale"}, "stale_element_token"),
        ({"type": "click", "element_token": TOKEN, "x": 0, "y": 1}, "invalid_action"),
        ({"type": "click", "x": 10, "y": 1}, "invalid_action"),
        ({"type": "click", "x": False, "y": 5}, "invalid_action"),
        ({"type": "click", "x": 1, "y": 0, "scope": "desktop"}, "invalid_action"),
        ({"type": "drag", "from_x": 1, "from_y": 0, "to_x": -1, "to_y": 3}, "invalid_action"),
        (
            {"type": "scroll", "direction": "up", "amount": 1, "x": 2, "y": 1},
            "background_unavailable",
        ),
    ],
)
def test_unusable_targets_never_dispatched(
    driver: WindowsDriver, call: Mock, action: dict[str, Any], error: str
) -> None:
    call.return_value = _pixels()
    frame = driver.observe(WINDOW, screenshot=True)
    with pytest.raises(DriverError, match=error):
        driver.act(frame, action, foreground=False)
    assert call.call_count == 1


@pytest.mark.parametrize(
    ("effect", "error"),
    [
        ("partial", "partial_input"),
        ("suspected_noop", "suspected_noop"),
        ("refused", "driver_rejected"),
        ("unrecognized", "driver_protocol"),
    ],
)
def test_incomplete_input_interrupts_batch_without_retry(
    driver: WindowsDriver, call: Mock, effect: str, error: str
) -> None:
    call.return_value = DriverReply({"effect": effect})
    with pytest.raises(DriverError, match=error):
        driver.act(Frame(WINDOW, (), 3), {"type": "type_text", "text": "春天"}, foreground=False)
    assert call.call_count == 1


@pytest.mark.parametrize(
    "action",
    [
        {"type": "click", "element_id": "e2"},
        {"type": "click", "element_token": TOKEN},
        {"type": "hotkey", "keys": ["Control", "SHIFT", "S"]},
        {"type": "hotkey", "keys": ["CTRL", "F12"]},
        {"type": "press_key", "key": "PageDown"},
        {"type": "type_text", "element_id": "e1", "text": "中文\n"},
    ],
)
def test_preflight_accepts_supported_key_names_and_both_references(action: dict[str, Any]) -> None:
    preflight_action(action)


@pytest.mark.parametrize(
    "action",
    [
        {"type": "click", "element_id": "e2", "element_token": TOKEN},
        {"type": "hotkey", "keys": ["ctrl", "control", "s"]},
        {"type": "hotkey", "keys": ["X", "Ctrl"]},
        {"type": "hotkey", "keys": ["ctrl", "x", "y"]},
        {"type": "hotkey", "keys": ["ctrl", "shift"]},
        {"type": "hotkey", "keys": ["ctrl", "not-a-key"]},
        {"type": "press_key", "key": "CTRL+A"},
        {"type": "press_key", "key": "F13"},
        {"type": "scroll", "amount": 51, "direction": "up"},
        {"type": "type_text", "text": "abc\ud800"},
    ],
)
def test_preflight_rejects_lossy_or_ambiguous_inputs(action: dict[str, Any]) -> None:
    with pytest.raises(DriverError, match="invalid_action"):
        preflight_action(action)


def _activation(**extra: Any) -> DriverReply:
    return DriverReply(
        {
            "status": "activated",
            "activated": True,
            "pid": WINDOW.pid,
            "window_id": WINDOW.window_id,
            "front_window_id": WINDOW.window_id,
            "exact_window_effect": {"verified": True},
            **extra,
        }
    )


def test_activation_is_once_and_does_not_retake_lost_focus(
    native: Mock, driver: WindowsDriver, call: Mock
) -> None:
    native.foreground.side_effect = [41, WINDOW.window_id, WINDOW.window_id, 52, 52]
    call.return_value = _activation()
    driver.activate(WINDOW)
    driver.activate(WINDOW)
    with pytest.raises(DriverError, match="foreground_unavailable"):
        driver.act(Frame(WINDOW, (), 5), {"type": "press_key", "key": "f6"}, foreground=True)
    with pytest.raises(DriverError, match="foreground_unavailable"):
        driver.activate(WINDOW)
    call.assert_called_once_with(
        "bring_to_front", {"pid": WINDOW.pid, "window_id": WINDOW.window_id}
    )


def test_initial_focus_needs_no_activation_and_must_not_be_reclaimed(
    native: Mock, driver: WindowsDriver, call: Mock
) -> None:
    driver.activate(WINDOW)
    native.foreground.return_value = 43
    with pytest.raises(DriverError, match="foreground_unavailable"):
        driver.activate(WINDOW)
    call.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        "minimized",
        "minimized_after",
        "denied",
        "unconfirmed",
        "missing",
        "wrong",
        "redirected",
        "wrong_pid",
        "unverified",
        "failed",
    ],
)
def test_unavailable_foreground_does_not_send_input(
    failure: str, native: Mock, driver: WindowsDriver, call: Mock
) -> None:
    native.foreground.side_effect = [43, 43 if failure == "unconfirmed" else WINDOW.window_id]
    native.iconic.side_effect = [failure == "minimized", failure == "minimized_after"]
    call.return_value = {
        "missing": DriverReply({}),
        "wrong": _activation(window_id=42),
        "redirected": _activation(front_window_id=42),
        "denied": _activation(activated=False),
        "wrong_pid": _activation(pid=42),
        "unverified": _activation(exact_window_effect={"verified": False}),
        "failed": _activation(status="failed"),
    }.get(failure, _activation())
    with pytest.raises(DriverError, match="foreground_unavailable"):
        driver.activate(WINDOW)
    assert call.call_count == int(failure != "minimized")


def test_process_identity_rechecked_after_activation(
    native: Mock, driver: WindowsDriver, call: Mock
) -> None:
    native.identify.side_effect = [WINDOW, replace(WINDOW, started=WINDOW.started + 1)]
    native.foreground.return_value = 43
    call.return_value = _activation()
    with pytest.raises(DriverError, match="target_changed"):
        driver.activate(WINDOW)
    assert call.call_count == 1


@pytest.mark.parametrize(
    ("action", "points"),
    [
        ({"type": "scroll", "direction": "down", "amount": 1}, [(-90, 106)]),
        (
            {"type": "scroll", "direction": "down", "amount": 1, "x": 7, "y": 4},
            [(-86, 108)],
        ),
        (
            {"type": "drag", "from_x": 0, "from_y": 0, "to_x": 9, "to_y": 5},
            [(-82, 110)],
        ),
    ],
)
def test_foreground_verifies_physical_target_not_dpi_virtualized_point(
    action: dict[str, Any],
    points: list[tuple[int, int]],
    native: Mock,
    driver: WindowsDriver,
    call: Mock,
) -> None:
    call.side_effect = [_pixels(), DriverReply({"effect": "unverifiable"})]
    frame = driver.observe(WINDOW, screenshot=True)
    driver.act(frame, action, foreground=True)
    received = [entry.args[0] for entry in native.hit_test.call_args_list]
    assert [(p.x, p.y) for p in received] == points
    native.ancestor.assert_called_with(7, 2)
    assert call.call_args.args[1].get("x") == action.get("x")
    bound = "x" in action or action["type"] == "drag"
    assert call.call_args.args[1].get("capture_id") == ("shot" if bound else None)


def test_wheel_scales_axes_independently_before_truncating(
    native: Mock, driver: WindowsDriver, call: Mock
) -> None:
    call.side_effect = [_pixels(), DriverReply({"effect": "unverifiable"})]
    frame = replace(driver.observe(WINDOW, screenshot=True), width=7, height=4)
    driver.act(
        frame,
        {"type": "scroll", "direction": "down", "amount": 1, "x": 2, "y": 3},
        foreground=True,
    )
    point = native.hit_test.call_args.args[0]
    assert (point.x, point.y) == (-95, 109)


@pytest.mark.parametrize("failure", ["covered", "miss", "moved", "no_bounds", "wrong_root"])
def test_foreground_scroll_fails_closed_on_uncertain_target(
    failure: str, native: Mock, driver: WindowsDriver, call: Mock
) -> None:
    reply = _pixels()
    if failure == "covered":
        native.ancestor.return_value = 42
    elif failure == "miss":
        native.hit_test.return_value = None
    elif failure == "moved":
        reply.data["window_bounds"]["x"] += 1
    elif failure == "no_bounds":
        del reply.data["window_bounds"]
    else:
        native.ancestor.return_value = None
    call.return_value = reply
    frame = driver.observe(WINDOW, screenshot=True)
    action = {"type": "scroll", "direction": "down", "amount": 1, "x": 2, "y": 2}
    code = {"covered": "target_occluded", "moved": "stale_pixels", "no_bounds": "stale_pixels"}
    with pytest.raises(DriverError, match=code.get(failure, "hit_test_unavailable")):
        driver.act(frame, action, foreground=True)
    assert call.call_count == 1


def test_background_input_does_not_activate_or_depend_on_foreground(
    native: Mock, driver: WindowsDriver, call: Mock
) -> None:
    call.return_value = DriverReply({"effect": "unverifiable"})
    action = {"type": "scroll", "direction": "down", "amount": 1}
    driver.act(Frame(WINDOW, (), 5), action, foreground=False)
    native.foreground.assert_not_called()
    native.hit_test.assert_not_called()
    native.thread_dpi.assert_not_called()
    native.dwm_attribute.assert_not_called()
    assert call.call_count == 1 and call.call_args.args[0] == "scroll"


@pytest.mark.parametrize("covered", [False, True])
def test_hit_testing_uses_per_monitor_dpi_and_restores_thread_context(
    native: Mock, covered: bool
) -> None:
    previous = 2**40 + 17
    active = previous
    per_monitor_v2 = ctypes.c_void_p(-4).value

    def switch(context: Any) -> int:
        nonlocal active
        saved = active
        value = context.value if isinstance(context, ctypes.c_void_p) else context
        assert isinstance(value, int)
        active = value
        return saved

    def hit(point: Any) -> int:
        assert active == per_monitor_v2
        assert (point.x, point.y) == (1469, 667)
        return 9

    native.thread_dpi.side_effect = switch
    native.hit_test.side_effect = hit
    if covered:
        native.ancestor.return_value = 42
        with pytest.raises(DriverError, match="target_occluded"):
            win32.verify_foreground(WINDOW, ((1469, 667),))
    else:
        win32.verify_foreground(WINDOW, ((1469, 667),))
    assert active == previous
    assert native.thread_dpi.call_count == 2
    native.hit_test.assert_called_once()


@pytest.mark.parametrize("failure", ["unsupported", "switch", "restore"])
def test_thread_dpi_failures_block_pointer_input(
    native: Mock, driver: WindowsDriver, call: Mock, failure: str
) -> None:
    call.return_value = _pixels()
    frame = driver.observe(WINDOW, screenshot=True)
    if failure == "unsupported":
        native.thread_dpi = None
    else:
        native.thread_dpi.side_effect = [None] if failure == "switch" else [33, None]
    with pytest.raises(DriverError, match="hit_test_unavailable"):
        driver.act(frame, {"type": "scroll", "amount": 1, "direction": "up"}, foreground=True)
    assert native.hit_test.call_count == int(failure == "restore")
    assert call.call_count == 1


def test_focus_check_without_pointer_does_not_override_dpi(native: Mock) -> None:
    win32.verify_foreground(WINDOW, ())
    native.thread_dpi.assert_not_called()
