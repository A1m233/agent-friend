from __future__ import annotations

import asyncio
import hashlib
import json
import stat
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from agent.attachments import AttachmentStore
from agent.command_runtime.workspace import check_workspace_budget, session_workspace_path
from agent.context.summary_prompt import render_transcript
from agent.session_files import SessionFileError, SessionFileService
from agent.session_files.service import safe_filename
from agent.session_workspaces.usage import ScanBudget, scan_usage
from agent.sessions import Event, JsonlSessionStore, Session, SessionManager
from agent.tools import ToolRegistry, make_default_registry
from agent.tools.builtin.session_files import SessionFilesTool

Environment = tuple[JsonlSessionStore, AttachmentStore, SessionFileService, ToolRegistry]

SESSION_ARG = "__agent_friend_current_session_id"


async def chunks(data: bytes) -> AsyncIterator[bytes]:
    yield data


def upload(
    store: JsonlSessionStore, assets: AttachmentStore, sid: str, data: bytes, name: str = "same.pdf"
) -> Event:
    _, ref = asyncio.run(assets.import_stream(chunks(data), display_name=name))
    event = Event(
        uuid=str(uuid4()),
        type="user_message",
        ts=datetime.now(UTC),
        payload={"content": "read upload", "attachments": [ref.to_dict()]},
    )
    store.append_event(sid, event)
    return event


@pytest.fixture
def environment(
    tmp_path: Path,
) -> tuple[JsonlSessionStore, AttachmentStore, SessionFileService, ToolRegistry]:
    sessions = JsonlSessionStore(tmp_path / "sessions")
    for sid in ("one", "two"):
        sessions.create(Session.new(title="test", persona="default", model="fake", session_id=sid))
    assets = AttachmentStore(tmp_path / "assets")
    service = SessionFileService(sessions, assets, tmp_path / "workspaces")
    return sessions, assets, service, ToolRegistry([SessionFilesTool(service)])


def test_cross_turn_restart_compaction_same_name_and_identity(
    environment: Environment, tmp_path: Path
) -> None:
    sessions, assets, service, registry = environment
    first = upload(sessions, assets, "one", b"%PDF-1.7\noriginal")
    upload(sessions, assets, "one", b"%PDF-1.7\ndifferent")
    sessions.append_event(
        "one",
        Event(
            uuid=str(uuid4()),
            type="compaction",
            ts=datetime.now(UTC),
            payload={"summary": "same.pdf", "covered_through_uuid": first.uuid},
        ),
    )
    # Recreate both stores: no process-local inventory or model history survives.
    restarted = SessionFileService(
        JsonlSessionStore(tmp_path / "sessions"), AttachmentStore(tmp_path / "assets"), service.root
    )
    registry = ToolRegistry([SessionFilesTool(restarted)])
    page = json.loads(
        registry.invoke("session_files", {"action": "list", "limit": 1, SESSION_ARG: "one"}).text
    )
    assert page["next_offset"] == 1
    assert not service.root.exists()
    entry = page["files"][0]
    assert entry["source_message_ref"] == first.uuid
    assert entry["sha256"] == hashlib.sha256(b"%PDF-1.7\noriginal").hexdigest()
    result = registry.invoke(
        "session_files", {"action": "prepare", "file_ref": entry["file_ref"], SESSION_ARG: "one"}
    )
    assert not result.is_error
    prepared = json.loads(result.text)
    path = Path(prepared["workspace"]) / prepared["relative_path"]
    assert path.read_bytes() == b"%PDF-1.7\noriginal"
    assert "original" not in result.text
    second = restarted.prepare("one", restarted.files("one")[1].file_ref)
    assert second["relative_path"] != prepared["relative_path"]
    assert not path.samefile(assets.verify(entry["asset_id"]))
    path.chmod(stat.S_IREAD | stat.S_IWRITE)
    path.write_bytes(b"changed copy")
    assert assets.verify(entry["asset_id"]).read_bytes() == b"%PDF-1.7\noriginal"
    restarted.prepare("one", entry["file_ref"])
    assert path.read_bytes() == b"%PDF-1.7\noriginal"
    transcript = render_transcript(sessions.load("one").messages)
    assert first.uuid in transcript and entry["asset_id"] in transcript


