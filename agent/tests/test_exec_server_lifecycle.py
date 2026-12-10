"""Timeouts end a waiter, not the request's ownership or reserved capacity."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from agent.command_runtime.exec_server import ExecServerClient, ExecServerError, ExecServerRequest
from agent.command_runtime.lifecycle.process import OwnedWindowsProcess

FIXTURE = Path(__file__).parent / "fixtures/fake_exec_server.py"


@pytest.fixture
def client() -> Iterator[ExecServerClient]:
    client = ExecServerClient(
        [sys.executable, str(FIXTURE)],
        env=os.environ,
        notification=lambda *_: None,
        max_ordinary_requests=1,
    )
    try:
        client.start()
        yield client
    finally:
        client.close()


def timed_out_start(client: ExecServerClient) -> ExecServerRequest:
    handles: list[ExecServerRequest] = []
    with pytest.raises(ExecServerError, match="request_timeout") as failure:
        client.request(
            "process/start",
            {"processId": "proc_late", "argv": ["fake:delayed-rejection"]},
            timeout_seconds=0.02,
            on_submitted=handles.append,
        )
    assert failure.value.request_sent is True
    assert not handles[0].event.is_set()
    return handles[0]


def test_timeout_retains_request_and_reserves_query_and_control(client: ExecServerClient) -> None:
    handle = timed_out_start(client)
    submitted: list[ExecServerRequest] = []
    with pytest.raises(ExecServerError, match="admission_timeout") as failure:
        client.request("fs/getMetadata", {}, timeout_seconds=0.02, on_submitted=submitted.append)
    assert failure.value.request_sent is False
    assert submitted == []
    with pytest.raises(ExecServerError, match="process is starting"):
        client.request("process/read", {"processId": "proc_late"}, timeout_seconds=1)
    assert client.request("process/terminate", {"processId": "proc_late"}, timeout_seconds=1) == {
        "running": False
    }
    # Neither a query error nor terminate acceptance retires the start request.
    assert not handle.event.is_set()
    client.notify("fixture/release-rejections", {})
    assert handle.event.wait(1)
    assert handle.response is not None and handle.response.from_peer
    assert isinstance(handle.response.error, dict)
    assert "orchestrator_helper_launch_canceled" in handle.response.error["message"]
    assert client.request("fs/getMetadata", {}, timeout_seconds=1)["isDirectory"]


def test_disconnect_completes_retained_handle_without_fabricating_peer_rejection(
    client: ExecServerClient,
) -> None:
    handle = timed_out_start(client)
    entered = threading.Event()

    def queued() -> None:
        entered.set()
        client.request("fs/getMetadata", {}, timeout_seconds=2)

    with ThreadPoolExecutor(1) as pool:
        waiter = pool.submit(queued)
        assert entered.wait(1)
        client.close()
        with pytest.raises(ExecServerError, match="disconnected") as failure:
            waiter.result(1)
        assert failure.value.request_sent is False
    assert handle.event.is_set()
    assert handle.response is not None and not handle.response.from_peer
    assert client._pending == {}


def test_duplicate_reply_cannot_replace_recorded_outcome(client: ExecServerClient) -> None:
    handle = timed_out_start(client)
    client.notify("fixture/release-rejections", {})
    assert handle.event.wait(1)
    response = handle.response
    client._dispatch({"id": handle.request_id, "result": {"sandboxType": "windowsRestrictedToken"}})
    assert handle.response is response


def test_reconciliation_and_shutdown_never_reap_the_same_transport_twice(
    client: ExecServerClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    second_caller = threading.Event()
    overlap = threading.Event()
    original = client._close_transport
    owners = []

    def reap(process: Any) -> None:
        if process is not None:
            owners.append(process)
            if entered.is_set():
                # Do not actually double-close native handles on a failing build.
                overlap.set()
                return
            entered.set()
            assert release.wait(5)
        original(process)

    def shutdown() -> None:
        second_caller.set()
        client.close()

    monkeypatch.setattr(client, "_close_transport", reap)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.close)
        assert entered.wait(5)
        second = pool.submit(shutdown)
        try:
            assert second_caller.wait(5)
            assert not overlap.wait(0.2)
            assert not second.done()
            assert not client.owned_scope_idle()
            assert client.owned_resource_count() is None
        finally:
            release.set()
        first.result(timeout=10)
        second.result(timeout=10)
    assert len(owners) == 1
    assert client._process is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job handle ownership")
def test_close_failure_retains_the_unreleased_handle_for_retry(
    client: ExecServerClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = client._process
    assert isinstance(process, OwnedWindowsProcess)
    handles = tuple(process._service_handles.values())
    assert handles
    failing = handles[-1]
    closed: list[int] = []
    original = process._close_handle

    def fail_once(handle: int) -> int:
        if handle == failing and failing not in closed:
            closed.append(handle)
            return 0
        closed.append(handle)
        return int(original(handle))

    monkeypatch.setattr(process, "_close_handle", fail_once)
    try:
        with pytest.raises(OSError):
            client.close()
        assert not client.resources_closed and client._process is process
        assert tuple(process._service_handles.values()) == (failing,)
        client.close()
        client.close()
        assert client.resources_closed and client._process is None
        assert not process._service_handles and not process.job and not process.handle
        assert closed.count(failing) == 2
        assert all(closed.count(handle) == 1 for handle in handles[:-1])
    finally:
        # The unpatched baseline discards a failed CloseHandle without reporting it.
        if closed.count(failing) == 1 and failing not in process._service_handles.values():
            original(failing)
