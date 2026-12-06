from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from agent.command_runtime.exec_server import (
    ExecServerClient,
    ExecServerError,
    ExecServerRequest,
    ExecServerResponse,
)
from agent.command_runtime.rpc_outcomes import classify_reply

METADATA = "fs/getMetadata"
START = "process/start"
FS_EXIT = "fs sandbox helper failed with status exit code: 1: "
CANCEL = (
    "windows sandbox failed: orchestrator_helper_launch_canceled: "
    "ShellExecuteExW failed to launch setup helper: 1223"
)


def rejection(text: str) -> ExecServerResponse:
    return ExecServerResponse(error={"code": -32603, "message": text})


@pytest.mark.parametrize(
    ("method", "reply", "expected"),
    [
        (METADATA, rejection(FS_EXIT + CANCEL), "setup_rejected"),
        (START, rejection(CANCEL), "setup_rejected"),
        (
            METADATA,
            ExecServerResponse(error={"code": -32004, "message": "不存在"}),
            "metadata_not_found",
        ),
        (METADATA, ExecServerResponse(result={"isDirectory": True}), "metadata_directory"),
        (METADATA, ExecServerResponse(result={"isDirectory": False}), "metadata_not_directory"),
        (
            START,
            ExecServerResponse(result={"sandboxType": "windowsRestrictedToken"}),
            "start_acknowledged",
        ),
        (START, ExecServerResponse(result={"sandboxType": "unspecified-future-type"}), "unknown"),
        (START, rejection(FS_EXIT + CANCEL), "unknown"),
        (START, ExecServerResponse(error={"code": -32004, "message": "not found"}), "unknown"),
        (METADATA, rejection(CANCEL), "unknown"),
        (METADATA, rejection("stderr: " + FS_EXIT + CANCEL), "unknown"),
        (METADATA, rejection(FS_EXIT + CANCEL + "\nother error"), "unknown"),
        (METADATA, rejection(FS_EXIT + CANCEL[:-4] + "999"), "unknown"),
        (METADATA, ExecServerResponse(result={"isDirectory": 1}), "unknown"),
        (
            METADATA,
            ExecServerResponse(error={"code": -32004, "message": "x"}, from_peer=False),
            "unknown",
        ),
        (
            METADATA,
            ExecServerResponse.from_wire({"result": {"isDirectory": True}, "error": None}),
            "unknown",
        ),
        (
            METADATA,
            ExecServerResponse.from_wire(
                {"result": None, "error": {"code": -32004, "message": "x"}}
            ),
            "unknown",
        ),
        (METADATA, ExecServerResponse.from_wire({"id": 1}), "unknown"),
        (METADATA, ExecServerResponse.from_wire({"error": None}), "unknown"),
    ],
)
def test_reply_proves_only_its_own_method(
    method: str, reply: ExecServerResponse, expected: str
) -> None:
    assert classify_reply(method, reply) == expected


def test_close_retains_first_peer_reply_until_its_observer_finishes() -> None:
    client = ExecServerClient([], env={}, notification=lambda *_: None)
    retained = ExecServerRequest(1, METADATA)
    client._pending[1] = retained
    observed, release = threading.Event(), threading.Event()
    finished = ExecServerResponse(result={"isDirectory": True})

    def complete() -> None:
        assert retained.response is finished
        with pytest.raises(ExecServerError, match="completion_reentry"):
            client.request("process/read", {})
        observed.set()
        assert release.wait(3)

    retained.completed = complete
    with ThreadPoolExecutor(2) as threads:
        receiving = threads.submit(client._complete, 1, finished)
        assert observed.wait(2)
        try:
            client._dispatch({"id": 1, "error": {"code": -32004, "message": "duplicate"}})
            closing = threads.submit(client.close)
            assert client._closed.wait(1)
            assert not retained.event.is_set()
            assert not closing.done()
        finally:
            release.set()
        receiving.result(2)
        closing.result(2)
    assert retained.event.is_set()
    assert retained.response is finished


def test_closed_stdin_during_flush_keeps_dispatch_unknown() -> None:
    client = ExecServerClient([], env={}, notification=lambda *_: None)
    writer = Mock()
    writer.stdin.flush.side_effect = ValueError("I/O operation on closed file")
    client._process = writer
    with pytest.raises(ExecServerError, match="disconnected") as result:
        client.request(START, {})
    assert result.value.request_sent is None
    assert classify_reply(START, result.value.response) == "unknown"


def test_conflicting_wire_reply_does_not_return_an_apparent_success() -> None:
    client = ExecServerClient([], env={}, notification=lambda *_: None)
    client._write = lambda message: client._dispatch(  # type: ignore[method-assign]
        {"id": message["id"], "result": {"isDirectory": True}, "error": None}
    )
    with pytest.raises(ExecServerError, match="invalid_response") as result:
        client.request(METADATA, {})
    assert classify_reply(METADATA, result.value.response) == "unknown"