def test_foreign_reference_and_inactive_upload_are_rejected(environment: Environment) -> None:
    sessions, assets, service, registry = environment
    event = upload(sessions, assets, "one", b"%PDF-1.7\nsecret")
    file_ref = service.files("one")[0].file_ref
    denied = registry.invoke(
        "session_files", {"action": "prepare", "file_ref": file_ref, SESSION_ARG: "two"}
    )
    assert denied.is_error and "session_file_not_found" in denied.text
    assert not service.root.exists()
    sessions.append_event(
        "one",
        Event(
            uuid=str(uuid4()),
            type="turn_rewrite",
            ts=datetime.now(UTC),
            payload={"inactive_event_uuids": [event.uuid]},
        ),
    )
    assert service.files("one") == []
    assert registry.invoke(
        "session_files", {"action": "prepare", "file_ref": file_ref, SESSION_ARG: "one"}
    ).is_error


@pytest.mark.parametrize("missing", [True, False])
def test_original_failure_never_uses_cached_or_same_name_file(
    environment: Environment, missing: bool, tmp_path: Path
) -> None:
    sessions, assets, service, registry = environment
    upload(sessions, assets, "one", b"%PDF-1.7\noriginal")
    entry = service.files("one")[0]
    prepared = service.prepare("one", entry.file_ref)
    (tmp_path / "same.pdf").write_bytes(b"local unrelated")
    original = assets.verify(entry.attachment.asset_id)
    if missing:
        original.unlink()
    else:
        original.write_bytes(b"%PDF-1.7\nreplaced")  # same byte count
    result = registry.invoke(
        "session_files", {"action": "prepare", "file_ref": entry.file_ref, SESSION_ARG: "one"}
    )
    assert result.is_error and "attachment_integrity_failed" in result.text
    assert (
        Path(prepared["workspace"]) / prepared["relative_path"]
    ).read_bytes() == b"%PDF-1.7\noriginal"


def test_schema_rejects_paths_and_ownership_overrides(environment: Environment) -> None:
    _, _, _, registry = environment
    for args in (
        {"action": "prepare", "file_ref": "../../other"},
        {"action": "list", "session_id": "two"},
        {"action": "prepare", "file_ref": "file-" + "a" * 64, "offset": 1},
        {"action": "list", "limit": 0},
    ):
        result = registry.invoke("session_files", {**args, SESSION_ARG: "one"})
        assert result.is_error and "invalid_arguments" in result.text
    wire = registry.to_openai_tools()[0]["function"]
    assert SESSION_ARG not in json.dumps(wire)
    assert "上下文压缩" in wire["description"]
    assert registry.invoke("session_files", {"action": "list"}).is_error


def test_filename_escape_and_symlink(environment: Environment, tmp_path: Path) -> None:
    sessions, assets, service, _ = environment
    event = upload(sessions, assets, "one", b"%PDF-1.7\ninput")
    # Persist a legacy unsafe display name: paths still derive only from safe host identifiers.
    sessions.append_event(
        "one",
        Event(
            uuid=str(uuid4()),
            type="user_message",
            ts=datetime.now(UTC),
            payload={
                "content": "unsafe name",
                "attachments": [
                    {**event.payload["attachments"][0], "display_name": "../../CON.pdf"}
                ],
            },
        ),
    )
    prepared = service.prepare("one", service.files("one")[1].file_ref)
    path = Path(prepared["workspace"]) / prepared["relative_path"]
    assert path.is_relative_to(session_workspace_path(service.root, "one"))
    assert "../" not in prepared["relative_path"]
    target = tmp_path / "outside"
    target.mkdir()
    foreign = session_workspace_path(service.root, "two")
    try:
        foreign.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    upload(sessions, assets, "two", b"%PDF-1.7\ninput")
    with pytest.raises(ValueError, match="unsafe_path"):
        service.prepare("two", service.files("two")[0].file_ref)
    assert list(target.iterdir()) == []


def test_capacity_preflight_counts_increment_and_does_not_delete(tmp_path: Path) -> None:
    original = tmp_path / "old.txt"
    original.write_bytes(b"12345")
    check_workspace_budget(tmp_path, added_bytes=5, added_files=1, max_bytes=10, max_files=2)
    with pytest.raises(ValueError, match="quota"):
        check_workspace_budget(tmp_path, added_bytes=6, added_files=1, max_bytes=10)
    with pytest.raises(ValueError, match="quota"):
        check_workspace_budget(tmp_path, added_bytes=5, added_files=1, max_file_bytes=4)
    assert original.read_bytes() == b"12345"


