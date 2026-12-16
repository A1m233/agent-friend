from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from agent.attachments import AttachmentRef, AttachmentStore
from agent.command_runtime.workspace import session_workspace_path
from agent.context.summary_prompt import render_transcript
from agent.session_files import SessionFileError, SessionFileService
from agent.session_files.service import safe_filename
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


def test_attachment_size_limit_still_applies_before_copy(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, assets, service, _ = environment
    upload(sessions, assets, "one", b"%PDF-1.7\noriginal")
    selected = service.files("one")[0]
    monkeypatch.setattr(assets, "max_attachment_bytes", selected.attachment.size_bytes - 1)
    with pytest.raises(SessionFileError, match="session_file_too_large"):
        service.prepare("one", selected.file_ref)
    assert not service.root.exists()


@pytest.mark.parametrize("name", ["CON.extra.pdf", "LPT¹.pdf", "NUL.pdf"])
def test_windows_reserved_names_are_portable(name: str) -> None:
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


@pytest.mark.parametrize("failure", ["write", "sync", "replace"])
def test_disk_full_keeps_original_and_existing_copy(
    environment: Environment, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from contextlib import contextmanager
    from unittest.mock import Mock

    sessions, assets, service, _ = environment
    data = b"%PDF-1.7\noriginal"
    upload(sessions, assets, "one", data)
    entry = service.files("one")[0]
    prepared = service.prepare("one", entry.file_ref)
    copy = Path(prepared["workspace"]) / prepared["relative_path"]
    copy.chmod(stat.S_IREAD | stat.S_IWRITE)
    copy.write_bytes(b"prior content")
    copy.chmod(stat.S_IREAD)
    prior = copy.stat()
    publish = service._publish
    fdopen = os.fdopen

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "fixture disk full")

    @contextmanager
    def partial(fd: int, mode: str) -> Iterator[Mock]:
        with fdopen(fd, mode) as stream:
            writer = Mock(wraps=stream)
            if mode == "wb":
                stream.write(b"partial")
                writer.write.side_effect = full
            yield writer

    def failed_publication(
        source: Path, destination: Path, ref: AttachmentRef, parent_fd: int | None
    ) -> None:
        with monkeypatch.context() as patch:
            if failure == "write":
                patch.setattr(os, "fdopen", partial)
            else:
                patch.setattr(os, "fsync" if failure == "sync" else "replace", full)
            publish(source, destination, ref, parent_fd)

    monkeypatch.setattr(service, "_publish", failed_publication)
    with pytest.raises(SessionFileError, match="session_file_io_error") as error:
        service.prepare("one", entry.file_ref)
    assert (
        isinstance(error.value.__cause__, OSError) and error.value.__cause__.errno == errno.ENOSPC
    )
    assert assets.verify(entry.attachment.asset_id).read_bytes() == data
    assert os.path.samestat(prior, copy.stat())
    assert not copy.stat().st_mode & 0o222 and copy.read_bytes() == b"prior content"
    assert list(copy.parent.iterdir()) == [copy]


@pytest.mark.parametrize("complete", [False, True])
def test_substituted_staging_file_is_neither_accepted_nor_cleaned_as_ours(
    environment: Environment, monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    sessions, assets, service, _ = environment
    data = b"%PDF-1.7\noriginal"
    upload(sessions, assets, "one", data)
    item = service.files("one")[0]
    root = service.workspace_manager.ensure(service.workspace_manager.plan("one")).path
    parent = root / "inputs" / item.file_ref
    replace = os.replace
    swapped: list[Path] = []

    def swap(source: str | Path, target: str | Path, **kwargs: int) -> None:
        if not Path(source).name.startswith(".preparing-"):
            replace(source, target, **kwargs)
            return
        temporary = parent / Path(source).name
        temporary.rename(parent / "moved-aside")
        temporary.write_bytes(b"third-party")
        if complete:
            replace(source, target, **kwargs)
            swapped.append(parent / Path(target).name)
        else:
            swapped.append(temporary)
            raise OSError(errno.EIO, "fixture failure")

    monkeypatch.setattr(os, "replace", swap)
    expected = "session_workspace_changed" if complete else "session_file_io_error"
    with pytest.raises(SessionFileError, match=expected):
        service.prepare("one", item.file_ref)
    assert len(swapped) == 1 and swapped[0].read_bytes() == b"third-party"
    assert assets.verify(item.attachment.asset_id).read_bytes() == data


def test_copy_destination_hardlink_cannot_modify_external_asset(
    environment: Environment, tmp_path: Path
) -> None:
    sessions, assets, service, _ = environment
    upload(sessions, assets, "one", b"%PDF-1.7\noriginal")
    entry = service.files("one")[0]
    prepared = service.prepare("one", entry.file_ref)
    copy = Path(prepared["workspace"]) / prepared["relative_path"]
    copy.chmod(stat.S_IREAD | stat.S_IWRITE)
    copy.unlink()
    outside = tmp_path / "external"
    outside.write_bytes(b"unrelated")
    os.link(outside, copy)
    with pytest.raises(SessionFileError, match="session_workspace_unsafe_path"):
        service.prepare("one", entry.file_ref)
    assert outside.read_bytes() == b"unrelated" and outside.samefile(copy)


def test_linked_original_is_not_delivered_or_copied(
    environment: Environment, tmp_path: Path
) -> None:
    sessions, assets, service, _ = environment
    upload(sessions, assets, "one", b"%PDF-1.7\noriginal")
    entry = service.files("one")[0]
    source = assets.verify(entry.attachment.asset_id)
    os.link(source, tmp_path / "other-name")
    with pytest.raises(SessionFileError, match="session_workspace_unsafe_path"):
        service.read_bytes("one", entry.file_ref, max_bytes=1024)
    with pytest.raises(SessionFileError, match="session_workspace_unsafe_path"):
        service.prepare("one", entry.file_ref)
    assert not service.root.exists()


def test_new_copy_does_not_enumerate_unrelated_history(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, assets, service, _ = environment
    upload(sessions, assets, "one", b"%PDF-1.7\nsmall")
    ref = service.files("one")[0].file_ref
    first = service.prepare("one", ref)

    root = Path(first["workspace"])
    scan = os.scandir

    def guarded(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if isinstance(path, (str, os.PathLike)) and Path(path).is_relative_to(root):
            pytest.fail("copy preparation must not enumerate the workspace")
        return scan(path)

    monkeypatch.setattr(os, "scandir", guarded)
    upload(sessions, assets, "one", b"%PDF-1.7\nother")
    second = service.prepare("one", service.files("one")[1].file_ref)
    assert (root / second["relative_path"]).read_bytes() == b"%PDF-1.7\nother"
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


@pytest.mark.parametrize("same_reference", [True, False])
def test_two_services_recheck_copy_after_concurrent_publication(
    environment: Environment, monkeypatch: pytest.MonkeyPatch, same_reference: bool
) -> None:
    from contextlib import contextmanager
    from unittest.mock import Mock

    from agent.session_workspaces.manager import WorkspaceScope

    sessions, assets, first, _ = environment
    second = SessionFileService(sessions, assets, first.root)
    for name in ("a", "b"):
        upload(sessions, assets, "one", f"%PDF-1.7\n{name}".encode())
    refs = first.files("one")
    scope = first.workspace_manager.ensure(first.workspace_manager.plan("one"))
    publish = first.workspace_manager.materialization
    writer = Mock(wraps=first._publish)
    monkeypatch.setattr(first, "_publish", writer)
    other = refs[0 if same_reference else 1]

    @contextmanager
    def second_copy_wins(target: WorkspaceScope) -> Iterator[None]:
        # Another publisher finishes between the cache miss and publication lock.
        second.prepare("one", other.file_ref)
        with publish(target):
            yield

    monkeypatch.setattr(first.workspace_manager, "materialization", second_copy_wins)
    first.prepare("one", refs[0].file_ref)
    assert writer.call_count == (0 if same_reference else 1)
    for item in (refs[0], other):
        copy = scope.path / "inputs" / item.file_ref / safe_filename(item.attachment)
        assert copy.read_bytes() == assets.verify(item.attachment.asset_id).read_bytes()
        assert list(copy.parent.iterdir()) == [copy]


def test_target_access_denied_is_local_and_does_not_recommend_workspace_maintenance(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.attachments import AttachmentError
    from agent.session_files.inputs import SessionFileInputs

    sessions, assets, service, registry = environment
    data = b"%PDF-1.7\nfresh"
    event = upload(sessions, assets, "one", data)
    fresh_ref = service.files("one")[0].file_ref
    destination = session_workspace_path(service.root, "one") / "inputs" / fresh_ref
    publish = service._publish

    def denied(*args: object) -> None:
        raise PermissionError(errno.EACCES, "private path")

    monkeypatch.setattr(service, "_publish", denied)
    result = registry.invoke(
        "session_files", {"action": "prepare", "file_ref": fresh_ref, SESSION_ARG: "one"}
    )
    assert result.is_error and result.meta["error_kind"] == "session_workspace_access_denied"
    with pytest.raises(AttachmentError) as error:
        SessionFileInputs(service, "one").prepare(event.uuid)
    assert json.loads(result.text) == {"error": error.value.code, "message": str(error.value)}
    assert "设置 → 系统权限" not in str(error.value) and "private path" not in result.text
    assert not list(destination.iterdir())
    assert service.read_bytes("one", fresh_ref, max_bytes=100)[0] == data
    monkeypatch.setattr(service, "_publish", publish)
    prepared = service.prepare("one", fresh_ref)
    assert (Path(prepared["workspace"]) / prepared["relative_path"]).read_bytes() == data


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("changed", "session_workspace_changed"),
        ("access_denied", "session_workspace_access_denied"),
        ("io_error", "session_workspace_io_error"),
        ("unsafe_path", "session_workspace_unsafe_path"),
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
    from agent.session_workspaces.types import AccessFailure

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
    else:
        cause = WorkspaceUnavailable(AccessFailure(reason, "private"))  # type: ignore[arg-type]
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


def test_attachment_does_not_publish_to_a_replaced_workspace(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.session_workspaces.manager import WorkspacePlan, WorkspaceScope

    sessions, assets, service, _ = environment
    manager = service.workspace_manager
    scope = manager.ensure(manager.plan("one"))
    upload(sessions, assets, "one", b"%PDF-1.7\nfresh")
    ref = service.files("one")[0].file_ref
    ensure = manager.ensure

    def swapped(plan: WorkspacePlan) -> WorkspaceScope:
        scope.path.rename(scope.path.with_name("original-root"))
        scope.path.mkdir()
        return ensure(plan)

    monkeypatch.setattr(manager, "ensure", swapped)
    with pytest.raises(SessionFileError, match="workspace_root_changed"):
        service.prepare("one", ref)
    assert scope.path.with_name("original-root").is_dir()
    assert not list(scope.path.iterdir())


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


def test_replacement_restores_oversized_modified_copy(environment: Environment) -> None:
    sessions, assets, service, _ = environment
    expected = b"%PDF-1.7\noriginal"
    upload(sessions, assets, "one", expected)
    ref = service.files("one")[0].file_ref
    prepared = service.prepare("one", ref)
    copy = Path(prepared["workspace"]) / prepared["relative_path"]
    copy.chmod(stat.S_IREAD | stat.S_IWRITE)
    copy.write_bytes(expected * 3)
    assert service.prepare("one", ref) == prepared
    assert copy.read_bytes() == expected and not copy.stat().st_mode & 0o222


def test_unreadable_unrelated_directory_does_not_hide_existing_assets(
    environment: Environment, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    fresh = service.prepare("one", service.files("one")[1].file_ref)
    assert (Path(fresh["workspace"]) / fresh["relative_path"]).read_bytes() == b"%PDF-1.7\nnew"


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
