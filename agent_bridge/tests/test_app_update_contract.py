"""Match a real tool call and native snapshots against the Rust host contract."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import test_app_update_relay as relay_tests
from agent.product_info import ProductInfoService
from agent.tools import ToolRegistry
from agent.tools.builtin.product_info.update import ManageAppUpdateTool
from agent_bridge.app_updates.protocol import Completion
from agent_bridge.app_updates.relay import AppUpdateRelay

running = relay_tests.running


def test_cancel_is_bound_to_the_native_request_not_model_arguments(
    running: relay_tests.Running,
) -> None:
    runtime, _, _, notified = running
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "manual_update.json").read_text(encoding="utf-8")
    )
    relay = AppUpdateRelay(runtime)
    tool = ManageAppUpdateTool(Mock(spec=ProductInfoService))
    tool.handler = relay.invoke
    registry = ToolRegistry([tool])
    versions = {"currentVersion": "0.4.7", "targetVersion": "0.4.8", "autoUpdate": True}
    relay.sync(relay_tests.snapshot(1, phase="waiting", **versions, **fixture["pending"]))
    args = {**relay_tests.ARGS, "action": "cancel"}
    task_id = fixture["cancel"]["requestId"]
    assert registry.invoke(tool.name, {**args, "requestId": task_id}).is_error
    assert not notified.is_set()

    with ThreadPoolExecutor() as pool:
        result = pool.submit(registry.invoke, tool.name, args)
        try:
            assert notified.wait(3)
            command = relay.claim()
            assert command is not None
            operation_id = command.pop("id")
            assert operation_id != task_id
            assert command == fixture["cancel"]
            assert relay.claim() is None
            ack = Completion(
                instanceId=runtime.runtime_identity.bridge_instance_id,
                id=operation_id,
                snapshot=relay_tests.snapshot(2, phase="ready", **versions, **fixture["cancelled"]),
            )
            assert relay.complete(ack) and relay.complete(ack)
            outcome = result.result(timeout=3)
        finally:
            relay.close()
    assert not outcome.is_error
    assert task_id not in outcome.text and operation_id not in outcome.text
    response = json.loads(outcome.text)
    assert response["status"] == "ok"
    view = response["snapshot"]
    assert view["autoUpdate"] and not view["manualPending"]
    assert view["manualRequest"] == {
        "version": "0.4.8",
        "state": "cancelled",
        "reason": "install_cancelled",
    }
