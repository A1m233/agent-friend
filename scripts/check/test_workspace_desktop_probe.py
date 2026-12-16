"""Offline qualification of the GUI driver. No desktop, provisioning or elevation."""

from __future__ import annotations

import http.client
import importlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from agent.command_runtime.tools import ExecCommandTool, HostProcessStartTool
from agent.sessions.events import Event
from agent.sessions.store import SessionPersistError

from agent import JsonlSessionStore

SCRIPTS = Path(__file__).resolve().parents[1]


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(SCRIPTS / "command-runtime"))
    monkeypatch.syspath_prepend(str(SCRIPTS / "package"))
    return SimpleNamespace(
        cli=importlib.import_module("workspace_probe.desktop"),
        provider=importlib.import_module("workspace_probe.desktop_provider"),
        runtime=importlib.import_module("workspace_probe.desktop_runtime"),
    )


def _request(peer, phase):
    return {
        "model": peer.model,
        "stream": True,
        "messages": [
            {"role": "user", "content": peer.prompts[phase]},
            {"role": "system", "content": "private context"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {"name": tool.name, "parameters": tool.parameters_schema},
            }
            for tool in (ExecCommandTool, HostProcessStartTool)
        ],
    }


def _result(request, call):
    return {
        **request,
        "messages": [
            *request["messages"],
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"], "content": "private result"},
        ],
    }


def test_only_fixed_actions_once_per_phase_and_after_observed_execution(probe):
    first_completed = False
    peer = probe.provider.Scenario(
        uuid4().hex,
        Path("cmd.exe"),
        lambda phase: first_completed == (not phase.endswith("_first")),
    )
    assert peer.respond(_request(peer, "exec_retry")) == ("suppressed", None)
    for phase in ("host_first", "exec_first", "host_retry", "exec_retry"):
        assert peer.respond(_request(peer, "python_healthy")) == ("suppressed", None)
        request = _request(peer, phase)
        if phase == "host_retry":
            assert peer.respond(request) == ("suppressed", None)
            first_completed = True
        assert peer.respond({**request, "tools": []}) == ("suppressed", None)
        assert peer.respond({**request, "stream": False}) == ("auxiliary", None)
        assert peer.respond({**request, "model": "other"}) == ("auxiliary", None)
        with ThreadPoolExecutor(max_workers=3) as pool:
            answers = list(pool.map(peer.respond, [request] * 3))
        (call,) = [c for _, c in answers if c]
        kind = phase.split("_")[0]
        args = json.loads(call["function"]["arguments"])
        assert call["function"]["name"] == (
            "exec_command" if kind == "exec" else "host_process_start"
        )
        name = peer.counters[phase]
        assert args["argv"] == [
            "cmd.exe",
            "/D",
            "/C",
            f"if exist {name} (echo AF191_OK>>{name}) else (exit /b 3)",
        ]
        if kind == "exec":
            assert args["access"] == {"filesystem": "read_write", "network": "disabled"}
        else:
            assert "access" not in args
        forged = {**call, "function": {**call["function"], "arguments": "{}"}}
        assert peer.respond(_result(request, forged)) == ("suppressed", None)
        assert phase not in peer.settled
        assert peer.respond(_result(request, call)) == (phase + "_result", None)
        assert peer.respond(request) == ("suppressed", None)
    request = _request(peer, "python_healthy")
    first_completed = False
    assert peer.respond(request) == ("suppressed", None)
    first_completed = True
    invalid = _request(peer, "python_healthy")
    invalid["messages"][0]["content"] += " extra"
    assert peer.respond(invalid) == ("auxiliary", None)
    assert peer.respond({**request, "tools": request["tools"][1:]}) == ("suppressed", None)
    assert peer.respond({**request, "tools": request["tools"] * 2}) == ("suppressed", None)
    with ThreadPoolExecutor(max_workers=3) as pool:
        replies = list(pool.map(peer.respond, [request] * 3))
    (call,) = [c for _, c in replies if c]
    assert call["function"]["name"] == "exec_command"
    args = json.loads(call["function"]["arguments"])
    assert args["argv"][:4] == ["python", "-I", "-B", "-c"]
    assert len(args["argv"]) == 5
    assert args["access"] == {"filesystem": "read_write", "network": "disabled"}
    assert len(set(peer.counters.values())) == 5
    assert peer.counters["python_healthy"] in args["argv"][4]
    assert "import pypdf" in args["argv"][4] and "'ab'" in args["argv"][4]
    compile(args["argv"][4], "<fixed managed Python probe>", "exec")
    assert peer.respond(_result(request, peer.calls["exec_retry"])) == ("suppressed", None)
    assert peer.respond(_result(request, call)) == ("python_healthy_result", None)
    assert peer.respond(request) == ("suppressed", None)
    assert peer.issued == peer.settled == set(peer.prompts)
    snapshot = json.dumps(peer.snapshot())
    assert all(value not in snapshot for value in (peer.key, peer.model, "private", "cmd.exe"))
    for _ in range(probe.provider.LIMIT):
        peer.respond(request)
    assert peer.respond(request) == ("limit", None)
    assert peer.snapshot()["requests"] == probe.provider.LIMIT