@pytest.mark.parametrize("name", ["CON.extra.pdf", "LPT¹.pdf", "NUL.pdf"])
def test_windows_reserved_names_are_portable(name: str) -> None:
    from agent.attachments import AttachmentRef

    ref = AttachmentRef("a" * 64, name, "document", "application/pdf", 1, "a" * 64)
    assert safe_filename(ref).startswith("_")
    assert safe_filename(ref).endswith(".pdf")


def test_factory_exposes_session_file_tool(environment: Environment) -> None:
    sessions, assets, _, _ = environment
    registry = make_default_registry(
        session_store=sessions, attachment_store=assets, stderr_warn=False
    )
    assert "session_files" in registry
    assert "session_files" not in make_default_registry(attachment_store=assets, stderr_warn=False)


def test_delete_cleans_readonly_inputs_but_preserves_other_session_and_asset(
    environment: Environment,
) -> None:
    sessions, assets, service, _ = environment
    for sid in ("one", "two"):
        upload(sessions, assets, sid, b"%PDF-1.7\nshared")
        service.prepare(sid, service.files(sid)[0].file_ref)
    asset = service.files("one")[0].attachment
    manager = SessionManager(store=sessions, command_workspaces_root=service.root)
    manager.delete("one")
    assert not session_workspace_path(service.root, "one").exists()
    assert session_workspace_path(service.root, "two").exists()
    assert assets.verify(asset.asset_id).read_bytes() == b"%PDF-1.7\nshared"


