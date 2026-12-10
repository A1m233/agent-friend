"""Guard tests use only disposable, ordinary fixture files. Never access an actual home."""

from __future__ import annotations

import importlib
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    scripts = Path(__file__).resolve().parents[1]
    for root in (scripts, scripts / "package", scripts / "command-runtime"):
        monkeypatch.syspath_prepend(str(root))
    return importlib.import_module("workspace_probe.identity_guard")


@pytest.mark.parametrize(
    "arguments",
    [
        ["--case", "hold"],
        ["--case", "hold", "--smoke-build-report", "test", "--release-sha256", "sample"],
        ["--case", "cleanup", "--approved-plan", "a" * 64],
        ["--case", "cleanup", "--consumers-closed"],
        ["--case", "plan", "--approved-plan", "a" * 64],
        ["--case", "hold", "--home", "other"],
    ],
)
def test_missing_confirmation_or_nonfixed_home_rejected_before_native_actions(
    guard, monkeypatch, arguments
):
    monkeypatch.setattr(guard, "_run", lambda _: pytest.fail("unexpected native call"))
    with pytest.raises(SystemExit) as error:
        guard.main(arguments)
    assert error.value.code == 2


def test_approved_plan_rejects_candidate_source_and_pending_copy_drift(guard, tmp_path):
    state = {"source": "original", "build": "one", "shell": "bound"}
    consent = guard._digest(state)
    root = tmp_path / "unpublished"
    guard._check_plan(consent, consent, root)
    for key in state:
        with pytest.raises(ValueError, match="authorization"):
            guard._check_plan(consent, guard._digest(state | {key: "replaced"}), root)
    root.mkdir()
    (root / "unidentified").write_bytes(b"fixture")
    with pytest.raises(ValueError, match="must be new"):
        guard._check_plan(consent, consent, root)
    assert (root / "unidentified").read_bytes() == b"fixture"


def test_cleanup_refuses_unrecorded_paths_and_replacement_before_any_disposition(
    guard, tmp_path, monkeypatch
):
    disposed = []

    @contextmanager
    def pinned(path, access, directory, *, share):
        assert share == 0 and access & guard.DELETE and not directory
        yield path, {"identity": path.name}

    api = SimpleNamespace(pinned=pinned)
    monkeypatch.setattr(guard, "_acl", lambda *_: None)
    monkeypatch.setattr(guard, "_metadata", lambda _api, _handle, binding: binding)
    monkeypatch.setattr(guard, "_dispose", disposed.append)
    with pytest.raises(ValueError, match="unexpected removal"):
        guard._remove(api, tmp_path, "host", {"../unknown": {}})
    with pytest.raises(ValueError, match="changed"):
        guard._remove(
            api,
            tmp_path,
            "host",
            {
                guard.FILES[0]: {"identity": "setup_marker.json"},
                guard.FILES[1]: {"identity": "replaced"},
            },
        )
    assert not disposed


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing and DACL contract")
def test_guarded_synthetic_file_requires_identity_and_protects_both_names(guard, tmp_path):
    from agent.command_runtime.lifecycle.windows import protect_directory

    api = guard.Native()
    actor = api.actor()
    if actor["restricted"] or actor["elevated"]:
        pytest.skip("ordinary account required")
    sid = actor["sid"]
    source, target = tmp_path / "mock-original", tmp_path / "mock-test"
    rel = guard.FILES[0]
    for root in (source, target):
        protect_directory((root / rel).parent)
    original = source / rel
    original.write_bytes(b"ordinary synthetic marker")
    other = (target / rel).parent / "unrelated"
    other.write_bytes(b"keep")
    with ExitStack() as pins:
        h, binding = pins.enter_context(api.pinned(original, guard.LIST_OR_READ, False, share=1))
        metadata = guard._metadata(api, h, binding)
        guard._share_probe(api, original)
        with ExitStack() as held:
            copy = guard._private_copy(api, held, original, target / rel, sid, metadata)
            assert copy["file_id"] != metadata["file_id"]
            with pytest.raises(OSError):
                guard._remove(api, target, sid, {rel: copy})
        with pytest.raises(ValueError, match="copy changed"):
            guard._remove(api, target, sid, {rel: copy | {"file_id": "foreign"}})
        assert (target / rel).read_bytes() == b"ordinary synthetic marker"
        guard._remove(api, target, sid, {rel: copy})
        assert not (target / rel).exists()
        assert original.read_bytes() == b"ordinary synthetic marker"
        assert other.read_bytes() == b"keep"


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing and reparse contract")
def test_hardlinks_and_preexisting_target_are_rejected_without_overwriting(guard, tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"fixture")
    target.write_bytes(b"prior")
    api = guard.Native()
    with ExitStack() as held, pytest.raises(FileExistsError):
        guard._private_copy(api, held, source, target, "unused", {})
    assert target.read_bytes() == b"prior"
    (tmp_path / "other-link").hardlink_to(source)
    with (
        pytest.raises(ValueError, match="non-unique"),
        api.pinned(source, guard.LIST_OR_READ, False, share=1),
    ):
        pytest.fail("linked source accepted")


