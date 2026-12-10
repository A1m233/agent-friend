"""Synthetic inputs only: no real account files, package actions or elevation."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def guard(monkeypatch):
    scripts = Path(__file__).resolve().parents[1]
    for folder in (scripts, scripts / "command-runtime", scripts / "package"):
        monkeypatch.syspath_prepend(str(folder))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    return importlib.import_module("workspace_probe.build_guard")


def test_plan_or_explicit_matching_run_only(guard, tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "_run", lambda _: pytest.fail("unexpected native call"))
    base = ["--guide-repo", str(tmp_path), "--state-dir", str(tmp_path), "--guide-commit", "a" * 40]
    for options in (
        ["--case", "plan", "--nonce", "1" * 32],
        ["--case", "plan", "--approved-plan", "a" * 64],
        ["--case", "run"],
        ["--case", "run", "--approved-plan", "b" * 64, "--nonce", "../different"],
        ["--case", "run", "--nonce", "a" * 32, "--approved-plan", "bad"],
        ["--case", "plan", "--home", "other"],
        ["--case", "plan", "--doctor-build-id", "../other"],
        ["--case", "plan", "--capture-native"],
        ["--case", "plan", "--capture-dump"],
        [
            "--case",
            "plan",
            "--doctor-build-id",
            "20261208T100853Z-bbbbbbbbbbbb-c8291115",
            "--capture-dump",
        ],
        ["--case", "plan", "--command", "other"],
    ):
        with pytest.raises(SystemExit):
            guard.main([*base, *options])


def _inputs(tmp_path):
    return {
        "source": {"commit": "b" * 40, "tree_sha256": "e" * 64, "dirty": True},
        "state": str(tmp_path / "state"),
        "releases": str(tmp_path / "release"),
        "guide": str(tmp_path / "guide"),
        "commit": "a" * 40,
    }


def test_temp_root_is_short_and_retains_the_entire_nonce(guard):
    import base64

    nonce = "00" * 15 + "ef"
    path = guard._private_root(nonce)
    assert path.parent == Path("D:/")
    token = path.name.removeprefix("af191-")
    assert len(token) == 26 and base64.b32decode(token.upper() + "======").hex() == nonce
    assert path != guard._private_root("00" * 15 + "ee")


def test_failed_doctor_stage_requires_registered_object_and_matching_helpers(
    guard, monkeypatch, tmp_path
):
    import paths
    from build_storage import store
    from build_storage.files import write_json
    from install_contract import INSTALLER_SMOKE_PROFILE

    inputs = _inputs(tmp_path)
    build_id = "20261208T100853Z-bbbbbbbbbbbb-c8291115"
    roots = SimpleNamespace(work_root=tmp_path / "registered")
    monkeypatch.setattr(paths, "resolve_package_roots", lambda *a, **kw: roots)
    storage = store.Storage(guard.ROOT, control=tmp_path / "control", common=tmp_path / "common")
    monkeypatch.setattr(store, "Storage", lambda _: storage)
    directory = roots.work_root / build_id
    record = storage.register(directory, "package-build")
    record.update(state="failed")
    write_json(storage.record_path(record["id"]), record)
    for name in guard.DOCTOR_FILES:
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    identity = {
        "schemaVersion": 1,
        "productVersion": "0.4.6",
        "buildId": build_id,
        "sourceCommit": "b" * 40,
        "sourceTreeSha256": "f" * 64,
        "dirty": True,
        "buildMode": "local-test",
        "distribution": "ordinary",
        "profileId": "installer-smoke",
    }

    def dump(name, obj):
        (directory / name).write_text(json.dumps(obj), encoding="utf-8")

    dump("config/build-identity.json", identity)
    dump("config/guide-baseline.json", {"source_commit": inputs["commit"]})
    dump("config/install-profile.json", INSTALLER_SMOKE_PROFILE.to_json_dict())
    digest = hashlib.sha256(b"fixture").hexdigest()
    dump(
        "runtime-stage/desktop-applications/agent-friend-app-launcher.identity.json",
        {"sha256": digest, "identity": {"build_identity": json.dumps(identity)}},
    )
    dump(
        "runtime-stage/workspace-maintenance/agent-friend-workspace-maintenance.identity.json",
        {"sha256": digest, "buildIdentity": identity},
    )
    api = SimpleNamespace(pinned=lambda *a, **kw: nullcontext())

    def observed():
        with ExitStack() as pins:
            return guard._doctor_inputs(api, pins, inputs, build_id)

    binding = observed()
    assert binding["identity"] == identity and binding["sha256"][guard.LAUNCHER] == digest
    assert guard._command({"doctor": binding}) == [str(directory / guard.LAUNCHER), "doctor"]
    (directory / guard.LAUNCHER).write_bytes(b"drift")
    assert guard._digest(observed()) != guard._digest(binding)
    (directory / "runtime-stage/desktop-applications/agent-friend-app-launcher.exe").write_bytes(
        b"wrong"
    )
    with pytest.raises(ValueError, match="helper"):
        observed()
    record["state"] = "running"
    write_json(storage.record_path(record["id"]), record)
    with pytest.raises(ValueError, match="unregistered"):
        observed()


@pytest.mark.parametrize("match", [True, False])
def test_doctor_only_preserves_raw_streams_and_checks_identity_first(
    guard, monkeypatch, tmp_path, match
):
    inputs = _inputs(tmp_path)
    directory = tmp_path / "stage"
    inputs["doctor"] = {"identity": {"buildId": "expected"}, "directory": str(directory)}
    seen = []
    monkeypatch.setattr(guard, "_check_environment", lambda *_: None)
    monkeypatch.setattr(guard.subprocess, "CREATE_NO_WINDOW", 0, raising=False)

    def call(command, *, env, stdout, stderr, **kwargs):
        assert command[0] == str(directory / guard.LAUNCHER)
        assert env["AGENT_FRIEND_COMMAND_RUNTIME_CODEX_HOME"] == str(tmp_path / "data" / guard.HOME)
        assert env["AGENT_FRIEND_COMMAND_RUNTIME_EXECUTION_ROOT"] == str(
            tmp_path / "tmp/agent-friend-command-execution"
        )
        assert env["AGENT_FRIEND_APP_LAUNCH_FIXTURE"] == str(
            directory / "desktop-launch-fixture/desktop-fixture.exe"
        )
        assert env["AGENT_FRIEND_CODEX_EXECUTABLE"] == str(
            directory / "runtime-stage/vendor/codex/bin/codex.exe"
        )
        seen.append(command[1])
        if command[1] == "build-identity":
            stdout.write(
                json.dumps(
                    {"ok": True, "identity": {"buildId": "expected" if match else "foreign"}}
                ).encode()
            )
            return 0
        stdout.write(b'{"message":"\xc6\xbc"}\r\n')
        stderr.write(b"bad\x80\xff")
        return 1

    monkeypatch.setattr(
        guard,
        "subprocess",
        SimpleNamespace(call=call, CREATE_NO_WINDOW=0, DEVNULL=guard.subprocess.DEVNULL),
    )
    if match:
        assert guard._child(tmp_path, inputs) == 1
        assert seen == ["build-identity", "doctor"]
        assert (tmp_path / "doctor.stdout.bin").read_bytes() == b'{"message":"\xc6\xbc"}\r\n'
        assert (tmp_path / "doctor.stderr.bin").read_bytes() == b"bad\x80\xff"
    else:
        with pytest.raises(ValueError, match="embedded identity"):
            guard._child(tmp_path, inputs)
        assert seen == ["build-identity"]
        assert not (tmp_path / "doctor.stdout.bin").exists()


def test_standard_environment_filter_retains_guarded_paths_and_cannot_relay(
    guard, tmp_path, monkeypatch
):
    import windows_host
    import windows_shell_paths
    from guide_baseline import RECEIPT_ENV

    inputs = _inputs(tmp_path)
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", "unused")
    monkeypatch.setenv("AGENT_FRIEND_COMMAND_RUNTIME_CODEX_HOME", "unused")
    monkeypatch.setenv("OPENAI_API_KEY", "never-reached")
    monkeypatch.setenv(RECEIPT_ENV, "stale")
    env = guard._environment(tmp_path, inputs)
    for name in (RECEIPT_ENV, "AGENT_FRIEND_COMMAND_RUNTIME_CODEX_HOME", "OPENAI_API_KEY"):
        assert name not in env
    monkeypatch.setattr(windows_shell_paths, "shell_folder", lambda _: tmp_path)
    command = guard._command(inputs)
    assert command[4:] == [
        str(guard.PACKAGE / "run.ps1"),
        "installer-smoke-build",
        "--offline",
        "--guide-repo",
        inputs["guide"],
        "--guide-commit",
        inputs["commit"],
        "--state-dir",
        inputs["state"],
        "--releases-dir",
        inputs["releases"],
    ]
    # Exercise both actual filters: candidate child, then doctor.
    package = guard._package()
    for _ in range(2):
        monkeypatch.setattr(os, "environ", env)
        env = package._sanitized_env()
        assert env[windows_host.MARKER] == "1"
        assert env["AGENT_FRIEND_DATA_DIR"] == str(tmp_path / "data")
        assert env["AGENT_FRIEND_LOG_DIR"] == str(tmp_path / "logs")
        assert all(env[name] == str(tmp_path / "tmp") for name in ("TEMP", "TMP", "TMPDIR"))
    monkeypatch.setattr(windows_host, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_host, "_relay", lambda _: pytest.fail("unexpected Explorer relay"))

    def redirected():
        raise windows_shell_paths.SmokePathRedirection("fixture")

    monkeypatch.setattr(windows_host, "verify_smoke_environment", redirected)
    with pytest.raises(RuntimeError, match="Explorer"):
        windows_host.maybe_relay(command[5:])


@pytest.mark.parametrize(
    ("original", "classification", "wrapper"),
    [
        (0, "success", 0),
        (1, "nonzero_exit", 1),
        (0xC0000005, "access_violation", 1),
        (0xFFFFFFFF, "native_status", 1),
    ],
)
def test_capture_targets_only_bound_doctor_and_keeps_original_exit(
    guard, monkeypatch, tmp_path, original, classification, wrapper
):
    stage = tmp_path / "stage"
    doctor = {
        "directory": str(stage),
        "identity": {"buildId": "exact"},
        "captureNative": True,
        "captureDump": original == 0xC0000005,
    }
    inputs = {"doctor": doctor}
    calls = []

    def probe_identity(command, **kwargs):
        assert command == [str(stage / guard.LAUNCHER), "build-identity"]
        calls.append(command[-1])
        kwargs["stdout"].write(json.dumps({"ok": True, "identity": doctor["identity"]}).encode())
        return 0

    def capture(executable, *, cwd, env, stdout, stderr, root, dump):
        assert executable == stage / guard.LAUNCHER and cwd == guard.ROOT
        assert root == tmp_path and dump is doctor["captureDump"]
        assert env["AGENT_FRIEND_COMMAND_RUNTIME_CODEX_HOME"] == str(root / "data" / guard.HOME)
        calls.append("doctor")
        stdout.write(b"\xc6\xbc")
        stderr.write(b"stderr")
        return original

    monkeypatch.setitem(
        sys.modules, "workspace_probe.native_crash_capture", SimpleNamespace(run_doctor=capture)
    )
    monkeypatch.setattr(guard, "_check_environment", lambda *_: None)
    monkeypatch.setattr(
        guard, "subprocess", SimpleNamespace(call=probe_identity, CREATE_NO_WINDOW=0, DEVNULL=-3)
    )
    assert guard._child(tmp_path, inputs) == wrapper
    assert calls == ["build-identity", "doctor"]
    assert (tmp_path / "doctor.stdout.bin").read_bytes() == b"\xc6\xbc"
    evidence = json.loads((tmp_path / "doctor.json").read_bytes())
    assert evidence == {
        "exitCode": original,
        "originalNativeExit": original,
        "originalNativeExitHex": f"0x{original:08X}",
        "exitClassification": classification,
    }
    assert guard._exit_evidence(tmp_path, inputs, wrapper) == {**evidence, "exitCode": wrapper}


def test_missing_or_invalid_doctor_receipt_never_reports_pass(guard, tmp_path):
    for value in (None, b"{}", b'{"exitCode":true}', b'{"exitCode":-1}'):
        if value:
            (tmp_path / "doctor.json").write_bytes(value)
        assert guard._exit_evidence(tmp_path, {"doctor": {}}, 0) == {
            "exitCode": 1,
            "exitClassification": "doctor_exit_unconfirmed",
        }


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing and ACLs")
@pytest.mark.parametrize("outcome", ["passed", "failed", "interrupted", "unconfirmed-copy", "av"])
def test_synthetic_build_locks_all_four_files_and_only_removes_witnessed_copies(
    guard, tmp_path, monkeypatch, capsys, outcome
):
    import win32security
    import windows_shell_paths
    from agent.command_runtime.lifecycle import windows
    from install_contract import PRODUCTION_PROFILE

    actor = guard.Native().actor()
    if actor["restricted"] or actor["elevated"]:
        pytest.skip("ordinary host required")
    group = win32security.ConvertStringSidToSid("S-1-5-21-1234-5678-9012-3456")
    monkeypatch.setattr(guard, "_actors", lambda _: (actor["sid"], group))
    monkeypatch.setattr(guard, "BUILD_TEMP_PARENT", tmp_path / "Temp")
    monkeypatch.setattr(windows, "maintenance_mutex", nullcontext)
    monkeypatch.setattr(windows_shell_paths, "shell_folder", lambda _: tmp_path)
    monkeypatch.setattr(windows_shell_paths, "verify_smoke_environment", lambda: None)
    inputs = _inputs(tmp_path)
    monkeypatch.setattr(guard, "_inputs", lambda _: inputs.copy())
    for name in ("guide", "state", "Temp"):
        (tmp_path / name).mkdir()
    source = tmp_path / PRODUCTION_PROFILE.data_namespace / guard.HOME
    for rel in guard.FILES:
        windows.protect_directory((source / rel).parent)
        (source / rel).write_bytes(b"disposable-opaque")
    args = SimpleNamespace(case="plan", nonce="a" * 32)
    if outcome == "av":
        args.doctor_build_id = "synthetic"
        args.capture_native = True
        args.capture_dump = False
        monkeypatch.setattr(
            guard, "_doctor_inputs", lambda *_: {"directory": str(tmp_path / "stage")}
        )
    assert guard._run(args) == 0
    plan = json.loads(capsys.readouterr().out)
    root = Path(plan["root"])
    home = root / "data" / guard.HOME
    assert not root.exists()
    assert "disposable-opaque" not in json.dumps(plan)
    args.case, args.approved_plan = "run", plan["plan"]
    inputs["commit"] = "c" * 40
    with pytest.raises(ValueError, match="unapproved"):
        guard._run(args)
    assert not root.exists()
    inputs["commit"] = "a" * 40
    if outcome == "av":
        args.capture_dump = True
        with pytest.raises(ValueError, match="unapproved"):
            guard._run(args)
        assert not root.exists()
        args.capture_dump = False

    def launch(observed, bound):
        assert observed == root and {k: v for k, v in bound.items() if k != "doctor"} == inputs
        assert json.loads((root / "ready.json").read_bytes())["shareChecks"] == 8
        for base in (source, home):
            for rel in guard.FILES:
                guard._share_probe(guard.Native(), base / rel)
        (home / "unrelated.txt").write_bytes(b"preserve")
        if outcome == "interrupted":
            raise InterruptedError
        if outcome == "av":
            (root / "doctor.json").write_text('{"exitCode":3221225477}', encoding="utf8")
            return 1
        return 1 if outcome == "failed" else 0

    monkeypatch.setattr(guard, "_launch", launch)
    if outcome == "unconfirmed-copy":
        copy = guard._private_copy

        def interrupt(*values):
            copy(*values)
            raise InterruptedError

        monkeypatch.setattr(guard, "_private_copy", interrupt)
    if outcome in {"interrupted", "unconfirmed-copy"}:
        with pytest.raises(InterruptedError):
            guard._run(args)
        assert not (root / "closed.json").exists()
        assert (root / "copy-0-intent.json").is_file()
        assert (home / guard.FILES[0]).is_file()
    else:
        assert guard._run(args) == int(outcome in {"failed", "av"})
        assert json.loads((root / "closed.json").read_bytes())["sourceMetadataUnchanged"]
        if outcome == "av":
            final = json.loads(capsys.readouterr().out.splitlines()[-1])
            assert final["status"] == "doctor_failed" and final["removed"] == 2
            for item in (
                final,
                *(
                    json.loads((root / name).read_bytes())
                    for name in ("exited.json", "closed.json")
                ),
            ):
                assert item["originalNativeExit"] == 0xC0000005 and item["exitCode"] == 1
                assert item["exitClassification"] == "access_violation"
        assert (home / "unrelated.txt").read_bytes() == b"preserve"
        assert not any((home / rel).exists() for rel in guard.FILES)
    for rel in guard.FILES:
        assert (source / rel).read_bytes() == b"disposable-opaque"
    with pytest.raises(ValueError, match="already exists"):
        guard._run(args)
    assert "disposable-opaque" not in capsys.readouterr().out


@pytest.mark.skipif(os.name != "nt", reason="Windows Job containment")
def test_supervisor_contains_only_disposable_python_child(guard, monkeypatch, tmp_path):
    # Keep the real bootstrap through join_before_spawning(), then exit immediately.
    bootstrap = guard._CHILD.split("from workspace_probe.build_guard import _child")[0]
    monkeypatch.setattr(guard, "_CHILD", bootstrap + "\nprint('joined'); sys.exit(7)")
    monkeypatch.setattr(guard, "_environment", lambda *_: dict(os.environ))
    assert guard._launch(tmp_path, {}) == 7
    assert (tmp_path / "build.log").read_text(encoding="utf-8").strip() == "joined"


@pytest.mark.skipif(os.name != "nt", reason="Windows build environment propagation")
def test_disposable_worker_rechecks_paths_before_its_fixed_child(guard, monkeypatch, tmp_path):
    actor = guard.Native().actor()
    if actor["elevated"] or actor["restricted"]:
        pytest.skip("ordinary host required")
    for name in ("tmp", "data", "logs"):
        (tmp_path / name).mkdir()
    # Exercise the actual venv bootstrap, Job and environment filters. Replace
    # the package command with a Python process which can only report test paths.
    bootstrap = guard._CHILD.split("from workspace_probe.build_guard import _child")[0]
    monkeypatch.setattr(
        guard,
        "_CHILD",
        bootstrap
        + """
import windows_shell_paths
from workspace_probe import build_guard as guard
windows_shell_paths.verify_smoke_environment = lambda: None
inputs = json.loads(sys.argv[3])
package = guard._package()
package._source_metadata = lambda: inputs["source"]
guard._package = lambda: package
code = "import os,json,tempfile; print(json.dumps([os.environ['AGENT_FRIEND_DATA_DIR'], os.environ['AGENT_FRIEND_LOG_DIR'], tempfile.gettempdir(), os.environ['AGENT_FRIEND_PACKAGE_NORMAL_HOST']]))"
guard._command = lambda _: [sys.executable, "-I", "-B", "-c", code]
raise SystemExit(guard._child(Path(sys.argv[2]), inputs))
""",
    )
    code = guard._launch(tmp_path, _inputs(tmp_path))
    output = (tmp_path / "build.log").read_text(encoding="utf-8")
    assert code == 0, output
    assert json.loads(output) == [str(tmp_path / part) for part in ("data", "logs", "tmp")] + ["1"]
    assert json.loads((tmp_path / "host.json").read_bytes())["relayAllowed"] is False
