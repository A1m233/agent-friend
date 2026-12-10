"""Request authenticity, bounded preflight and honest partial progress."""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import pytest
from agent.session_workspaces import maintenance_worker as worker
from agent.session_workspaces import native
from agent.session_workspaces.types import HostExclusion, RootBinding

HOST = "S-1-5-21-7-8-9-1001"
ACTOR = "S-1-5-21-7-8-9-1004"


def test_supplier_rejects_sandbox_write_even_on_a_host_owned_file() -> None:
    sid = native._account_bytes(ACTOR)
    header = struct.pack("<BBHI", 0, 0, 8 + len(sid), 0x1200A9)
    ace = header + sid
    worker._trusted_supplier(native.Descriptor(HOST, HOST, 0, 2, (ace,)), HOST)
    write = struct.pack("<BBHI", 0, 0, 8 + len(sid), 0x1200AB) + sid
    with pytest.raises(native.NativeWorkspaceError, match="request_writable"):
        worker._trusted_supplier(native.Descriptor(HOST, HOST, 0, 2, (write,)), HOST)


@pytest.mark.skipif(os.name != "nt", reason="Windows source entry and local paths")
def test_wire_schema_rejects_replay_scope_changes_and_unknown_fields(tmp_path: Path) -> None:
    root = tmp_path / "command-workspaces" / ("session-" + "a" * 64)
    now = time.time()
    binding = {"volume": 3, "file_id": "1" * 32}
    wire = {
        "schema_version": 1,
        "operation_id": "op",
        "host_sid": HOST,
        "workspace_path": str(root),
        "workspace_binding": binding,
        "request_parent_binding": binding,
        "capability": "read",
        "selected_relative_paths": ["reports/a.pdf"],
        "expected_selected": {"reports/a.pdf": binding},
        "expires_at": now + 15,
    }
    assert worker._parse(json.dumps(wire).encode(), now=now).selected == ("reports/a.pdf",)
    delta: dict[str, Any]
    for delta in (
        {"expires_at": now - 1},
        {"expires_at": now + 130},
        {"time_budget_seconds": 99},
        {"command": "arbitrary"},
        {"selected_relative_paths": ["../external"]},
        {"workspace_path": str(tmp_path)},
        {"capability": "delete"},
        {"schema_version": True},
        {"host_sid": "S-1-1-0"},
        {"expected_selected": {}},
        {"expected_selected": {"wrong": binding}},
        {"host_exclusions": []},
    ):
        with pytest.raises(ValueError):
            worker._parse(json.dumps(wire | delta).encode(), now=now)
    with pytest.raises(native.NativeWorkspaceError, match="duplicate_field"):
        worker._parse(b'{"capability":"read","capability":"delete"}', now=now)
    count = {
        key: value
        for key, value in wire.items()
        if key not in {"selected_relative_paths", "expected_selected"}
    } | {"capability": "count"}
    branch = {"relative_path": "inputs", "binding": binding, "directory": True, "entries": 3}
    for invalid in (
        [branch, branch],
        [branch, branch | {"relative_path": "inputs/child"}],
        [branch | {"relative_path": "../outside"}],
        [branch | {"entries": 4097}],
        [branch | {"binding": binding | {"volume": 9}}],
    ):
        with pytest.raises(ValueError):
            worker._parse(json.dumps(count | {"host_exclusions": invalid}).encode(), now=now)


def _binding(relative: str) -> RootBinding:
    return RootBinding(1, hashlib.sha256(relative.encode()).hexdigest()[:32])


