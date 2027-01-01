"""tool result 的模型视图安全投影；原始 Message 不做任何改写。"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace

from llm_providers.multimodal.tool_images import ImageHistoryLimits, image_history_limits

from ..messages import Message
from .budget import (
    CHARS_TO_TOKENS,
    assess_request_budget,
    estimate_attachment_allowance,
    estimate_request_tokens,
    estimate_tokens,
)
from .image_history import image_cut
from .protocol import RuntimeContext, ToolContextEditRecord

MIN_TOOL_RESULT_TOKENS = 512
MAX_TOOL_RESULT_TOKENS = 16_000
TOOL_EDIT_HIGH_WATER_RATIO = 0.30
TOOL_EDIT_LOW_WATER_RATIO = 0.15
TOOL_EDIT_HIGH_WATER_MAX_TOKENS = 64_000
TOOL_EDIT_LOW_WATER_MAX_TOKENS = 32_000
TOOL_EDIT_MIN_BATCH_TOKENS = 16_000
TOOL_EDIT_RECENT_HISTORY_BATCH_COUNT = 3
TOOL_CONTEXT_EDIT_POLICY_VERSION = 2

# 040 上线前的事件没有 ``context_retention`` 元数据。只为已知只读、可重放工具
# 提供兼容判定；新事件以工具实现声明并落盘的元数据为准。未知工具默认 pinned。
LEGACY_RECOVERABLE_TOOL_NAMES = frozenset(
    {
        "calculate",
        "datetime_calculate",
        "nearby_place_search",
        "recall_past_chats",
        "recover_tool_result",
        "social_read",
        "social_search",
        "weather_query",
        "web_fetch",
        "web_search",
    }
)


@dataclass(frozen=True)
class ToolProjectionStats:
    truncated: int = 0
    omitted: int = 0
    image_groups_omitted: int = 0
    cleared: int = 0
    cleared_tokens: int = 0

    def clearing_notes(self, edit: ToolContextEditRecord | None = None) -> dict[str, int]:
        """Combine replayed placeholders with edits in the selected main request."""
        return {
            "tool_results_cleared": self.cleared
            + (len(edit.newly_cleared_result_uuids) if edit else 0),
            "tool_result_cleared_tokens": self.cleared_tokens
            + (edit.cleared_tokens if edit else 0),
        }


def _char_budget(token_budget: int) -> int:
    return max(0, math.floor(token_budget / CHARS_TO_TOKENS))


def _project_message(
    message: Message, content: str, *, stage: str, original_tokens: int
) -> Message:
    meta = dict(message.meta)
    meta["context_projection"] = {
        "kind": (
            "tool_result_cleared" if stage == "low_water_placeholder" else "tool_result_truncated"
        ),
        "stage": stage,
        "original_estimated_tokens": original_tokens,
        "projected_estimated_tokens": int(len(content) * CHARS_TO_TOKENS),
    }
    if message.images:
        content += (
            f"\n[工具图像已从模型上下文移除；result_ref={message.uuid}；"
            "使用 recover_tool_result(mode=images) 恢复原图；当前不可见]"
        )
    meta["context_projection"]["projected_estimated_tokens"] = int(len(content) * CHARS_TO_TOKENS)
    return replace(message, content=content, meta=meta, images=())


def _cleared_placeholder(message: Message, original_tokens: int) -> str:
    tool_name = str(message.meta.get("tool_name", "unknown"))
    return (
        "[tool result cleared from active model context; "
        f"tool={tool_name}; result_ref={message.uuid}; "
        f"original_estimated_tokens={original_tokens}; raw_result_is_preserved; "
        "use recover_tool_result with result_ref and a focused query or page only if exact "
        "details are needed]"
    )


def _is_recoverable(message: Message) -> bool:
    explicit = message.meta.get("context_retention")
    if not isinstance(explicit, str):
        extra = message.meta.get("extra")
        if isinstance(extra, dict):
            explicit = extra.get("context_retention")
    if explicit == "pinned":
        return False
    if explicit == "recoverable":
        return True
    return message.meta.get("tool_name") in LEGACY_RECOVERABLE_TOOL_NAMES


def _tool_result_batches(messages: list[Message]) -> list[tuple[int, ...]]:
    """按发起工具调用的 assistant 消息聚合结果，无法关联时单条成批。"""
    call_batch_by_id: dict[str, int] = {}
    batches: dict[tuple[str, int], list[int]] = {}
    for index, message in enumerate(messages):
        if message.role == "assistant":
            tool_calls = message.meta.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                call_id = tool_call.get("id")
                if isinstance(call_id, str) and call_id:
                    call_batch_by_id[call_id] = index
            continue
        if message.role != "tool":
            continue

        call_id = message.meta.get("tool_call_id")
        assistant_index = (
            call_batch_by_id.get(call_id) if isinstance(call_id, str) and call_id else None
        )
        key = (
            ("assistant", assistant_index)
            if assistant_index is not None
            else ("unmatched_tool", index)
        )
        batches.setdefault(key, []).append(index)
    return [tuple(indices) for indices in batches.values()]


def _recent_historical_tool_indices(
    messages: list[Message], current_turn_indices: set[int]
) -> set[int]:
    """保护当前轮之外最近若干个完整工具批次。"""
    historical_batches = [
        tuple(index for index in batch if index not in current_turn_indices)
        for batch in _tool_result_batches(messages)
    ]
    historical_batches = [batch for batch in historical_batches if batch]
    return {
        index
        for batch in historical_batches[-TOOL_EDIT_RECENT_HISTORY_BATCH_COUNT:]
        for index in batch
    }


def _cleared_result(message: Message, current_tokens: int) -> tuple[Message, int]:
    original_tokens = int(
        message.meta.get("context_projection", {}).get("original_estimated_tokens", current_tokens)
    )
    placeholder = _project_message(
        message,
        _cleared_placeholder(message, original_tokens),
        stage="low_water_placeholder",
        original_tokens=original_tokens,
    )
    return placeholder, original_tokens


def compact_tool_results(
    history: list[Message],
    runtime: RuntimeContext,
    *,
    protect_last_history_turn: bool,
    start: int = 0,
    end: int | None = None,
) -> tuple[list[Message], ToolContextEditRecord | None]:
    """Shrink just one region of an already bounded history during compaction."""
    projected = history[start:end]
    if not runtime.tool_result_recovery_available:
        return projected, None
    threshold = runtime.budget.trigger_threshold
    high_water = min(
        TOOL_EDIT_HIGH_WATER_MAX_TOKENS,
        max(1, int(threshold * TOOL_EDIT_HIGH_WATER_RATIO)),
    )
    tool_costs = {}
    for index, message in enumerate(projected):
        if message.role != "tool":
            continue
        cost = estimate_tokens([message])
        # The rendered estimator prices images separately.
        if runtime.request_assessment is not None or runtime.request_estimator is not None:
            cost -= estimate_attachment_allowance([message])
        tool_costs[index] = cost
    tokens_before = sum(tool_costs.values())
    if tokens_before <= high_water:
        return projected, None

    # Protection is evaluated against the entire active history. A cut inside
    # a task can put the user in the prefix and its results in the suffix.
    current_turn_indices: set[int] = set()
    if protect_last_history_turn:
        last_user_index = max(
            (index for index, message in enumerate(history) if message.role == "user"),
            default=len(history),
        )
        current_turn_indices.update(range(last_user_index + 1, len(history)))
    protected = current_turn_indices | _recent_historical_tool_indices(
        history, current_turn_indices
    )
    protected_ids = {
        message.uuid
        for index, message in enumerate(history)
        if message.role == "tool"
        and (
            index in protected
            or index < start
            or (end is not None and index >= end)
            or not _is_recoverable(message)
        )
    }
    prior = runtime.prior_tool_context_edit
    prior_ids = set(prior.cleared_result_uuids) if prior else set()
    low_water = min(
        TOOL_EDIT_LOW_WATER_MAX_TOKENS,
        max(1, int(threshold * TOOL_EDIT_LOW_WATER_RATIO)),
    )
    # 清理记录按结果身份生效，同一身份在视图中多次出现时仍逐项计费。
    occurrences: dict[str, list[int]] = {}
    for index in tool_costs:
        occurrences.setdefault(projected[index].uuid, []).append(index)
    replacements: dict[int, Message] = {}
    newly_cleared: list[str] = []
    tokens_after = tokens_before
    for uid, positions in occurrences.items():
        if uid in protected_ids or uid in prior_ids:
            continue
        newly_cleared.append(uid)
        for position in positions:
            placeholder, _ = _cleared_result(projected[position], tool_costs[position])
            replacements[position] = placeholder
            # 短结果换成占位符可能反而增加成本。这里只计算低水位，
            # 最终请求仍由调用方按完整投影和用量锚点校验。
            tokens_after += estimate_tokens([placeholder]) - tool_costs[position]
        if tokens_after <= low_water:
            break

    saved = tokens_before - tokens_after
    if not newly_cleared or saved < TOOL_EDIT_MIN_BATCH_TOKENS:
        return projected, None
    for index, replacement in replacements.items():
        projected[index] = replacement
    effective = prior_ids.union(newly_cleared)
    return projected, ToolContextEditRecord(
        cleared_result_uuids=tuple(
            projected[i].uuid for i in tool_costs if projected[i].uuid in effective
        ),
        newly_cleared_result_uuids=tuple(newly_cleared),
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        cleared_tokens=saved,
        high_water_tokens=high_water,
        low_water_tokens=low_water,
        policy_version=TOOL_CONTEXT_EDIT_POLICY_VERSION,
    )


def _truncate_middle(content: str, token_budget: int, original_tokens: int) -> str:
    marker = (
        "\n[tool result truncated for model context; "
        f"original_estimated_tokens={original_tokens}]\n"
    )
    available = max(0, _char_budget(token_budget) - len(marker))
    head = math.ceil(available * 0.6)
    tail = available - head
    suffix = content[-tail:] if tail else ""
    return f"{content[:head]}{marker}{suffix}"


def project_tool_results(
    messages: list[Message],
    runtime: RuntimeContext,
    *,
    emergency: bool = False,
    assemble: Callable[[list[Message]], list[Message]] | None = None,
) -> tuple[list[Message], ToolProjectionStats]:
    """重放已提交的占位并限制单条正文和图片，普通投影不新增批量清理。"""
    threshold = runtime.budget.trigger_threshold
    per_result_cap = max(
        MIN_TOOL_RESULT_TOKENS,
        min(MAX_TOOL_RESULT_TOKENS, max(1, threshold // 4)),
    )
    prior_ids = (
        set(runtime.prior_tool_context_edit.cleared_result_uuids)
        if runtime.prior_tool_context_edit is not None
        else set()
    )
    projected = list(messages)
    cleared = cleared_tokens = truncated = 0
    for index, message in enumerate(messages):
        if message.role != "tool":
            continue
        tokens = estimate_tokens([message])
        if message.uuid in prior_ids:
            projected[index], original_tokens = _cleared_result(message, tokens)
            tokens = estimate_tokens([projected[index]])
            cleared += 1
            cleared_tokens += max(0, original_tokens - tokens)
        elif not message.images and tokens > per_result_cap:
            projected[index] = _project_message(
                message,
                _truncate_middle(message.content, per_result_cap, tokens),
                stage="per_result_cap",
                original_tokens=tokens,
            )
            truncated += 1

    projected, image_groups_omitted = bound_tool_images(
        projected, runtime=runtime, assemble=assemble
    )
    omitted = 0
    if emergency and estimate_request_tokens(projected, runtime) > threshold:
        candidates = sorted(
            (
                (estimate_tokens([message]), index)
                for index, message in enumerate(projected)
                if message.role == "tool"
            ),
            key=lambda item: (-item[0], item[1]),
        )
        for current_tokens, index in candidates:
            message = projected[index]
            original_tokens = int(
                message.meta.get("context_projection", {}).get(
                    "original_estimated_tokens", current_tokens
                )
            )
            placeholder = (
                "[tool result omitted from model context; "
                f"original_estimated_tokens={original_tokens}; "
                "reason=context_window_budget; raw_result_is_preserved]"
            )
            projected[index] = _project_message(
                message,
                placeholder,
                stage="emergency_placeholder",
                original_tokens=original_tokens,
            )
            omitted += 1
            if estimate_request_tokens(projected, runtime) <= threshold:
                break

    return projected, ToolProjectionStats(
        truncated=truncated,
        omitted=omitted,
        image_groups_omitted=image_groups_omitted,
        cleared=cleared,
        cleared_tokens=cleared_tokens,
    )


def bound_tool_images(
    messages: list[Message],
    *,
    runtime: RuntimeContext | None = None,
    assemble: Callable[[list[Message]], list[Message]] | None = None,
) -> tuple[list[Message], int]:
    """Only change model history. Keep the full tool result available for recovery."""
    indices = [i for i, msg in enumerate(messages) if msg.images]
    if not indices:
        return messages, 0
    limits = image_history_limits(runtime.llm_client) if runtime else ImageHistoryLimits()
    request = assemble(messages) if assemble else messages
    cut = image_cut(messages, indices, request, limits)
    projected = list(messages)
    for index in indices[:cut]:
        projected[index] = _without_images(messages[index])
    return projected, cut


def _without_images(old: Message) -> Message:
    return _project_message(
        old, old.content, stage="image_budget", original_tokens=estimate_tokens([old])
    )


def relieve_image_pressure(
    projected: list[Message],
    runtime: RuntimeContext,
    assemble: Callable[[list[Message]], list[Message]],
) -> int:
    """On overflow only, shrink a private projection before whole-turn compaction."""
    indices = [i for i, message in enumerate(projected) if message.images]
    if len(indices) < 2:
        return 0
    # Reassess complete requests instead of subtracting guessed costs from usage.
    assess = (
        runtime.candidate_assessment_factory()
        if runtime.candidate_assessment_factory is not None
        else lambda items: assess_request_budget(items, runtime)
    )
    target = max(0, runtime.budget.trigger_threshold - runtime.budget.buffer)
    cut = 0
    while len(indices) - cut > 1:
        runtime.check_cancelled()
        end = cut + (len(indices) - cut) // 2
        for index in indices[cut:end]:
            projected[index] = _without_images(projected[index])
        cut = end
        estimate = assess(assemble(projected))
        if estimate.tokens <= target and not estimate.unknown_components:
            break
    return cut
