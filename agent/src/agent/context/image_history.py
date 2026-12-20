"""History transport limits. A tool's result is one indivisible group of images."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence

from llm_providers.multimodal.tool_images import ImageHistoryLimits

from ..attachments import AttachmentRef
from ..messages import Message
from .errors import ContextInputTooLargeError

_HIGH_BYTES = 25 * 1024 * 1024
_LOW_BYTES = 15 * 1024 * 1024


def inline_bytes(ref: AttachmentRef) -> int:
    """Size of the ASCII data URI, without opening or encoding the asset."""
    return len(f"data:{ref.media_type};base64,") + 4 * ((ref.size_bytes + 2) // 3)


def image_cut(
    messages: Sequence[Message],
    indices: list[int],
    request: Sequence[Message],
    limits: ImageHistoryLimits,
) -> int:
    """Return the number of oldest groups to omit, replaying each crossing in order."""
    # User images occupy capacity but are never eviction candidates.
    fixed = [ref for msg in request for ref in msg.attachments if ref.kind == "image"]
    fixed_size = sum(map(inline_bytes, fixed))
    max_count = limits.max_count
    high_bytes = min(_HIGH_BYTES, limits.max_bytes or _HIGH_BYTES)
    low_bytes = min(_LOW_BYTES, high_bytes * 3 // 5)
    kept: deque[tuple[int, int]] = deque()
    count = len(fixed)
    size = fixed_size
    for index in indices:
        images = messages[index].images
        added = sum(map(inline_bytes, images))
        kept.append((len(images), added))
        count += len(images)
        size += added
        # The two limits are independent. Crossing a count cap need not evict
        # additional groups to meet a byte target that was never triggered.
        count_target = (
            max(1, max_count * 3 // 4) if max_count is not None and count > max_count else None
        )
        byte_target = low_bytes if size > high_bytes else None
        while len(kept) > 1 and (
            (count_target is not None and count > count_target)
            or (byte_target is not None and size > byte_target)
        ):
            old_count, old_size = kept.popleft()
            count -= old_count
            size -= old_size

    # A single result may exceed our soft transport target. Never split it or
    # send a request already known to exceed this route's hard contract.
    if (max_count is not None and count > max_count) or (
        limits.max_bytes is not None and size > limits.max_bytes
    ):
        raise ContextInputTooLargeError("当前附件和最新工具图片超过模型的请求限制。")
    return len(indices) - len(kept)