def test_cached_verified_copy_is_readable_even_when_new_writes_exceed_quota(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, assets, service, _ = environment
    upload(sessions, assets, "one", b"%PDF-1.7\nsmall")
    ref = service.files("one")[0].file_ref
    first = service.prepare("one", ref)

    from functools import partial

    monkeypatch.setattr(
        "agent.session_workspaces.manager.scan_usage", partial(scan_usage, max_files=1)
    )
    upload(sessions, assets, "one", b"%PDF-1.7\nother")
    with pytest.raises(SessionFileError, match="session_workspace_quota_exceeded"):
        service.prepare("one", service.files("one")[1].file_ref)
    assert service.prepare("one", ref) == first


def test_removed_registered_root_is_not_recreated_for_an_attachment(
    environment: Environment,
) -> None:
    sessions, assets, service, _ = environment
    upload(sessions, assets, "one", b"%PDF-1.7\noriginal")
    manager = service.workspace_manager
    scope = manager.ensure(manager.plan("one"))
    scope.path.rename(scope.path.with_name("original-root"))
    with pytest.raises(SessionFileError, match="workspace_root_missing"):
        service.prepare("one", service.files("one")[0].file_ref)
    assert not scope.path.exists()


def test_two_services_recheck_shared_quota_at_publication(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from functools import partial

    from agent.session_workspaces.manager import WorkspaceScope

    sessions, assets, first, _ = environment
    second = SessionFileService(sessions, assets, first.root)
    for name in ("a", "b"):
        upload(sessions, assets, "one", f"%PDF-1.7\n{name}".encode())
    refs = first.files("one")
    scope = first.workspace_manager.ensure(first.workspace_manager.plan("one"))
    monkeypatch.setattr(
        "agent.session_workspaces.manager.scan_usage", partial(scan_usage, max_files=1)
    )
    publish = first.workspace_manager.materialization

    @contextmanager
    def second_copy_wins(
        target: WorkspaceScope,
        *,
        added_bytes: int,
        added_files: int,
        replacing: Path,
        budget: ScanBudget,
    ) -> Iterator[None]:
        # Interleave the independent writer after the first writer's successful
        # preflight and before it acquires the publication lock.
        second.prepare("one", refs[1].file_ref)
        with publish(
            target,
            added_bytes=added_bytes,
            added_files=added_files,
            replacing=replacing,
            budget=budget,
        ):
            yield

    monkeypatch.setattr(first.workspace_manager, "materialization", second_copy_wins)
    with pytest.raises(SessionFileError, match="session_workspace_quota_exceeded"):
        first.prepare("one", refs[0].file_ref)
    assert scan_usage(scope.path).files == 1
    assert (scope.path / "inputs" / refs[1].file_ref).is_dir()
    assert not (scope.path / "inputs" / refs[0].file_ref).exists()
    assert all(assets.verify(item.attachment.asset_id).is_file() for item in refs)


@pytest.mark.parametrize("phase", ["preflight", "publication"])
@pytest.mark.parametrize("available", [True, False])
def test_attachment_denial_survives_restart_without_rechecking_or_hiding_originals(
    environment: Environment, monkeypatch: pytest.MonkeyPatch, phase: str, available: bool
) -> None:
    from unittest.mock import Mock, patch

    from agent.attachments import AttachmentError
    from agent.session_files.inputs import SessionFileInputs
    from agent.session_workspaces.recovery import WorkspaceRecoveryService
    from agent.session_workspaces.types import AccessFailure, Usage

    sessions, assets, initial, _ = environment
    manager = initial.workspace_manager
    recovery = WorkspaceRecoveryService(manager, None)
    monkeypatch.setattr(recovery, "_tracks_owned_jobs", True)
    if available:
        monkeypatch.setattr(recovery, "runtime", Mock(available=True, windows_sandbox_ready=True))
    service = SessionFileService(sessions, assets, initial.root, workspace_recovery=recovery)
    registry = ToolRegistry([SessionFilesTool(service)])
    upload(sessions, assets, "one", b"%PDF-1.7\ncached")
    cached_ref = service.files("one")[0].file_ref
    cached = service.prepare("one", cached_ref)
    data = b"%PDF-1.7\nfresh"
    event = upload(sessions, assets, "one", data)
    fresh_ref = service.files("one")[1].file_ref
    destination = Path(cached["workspace"]) / "inputs" / fresh_ref
    denied = Usage("unknown", 1, 1, AccessFailure("access_denied", "private"))
    scans = [denied] if phase == "preflight" else [Usage("compliant", 2, 2), denied]
    try:
        with patch("agent.session_workspaces.manager.scan_usage", side_effect=scans * 2) as inspect:
            result = registry.invoke(
                "session_files", {"action": "prepare", "file_ref": fresh_ref, SESSION_ARG: "one"}
            )
            assert result.is_error
            with pytest.raises(AttachmentError) as error:
                SessionFileInputs(service, "one").prepare(event.uuid)
            assert json.loads(result.text) == {
                "error": error.value.code,
                "message": str(error.value),
            }
            expected = "session_workspace_access_denied" + ("_recoverable" if available else "")
            assert error.value.code == result.meta["error_kind"] == expected
            assert ("设置 → 系统权限" in str(error.value)) is available
            assert not destination.exists()
            assert service.prepare("one", cached_ref) == cached
            assert service.read_bytes("one", fresh_ref, max_bytes=100)[0] == data
            assert inspect.call_count == len(scans) * 2
            budgets = [call.kwargs["budget"] for call in inspect.call_args_list]
            assert budgets[0] is not None and budgets[0] is not budgets[-1]
            if phase == "publication":
                assert budgets[0] is budgets[1] and budgets[2] is budgets[3]
        assert not recovery.maintenance_failures({"two": "chat"})
    finally:
        recovery.close()
    reopened = WorkspaceRecoveryService(manager, None)
    try:
        failures = reopened.maintenance_failures({"one": "chat", "two": "chat"})
        assert len(failures) == 1
        assert failures[0]["session_id"] == "one" and failures[0]["source"] == "attachment"
        assert "tool_call_id" not in failures[0]
        assert failures[0]["operation"] is None
    finally:
        reopened.close()
    prepared = initial.prepare("one", fresh_ref)
    assert (Path(prepared["workspace"]) / prepared["relative_path"]).read_bytes() == data


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("changed", "session_workspace_changed"),
        ("scan_limit", "session_workspace_scan_limit"),
        ("io_error", "session_workspace_io_error"),
        ("unsafe_path", "session_workspace_unsafe_path"),
        ("quota_exceeded", "session_workspace_quota_exceeded"),
        ("workspace_in_use", "workspace_in_use"),
        ("workspace_busy", "workspace_busy"),
        ("workspace_cleanup_recorded", "workspace_cleanup_recorded"),
        ("workspace_state_unavailable", "workspace_state_unavailable"),
        ("workspace_private_error", "session_file_io_error"),
    ],
)
def test_file_preparation_preserves_workspace_cause_across_entry_points(
    environment: Environment, reason: str, expected: str
) -> None:
    from unittest.mock import patch

    from agent.attachments import AttachmentError
    from agent.session_files.inputs import SessionFileInputs
    from agent.session_workspaces.coordination import WorkspaceConflict
    from agent.session_workspaces.manager import WorkspaceUnavailable
    from agent.session_workspaces.types import AccessFailure, Usage

    sessions, assets, service, registry = environment
    upload(sessions, assets, "one", b"%PDF-1.7\ncached")
    cache_ref = service.files("one")[0].file_ref
    cached = service.prepare("one", cache_ref)
    data = b"%PDF-1.7\nfresh"
    event = upload(sessions, assets, "one", data)
    ref = service.files("one")[1].file_ref
    cause: Exception
    if reason.startswith("workspace_"):
        cause = WorkspaceConflict(reason)
    elif reason == "quota_exceeded":
        cause = WorkspaceUnavailable(Usage("exceeded", 2001, 1, limit_exceeded=True))
    else:
        cause = WorkspaceUnavailable(
            Usage("unknown", 1, 1, AccessFailure(reason, "private"))  # type: ignore[arg-type]
        )
    with patch.object(service.workspace_manager, "preflight", side_effect=cause) as check:
        result = registry.invoke(
            "session_files", {"action": "prepare", "file_ref": ref, SESSION_ARG: "one"}
        )
        assert result.is_error and result.meta["error_kind"] == expected
        with pytest.raises(AttachmentError) as failed:
            SessionFileInputs(service, "one").prepare(event.uuid)
        assert failed.value.code == expected
        assert json.loads(result.text) == {"error": expected, "message": str(failed.value)}
        assert "private" not in result.text and str(service.root) not in result.text
        assert not (Path(cached["workspace"]) / "inputs" / ref).exists()
        assert service.prepare("one", cache_ref) == cached
        assert service.read_bytes("one", ref, max_bytes=1024)[0] == data
        assert check.call_count == 2
    prepared = service.prepare("one", ref)
    assert (Path(prepared["workspace"]) / prepared["relative_path"]).read_bytes() == data