def test_python_receipt_requires_matching_raw_history_and_redacts_diagnostics(probe, tmp_path):
    nonce = uuid4().hex
    peer = probe.provider.Scenario(nonce, Path("cmd.exe"), lambda *_: True)
    call = peer.calls["python_healthy"]
    fields = {
        "tool_call_id": call["id"],
        "event_tool_call_id": uuid4().hex,
        "tool_name": "exec_command",
    }
    request = Event(
        type="tool_call_request",
        uuid=str(uuid4()),
        ts=datetime.now(UTC),
        meta={"run_id": "one"},
        payload={**fields, "args": json.loads(call["function"]["arguments"])},
    )
    payload = {
        "status": "exited",
        "execution_result": "exited",
        "exit_code": 0,
        "sandbox_type": "windowsRestrictedToken",
        "stdout": "AF191_OK\r\n",
        "stderr": "private result",
        "execution_environment": {"provider": "python", "environment_revision": 0},
    }
    result = Event(
        type="tool_call_result",
        uuid=str(uuid4()),
        ts=datetime.now(UTC),
        meta={"run_id": "one"},
        payload={**fields, "content": json.dumps(payload), "executed": True, "is_error": False},
    )
    sid = "admin-qualification-" + nonce
    directory = tmp_path / "sessions"
    probe.cli._create_session(directory, sid, f"custom/{uuid4()}/{uuid4()}")
    JsonlSessionStore(directory).append_events(sid, [request, result])
    session = JsonlSessionStore(directory).load(sid)
    request, result = session.events[1:]
    assert probe.cli._python_evidence(session, call) == {
        "exitCode": 0,
        "environmentRevision": 0,
        "verified": True,
    }
    for change in (
        {"exit_code": False},
        {"exit_code": 1},
        {"execution_result": "unknown"},
        {"sandbox_type": "none"},
        {"stdout": "untrusted"},
        {"execution_environment": None},
        {"execution_environment": {"provider": "python", "environment_revision": False}},
        {"execution_environment": {"provider": "other", "environment_revision": 0}},
    ):
        result.payload["content"] = json.dumps(payload | change)
        evidence = probe.cli._python_evidence(session, call)
        assert evidence["verified"] is False and "private" not in json.dumps(evidence)
    result.payload["content"] = json.dumps(payload)
    result.meta["run_id"] = "two"
    with pytest.raises(ValueError, match="identity"):
        probe.cli._python_evidence(session, call)
    result.meta["run_id"] = "one"
    request.payload["args"] = {"argv": ["python"]}
    with pytest.raises(ValueError, match="identity"):
        probe.cli._python_evidence(session, call)
    session.events.append(result)
    with pytest.raises(ValueError, match="duplicate"):
        probe.cli._python_evidence(session, call)


def test_loopback_authentication_catalog_stream_and_no_repeat_dispatch(probe):
    peer = probe.provider.Scenario(uuid4().hex, Path("cmd.exe"), lambda *_: True)
    with probe.provider.serve(peer) as port:

        def request(path, data=None, key=peer.key):
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                client.request(
                    "GET" if data is None else "POST",
                    path,
                    body=None if data is None else json.dumps(data),
                    headers={"Authorization": "Bearer " + key},
                )
                response = client.getresponse()
                return response.status, response.read()
            finally:
                client.close()

        assert request("/v1/models", key="wrong")[0] == 401
        assert request("/v1/other")[0] == 404
        assert json.loads(request("/v1/models")[1])["data"][0]["id"] == peer.model
        body = _request(peer, "exec_first")
        path = "/v1/chat/completions"
        assert request(path, body, key="wrong")[0] == 401
        assert not peer.issued
        assert request(path, {**body, "model": "foreign"})[0] == 400
        status, data = request(path, body)
        assert status == 200 and data.endswith(b"data: [DONE]\n\n") and b"exec_command" in data
        assert b"exec_command" not in request(path, body)[1]
        assert not peer.settled
        assert peer.snapshot()["requests"] == 2


