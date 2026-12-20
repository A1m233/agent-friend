"""Narrow image-modality error classification at the provider boundary."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ImageHistoryLimits:
    """Explicit aggregate limits on images sent in one request, not per tool result."""

    max_count: int | None = None
    max_bytes: int | None = None


_REQUEST = r"(?:per|in|for) (?:a |one |each |this )?(?:single )?request"
_COUNT = r"([1-9][0-9]{0,8})"
_COUNT_FORMS = (
    r"(?:this model supports )?(?:(?:a )?max(?:imum)?(?: of)?|at most|up to) "
    rf"{_COUNT} (?:input )?images? (?:allowed )?{_REQUEST}",
    r"(?:the )?max(?:imum)?(?: allowed)? (?:number of )?(?:input )?images? "
    rf"(?:allowed )?{_REQUEST}(?: is|:)? {_COUNT}",
    r"(?:the |a |each )?request (?:may (?:include|contain)|supports?|allows?) "
    rf"(?:at most|up to|a maximum of) {_COUNT} (?:input )?images?",
    rf"(?:每个|每次|单次|一次)请求(?:中)?最多(?:支持|允许|包含|可包含)?\s*{_COUNT}\s*张(?:图片|图像)",
)
_SIZE_FORMS = (
    r"(?:the )?(?:max(?:imum)? )?(?:total|combined) "
    rf"(?:image (?:size|payload)|size of (?:all )?(?:input )?images) {_REQUEST}"
    r"(?: is|:| (?:must not|cannot) exceed) ([1-9][0-9]{0,11}) ?(bytes?|kb|kib|mb|mib)",
    r"(?:每个|每次|单次|一次)请求中?的?(?:图片|图像)总大小(?:不能超过|不得超过|上限为)"
    r"\s*([1-9][0-9]{0,11})\s*(字节|kb|kib|mb|mib)",
)
_UNITS = {"bytes": 1, "byte": 1, "字节": 1, "kb": 1000, "kib": 1024, "mb": 10**6, "mib": 2**20}


def image_history_limit(message: str) -> ImageHistoryLimits | None:
    """Require an explicit request scope and an unambiguous positive limit.

    A 413 alone may concern the entire body. An image error may concern a single
    file, message, or batch. Do not infer a history cap from any of these.
    """
    text = " ".join(message.casefold().split()).rstrip(".。")
    text = re.sub(r"^too many images[.:] ", "", text)
    text = re.sub(r"[.,] (?:you (?:have )?provided|got|received) [0-9]+(?: images)?$", "", text)
    for pattern in _COUNT_FORMS:
        if match := re.fullmatch(pattern, text):
            return ImageHistoryLimits(max_count=int(match[1]))
    for pattern in _SIZE_FORMS:
        if match := re.fullmatch(pattern, text):
            return ImageHistoryLimits(max_bytes=int(match[1]) * _UNITS[match[2]])
    return None


def is_image_input_rejection(message: str) -> bool:
    text = message.lower()
    return any(
        marker in text
        for marker in (
            "image input is not supported",
            "image inputs are not supported",
            "does not support image",
            "doesn't support image",
            "images are not supported",
            "unsupported image input",
            "image_url is not supported",
            "不支持图片输入",
        )
    )
