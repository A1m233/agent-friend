from __future__ import annotations

import hashlib
import importlib
import json
import os
import struct
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.fixture
def bootstrap(monkeypatch):
    scripts = Path(__file__).resolve().parents[1]
    for path in (scripts, scripts / "package", scripts / "command-runtime"):
        monkeypatch.syspath_prepend(str(path))
    return importlib.import_module("admin_probe.bootstrap")


def test_count_fixture_cannot_issue_a_ticket_or_request_elevation(bootstrap, tmp_path, monkeypatch):
    from admin_probe import scenario
    from agent.session_workspaces import native

    nonce = uuid4().hex
    data = tmp_path / bootstrap.PROFILE.data_namespace
    state = data / "workspace-state"
    requests = state / "admin-requests"
    fixtures = state / "admin-qualification"
    requests.mkdir(parents=True)
    fixtures.mkdir()
    scenario.write_new(fixtures / f"{nonce}.json", {"capability": "count"})
    monkeypatch.setattr(native, "current_identity", lambda: SimpleNamespace(sid="fixture"))
    monkeypatch.setattr(scenario, "ancestry", lambda *args, **kwargs: {})
    monkeypatch.setattr(scenario, "require_qualified", lambda *args: None)
    monkeypatch.setattr(
        scenario.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected process")
    )
    with pytest.raises(ValueError, match="admin recovery is retired"):
        scenario.launch(tmp_path / "absent", data, nonce, "applied", {})
    assert not list(requests.iterdir())


def ace(mask: int, parts: tuple[int, ...], *, flags: int = 0, kind: int = 0) -> bytes:
    sid = (
        bytes((1, len(parts)))
        + (5).to_bytes(6, "big")
        + struct.pack("<" + "I" * len(parts), *parts)
    )
    return struct.pack("<BBHI", kind, flags, 8 + len(sid), mask) + sid


