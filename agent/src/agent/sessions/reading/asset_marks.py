"""Enumerate all journals during attachment collection, independent of chat visibility."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ..business_index import asset_refs
from ..errors import SessionCorruptError, SessionHistoryChanged
from ..events import Event
from ..store_types import SessionReadState, SourceVersion
from .maintenance import maintenance_events

if TYPE_CHECKING:
    from ..store import JsonlSessionStore


def collect(
    store: JsonlSessionStore, candidates: set[str] | None, check: Callable[[], None]
) -> set[str]:
    def paths() -> set[Path]:
        with os.scandir(store.base_dir) as children:
            return {Path(child.path) for child in children if Path(child.name).match("*.jsonl")}

    sources = paths()
    versions: dict[Path, tuple[SourceVersion, tuple[int, ...] | None]] = {}
    marked: set[str] = set()
    for path in sources:
        check()
        if path.is_symlink() or path.is_junction() or not path.is_file():
            raise SessionCorruptError("unexpected journal path during attachment mark")
        version = store._source_version(path)
        with path.open("rb") as handle:
            proof = asset_refs.file_proof(handle)
            head = Event.from_jsonl(handle.readline().decode("utf8"))
        if head.type != "session_meta" or store._existing_path(head.uuid) != path:
            raise SessionCorruptError("unidentified journal during attachment mark")
        sid = head.uuid
        found = asset_refs.read_if_current(
            store._business_index.path(sid), sid, version, proof, candidates, check
        )
        if found is None:
            state = SessionReadState()
            found = {
                asset
                for event in maintenance_events(
                    store, sid, state, purpose="attachment_reachability", cancel_check=check
                )
                for asset in asset_refs.entries(event)
            }
            if state.diagnostics.parse_error_count:
                raise SessionCorruptError("incomplete session history during attachment mark")
            if state.source_version != version:
                raise SessionHistoryChanged()
            if proof is not None:
                with path.open("rb") as handle:
                    if asset_refs.file_proof(handle) != proof:
                        raise SessionHistoryChanged()
                asset_refs.remember(store._business_index, sid, version, proof, found, check)
            if candidates is not None:
                found &= candidates
        marked.update(found)
        versions[path] = (version, proof)
    if paths() != sources:
        raise SessionHistoryChanged()
    for path, (version, proof) in versions.items():
        check()
        if store._source_version(path) != version:
            raise SessionHistoryChanged()
        if proof is not None:
            with path.open("rb") as handle:
                if asset_refs.file_proof(handle) != proof:
                    raise SessionHistoryChanged()
    return marked