def test_private_receipt_and_empty_session_are_bound_to_one_candidate(probe, tmp_path):
    nonce = uuid4().hex
    sid = "admin-qualification-" + nonce
    record = {
        "fixture_id": nonce,
        "session_id": sid,
        "source_build": "build",
        "source_shell": "hash",
        "capability": "count",
        "restricted": True,
        "elevated": False,
        "bindings": {"private": {}, "private/selected.bin": {}, "private/other.bin": {}},
    }
    facts = {"build_id": "build", "shell_sha256": "hash"}
    probe.cli._check_receipt(record, nonce, sid, facts)
    for key, value in (
        ("session_id", "other"),
        ("source_build", "old"),
        ("source_shell", "old"),
        ("capability", "read"),
        ("restricted", False),
        ("elevated", True),
        ("bindings", {}),
    ):
        with pytest.raises(ValueError, match="identity"):
            probe.cli._check_receipt({**record, key: value}, nonce, sid, facts)
    model = f"custom/{uuid4()}/{uuid4()}"
    probe.cli._create_session(tmp_path, sid, model)
    with pytest.raises(SessionPersistError):
        probe.cli._create_session(tmp_path, sid, "other")
    loaded = JsonlSessionStore(tmp_path).load(sid)
    assert loaded.initial_model == model
    assert [event.type for event in loaded.events] == ["session_meta"]


def test_rejects_foreign_listeners_targets_and_ambiguous_models(probe):
    runtime = probe.runtime
    port = 29876
    addr = SimpleNamespace(ip="127.0.0.1", port=port)
    row = SimpleNamespace(status="LISTEN", pid=12, laddr=addr)
    assert runtime.owned_ports([row], {12}, {port}) == {port}
    with pytest.raises(ValueError, match="listener"):
        runtime.owned_ports([row], {99}, {port})
    addr.ip = "0.0.0.0"
    with pytest.raises(ValueError, match="listener"):
        runtime.owned_ports([row], {12}, {port})
    page = {
        "type": "page",
        "url": "http://tauri.localhost/chat.html",
        "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/ab",
    }
    assert runtime.chat_present([page], port)
    with pytest.raises(ValueError):
        runtime.chat_present([page, page], port)
    with pytest.raises(ValueError):
        runtime.chat_present([page], port + 1)
    with pytest.raises(ValueError):
        runtime.chat_present([{**page, "url": "http://localhost:1420/chat.html"}], port)
    model = {"label": "AF191 loopback · fixture", "id": f"custom/{uuid4()}/{uuid4()}"}
    catalog = {"providers": [{"id": "custom", "models": [model]}]}
    assert runtime.catalog_model(catalog, "fixture") == model["id"]
    catalog["providers"][0]["models"].append(model)
    with pytest.raises(ValueError):
        runtime.catalog_model(catalog, "fixture")


def test_cli_rejects_unbound_prepare_or_start_and_untrusted_command_overrides(probe):
    for action in ("prepare", "start", "seed", "stop", "status", "restart"):
        with pytest.raises(SystemExit):
            probe.cli.main(
                ["--case", action, "--fixture-id", uuid4().hex, "--approved-plan", "digest"]
            )
    with pytest.raises(SystemExit):
        probe.cli.main(["--case", "seed", "--fixture-id", uuid4().hex, "--session-id", "other"])