def _scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    capability: native.Capability = "count",
    selected: tuple[str, ...] = (),
    excluded: tuple[HostExclusion, ...] = (),
    expected: dict[str, RootBinding] | None = None,
    stream_count: bool = False,
) -> tuple[Path, list[str], dict[str, native.Descriptor]]:
    root = tmp_path / "command-workspaces" / ("session-" + "a" * 64)
    root.mkdir(parents=True)
    root_id = RootBinding(1, "0" * 31 + "1")
    req = worker.Request(
        "test-op",
        HOST,
        root,
        root_id,
        RootBinding(1, "2" * 32),
        capability,
        selected,
        time.time() + 40,
        15,
        expected if expected is not None else {path: _binding(path) for path in selected},
        {branch.relative_path: branch for branch in excluded},
        stream_count,
    )
    descriptors: dict[str, native.Descriptor] = {".": native.Descriptor(HOST, HOST, 0x8004, 2, ())}
    writes: list[str] = []
    root_obj = native.PinnedObject(root, root_id, True, "identity", 10)
    monkeypatch.setattr(
        native, "current_identity", lambda: native.ProcessIdentity(ACTOR, False, True)
    )
    monkeypatch.setattr(worker, "_request_file", lambda path, actor: nullcontext(req))
    monkeypatch.setattr(native, "open_bound_root", lambda path, expected: nullcontext(root_obj))

    @contextmanager
    def pin(
        parent: native.PinnedObject, name: str, *, directory: bool, access: native.Access
    ) -> Iterator[native.PinnedObject]:
        path = parent.path / name
        actual = path.relative_to(root).as_posix()
        binding = root_id if actual == "." else _binding(actual)
        yield native.PinnedObject(path, binding, directory, access, 11)

    def descriptor(obj: native.PinnedObject) -> native.Descriptor:
        return descriptors.get(
            obj.path.relative_to(root).as_posix(), native.Descriptor(ACTOR, ACTOR, 0x8004, 2, ())
        )

    def grant(obj: native.PinnedObject, **kwargs: Any) -> bool:
        writes.append(obj.path.relative_to(root).as_posix())
        return True

    monkeypatch.setattr(native, "pin_relative", pin)
    monkeypatch.setattr(
        native,
        "directory_entries",
        lambda listing, _check: (
            (entry.name, entry.is_dir(), _binding(entry.relative_to(root).as_posix()))
            for entry in listing.path.iterdir()
        ),
    )
    monkeypatch.setattr(native, "read_descriptor", descriptor)
    monkeypatch.setattr(native, "grant_host_access", grant)
    return root, writes, descriptors


def test_unknown_owner_stops_all_writes_during_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, writes, descriptors = _scenario(tmp_path, monkeypatch)
    (root / "ok").touch()
    (root / "nested").mkdir()
    (root / "nested" / "foreign").touch()
    descriptors["nested/foreign"] = native.Descriptor("foreign", "foreign", 0x8004, 2, ())
    result = worker.maintain(tmp_path / "request.json")
    assert (result["status"], result["phase"], result["first_error"]["code"]) == (
        "failed",
        "preflight",
        "workspace_unknown_owner",
    )
    assert result["first_error"]["relative_path"] == "nested/foreign"
    assert result["changed"] == writes == []


def test_postwrite_failure_retains_changed_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, _ = _scenario(tmp_path, monkeypatch)
    (root / "a").touch()
    (root / "b").touch()
    calls = []

    def grant(obj: native.PinnedObject, **kwargs: Any) -> bool:
        calls.append(obj.path.name)
        if len(calls) == 2:
            raise native.NativeWorkspaceError("workspace_grant_verification_failed", changed=True)
        return True

    monkeypatch.setattr(native, "grant_host_access", grant)
    result = worker.maintain(tmp_path / "request.json")
    assert result["status"] == "partial"
    assert result["first_error"]["code"] == "workspace_grant_verification_failed"
    assert [item["relative_path"] for item in result["changed"]] == calls
    assert all(item["binding"]["volume"] == 1 for item in result["changed"])


def test_content_delivery_touches_only_selected_files_and_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, writes, descriptors = _scenario(
        tmp_path, monkeypatch, capability="read", selected=("images/chosen",)
    )
    (root / "images").mkdir()
    (root / "images" / "chosen").touch()
    (root / "images" / "unselected").touch()
    descriptors["images/unselected"] = native.Descriptor("foreign", "foreign", 0x8004, 2, ())
    result = worker.maintain(tmp_path / "request.json")
    assert result["status"] == "verified"
    assert writes == ["images", "images/chosen"]


