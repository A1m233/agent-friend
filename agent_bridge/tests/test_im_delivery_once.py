"""One physical send can service several claimed records."""

import sqlite3
from unittest.mock import Mock

import pytest
from agent_bridge.protocols.im.delivery.once import DeliveryAttempt, deliver_once
from agent_bridge.protocols.im.provider import OutboundSendResult


def test_partial_claim_does_not_send_shared_content() -> None:
    send = Mock()
    settle_first = Mock()
    settle_other = Mock()
    assert not deliver_once(
        [
            DeliveryAttempt(lambda: True, settle_first),
            DeliveryAttempt(lambda: False, settle_other),
        ],
        send,
    )
    send.assert_not_called()
    settle_other.assert_not_called()
    settle_first.assert_called_once_with(
        OutboundSendResult("failed", error_kind="batch_not_claimed")
    )


def test_unwritable_receipt_cannot_resend_or_hide_a_sibling_result() -> None:
    result = OutboundSendResult("delivered", "message")
    send = Mock(return_value=result)
    settle_first = Mock(side_effect=sqlite3.OperationalError("database is locked"))
    settle_other = Mock()
    claim = Mock(return_value=True)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        deliver_once(
            [
                DeliveryAttempt(claim, settle_first, retry_settlement=True),
                DeliveryAttempt(lambda: True, settle_other),
            ],
            send,
        )
    claim.assert_called_once_with()
    send.assert_called_once_with()
    assert settle_first.call_count == 2
    assert all(call.args == (result,) for call in settle_first.call_args_list)
    settle_other.assert_called_once_with(result)


def test_non_idempotent_settlement_does_not_get_a_second_call() -> None:
    settle = Mock(side_effect=OSError("storage"))
    with pytest.raises(OSError, match="storage"):
        deliver_once([DeliveryAttempt(lambda: True, settle)], lambda: None)
    settle.assert_called_once_with(OutboundSendResult("unknown", error_kind="missing_receipt"))