def test_nsis_shell_digest_derives_only_the_pinned_read_only_bundle_marker(bootstrap, tmp_path):
    pytest.importorskip("pefile")
    from test_workspace_maintenance import _image

    marker = b"__TAURI_BUNDLE_TYPE_VAR_UNK"
    raw = bytearray(_image())
    origin = tmp_path / "desktop.exe"
    offset = 0x560  # Free initialized bytes in the fixture's second section.
    raw[offset : offset + len(marker)] = marker

    def pin(data):
        origin.write_bytes(data)
        return {"name": origin.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    entry = pin(raw)
    expected = raw.copy()
    expected[offset + len(marker) - 3 : offset + len(marker)] = b"NSS"
    assert (
        bootstrap.nsis_shell_digest(tmp_path, entry, "2.11.2")
        == hashlib.sha256(expected).hexdigest()
    )
    assert origin.read_bytes() == raw
    with pytest.raises(ValueError, match="bundler version"):
        bootstrap.nsis_shell_digest(tmp_path, entry, "unknown")
    changed = raw.copy()
    changed[-1] ^= 1
    origin.write_bytes(changed)
    with pytest.raises(ValueError, match="archived shell content"):
        bootstrap.nsis_shell_digest(tmp_path, entry, "2.11.2")
    for new_offset, flags in ((0x218, None), (offset, 0xC0000040), (offset, 0x60000040)):
        bad = bytearray(_image())
        bad[new_offset : new_offset + len(marker)] = marker
        if flags is not None:
            struct.pack_into("<I", bad, 0x98 + 240 + 40 + 36, flags)
        with pytest.raises(ValueError, match="read-only initialized data"):
            bootstrap.nsis_shell_digest(tmp_path, pin(bad), "2.11.2")
    for data in (expected, raw + marker):
        with pytest.raises(ValueError, match="one original"):
            bootstrap.nsis_shell_digest(tmp_path, pin(data), "2.11.2")


def test_principals_are_decoded_before_allowing_trusted_writes(bootstrap):
    allowed = [ace(0x1F01FF, parts) for parts in ((18,), (32, 544), (21, 1, 2, 3, 4))]
    host = "S-1-5-21-1-2-3-4"
    assert bootstrap.describe(host, 4, allowed, host, leaf=True)["qualified"]
    allowed.append(ace(0x1F01FF, (11,)))
    assert not bootstrap.describe(host, 4, allowed, host, leaf=True)["qualified"]


def test_host_keeps_system_data_locations_and_replaces_inherited_search_path(
    bootstrap, monkeypatch
):
    from admin_probe.scenario import host_environment

    system32 = Path("system32-only")
    monkeypatch.setattr(
        os,
        "environ",
        {
            "SystemDrive": "D:",
            "ProgramData": r"D:\ProgramData",
            "Temp": "scratch",
            "Path": "user-search-path",
            "OTHER": "unrelated",
        },
    )
    assert host_environment(system32) == {
        "SystemDrive": "D:",
        "ProgramData": r"D:\ProgramData",
        "Temp": "scratch",
        "PATH": str(system32),
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows recovery ticket directory protection")
def test_fixture_state_accepts_bridge_ticket_publication(bootstrap, tmp_path):
    from admin_probe.scenario import prepare_fixture_state
    from agent.session_workspaces.admin_journal import publish_ticket

    state = prepare_fixture_state(tmp_path)
    ticket = {"request_id": "a" * 32}
    publish_ticket(state, ticket)
    assert prepare_fixture_state(tmp_path) == state
    published = state / "admin-requests" / f"{ticket['request_id']}.json"
    assert json.loads(published.read_bytes()) == ticket


@pytest.mark.skipif(os.name != "nt", reason="Windows recovery ticket directory protection")
def test_fixture_state_refuses_existing_inherited_request_directory(bootstrap, tmp_path):
    from admin_probe.scenario import prepare_fixture_state
    from agent.command_runtime.lifecycle.windows import protect_directory

    state = tmp_path / "workspace-state"
    protect_directory(state)
    requests = state / "admin-requests"
    requests.mkdir()
    existing = requests / "existing"
    existing.write_bytes(b"unchanged")
    with pytest.raises(ValueError, match="DACL must be protected"):
        prepare_fixture_state(tmp_path)
    with pytest.raises(ValueError, match="DACL must be protected"):
        protect_directory(requests)
    assert existing.read_bytes() == b"unchanged"


def test_installed_shell_receipt_ignores_only_optional_version_history(bootstrap, tmp_path):
    path = tmp_path / "active-install.json"
    fields = bootstrap.ActiveInstallReceipt(
        1, "installer-smoke", "1" * 64, "sample", "packages/sample", "2" * 64, "time", "txn"
    ).to_json_dict()
    for value in (
        fields,
        fields | {"versionHistory": {"entries": []}},
        fields | {"versionHistory": None},
    ):
        path.write_text(json.dumps(value), encoding="utf-8")
        assert bootstrap.installed_shell_receipt(path).to_json_dict() == fields
    for extra in (
        {"unused": True},
        {"versionHistory": {}, "unexpected": {}},
        {"schemaVersion": 99},
    ):
        path.write_text(json.dumps(fields | extra), encoding="utf-8")
        with pytest.raises(RuntimeError):
            bootstrap.installed_shell_receipt(path)


def test_broker_witness_binds_journal_before_sampling_and_records_module_deltas(
    bootstrap, monkeypatch, tmp_path
):
    from admin_probe import broker_modules as bm

    ticket = {
        "schema_version": 1,
        "request_id": "fixture",
        "operation_id": "wrec_fixture",
        "attempt": 1,
    }
    host = ticket | {"kind": "host_started", "host_pid": 12, "host_creation": 100}
    broker = ticket | {"kind": "broker_started", "broker_pid": 34, "broker_creation": 200}
    path = tmp_path / "receipt.jsonl"
    image = tmp_path / "fixed-broker.exe"

    def record(*rows):
        path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows) + b'{"partial":')

    samples = [{"kernel.dll"}, {"kernel.dll", "audio.dll"}, {"kernel.dll"}]

    def collect(pid, born, parent, program, user):
        assert (pid, born, parent, program, user) == (34, 200, 12, image, "host")
        return samples.pop(0)

    monkeypatch.setattr(bm, "read_modules", collect)
    f = {}
    observer = bm.BrokerModules(f)

    def poll():
        observer.due = 0
        observer.poll(path, ticket, (12, 100), image, "host")

    record(host)
    poll()
    record(host | {"host_creation": 99}, broker)
    poll()
    record(host, broker | {"request_id": "foreign"})
    poll()
    assert f["attempts"] == 0 and not f["snapshots"]
    record(host, broker)
    poll()
    record(host, broker, ticket | {"phase": "awaiting_elevation"})
    poll()
    record(host, broker, ticket | {"phase": "planning", "worker_pid": 55, "worker_creation": 300})
    poll()
    assert [s["phase"] for s in f["snapshots"]] == [
        "broker_started",
        "awaiting_elevation",
        "planning",
    ]
    assert f["snapshots"][0]["modules"] == ["kernel.dll"]
    assert f["snapshots"][1]["added"] == ["audio.dll"]
    assert f["snapshots"][2]["removed"] == ["audio.dll"]

    def denied(*_):
        raise PermissionError("observation denied")

    monkeypatch.setattr(bm, "read_modules", denied)
    poll()
    assert f["gaps"][-1]["reason"] == "PermissionError"