def test_interrupted_copy_demands_receipt_and_original_parent(guard, tmp_path):
    import json

    @contextmanager
    def pinned(path, *_args, **_kwargs):
        assert path.is_relative_to(receipt)
        yield path, None

    api = SimpleNamespace(pinned=pinned, read_fixed=lambda p, _: p.read_bytes())
    target = tmp_path / "mock-test"
    receipt = tmp_path / "private-receipt"
    receipt.mkdir()
    first = target / guard.FILES[0]
    first.parent.mkdir(parents=True)
    first.write_bytes(b"marker")
    pins = {target: (None, "original")}
    (receipt / "started.json").write_text(
        json.dumps({"plan": "one", "directories": {".": "original"}})
    )
    (receipt / "copy-0-intent.json").write_text(json.dumps({"file": guard.FILES[0]}))
    with pytest.raises(FileNotFoundError):
        guard._recover_copies(api, receipt, target, "one", pins)
    (receipt / "copy-0.json").write_text('{"id":"known"}')
    assert guard._recover_copies(api, receipt, target, "one", pins) == {
        guard.FILES[0]: {"id": "known"}
    }
    with pytest.raises(ValueError, match="directory identity"):
        guard._recover_copies(api, receipt, target, "one", {target: (None, "substituted")})
    with pytest.raises(ValueError, match="directory identity"):
        guard._recover_copies(api, receipt, target, "other", pins)
    assert first.read_bytes() == b"marker"


