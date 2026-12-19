from __future__ import annotations

import httpx
import openai
import pytest
from agent.context.errors import ContextCompactionUnavailableError
from agent.sessions.errors import HistoryRecoveryError
from agent_bridge.errors import map_exception
from llm_providers.error_normalization import map_provider_error

from llm_providers import (
    LLMAuthError,
    LLMContextWindowError,
    LLMError,
    LLMPaymentRequiredError,
    LLMPermissionError,
    LLMProviderError,
    LLMTransientProviderError,
    LLMUnsupportedParameterError,
)


@pytest.mark.parametrize(
    "error,code,recoverable",
    [
        (LLMProviderError("private"), "model_provider_error", False),
        (LLMAuthError("private"), "auth_failed", False),
        (LLMPermissionError("private"), "permission_denied", False),
        (LLMPaymentRequiredError("private"), "payment_required", False),
        (LLMContextWindowError("private"), "context_window_exceeded", False),
        (LLMUnsupportedParameterError("private"), "unsupported_model_parameter", False),
        (
            LLMTransientProviderError("private", provider_error_type="server_is_overloaded"),
            "upstream_transient",
            True,
        ),
    ],
)
def test_model_failure_presentation(error: LLMError, code: str, recoverable: bool) -> None:
    result = map_exception(error)
    assert result.code == code and result.recoverable is recoverable
    assert "private" not in result.message
    wrapped = ContextCompactionUnavailableError("private")
    wrapped.__cause__ = error
    projection = map_exception(wrapped)
    assert projection.code == "context_compaction_unavailable"
    assert projection.recoverable is recoverable
    assert result.message in projection.message and "已保留原历史" in projection.message


def test_local_request_and_protocol_errors_keep_their_origin() -> None:
    from llm_providers.responses.request import _invalid
    from llm_providers.responses.stream import _protocol

    assert map_exception(_invalid("unsupported request settings")).code == "model_request_invalid"
    assert map_exception(_protocol("expected an object")).code == "model_protocol_error"
    unsupported = map_exception(_protocol("unsupported output capability"))
    assert unsupported.code == "model_output_unsupported"
    assert "没有可用回答" in unsupported.message


def test_unprojected_attachment_is_a_local_history_error() -> None:
    from types import SimpleNamespace

    from llm_providers import LLMBadRequestError, LLMClient, MultimodalInputAdapter, ProviderSpec

    adapter = MultimodalInputAdapter(open_asset=lambda _: pytest.fail("unexpected asset read"))
    with pytest.raises(LLMBadRequestError) as caught:
        adapter.render_budget_message(
            SimpleNamespace(attachments=[object()]),
            LLMClient(ProviderSpec(model="deepseek/deepseek-chat", api_key="fixture")),
        )
    result = map_exception(caught.value)
    assert result.code == "attachment_projection_required"
    assert "没有发送模型请求" in result.message


@pytest.mark.parametrize(
    "reason,action",
    [
        ("input_cost_unknown", "compact_then_resume"),
        ("retained_context_over_budget", "adjust_input"),
        ("tool_transaction_pending", "wait"),
        ("checkpoint_unsupported", "adjust_configuration"),
        ("source_changed", "retry"),
        ("compaction_no_progress", "adjust_input"),
        ("summary_attempt_limit", "adjust_input"),
        ("summary_context_window_exceeded", "adjust_configuration"),
        ("summary_input_too_large", "adjust_configuration"),
        ("history_not_prepared", "retry"),
        ("task_source_unavailable", "adjust_input"),
    ],
)
def test_compaction_reason_and_action_are_structured(reason: str, action: str) -> None:
    result = map_exception(ContextCompactionUnavailableError("private", reason=reason))
    assert result.reason == reason
    assert result.recovery_action == action
    assert result.recovery_details() == {"reason": reason, "recoveryAction": action}
    assert "private" not in result.message
    if reason == "input_cost_unknown":
        assert "超过" not in result.message


@pytest.mark.parametrize(
    "reason,detail",
    [
        ("summary_context_window_exceeded", "无法确认"),
        ("summary_input_too_large", "安全省略"),
        ("summary_attempt_limit", "次数已用完"),
    ],
)
def test_summary_limits_explain_the_actual_blocker(reason: str, detail: str) -> None:
    failure = ContextCompactionUnavailableError("private", reason=reason)
    failure.__cause__ = LLMContextWindowError("private")
    result = map_exception(failure)
    assert result.reason == reason
    assert detail in result.message and "已保留原历史" in result.message
    assert "private" not in result.message
    assert "缩短" not in result.message


def test_history_recovery_error_does_not_expose_raw_reasons() -> None:
    result = map_exception(HistoryRecoveryError("private"))
    assert "已保留原始记录" in result.message and "private" not in result.message
    assert "回复或工具" in map_exception(HistoryRecoveryError("unverified_response")).message


def test_http_401_with_generic_request_code_shows_credential_guidance() -> None:
    original = openai.AuthenticationError(
        "private provider detail",
        response=httpx.Response(
            401, request=httpx.Request("POST", "https://example.test/responses")
        ),
        body={
            "error": {
                "code": "invalid_request_error",
                "type": "authentication_error",
                "message": "private provider detail",
            }
        },
    )

    result = map_exception(map_provider_error(original))

    assert result.http_status == 401
    assert result.code == "auth_failed"
    assert result.recoverable is False
    assert "模型与凭据" in result.message
    assert "请求格式" not in result.message
    assert "private" not in result.message
