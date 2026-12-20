"""Run-local references. A driver's element token never crosses a driver session."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from threading import Lock
from typing import Any
from uuid import uuid4

from PIL import Image

from .transport import DriverError
from .windows import Element, Frame, Window


@dataclass
class Observation:
    window_ref: str
    frame: Frame
    observation_id: str = field(default_factory=lambda: f"obs_{uuid4().hex}")
    elements: dict[str, Element] = field(init=False)

    def __post_init__(self) -> None:
        self.elements = {
            f"e{index}": row for index, row in enumerate(self.frame.elements, 1) if row.token
        }

    def public(self) -> dict[str, Any]:
        rows = []
        truncated = self.frame.truncated
        for index, item in enumerate(self.frame.elements, 1):
            row: dict[str, Any] = {"role": item.role}
            if item.token:
                row["element_id"] = f"e{index}"
            for key in ("label", "value", "status"):
                text = getattr(item, key)
                if text:
                    row[key] = text[:512]
                    truncated |= len(text) > 512
            if item.bounds:
                row["bounds_xywh"] = list(item.bounds)
            rows.append(row)
        data: dict[str, Any] = {
            "window_ref": self.window_ref,
            "application": self.frame.window.app,
            "title": self.frame.window.title,
            "observation_id": self.observation_id,
            "enabled": self.frame.enabled,
            "owned_window_count": len(self.frame.owned_windows),
            "elements": rows,
            "truncated": truncated,
        }
        if self.frame.image:
            data.update(width=self.frame.width, height=self.frame.height)
        return data

    def element(self, key: str) -> Element:
        if key not in self.elements:
            raise DriverError("stale_element")
        return self.elements[key]

    def resolve(
        self, action: dict[str, Any], current: Frame, *, foreground: bool
    ) -> dict[str, Any]:
        """Preflight every action, then resolve again against the live frame before dispatch."""
        if current.window.identity != self.frame.window.identity:
            raise DriverError("target_changed")
        if not current.enabled or current.owned_windows != self.frame.owned_windows:
            raise DriverError("window_blocked")
        resolved = action.copy()
        if "element_id" in action:
            expected = self.element(resolved.pop("element_id"))
            matches = [e for e in current.elements if e.token and e.identity == expected.identity]
            if len(matches) != 1:
                raise DriverError("stale_element")
            resolved["element_token"] = matches[0].token
        if "x" in action or "from_x" in action:
            if action["type"] == "scroll" and not foreground:
                raise DriverError("background_unavailable")
            prefixes = ("from_", "to_") if "from_x" in action else ("",)
            for prefix in prefixes:
                x = action[prefix + "x"]
                y = action[prefix + "y"]
                self._verify_point(current, x, y)
        return resolved

    def _verify_point(self, current: Frame, x: int, y: int) -> None:
        original = self.frame
        if not original.image or not current.image:
            raise DriverError("screenshot_required")
        if not (0 <= x < original.width and 0 <= y < original.height):
            raise DriverError("invalid_point")
        if (current.width, current.height) != (original.width, original.height):
            raise DriverError("stale_pixels")
        if current.image == original.image:
            return
        # Unrelated animation elsewhere in the window need not invalidate this target.
        area = (
            max(0, x - 16),
            max(0, y - 16),
            min(current.width, x + 17),
            min(current.height, y + 17),
        )
        with (
            Image.open(io.BytesIO(original.image)) as a,
            Image.open(io.BytesIO(current.image)) as b,
        ):
            if a.crop(area).convert("RGB").tobytes() != b.crop(area).convert("RGB").tobytes():
                raise DriverError("stale_pixels")


@dataclass
class DesktopState:
    """Owned by ToolRunContext. No process or native window handle is restored from history."""

    lock: Lock = field(default_factory=Lock)
    windows: dict[str, Window] = field(default_factory=dict)
    latest: Observation | None = None
    closed: bool = False

    def close(self) -> None:
        self.closed = True
        self.windows.clear()
        self.latest = None

    def discover(self, windows: list[Window]) -> dict[str, Any]:
        self.latest = None
        self.windows = {f"win_{uuid4().hex}": item for item in windows}
        return {
            "status": "listed",
            "windows": [
                {"window_ref": key, "application": w.app, "title": w.title}
                for key, w in self.windows.items()
            ],
        }

    def require(self, observation_id: str) -> Observation:
        if self.latest is None or self.latest.observation_id != observation_id:
            raise DriverError("stale_observation")
        return self.latest