def test_output_never_includes_native_exception_content(guard, monkeypatch, capsys):
    def fail(_):
        raise ValueError("private-fixture-text")

    monkeypatch.setattr(guard, "_run", fail)
    monkeypatch.setattr(guard, "os", SimpleNamespace(name="nt"))
    assert guard.main(["--case", "cleanup", "--approved-plan", "1" * 64, "--consumers-closed"]) == 1
    output = capsys.readouterr()
    assert "blocked" in output.out and "private-fixture-text" not in output.out + output.err


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL representation")
@pytest.mark.parametrize(
    "variant",
    [
        "vendor",
        "reordered",
        "group_extra",
        "mixed",
        "foreign",
        "duplicate",
        "extra",
        "flags",
        "deny",
        "wrong_owner",
        "unprotected",
        "home",
        "work",
        "secrets",
        "file",
    ],
)
def test_only_the_known_bin_permissions_are_accepted_after_use(guard, monkeypatch, variant):
    import win32security as ws

    host, group, foreign = [f"S-1-5-21-1234-5678-9012-{i}" for i in (1001, 1002, 1003)]
    users = [group, "S-1-5-18", "S-1-5-32-544", host]
    masks = [0x1200A9, *([0x1F01FF if variant == "reordered" else 0x1301BF] * 3)]
    if variant == "group_extra":
        masks[0] |= 2
    elif variant == "mixed":
        masks[1] = 0x1F01FF
    elif variant == "foreign":
        users[3] = foreign
    elif variant == "duplicate":
        users[3] = users[1]
    elif variant == "extra":
        users.append(foreign)
        masks.append(0x1200A9)
    acl = ws.ACL()
    for i, (who, mask) in enumerate(zip(users, masks, strict=True)):
        add = (
            acl.AddAccessDeniedAceEx if variant == "deny" and i == 0 else acl.AddAccessAllowedAceEx
        )
        add(
            ws.ACL_REVISION,
            1 if variant == "flags" and i == 0 else 3,
            mask,
            ws.ConvertStringSidToSid(who),
        )
    descriptor = SimpleNamespace(
        GetSecurityDescriptorOwner=lambda: ws.ConvertStringSidToSid(
            foreign if variant == "wrong_owner" else host
        ),
        GetSecurityDescriptorControl=lambda: (0 if variant == "unprotected" else 0x1000, 1),
        GetSecurityDescriptorDacl=lambda: acl,
    )
    monkeypatch.setattr(ws, "GetSecurityInfo", lambda *_: descriptor)
    monkeypatch.setattr(
        ws, "SetSecurityInfo", lambda *_: pytest.fail("verification must not write")
    )
    mode = variant if variant in {"home", "work", "secrets", "file"} else "bin"
    if variant in {"vendor", "reordered"}:
        guard._acl(0, host, mode=mode, group=ws.ConvertStringSidToSid(group))
    else:
        with pytest.raises(ValueError):
            guard._acl(0, host, mode=mode, group=ws.ConvertStringSidToSid(group))


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing and private identity receipt")
@pytest.mark.parametrize("interrupt", [False, True])
def test_disposable_profile_holds_four_files_and_cleans_only_recorded_copies(
    guard, monkeypatch, tmp_path, capsys, interrupt
):
    import json
    from contextlib import nullcontext

    import paths
    import win32security
    import windows_shell_paths
    from admin_probe import bootstrap
    from agent.command_runtime.lifecycle import windows
    from install_contract import PRODUCTION_PROFILE

    actor = guard.Native().actor()
    if actor["restricted"] or actor["elevated"]:
        pytest.skip("ordinary account required")
    fake_group = win32security.ConvertStringSidToSid("S-1-5-21-1234-5678-9012-3456")
    monkeypatch.setattr(guard, "_actors", lambda _: (actor["sid"], fake_group))
    monkeypatch.setattr(guard._Consumers, "busy", lambda _: False)
    monkeypatch.setattr(windows, "maintenance_mutex", nullcontext)
    monkeypatch.setattr(windows_shell_paths, "shell_folder", lambda _: tmp_path)
    monkeypatch.setattr(
        paths, "resolve_package_roots", lambda _: SimpleNamespace(work_root=tmp_path)
    )
    data = tmp_path / bootstrap.PROFILE.data_namespace
    data.mkdir()
    report = tmp_path / "installer-smoke-reports" / "build-test.json"
    report.parent.mkdir()
    report.write_bytes(b"{}")
    original = tmp_path / PRODUCTION_PROFILE.data_namespace / guard.HOME
    test_home = data / guard.HOME
    for rel in guard.FILES:
        windows.protect_directory((original / rel).parent)
        (original / rel).write_bytes(b"plain disposable test fixture")

    @contextmanager
    def synthetic_install(_report, _digest, facts, **kwargs):
        facts.update(build_id="test", shell_sha256="1" * 64)
        yield tmp_path / "mock-install" / "shell.exe", data

    monkeypatch.setattr(bootstrap, "candidate", synthetic_install)
    args = SimpleNamespace(case="plan", smoke_build_report=report, release_sha256="2" * 64)
    guard._run(args)
    args.approved_plan = json.loads(capsys.readouterr().out)["plan"]
    assert not test_home.exists()
    args.case = "hold"

    def hold(_consumer, plan):
        assert plan == args.approved_plan
        for root in (original, test_home):
            for rel in guard.FILES:
                with pytest.raises(OSError) as error:
                    (root / rel).open("ab").close()
                assert error.value.winerror in (5, 32) or error.value.errno == 13
        (test_home / "preserve.txt").write_bytes(b"preserve")
        if interrupt:
            raise InterruptedError

    monkeypatch.setattr(guard, "_hold", hold)
    if interrupt:
        with pytest.raises(InterruptedError):
            guard._run(args)
        with pytest.raises(ValueError, match="must be new"):
            guard._run(args)
        args.case = "reconcile"
    guard._run(args)
    assert json.loads(capsys.readouterr().out)["removed"] == 2
    for rel in guard.FILES:
        assert (original / rel).read_bytes() == b"plain disposable test fixture"
        assert not (test_home / rel).exists()
    assert (test_home / "preserve.txt").read_bytes() == b"preserve"
