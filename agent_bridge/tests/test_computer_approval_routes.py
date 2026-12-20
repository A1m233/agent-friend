from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agent.approvals import ApprovalBroker
from agent.approvals.models import TurnApprovalScope
from agent.computer_use.approval import PendingComputerApproval
from agent_bridge.routes.approvals import register_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.mark.parametrize("bound", [True, False])
def test_computer_scope_decision_is_targeted_and_single_use(bound: bool) -> None:
    broker = ApprovalBroker()
    scope = TurnApprovalScope("trusted", "observe", frozenset(), frozenset()) if bound else None
    pending = PendingComputerApproval(
        request_id="computer-1",
        session_id="s",
        run_id="r",
        tool_call_id="c",
        kind="computer_use",
        turn_scope=scope,
        details={"application": "Editor", "operation": "observe" if bound else "discover"},
    )
    ready = threading.Event()
    broker.add_listener(lambda row: ready.set() if row["status"] == "pending" else None)
    worker = threading.Thread(target=broker.request, args=(pending,), kwargs={"timeout_seconds": 5})
    worker.start()
    try:
        assert ready.wait(2)
        app = FastAPI()
        register_routes(app, cast(Any, SimpleNamespace(approval_broker=broker)))
        with TestClient(app) as client:
            url = "/v1/approvals/computer-1/computer-decision"
            [row] = client.get("/v1/approvals?kind=computer_use").json()["requests"]
            assert row["can_allow_turn"] is bound
            assert row["details"] == pending.details
            assert "trusted" not in str(row)
            body = {
                "session_id": "s",
                "run_id": "r",
                "allow": True,
                "expected_version": row["version"],
            }
            for mismatch in ({"run_id": "other"}, {"session_id": "other"}, {"expected_version": 2}):
                assert client.post(url, json=body | mismatch).status_code == 409
            for invalid in (
                {"allow": False, "lifetime": "turn"},
                {"application_id": "forged"},
                {"lifetime": "session"},
                {"allow": 1},
            ):
                assert client.post(url, json=body | invalid).status_code == 422
            response = client.post(url, json=body | {"lifetime": "turn"})
            if not bound:
                assert response.status_code == 409
                response = client.post(url, json=body)
            assert response.status_code == 200
            approval = response.json()["approval"]
            assert approval["status"] == "approved"
            assert approval["can_allow_turn"] is False
            assert approval["decision_source"] == ("user_turn" if bound else "user_once")
            assert client.post(url, json=body).status_code == 409
    finally:
        broker.cancel_run("s", "r")
        worker.join(5)
