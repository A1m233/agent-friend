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


@pytest.mark.parametrize("module", ["pet_surface", "first_chat_checks"])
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
