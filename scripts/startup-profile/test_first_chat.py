from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from first_chat_fixture import ChatFixture, journal_proof, seed_settings, summarize
from startup_journal import analyze
from startup_verify import verification_metrics


def test_recovery_and_migration_probes_are_opt_in():
    import importlib.util

    script = Path(__file__).with_name("run.py")
    spec = importlib.util.spec_from_file_location("startup_profile", script)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    args = ["first-chat", "--installer", "isolated.exe", "--artifacts", "new", "--output", "r.json"]
    parser = runner.parser()
    default = parser.parse_args(args)
    assert not default.check_recovery and not default.check_migration
    assert not default.check_service_recovery
    assert parser.parse_args([*args, "--check-service-recovery"]).check_service_recovery
    recovery = parser.parse_args([*args, "--check-recovery"])
    assert recovery.check_recovery and not recovery.check_migration
    assert parser.parse_args([*args, "--check-migration"]).check_migration


def test_restart_waits_for_the_replacement_webview_without_adopting_a_foreign_port(monkeypatch):
    from types import SimpleNamespace

    import first_chat
    import psutil

    elapsed = 0.0
    children = []
    owner = SimpleNamespace(pid=1, children=lambda recursive: list(children))
    shell = SimpleNamespace(poll=lambda: None, process=owner)
    address = SimpleNamespace(port=1234, ip="127.0.0.1")
    row = SimpleNamespace(status=psutil.CONN_LISTEN, laddr=address, pid=2)

    def sockets(kind):
        if elapsed > 0.15 and not children:
            children.append(SimpleNamespace(pid=2))
        return [row]

    def advance(delay):
        nonlocal elapsed
        elapsed += delay

    monkeypatch.setattr(psutil, "net_connections", sockets)
    monkeypatch.setattr(first_chat.time, "perf_counter", lambda: elapsed)
    monkeypatch.setattr(first_chat.time, "sleep", advance)
    first_chat._wait_for_webview(shell, {1234}, 1234, 30)
    assert elapsed == 0.2
    row.pid = 3
    with pytest.raises(ValueError, match="unrelated listener"):
        first_chat._wait_for_webview(shell, {1234}, 1234, 30)
    assert 3 <= elapsed < 4


def test_restart_retains_only_the_same_owned_browser_and_never_a_service(monkeypatch):
    from types import SimpleNamespace

    import first_chat
    import psutil
    from first_chat_migration import WebViewListener

    browser = WebViewListener(1234)
    original = SimpleNamespace(
        pid=8, name=lambda: "msedgewebview2.exe", is_running=lambda: True, create_time=lambda: 12
    )
    first = SimpleNamespace(pid=7, children=lambda recursive: [original])
    second = SimpleNamespace(pid=9, children=lambda recursive: [])
    address = SimpleNamespace(port=1234, ip="127.0.0.1")
    row = SimpleNamespace(status=psutil.CONN_LISTEN, laddr=address, pid=original.pid)
    monkeypatch.setattr(psutil, "net_connections", lambda kind: [row])
    monkeypatch.setattr(psutil, "Process", lambda pid: original)

    def ports(owner):
        return first_chat._check_ports({1234, 2345}, owner, browser)

    with pytest.raises(ValueError, match="unverified"):
        ports(second)
    assert ports(first) == ports(second) == {1234}
    assert [e["retained"] for e in browser.history] == [False, True]
    address.port = 2345
    with pytest.raises(ValueError, match="unrelated"):
        ports(second)
    address.port = 1234
    row.pid = 10
    with pytest.raises(ValueError, match="unverified"):
        ports(second)
    row.pid = 8
    original.is_running = lambda: False
    with pytest.raises(ValueError, match="unverified"):
        ports(second)