def test_source_entry_runs_in_isolated_python_and_denies_ordinary_actor(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "-B", worker.__file__, str(tmp_path / "request.json")],
        capture_output=True,
        timeout=10,
        text=True,
        check=False,
    )
    assert proc.returncode == 1 and not proc.stderr
    result = json.loads(proc.stdout)
    assert result["phase"] == "request" and not result["changed"]
    assert result["first_error"]["code"] in {
        "workspace_original_identity_required",
        "workspace_native_unsupported",
    }


@pytest.mark.parametrize("replace_boundary", [False, True])
def test_worker_excludes_exact_bound_branch_or_refuses_before_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_boundary: bool
) -> None:
    binding = _binding("old_directory" if replace_boundary else "protected")
    skip = HostExclusion("protected", binding, True, 2)
    root, changed, _ = _scenario(tmp_path, monkeypatch, excluded=(skip,))
    (root / "private").touch()
    (root / "protected").mkdir()
    (root / "protected" / "previous").touch()
    # An object appearing after the host inspected the branch cannot receive a grant.
    (root / "protected" / "new").touch()
    result = worker.maintain(tmp_path / "request.json")
    if replace_boundary:
        assert result["first_error"]["code"] == "workspace_object_changed" and not changed
    else:
        assert result["status"] == "verified" and changed == ["private"]


def test_selected_file_id_mismatch_rejects_before_any_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, changed, _ = _scenario(
        tmp_path,
        monkeypatch,
        capability="read",
        selected=("a", "b"),
        expected={"a": _binding("a"), "b": _binding("replaced")},
    )
    (root / "a").touch()
    (root / "b").touch()
    result = worker.maintain(tmp_path / "request.json")
    assert not changed and result["first_error"]["code"] == "workspace_object_changed"


def test_large_count_worker_streams_every_change_to_the_host_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent.session_workspaces.count_journal import CountJournal

    root, writes, _ = _scenario(tmp_path, monkeypatch, stream_count=True)
    monkeypatch.setattr(worker, "_await_count_receipt", lambda *_: None)
    for i in range(1200):
        (root / (f"{i:04d}-" + "long-relative-name-" * 6)).touch()
    result = worker.maintain(tmp_path / "request.json")
    stream = capsys.readouterr().out.encode() + json.dumps(result).encode() + b"\n"
    assert len(stream) > 256 * 1024
    ack = tmp_path / "count.ack"
    ack.touch()
    journal = CountJournal(tmp_path / "journal", "test-op", RootBinding(1, "0" * 31 + "1"), ack)
    try:
        for i in range(0, len(stream), 8191):
            journal.receive(stream[i : i + 8191])
        assert journal.finish()["status"] == "verified"
        assert ack.stat().st_size == 1200
        assert journal.changed == len(writes) == 1200
    finally:
        journal.close()
    records = [json.loads(line) for line in (tmp_path / "journal").read_bytes().splitlines()]
    assert [r["relative_path"] for r in records if "intent" in r] == writes
    assert [r["changed"] for r in records if set(r) == {"changed"}] == list(range(1200))


def test_incomplete_count_journal_preserves_pending_object(tmp_path: Path) -> None:
    from agent.session_workspaces.count_journal import CountJournal

    binding = {"volume": 1, "file_id": "1" * 32}
    journal = CountJournal(
        tmp_path / "journal", "op", RootBinding(1, "1" * 32), tmp_path / "count.ack"
    )
    try:
        journal.receive(
            json.dumps({"intent": 0, "relative_path": "a", "binding": binding}).encode() + b"\n"
        )
        with pytest.raises(ValueError, match="incomplete"):
            journal.finish()
        assert journal.pending and not journal.changed
        journal.receive(b'{"changed":1}\n')
        assert journal.invalid
    finally:
        journal.close()
    assert b'"relative_path": "a"' in (tmp_path / "journal").read_bytes()


def test_missing_host_acknowledgement_stops_before_first_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, writes, _ = _scenario(tmp_path, monkeypatch, stream_count=True)
    (root / "first").touch()
    result = worker.maintain(tmp_path / "request.json")
    assert result["status"] == "failed" and result["changed_count"] == 0
    assert result["journal_intents"] == 1 and writes == []