def test_payload_wait_is_bounded_and_only_uses_current_startup(probe, tmp_path, monkeypatch):
    journal = tmp_path / "runtime.jsonl"
    clock = SimpleNamespace(now=0.0)
    desktop = object.__new__(probe.runtime.Desktop)
    desktop.journal = journal
    desktop.session, desktop.shell, desktop.cdp = "current", SimpleNamespace(pid=19), 50123
    desktop.status = lambda: {"pid": 19}
    desktop._ports = lambda: {50123} if clock.now >= 90 else set()
    monkeypatch.setattr(
        probe.runtime,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.now, sleep=lambda n: setattr(clock, "now", clock.now + n)
        ),
    )

    def row(session, pid, kind):
        return json.dumps(
            {
                "source": "startup",
                "processId": pid,
                "processSessionId": session,
                "kind": kind,
                "details": {
                    "phase": "payload-verification",
                    "status": "ok" if kind == "phase-finished" else "running",
                },
            }
        )

    journal.write_text(
        row("old", 19, "phase-started") + "\n" + row("current", 20, "phase-started"),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="CDP"):
        desktop._wait_for_cdp(300)
    assert 60 <= clock.now < 61
    clock.now = 0
    journal.write_text(row("current", 19, "phase-started"), encoding="utf-8")

    def cold_ports():
        if clock.now >= 78 and not getattr(clock, "finished", False):
            with journal.open("a", encoding="utf-8") as stream:
                stream.write("\n" + row("current", 19, "phase-finished") + "\n")
            clock.finished = True
        return {50123} if clock.now >= 90 else set()

    desktop._ports = cold_ports
    assert desktop._wait_for_cdp(300) == {"pid": 19}
    assert 90 <= clock.now < 91
    desktop._ports = lambda: set()
    clock.now = 0
    journal.write_text(row("current", 19, "phase-started"), encoding="utf-8")
    with pytest.raises(RuntimeError, match="payload verification"):
        desktop._wait_for_cdp(100)
    assert 100 <= clock.now < 101


def test_controller_failure_preserves_primary_and_cleanup(probe):
    cleanup = {"remaining": 0, "method": "owned job"}
    assert probe.cli._error(
        probe.runtime.DesktopFailure(RuntimeError("owned CDP did not become ready"), cleanup)
    ) == {**probe.cli._error(RuntimeError("owned CDP did not become ready")), "cleanup": cleanup}


def test_busy_instance_has_no_owned_job_and_cleanup_errors_keep_primary(probe):
    desktop = object.__new__(probe.runtime.Desktop)
    desktop.job = None
    desktop.consumers = SimpleNamespace(busy=lambda: True)
    with pytest.raises(probe.runtime.DesktopFailure) as busy:
        desktop.launch()
    assert str(busy.value.primary) == "installer-smoke consumers already active"
    assert busy.value.cleanup == {"method": "no owned job"}

    def failed_accounting():
        raise OSError("synthetic accounting failure")

    closed = []
    desktop.job = SimpleNamespace(
        terminate_and_wait=failed_accounting, close=lambda: closed.append(1)
    )
    desktop.shell = None
    with pytest.raises(probe.runtime.DesktopFailure) as failed, desktop.cleanup_on_failure():
        raise RuntimeError("owned CDP did not become ready")
    assert (
        failed.value.cleanup["errorType"] == "OSError" and failed.value.cleanup["remaining"] is None
    )
    assert str(failed.value.primary) == "owned CDP did not become ready" and closed == [1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job lifecycle")
def test_windowless_start_failure_closes_own_nested_job_tree(probe, tmp_path, monkeypatch):
    # Use the same suspended spawn and real nested Job as the installed shell and its
    # services, with a synthetic worker that never opens a window or touches user data.
    import psutil

    desktop = object.__new__(probe.runtime.Desktop)
    desktop.image = Path(sys.executable)
    desktop.job, desktop.shell, desktop.assigned = None, None, False
    source = str(SCRIPTS / "command-runtime")
    marker = tmp_path / "child"
    worker = (
        "import os,sys,time,subprocess,uuid\n"
        f"sys.path.insert(0,{source!r})\n"
        "from lifecycle_probe.windows_job import ProbeJob,join_before_spawning\n"
        "name='Local\\\\AF191-NestedTest-'+uuid.uuid4().hex\n"
        "job=ProbeJob(name)\njoin_before_spawning(name)\n"
        "child=subprocess.Popen([sys.executable,'-I','-B','-c','import time; time.sleep(30)'])\n"
        f"with open({str(marker)!r},'w') as out: out.write(str(child.pid))\n"
        "time.sleep(30)"
    )
    popen = subprocess.Popen
    monkeypatch.setattr(
        probe.runtime.subprocess,
        "Popen",
        lambda args, **kw: popen([*args, "-I", "-B", "-c", worker], **kw),
    )
    with (
        pytest.raises(probe.runtime.DesktopFailure, match="synthetic startup failure") as failed,
        desktop.cleanup_on_failure(),
    ):
        desktop._start_shell(dict(os.environ))
        deadline = time.monotonic() + 10
        while not marker.exists() or marker.stat().st_size == 0:
            assert desktop.shell.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        child = psutil.Process(int(marker.read_text()))
        raise RuntimeError("synthetic startup failure")
    assert failed.value.cleanup == {"method": "owned job", "remaining": 0}
    assert desktop.job is None and desktop.shell.poll() is not None and not child.is_running()
