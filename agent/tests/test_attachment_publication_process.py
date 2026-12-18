"""Cross-process collection and interrupted attachment publication."""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable
from multiprocessing.synchronize import Event
from pathlib import Path
from threading import Event as Stop
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from agent.attachments import AttachmentStore
from agent.session_requests.store import SessionRequestStore
from agent.sessions import JsonlSessionStore

if TYPE_CHECKING:
    from agent_bridge.assembly import BridgeRuntime


def _old_asset(store: AttachmentStore, content: bytes) -> str:
    draft, ref = store.import_image_bytes(b"\x89PNG\r\n\x1a\n" + content, display_name="file.png")
    store.release_draft(draft)
    os.utime(store.metadata_dir / f"{ref.asset_id}.json", (1, 1))
    return ref.asset_id


def _publisher(root: Path, asset: str, entered: Event, release: Event, stage: str) -> None:
    store = AttachmentStore(root / "attachments")
    with store.publishing([asset]):
        entered.set()
        assert release.wait(30)
        if stage == "crash":
            os._exit(41)
        SessionRequestStore(root / "requests.db").admit(
            "r", "s", "m", {"options": {"attachments": [{"asset_id": asset}]}}
        )
        if stage == "commit_then_crash":
            os._exit(42)


def _runtime(root: Path, store: AttachmentStore, requests: SessionRequestStore) -> BridgeRuntime:
    return cast(
        "BridgeRuntime",
        SimpleNamespace(
            attachment_store=store,
            persistent_store=JsonlSessionStore(root / "sessions"),
            session_delivery=None,
            scheduled_task_store=None,
            session_request_service=SimpleNamespace(store=requests),
        ),
    )


@pytest.mark.parametrize("stage", ["crash", "commit_then_crash", "handoff"])
def test_publication_crosses_collector_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from agent_bridge.attachment_reconciliation import reconcile_attachments

    store = AttachmentStore(tmp_path / "attachments")
    asset = _old_asset(store, b"held")
    other = _old_asset(store, b"orphan")
    requests = SessionRequestStore(tmp_path / "requests.db")
    runtime = _runtime(tmp_path, store, requests)
    ctx = multiprocessing.get_context("spawn")
    entered, release = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_publisher, args=(tmp_path, asset, entered, release, stage))
    try:
        if stage == "handoff":
            read = requests.referenced_assets

            def after_read(candidates: set[str] | None, *, check: Callable[[], None]) -> set[str]:
                before = read(candidates, check=check)
                # The publisher starts and completes between mark and sweep.
                # A final check of live handles alone would miss this transfer.
                child.start()
                assert entered.wait(30)
                release.set()
                child.join(30)
                assert child.exitcode == 0
                return before

            with monkeypatch.context() as patch:
                patch.setattr(requests, "referenced_assets", after_read)
                assert reconcile_attachments(runtime, Stop()) is None
            assert child.exitcode == 0
            assert store.verify(asset).is_file() and store.verify(other).is_file()
        else:
            child.start()
            assert entered.wait(30)
            assert reconcile_attachments(runtime, Stop()) == {
                "removed_assets": 1,
                "expired_drafts": 0,
            }
            assert store.verify(asset).is_file()
            release.set()
            child.join(30)
            assert child.exitcode == (41 if stage == "crash" else 42)
        result = reconcile_attachments(runtime, Stop())
        assert result is not None and result["removed_assets"] == int(stage != "commit_then_crash")
        if stage != "crash":
            assert store.verify(asset).is_file()
            requests.settle("r", "completed")
            settled = reconcile_attachments(runtime, Stop())
            assert settled is not None and settled["removed_assets"] == 1
        assert not list(store.root.glob(".publication/*.hold"))
        assert not list(store.metadata_dir.glob("*.json"))
    finally:
        release.set()
        if child.is_alive():
            child.terminate()
            child.join(10)
        child.close()


@pytest.mark.parametrize("fault", ["refused", "damaged"])
def test_unreadable_draft_blocks_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from agent_bridge.attachment_reconciliation import reconcile_attachments

    store = AttachmentStore(tmp_path / "attachments")
    draft, ref = store.import_image_bytes(b"\x89PNG\r\n\x1a\nheld", display_name="file.png")
    lease = store.drafts_dir / f"{draft}.json"
    if fault == "damaged":
        lease.write_bytes(b"{")
    else:
        read = Path.read_text

        def refusing(path: Path, *, encoding: str) -> str:
            if path == lease:
                raise PermissionError("draft is busy")
            return read(path, encoding=encoding)

        monkeypatch.setattr(Path, "read_text", refusing)
    os.utime(lease, (1, 1))
    os.utime(store.metadata_dir / f"{ref.asset_id}.json", (1, 1))
    runtime = _runtime(tmp_path, store, SessionRequestStore(tmp_path / "requests.db"))
    assert reconcile_attachments(runtime, Stop()) is None
    assert lease.exists() and store.verify(ref.asset_id).is_file()


def test_no_candidates_do_not_open_ownership_ledgers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.attachment_reconciliation import reconcile_attachments

    store = AttachmentStore(tmp_path / "attachments")
    requests = SessionRequestStore(tmp_path / "requests.db")
    runtime = _runtime(tmp_path, store, requests)
    monkeypatch.setattr(
        requests, "referenced_assets", lambda *_a, **_kw: pytest.fail("read ledger")
    )
    assert reconcile_attachments(runtime, Stop()) == {"removed_assets": 0, "expired_drafts": 0}