def test_native_exit_records_owned_wait_without_extending_deadline(monkeypatch):
    from types import SimpleNamespace

    import first_chat

    elapsed = 0
    waits = []

    def wait(timeout):
        nonlocal elapsed
        elapsed += timeout
        waits.append(elapsed)
        raise subprocess.TimeoutExpired("fake shell", timeout)

    owner = SimpleNamespace(is_running=lambda: True, num_threads=lambda: 4, children=lambda **_: [])
    sample = {"teardown": {}}
    monkeypatch.setattr(first_chat.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(first_chat, "_check_ports", lambda ports, process: ports)
    with pytest.raises(RuntimeError, match="45 seconds"):
        first_chat._wait_for_exit(SimpleNamespace(wait=wait), owner, {12345}, sample)
    assert waits == [4, 20, 40, 45]
    assert [row["seconds"] for row in sample["teardown"]["waiting"]] == [4, 20, 40]


def test_application_restart_binds_exit_to_original_candidate(tmp_path):
    from types import SimpleNamespace

    import first_chat

    log = tmp_path / "tauri.log.runtime"
    base = {"processId": 321, "processSessionId": "old", "source": "lifecycle"}
    identity = {
        **base,
        "kind": "identity-resolved",
        "source": "instance-governance",
        "details": {
            "runtimeKind": "installer-smoke",
            "profileId": "installer-smoke",
            "buildIdentity": {"buildId": "candidate"},
        },
    }
    (tmp_path / "tauri.log.runtime.1").write_bytes(json.dumps(identity).encode())
    rows = [
        {**base, "kind": "exit-windows-withdrawn", "details": {"failedOperations": 0}},
        {**base, "kind": "exit-requested", "details": {"code": 2**31 - 1}},
        {**base, "kind": "process-exit-started"},
        {**base, "kind": "process-exit-completed"},
    ]
    current = SimpleNamespace(pid=321, wait=lambda timeout: 0)

    def check(build="candidate"):
        log.write_bytes(b"\n".join(json.dumps(r).encode() for r in rows))
        record = {"processSessionId": "old"}
        first_chat._wait_for_restart(current, None, set(), record, log, build)
        return record

    assert check()["exitCode"] == 0
    with pytest.raises(ValueError, match="not confirmed"):
        check("other-candidate")
    rows[0]["details"]["failedOperations"] = 1
    with pytest.raises(ValueError, match="not confirmed"):
        check()
    rows[0]["details"]["failedOperations"] = 0
    rows[-1]["processSessionId"] = "other"
    with pytest.raises(ValueError, match="not confirmed"):
        check()
    current.wait = lambda timeout: None
    with pytest.raises(RuntimeError, match="unknown"):
        check()


@pytest.mark.parametrize("visible,seconds", [(True, 2), (False, 45)])
def test_restart_observes_visibility_and_bounds_wait_without_sending_quit(
    tmp_path, monkeypatch, visible, seconds
):
    from types import SimpleNamespace

    import first_chat
    import psutil

    elapsed = 0

    def wait(timeout):
        nonlocal elapsed
        elapsed += timeout
        raise psutil.TimeoutExpired(timeout)

    record = {"processSessionId": "old"}
    owner = SimpleNamespace(
        pid=321, is_running=lambda: True, num_threads=lambda: 4, children=lambda **_: []
    )
    monkeypatch.setattr(first_chat.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(first_chat, "visible_window_count", lambda pid: int(pid == 321 and visible))
    monkeypatch.setattr(first_chat, "_check_ports", lambda ports, process: ports)
    with pytest.raises(RuntimeError, match="still visible" if visible else "45 seconds"):
        first_chat._wait_for_restart(
            SimpleNamespace(pid=321, wait=wait),
            owner,
            set(),
            record,
            tmp_path / "tauri.log.runtime",
            "candidate",
        )
    assert elapsed == seconds
    assert record["stage"] == "original-exit" and not record["lifecycle"]["candidateMatched"]
    waits = record["teardown"]["waiting"]
    assert [w["seconds"] for w in waits] == ([2] if visible else [2, 4, 20, 40])
    assert waits[0]["visibleWindows"] == int(visible)


@pytest.mark.parametrize("module", ["pet_surface", "first_chat_checks", "first_chat_recovery"])
def test_webview_observation(module):
    node = shutil.which("node")
    if not node:
        pytest.skip("installed WebView observation requires Node.js")
    subprocess.run(
        [node, "--test", str(Path(__file__).with_name(f"{module}.test.mjs"))],
        check=True,
        timeout=15,
    )


def test_redirected_host_forwards_fixed_args_and_rechecks_paths(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import first_chat_host as host
    import paths

    installer = tmp_path / "smoke.exe"
    installer.touch()
    args = SimpleNamespace(
        installer=installer,
        state_dir=tmp_path,
        candidate_worktree=tmp_path,
        output=tmp_path / "o.json",
        artifacts=tmp_path / "sample",
        repeats=3,
        check_optimistic=True,
        check_recovery=True,
        check_migration=True,
        check_service_recovery=True,
    )
    received = []
    monkeypatch.setattr(host.sys, "platform", "win32")
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path))
    monkeypatch.delenv(host.MARKER, raising=False)
    monkeypatch.setattr(host, "verify_smoke_environment", lambda: None)
    assert host.maybe_relay(args) is None

    def redirected():
        raise host.SmokePathRedirection("untrusted AppData")

    monkeypatch.setattr(host, "verify_smoke_environment", redirected)
    monkeypatch.setattr(
        paths,
        "resolve_package_roots",
        lambda *_a, **_k: SimpleNamespace(work_root=tmp_path / "workspace", state_root=tmp_path),
    )
    monkeypatch.setattr(host.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(host.subprocess, "run", lambda cmd, **kw: received.append(cmd))
    monkeypatch.setattr(host, "_follow", lambda *_a: 23)
    assert host.maybe_relay(args) == 23
    request = Path(received[0][-1])
    value = json.loads(request.read_bytes())
    assert value["args"][0] == "first-chat" and "--check-optimistic" in value["args"]
    assert {"--check-recovery", "--check-migration", "--check-service-recovery"} <= set(
        value["args"]
    )
    assert received[0][-3] == str(Path(host.__file__).resolve())
    assert host.worker(request) == 1
    assert "untrusted AppData" in (request.parent / "output.log").read_text()
    monkeypatch.setenv(host.MARKER, "1")
    with pytest.raises(RuntimeError, match="still redirected"):
        host.maybe_relay(args)
    value["args"] = ["all"]
    request.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="unexpected"):
        host.worker(request)


def test_service_probe_rejects_wrong_owner_listener_and_installation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import psutil
    from first_chat_recovery import owned_listener

    receipt = {"profileId": "installer-smoke", "buildId": "b", "payloadRelativePath": "packages/b"}
    active = tmp_path / "active-install.json"
    active.write_bytes(json.dumps(receipt).encode())
    exe = tmp_path / "packages/b/runtime/python/agent-friend-runtime.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    owner = SimpleNamespace(pid=7, is_running=lambda: True, create_time=lambda: 20)
    process = SimpleNamespace(
        ppid=lambda: 7,
        create_time=lambda: 21,
        exe=lambda: str(exe),
        is_running=lambda: True,
        cmdline=lambda: [str(exe), "bridge", "--config-mode", "desktop"],
    )
    row = SimpleNamespace(
        pid=8, status=psutil.CONN_LISTEN, laddr=SimpleNamespace(ip="127.0.0.1", port=1234)
    )
    listeners = [row]
    monkeypatch.setattr(psutil, "net_connections", lambda kind: listeners)
    monkeypatch.setattr(psutil, "Process", lambda pid: process)
    assert owned_listener(owner, tmp_path, "b", "bridge", 1234) is process
    with pytest.raises(ValueError, match="owner"):
        owned_listener(owner, tmp_path, "b", "voice", 1234)
    listeners.append(row)
    with pytest.raises(ValueError, match="listener"):
        owned_listener(owner, tmp_path, "b", "bridge", 1234)
    listeners.pop()
    owner.pid = 9
    with pytest.raises(ValueError, match="owner"):
        owned_listener(owner, tmp_path, "b", "bridge", 1234)
    owner.pid = 7
    active.write_bytes(json.dumps(dict(receipt, profileId="production")).encode())
    with pytest.raises(ValueError, match="runtime"):
        owned_listener(owner, tmp_path, "b", "bridge", 1234)


def test_service_probe_only_exempts_the_system_console(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from first_chat_recovery import _active_dependents

    monkeypatch.setenv("SYSTEMROOT", str(tmp_path))
    console = tmp_path / "System32/conhost.exe"
    console.parent.mkdir()
    console.touch()
    other = tmp_path / "conhost.exe"
    other.touch()
    children = [SimpleNamespace(exe=lambda: str(console))]
    service = SimpleNamespace(children=lambda: children)
    assert not _active_dependents(service)
    children.append(SimpleNamespace(exe=lambda: str(other)))
    assert _active_dependents(service)


def test_service_probe_interrupts_once_and_checks_replacement(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import first_chat_recovery as recovery

    actions = []
    child = SimpleNamespace(
        pid=8,
        children=lambda: [],
        terminate=lambda: actions.append("terminate"),
        wait=lambda timeout: actions.append("exit"),
    )
    monkeypatch.setattr(recovery, "owned_listener", lambda *args: child)
    records = []

    def observe(kind, service="voice"):
        event = {"event": kind, "service": service}
        recovery.observe_service(None, tmp_path, "build", 1234, records, event)

    with pytest.raises(ValueError, match="unexpected service"):
        observe("interruptService", "bridge")
    observe("interruptService")
    with pytest.raises(ValueError, match="replacement"):
        observe("serviceRecovered")
    child.pid = 9
    observe("serviceRecovered")
    with pytest.raises(ValueError, match="unexpected service"):
        observe("interruptService")
    assert records[0]["replacementPid"] == 9
    assert actions == ["terminate", "exit"]


def test_local_endpoint_classifies_only_matching_main_request(tmp_path):
    fixture = ChatFixture()
    fixture.prompt = "prompt " + uuid4().hex
    with fixture.service() as port:
        seed_settings(tmp_path, fixture, port)
        config = json.loads((tmp_path / "settings.json").read_bytes())["settings"]
        assert (
            config["modelConnections"]["connections"][0]["baseUrl"] == f"http://127.0.0.1:{port}/v1"
        )
        assert (
            config["chatModel"]
            == config["memoryModel"]
            == {"provider": "custom", "model": fixture.reference}
        )
        assert fixture.key not in json.dumps(config)
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        payload = dict(
            model=fixture.model,
            stream=True,
            tools=[{"type": "function"}],
            messages=[{"role": "user", "content": [{"type": "text", "text": fixture.prompt}]}],
        )
        headers = {"Authorization": "Bearer " + fixture.key}
        for mode in ("wrong-auth", "title", "different-user", "conversation"):
            body = dict(payload)
            if mode == "title":
                body["tools"] = []
            if mode == "different-user":
                body["messages"] = [{"role": "user", "content": "other user"}]
            client.request(
                "POST",
                "/v1/chat/completions",
                json.dumps(body),
                {} if mode == "wrong-auth" else headers,
            )
            response = client.getresponse()
            assert response.status == (401 if mode == "wrong-auth" else 200)
            data = response.read()
            if response.status == 200:
                assert b"[DONE]" in data
        client.close()
    assert [kind for kind, _ in fixture.calls] == ["auxiliary", "auxiliary", "chat"]
    with pytest.raises(FileExistsError):
        seed_settings(tmp_path, fixture, port)


def test_legacy_fixture_requires_stopped_shell_and_preserves_unrelated_data(tmp_path):
    import re

    from first_chat_recovery import legacy_journal

    original = tmp_path / "keep"
    original.write_bytes(b"preserved")
    calls = []
    with legacy_journal(tmp_path, lambda: calls.append(True)) as op:
        assert re.fullmatch(r"\d{13}-[0-9a-f]{16}", op)
        payload = json.loads((tmp_path / "migration" / op / "journal.json").read_bytes())
        assert payload["schemaVersion"] == 1 and payload["phase"] == "filesSwapping"
        assert len(calls) == 1
    assert len(calls) == 2 and list(tmp_path.iterdir()) == [original]
    assert original.read_bytes() == b"preserved"


def test_only_migration_enables_local_stores_and_requires_no_im_credentials(tmp_path, monkeypatch):
    from first_chat import _clean_env

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "tauri-runtime-regression")
    )
    for name in (
        "AGENT_BRIDGE_IM_CREDENTIALS_DIR",
        "QQ_APP_SECRET",
        "CUSTOM_LLM_OLD",
        "OPENAI_API_KEY",
    ):
        monkeypatch.setenv(name, "external")
    fixture = ChatFixture()
    ordinary = _clean_env(fixture, 1234, 4321)
    assert ordinary["AGENT_BRIDGE_IM_ENABLED"] == ordinary["AGENT_BRIDGE_MEMORY_ENABLED"] == "false"
    migrated = _clean_env(fixture, 1234, 4321, migration_data=tmp_path)
    credentials = tmp_path / "im_credentials"
    assert migrated["AGENT_BRIDGE_IM_CREDENTIALS_DIR"] == str(credentials)
    assert migrated["AGENT_BRIDGE_IM_ENABLED"] == migrated["AGENT_BRIDGE_MEMORY_ENABLED"] == "true"
    assert migrated[fixture.credential_name] == fixture.key
    assert migrated["HTTPS_PROXY"] == "http://127.0.0.1:4321"
    assert "external" not in migrated.values()
    credentials.mkdir()
    (credentials / "unexpected").touch()
    with pytest.raises(ValueError, match="empty isolated"):
        _clean_env(fixture, 1234, 4321, migration_data=tmp_path)


def test_legacy_fixture_refuses_unverified_shutdown_changed_journal_and_existing_backup(tmp_path):
    from first_chat_recovery import legacy_journal

    calls = iter([True, False])

    def idle():
        if not next(calls):
            raise ValueError("in use")

    with pytest.raises(ValueError, match="in use"), legacy_journal(tmp_path, idle) as op:
        path = tmp_path / "migration" / op / "journal.json"
    assert path.is_file()
    data = tmp_path / "isolated"
    data.mkdir()
    with (
        pytest.raises(ValueError, match="fixture changed"),
        legacy_journal(data, lambda: None) as op,
    ):
        journal = data / "migration" / op / "journal.json"
        journal.write_bytes(b"later")
    assert journal.read_bytes() == b"later"
    backup = tmp_path / "other" / "migration-backups" / "latest"
    backup.mkdir(parents=True)
    with (
        pytest.raises(ValueError, match="empty isolated"),
        legacy_journal(backup.parent.parent, lambda: None),
    ):
        pytest.fail("must not enter the fixture")


def test_recovery_rejects_missing_recheck_and_transient_service_start():
    from first_chat_recovery import BLOCKED, check_observations

    sample = {
        "scenario": BLOCKED,
        "transport": {"submits": 0, "checks": 0},
        "observations": [{"step": "blocked"}],
        "startup": {"ok": True, "phases": [{"phase": "tauri-setup"}]},
        "localModel": {"mainRequests": 0, "auxiliaryRequests": 0},
    }
    with pytest.raises(ValueError, match="incomplete"):
        check_observations(sample)
    sample["observations"].append({"step": "rechecked"})
    check_observations(sample)
    sample["startup"]["phases"].append({"phase": "service-spawn"})
    with pytest.raises(ValueError, match="service isolation"):
        check_observations(sample)


def test_migration_uses_only_isolated_transfer_and_new_exact_child(tmp_path):
    from types import SimpleNamespace

    from first_chat_migration import match_restart, remove_transfer, transfer_target

    transfer = transfer_target(tmp_path)
    transfer.write_bytes(b"export")
    shell = tmp_path / "owned.exe"
    shell.touch()
    parent = SimpleNamespace(pid=10, create_time=lambda: 5)
    child = SimpleNamespace(
        pid=11,
        ppid=lambda: 10,
        create_time=lambda: 6,
        exe=lambda: shell,
        cmdline=lambda: [str(shell)],
    )
    assert match_restart(child, parent, shell)
    assert not match_restart(child, parent, transfer)
    for args in ([], [str(shell), "--af-native-watch-v1", "ipc"], [str(shell), "other"]):
        child.cmdline = lambda args=args: args
        assert not match_restart(child, parent, shell)
    child.cmdline = lambda: [str(shell)]
    child.ppid = lambda: 1
    assert not match_restart(child, parent, shell)
    with pytest.raises(ValueError, match="unsafe"):
        remove_transfer(shell)
    remove_transfer(transfer)
    assert list(tmp_path.iterdir()) == [shell]


def test_proof_distinguishes_missing_applied_and_foreign_session(tmp_path):
    sid, mid, rid = (str(uuid4()) for _ in range(3))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    receipt = {"sessionId": sid, "messageId": mid, "ownerRunId": rid}
    events = [
        {
            "type": "user_input_received",
            "uuid": mid,
            "meta": {"run_id": rid},
            "payload": {"content": "fixture"},
        },
        {"type": "input_applied", "payload": {"run_id": rid, "message_ids": [mid]}},
        {"type": "run_started", "payload": {"run_id": rid}},
    ]
    path = sessions / (sid + ".jsonl")
    path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    assert journal_proof(tmp_path, "fixture", receipt) == {
        "receipts": 1,
        "applications": 1,
        "runStarts": 1,
    }
    assert not any(journal_proof(tmp_path, "unsubmitted", None).values())
    path.rename(sessions / (str(uuid4()) + ".jsonl"))
    with pytest.raises(ValueError, match="differs from its receipt"):
        journal_proof(tmp_path, "fixture", receipt)


def test_report_keeps_first_launch_and_controlled_samples_out_of_regular_samples():
    from first_chat import _scenarios

    assert _scenarios(1, False) == ["new", "new", "restore"]
    assert _scenarios(1, True) == ["new", "new", "restore", "optimistic-restore", "optimistic-new"]
    times = dict.fromkeys(
        (
            "chatVisible",
            "editorUsable",
            "firstSendAttempt",
            "sendAction",
            "durableReceipt",
            "modelRequest",
            "sendToReceipt",
            "attemptToModel",
        ),
        5.0,
    )
    regular = {"ok": True, "scenario": "new", "firstLaunchAfterInstall": False, "elapsedMs": times}
    result = summarize(
        [
            regular,
            {**regular, "firstLaunchAfterInstall": True, "elapsedMs": {}},
            {**regular, "scenario": "optimistic-new", "elapsedMs": {}},
            {**regular, "scenario": "optimistic-restore", "elapsedMs": {}},
            {**regular, "ok": False, "elapsedMs": {}},
        ]
    )
    assert result["new"]["regularCount"] == 1
    assert result["new"]["regular"]["modelRequest"] == {"medianMs": 5.0, "maxMs": 5.0}
    assert result["new"]["regular"]["petModelPixels"] == {
        "observations": 0,
        "missing": 1,
        "medianMs": None,
        "maxMs": None,
    }
    assert result["new"]["successCount"] == 2
    assert result["restore"]["regularCount"] == 0


def test_detailed_payload_costs_are_aggregated_and_old_samples_still_readable(tmp_path):
    base = {
        "totalMs": 11,
        "metadataMs": 4,
        "readMs": 3,
        "hashMs": 2,
        "manifestFiles": 3,
        "metadataChecked": 3,
        "filesVerified": 3,
        "bytesRead": 160,
    }
    assert verification_metrics(base) == base
    extra = {
        "fileScanWallMs": 8,
        "manifestParseMs": 1,
        "otherWallMs": 2,
        "workerCount": 3,
        "openMs": 10,
        "openAttempts": 3,
        "otherFileWorkMs": 1,
        "byCapability": {
            "runtime-python": {
                "manifestFiles": 3,
                "openAttempts": 3,
                "filesVerified": 3,
                "bytesRead": 160,
            }
        },
    }
    metrics = base | extra
    assert verification_metrics(metrics | {"privatePath": "secret"}) == metrics
    assert verification_metrics(metrics | {"byCapability": {"private/path": {}}}) is None
    assert verification_metrics(metrics | {"openMs": -2}) is None
    source = tmp_path / "runtime.jsonl"
    source.write_text(
        json.dumps(
            {
                "processSessionId": "test",
                "source": "startup",
                "kind": "phase-finished",
                "details": {
                    "phase": "payload-verification",
                    "phaseId": 1,
                    "startElapsedMs": 20,
                    "elapsedMs": 31,
                    "durationMs": 11,
                    "status": "ok",
                    "context": {"applicable": True, "verification": metrics},
                },
            }
        ),
        encoding="utf-8",
    )
    result = analyze([source], "test")
    assert result["payloadVerification"] == [
        {"status": "ok", "phaseId": 1, "applicable": True, **metrics}
    ]