def test_attachment_does_not_bind_an_old_failure_to_a_replaced_workspace(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.session_workspaces.recovery import WorkspaceRecoveryService
    from agent.session_workspaces.types import AccessFailure, Usage

    sessions, assets, initial, _ = environment
    manager = initial.workspace_manager
    scope = manager.ensure(manager.plan("one"))
    recovery = WorkspaceRecoveryService(manager, None)
    monkeypatch.setattr(recovery, "_tracks_owned_jobs", True)
    service = SessionFileService(sessions, assets, initial.root, workspace_recovery=recovery)
    upload(sessions, assets, "one", b"%PDF-1.7\nfresh")
    ref = service.files("one")[0].file_ref
    observe = recovery.note_workspace_failure

    def replaced(session_id: str, **kwargs: object) -> bool:
        scope.path.rename(scope.path.with_name("original-root"))
        scope.path.mkdir()
        assert kwargs["binding"] == scope.binding
        return observe(session_id, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(recovery, "note_workspace_failure", replaced)
    monkeypatch.setattr(
        "agent.session_workspaces.manager.scan_usage",
        lambda *args, **kwargs: Usage("unknown", 0, 0, AccessFailure("access_denied", "private")),
    )
    try:
        with pytest.raises(SessionFileError):
            service.prepare("one", ref)
        assert not recovery.maintenance_failures({"one": "chat"})
        assert scope.path.with_name("original-root").is_dir()
        assert not list(scope.path.iterdir())
    finally:
        recovery.close()


def test_cache_and_original_survive_unknown_writer_and_other_session_can_publish(
    environment: Environment,
) -> None:
    sessions, assets, service, _ = environment
    original = b"%PDF-1.7\nfirst"
    upload(sessions, assets, "one", original)
    cached_ref = service.files("one")[0].file_ref
    cached = service.prepare("one", cached_ref)
    upload(sessions, assets, "one", b"%PDF-1.7\nsecond")
    fresh_ref = service.files("one")[1].file_ref
    manager = service.workspace_manager
    with manager.bound_scope("one") as scope:
        manager.use(scope, "fixture", "host", ["."])
        manager.finish_use(scope, "fixture", "unverified")
    assert service.prepare("one", cached_ref) == cached
    assert service.read_bytes("one", cached_ref, max_bytes=1024)[0] == original
    with pytest.raises(SessionFileError, match="workspace_in_use"):
        service.prepare("one", fresh_ref)
    assert not (scope.path / "inputs" / fresh_ref).exists()
    upload(sessions, assets, "two", b"%PDF-1.7\nunrelated")
    assert (
        service.prepare("two", service.files("two")[0].file_ref)["integrity"] == "sha256_verified"
    )


def test_replacement_which_brings_an_oversized_copy_back_within_quota(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from functools import partial

    sessions, assets, service, _ = environment
    expected = b"%PDF-1.7\noriginal"
    upload(sessions, assets, "one", expected)
    ref = service.files("one")[0].file_ref
    prepared = service.prepare("one", ref)
    copy = Path(prepared["workspace"]) / prepared["relative_path"]
    copy.chmod(stat.S_IREAD | stat.S_IWRITE)
    copy.write_bytes(expected * 3)
    monkeypatch.setattr(
        "agent.session_workspaces.manager.scan_usage", partial(scan_usage, max_bytes=len(expected))
    )
    assert service.prepare("one", ref) == prepared
    assert copy.read_bytes() == expected and not copy.stat().st_mode & 0o222


def test_unreadable_unrelated_directory_does_not_hide_existing_assets(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    sessions, assets, service, _ = environment
    original = b"%PDF-1.7\npublic"
    upload(sessions, assets, "one", original)
    ref = service.files("one")[0].file_ref
    cached = service.prepare("one", ref)
    blocked = Path(cached["workspace"]) / "private-deps"
    blocked.mkdir()
    upload(sessions, assets, "one", b"%PDF-1.7\nnew")
    scandir = os.scandir

    def restricted(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if path == blocked:
            raise PermissionError(13, "access denied")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", restricted)
    assert service.prepare("one", ref) == cached
    assert service.read_bytes("one", ref, max_bytes=100)[0] == original
    with pytest.raises(SessionFileError, match="session_workspace_access_denied"):
        service.prepare("one", service.files("one")[1].file_ref)


def test_unavailable_private_state_keeps_verified_reads_but_refuses_new_capabilities(
    environment: Environment, tmp_path: Path
) -> None:
    from agent.session_workspaces.coordination import WorkspaceConflict
    from agent.session_workspaces.manager import WorkspaceManager

    sessions, assets, healthy, _ = environment
    original = b"%PDF-1.7\nexisting"
    upload(sessions, assets, "one", original)
    ref = healthy.files("one")[0].file_ref
    cached = healthy.prepare("one", ref)
    upload(sessions, assets, "one", b"%PDF-1.7\nnext")
    unhealthy_state = tmp_path / "not-a-directory"
    unhealthy_state.write_text("retain", encoding="utf-8")
    unavailable = WorkspaceManager(healthy.root, unhealthy_state)
    assert not unavailable.state_available
    service = SessionFileService(sessions, assets, healthy.root, workspace_manager=unavailable)
    mgr = SessionManager(sessions, workspace_manager=unavailable)
    assert mgr.exists("one") and service.files("one")
    assert service.read_bytes("one", ref, max_bytes=100)[0] == original
    assert service.prepare("one", ref) == cached
    with pytest.raises(SessionFileError, match="workspace_state_unavailable") as exc:
        service.prepare("one", service.files("one")[1].file_ref)
    assert isinstance(exc.value.__cause__, WorkspaceConflict)
    assert exc.value.__cause__.code == "workspace_state_unavailable"
    with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
        mgr.delete("one")
    assert mgr.exists("one") and mgr.workspace_cleanup_status("one")["status"] == "unavailable"
    missing = unavailable.plan("two")
    with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
        unavailable.ensure(missing)
    assert not missing.path.exists() and unhealthy_state.read_text(encoding="utf-8") == "retain"


def test_large_pdf_above_old_25_mib_limit_is_materialized_without_model_payload(
    environment: Environment,
) -> None:
    sessions, assets, service, registry = environment
    data = b"%PDF-1.7\n" + b" " * (26 * 1024 * 1024)
    upload(sessions, assets, "one", data)
    ref = service.files("one")[0].file_ref
    result = registry.invoke(
        "session_files", {"action": "prepare", "file_ref": ref, SESSION_ARG: "one"}
    )
    assert not result.is_error and len(result.text) < 2500
    payload = json.loads(result.text)
    path = Path(payload["workspace"]) / payload["relative_path"]
    assert path.stat().st_size == len(data)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == hashlib.sha256(data).hexdigest()