@pytest.mark.skipif(os.name != "nt", reason="Windows Toolhelp observation")
def test_broker_reader_observes_only_the_bound_ordinary_child(bootstrap):
    import subprocess
    import sys

    from admin_probe.broker_modules import read_modules
    from agent.session_workspaces.admin_resources import _created
    from workspace_probe.worker import Native

    actor = Native().actor()
    if actor["elevated"] or actor["restricted"]:
        pytest.skip("this observation requires the ordinary user")
    python = Path(sys.base_prefix) / "python.exe"
    with subprocess.Popen(
        [
            str(python),
            "-I",
            "-B",
            "-c",
            "import sys;print('ready',flush=True);sys.stdin.buffer.read(1)",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as proc:
        try:
            assert proc.stdout.readline().strip() == b"ready"
            born = _created(int(proc._handle))
            assert born
            paths = read_modules(proc.pid, born, os.getpid(), python, actor["sid"])
            assert any(Path(p) == python for p in paths)
            with pytest.raises(ValueError, match="pid_reused"):
                read_modules(proc.pid, born + 1, os.getpid(), python, actor["sid"])
            with pytest.raises(ValueError, match="image_or_parent_mismatch"):
                read_modules(proc.pid, born, proc.pid, python, actor["sid"])
            with pytest.raises(ValueError, match="broker_not_original_user"):
                read_modules(proc.pid, born, os.getpid(), python, "invalid")
        finally:
            proc.communicate(b"x", timeout=5)


def test_qualification_binds_broker_to_observed_coordinator_not_client(
    bootstrap, tmp_path, monkeypatch
):
    from contextlib import ExitStack

    from admin_probe import process_witness as witness

    ticket = {"schema_version": 1, "request_id": "r", "operation_id": "op", "attempt": 1}
    client = (11, 100)
    host = ticket | {"kind": "host_started", "host_pid": 12, "host_creation": 200}
    broker = ticket | {"kind": "broker_started", "broker_pid": 13, "broker_creation": 300}
    journal = tmp_path / "journal"

    def write(*rows):
        journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    image = tmp_path / "shell.exe"
    helper = tmp_path / "worker.exe"
    calls = []

    def bind(pair, launch, program, sid, system32, pins):
        calls.append((pair, launch, program, sid))
        return 42, {str(image): "digest"}

    monkeypatch.setattr(witness, "bind_coordinator", bind)
    with ExitStack() as held:
        facts = {}
        tracked = witness.RecoveryProcesses(facts, client, image, "user", tmp_path, held)
        broker_parents = []
        monkeypatch.setattr(
            tracked.modules, "poll", lambda _j, _t, p, _i, _s: broker_parents.append(p)
        )
        for forged, reason in (
            (host | {"host_pid": client[0]}, "identity"),
            (host | {"host_creation": 99}, "identity"),
            (host | {"attempt": 2}, "journal_identity_mismatch"),
        ):
            write(forged, broker)
            with pytest.raises(ValueError, match=reason):
                tracked.poll(journal, ticket, helper)
        assert not calls and not broker_parents
        write(host, broker)
        tracked.poll(journal, ticket, helper)
        tracked.poll(journal, ticket, helper)
        assert calls == [((12, 200), client, image, "user")]
        assert facts["host_pid"] == 12 and facts["host_creation"] == 200
        assert broker_parents == [(12, 200), (12, 200)]
        write(host | {"host_creation": 201}, broker)
        with pytest.raises(ValueError, match="identity changed"):
            tracked.poll(journal, ticket, helper)


def test_cancellation_cannot_substitute_a_different_stage_or_unknown_worker(bootstrap):
    from admin_probe.scenario import verify_cancellation

    before = ["broker_ready", "awaiting_elevation"]
    planned = [*before, "planning", "awaiting_confirmation"]
    worker = (14, 400)
    for expected, phases, bound, state, code in (
        ("declined-elevation", before, None, "not_created", "workspace_elevation_cancelled"),
        ("declined-plan", planned, worker, "closed", "workspace_cancelled"),
    ):
        reply = {"status": "cancelled", "error_code": code}
        terminal = reply | {"worker_state": state}
        verify_cancellation(expected, reply, terminal, bound, phases)
        other = "declined-plan" if bound is None else "declined-elevation"
        for case, end, actor, events in (
            (other, terminal, bound, phases),
            (expected, terminal | {"worker_state": "unknown"}, bound, phases),
            (expected, terminal, worker if bound is None else None, phases),
            (expected, terminal, bound, [*phases, "before_change"]),
        ):
            with pytest.raises(ValueError, match="unexpected cancellation"):
                verify_cancellation(case, reply, end, actor, events)


def test_pinned_ancestor_cannot_lend_write_access_to_loader_directory(bootstrap):
    ancestor = [ace(0x1301BF, (11,))]
    host = "S-1-5-21-1-2-3-4"
    assert bootstrap.describe(host, 4, ancestor, host, leaf=False)["qualified"]
    assert not bootstrap.describe(host, 4, ancestor, host, leaf=True)["qualified"]
    for unsafe_mask in (0x40, 0x40000, 0x80000):
        assert not bootstrap.describe(host, 4, [ace(unsafe_mask, (11,))], host, leaf=False)[
            "qualified"
        ]
    for flags, kind in ((8, 0), (0, 1)):
        assert bootstrap.describe(
            host, 4, [ace(0x1F01FF, (11,), flags=flags, kind=kind)], host, leaf=True
        )["qualified"]


def test_preflight_cannot_certify_missing_leaf_or_unknown_owner(bootstrap):
    with pytest.raises(ValueError, match="unqualified"):
        bootstrap.require_qualified(
            {"ancestor": {"exists": True, "qualified": True}, "leaf": {"exists": False}}
        )
    assert not bootstrap.describe("S-1-5-11", 4, [], "S-1-5-21-1-2-3-4", leaf=True)["qualified"]


@pytest.mark.skipif(
    os.name != "nt", reason="Windows installer receipt and directory sharing contract"
)
def test_fresh_roots_permit_installer_receipt_activation_but_prevent_root_replacement(
    bootstrap, monkeypatch, request
):
    import ctypes
    import shutil
    import winreg
    from contextlib import ExitStack
    from ctypes import wintypes
    from uuid import uuid4

    from admin_probe.installation import create_fresh_roots
    from agent.command_runtime.lifecycle.windows import protect_directory
    from workspace_probe.worker import Native

    # These are newly allocated test directories; the real profile registration is irrelevant.
    def absent(*_args):
        raise FileNotFoundError

    monkeypatch.setattr(winreg, "OpenKey", absent)
    # AppData writes can be redirected by packaged hosts, and the system temp
    # tree can grant extra accounts WRITE_DAC. Protect a fresh profile child
    # and exercise the two installer roots with the real ancestry checks.
    fixture = Path.home() / ("af-receipt-pin-" + uuid4().hex)
    assert not fixture.exists()
    protect_directory(fixture)
    request.addfinalizer(lambda: shutil.rmtree(fixture))
    local, roaming = fixture / "Local", fixture / "Roaming"
    local.mkdir()
    roaming.mkdir()
    name = bootstrap.PROFILE.install_dir_name
    install = local / name
    paths = {"local": local, "roaming": roaming, "install": install, "data": roaming / name}
    api = Native()
    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move.restype = wintypes.BOOL
    pending, active = install / "active-install.json.pending", install / "active-install.json"
    with ExitStack() as stack:
        create_fresh_roots(paths, stack, api, api.actor()["sid"])
        for contents in (b"first", b"replacement"):
            pending.write_bytes(contents)
            if not move(str(pending), str(active), 0x1 | 0x8):
                raise ctypes.WinError(ctypes.get_last_error())
            assert active.read_bytes() == contents
        assert not move(str(install), str(local / "swapped"), 0x8)
        assert ctypes.get_last_error() == 32
