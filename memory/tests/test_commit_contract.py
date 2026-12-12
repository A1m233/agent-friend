from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from memory.extraction import AsyncExtractionWorker, ExtractionContextBuilder, Extractor, Reconciler
from memory.extraction.deferred import decode, encode, observation_id

from llm_providers import ModelRequest, ModelResponse
from memory import (
    ConversationFragment,
    Memory,
    SqliteMemoryStore,
    Utterance,
    existing_memory_sources,
)


class Model:
    def __init__(self, *outputs: str) -> None:
        self.outputs = list(outputs)
        self.requests: list[ModelRequest] = []

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(self.outputs.pop(0))


def proposal(*updates: dict[str, Any], episode: str | None = None) -> str:
    return json.dumps(
        {
            "core_updates": list(updates),
            "semantic_changes": [],
            "episodic_entries": [episode] if episode else [],
        }
    )


def update(value: str = "12345", *, op: str = "add") -> dict[str, Any]:
    item: dict[str, Any] = {"field": "user.bilibili_uid", "op": op, "reason": "用户本人身份"}
    if op != "remove":
        item["value"] = value
    if op != "add":
        item["target_ref"] = "C001"
    return item


def material(index: int = 0) -> ConversationFragment:
    return ConversationFragment(
        "s",
        [
            Utterance(
                "user",
                f"本人的账号确认 {index}",
                datetime(2026, 11, 1, tzinfo=UTC) + timedelta(seconds=index),
                f"s#{index}",
            )
        ],
        "p",
    )


def test_contract_error_is_repaired_once_with_exact_feedback() -> None:
    invalid = update()
    invalid.pop("reason")
    model = Model(proposal(invalid), proposal(update()))
    out = Extractor(model).extract(material(), [])  # type: ignore[arg-type]
    assert out.validation_error is None and out.core_updates[0].value == "12345"
    assert len(model.requests) == 2
    assert len(model.requests[0].messages) == 2
    assert "core_updates[0].reason" in model.requests[1].messages[-1]["content"]
    assert model.requests[1].control.allow_retries is False
    assert model.requests[1].control.trace_context is not None
    assert model.requests[1].control.trace_context.call_kind == "contract_repair"


def test_invalid_item_is_preserved_but_does_not_block_next_material(tmp_path: Path) -> None:
    store = SqliteMemoryStore(tmp_path / "memory.db")
    model = Model("not json", "not json", proposal(episode="有效材料"))
    worker = AsyncExtractionWorker(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    receipt = worker.submit(material(0))
    worker.flush()
    assert store.extraction_status(receipt.observation_id).status == "blocked"
    next_receipt = worker.submit(material(1))
    worker.flush()
    worker.close()
    assert store.extraction_status(next_receipt.observation_id).status == "committed"
    assert len(model.requests) == 3
    store.close()
    reopened = SqliteMemoryStore(tmp_path / "memory.db")
    assert (
        reopened.extraction_status(receipt.observation_id).error_code == "invalid_extraction_output"
    )
    assert reopened.extraction_status(next_receipt.observation_id).status == "committed"
    reopened.close()


def test_core_barrier_is_idempotent_and_does_not_commit_full_observation() -> None:
    store = SqliteMemoryStore(":memory:")
    model = Model(proposal(update()), proposal(episode="用户确认账号"))
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    source = material()
    core = replace(source, extraction_scope="core")
    assert observation_id(source) != observation_id(core)
    assert decode(encode(core)) == core
    assert memory.ensure_core_profile(source, ("user.bilibili_uid",))["status"] == "ready"
    assert memory.ensure_core_profile(source, ("user.bilibili_uid",))["status"] == "ready"
    assert len(model.requests) == 1
    assert memory.observation_status(observation_id(source)).status == "unknown"
    assert memory.observation_status(observation_id(core)).status == "committed"
    full = memory.observe(source)
    memory.flush()
    assert memory.observation_status(full.observation_id).status == "committed"
    assert len(model.requests) == 2
    memory.close()
    store.close()


def test_core_barrier_honours_correction_and_withdrawal_before_action() -> None:
    store = SqliteMemoryStore(":memory:")
    model = Model(
        proposal(update()), proposal(update("67890", op="replace")), proposal(update(op="remove"))
    )
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    assert memory.ensure_core_profile(material(0), ("user.bilibili_uid",))["status"] == "ready"
    assert memory.ensure_core_profile(material(1), ("user.bilibili_uid",))["status"] == "ready"
    assert store.core_profile(owner_user_id="local", persona_id="p").entries[0].value == "67890"
    assert memory.ensure_core_profile(material(2), ("user.bilibili_uid",))["status"] == "missing"
    assert store.core_profile(owner_user_id="local", persona_id="p").is_empty()
    memory.close()
    store.close()


def test_failed_correction_cannot_use_old_identity_or_repeat_same_model_attempt() -> None:
    store = SqliteMemoryStore(":memory:")
    model = Model(proposal(update()), "broken", "broken")
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    assert memory.ensure_core_profile(material(0), ("user.bilibili_uid",))["status"] == "ready"
    assert memory.ensure_core_profile(material(1), ("user.bilibili_uid",))["status"] == "blocked"
    assert memory.ensure_core_profile(material(1), ("user.bilibili_uid",))["status"] == "blocked"
    assert len(model.requests) == 3
    assert store.core_profile(owner_user_id="local", persona_id="p").entries[0].value == "12345"
    memory.close()
    store.close()


def test_core_scope_cannot_write_other_memory_layers() -> None:
    store = SqliteMemoryStore(":memory:")
    model = Model(proposal(update(), episode="不该提前写入"), proposal(update()))
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    assert memory.ensure_core_profile(material(), ("user.bilibili_uid",))["status"] == "ready"
    assert "invalid_core_scope" in model.requests[1].messages[-1]["content"]
    assert (
        ExtractionContextBuilder(store)
        .build(replace(material(), extraction_scope="core"))
        .semantic_facts
        == ()
    )
    memory.close()
    store.close()


def test_cancel_and_zero_budget_do_not_commit_or_enqueue_stale_identity() -> None:
    store = SqliteMemoryStore(":memory:")
    model = Model(proposal(update()))
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]

    class Cancelled(Exception):
        pass

    def cancelled() -> None:
        raise Cancelled()

    with pytest.raises(Cancelled):
        memory.ensure_core_profile(material(), ("user.bilibili_uid",), cancel_check=cancelled)
    assert not store.pending_extractions()
    receipt = memory.ensure_core_profile(material(), ("user.bilibili_uid",), timeout_seconds=0)
    assert receipt["status"] == "unknown" and not model.requests
    assert store.core_profile(owner_user_id="local", persona_id="p").is_empty()
    memory.close()
    store.close()


def test_deleted_source_cannot_be_recreated_by_same_core_receipt() -> None:
    store = SqliteMemoryStore(":memory:")
    model = Model(proposal(update()))
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    assert memory.ensure_core_profile(material(), ("user.bilibili_uid",))["status"] == "ready"
    memory.invalidate_sources(session_id="s", event_uuids={"0"}, reason="source_deleted")
    assert memory.ensure_core_profile(material(), ("user.bilibili_uid",))["status"] == "missing"
    assert len(model.requests) == 1
    memory.close()
    store.close()


@pytest.mark.parametrize("kind", ["delete", "rewrite"])
def test_second_instance_prevents_inflight_result_and_stale_reenqueue(
    tmp_path: Path, kind: str
) -> None:
    starting, release = Event(), Event()

    class WaitingModel(Model):
        def generate(self, request: ModelRequest) -> ModelResponse:
            starting.set()
            assert release.wait(timeout=15)
            return super().generate(request)

    db = tmp_path / "memory.db"
    first = SqliteMemoryStore(db)
    model = WaitingModel(proposal(episode="stale"))
    memory = Memory(first, Extractor(model), Reconciler(first))  # type: ignore[arg-type]
    changes = existing_memory_sources(db)
    assert changes is not None
    original = replace(material(10), session_creation_identity="first")
    receipt = memory.observe(original)
    try:
        assert starting.wait(timeout=10)
        # Even the instance performing a blocked model call can change another session.
        memory.prepare_session_delete("unrelated", "op", "first")
        memory.abort_session_delete("unrelated", "op")
        if kind == "rewrite":
            changes.prepare_source_rewrite("s", "op", {"10"})
            changes.finish_source_rewrite("s", "op")
        else:
            changes.prepare_session_delete("s", "op", "first")
            changes.finish_session_delete("s", "op")
    finally:
        release.set()
        memory.flush()
    assert first.extraction_status(receipt.observation_id).status == "unknown"
    assert memory.observe(original).status == "unknown"
    memory.flush()
    assert len(model.requests) == 1
    assert not first.list_episodic(owner_user_id="local", persona_id="p")
    assert first.extraction_cooldown() == 0
    changes.close()
    memory.close()


def test_restart_restores_or_finishes_partial_source_change(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    store = SqliteMemoryStore(db)
    model = Model(proposal(episode="kept on deletion"))
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    memory.observe(material(0))
    memory.flush()
    pending = replace(material(1), defer_extraction=True)
    receipt = memory.observe(pending)
    memory.prepare_session_delete("s", "delete", "old")
    assert memory.all_pending_source_operations() == [("s", "delete", "delete")]
    assert not store.pending_extractions()
    assert store.list_episodic(owner_user_id="local", persona_id="p")
    memory.close()

    store = SqliteMemoryStore(db)
    memory = Memory(store, Extractor(Model()), Reconciler(store))  # type: ignore[arg-type]
    assert memory.pending_source_operations("s") == [("delete", "delete")]
    memory.abort_session_delete("s", "delete")
    assert store.pending_extractions()[0][0] == receipt.observation_id
    memory.prepare_session_delete("s", "delete", "old")
    memory.finish_session_delete("s", "delete")
    memory.finish_session_delete("s", "delete")
    assert not store.pending_extractions()
    assert store.list_episodic(owner_user_id="local", persona_id="p")
    for old_identity in (None, "old"):
        assert (
            memory.observe(replace(pending, session_creation_identity=old_identity)).status
            == "unknown"
        )
    assert memory.observe(replace(pending, session_creation_identity="new")).status == "pending"
    reused_input = replace(material(0), session_creation_identity="new", defer_extraction=True)
    assert memory.observe(reused_input).status == "pending"

    memory.prepare_source_rewrite("s", "rewrite", {"0"})
    assert not store.list_episodic(owner_user_id="local", persona_id="p")
    assert not store.search_episodic("kept", owner_user_id="local", persona_id="p", limit=5)
    memory.abort_source_rewrite("s", "rewrite")
    assert store.search_episodic("kept", owner_user_id="local", persona_id="p", limit=5)
    memory.prepare_source_rewrite("s", "rewrite", {"0"})
    memory.finish_source_rewrite("s", "rewrite")
    assert not store.list_episodic(owner_user_id="local", persona_id="p")
    memory.close()


def test_recreated_session_edits_its_own_generation_only(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    store = SqliteMemoryStore(db)
    model = Model(proposal(episode="first generation"), proposal(episode="second generation"))
    memory = Memory(store, Extractor(model), Reconciler(store))  # type: ignore[arg-type]
    first = replace(material(), session_creation_identity="first")
    second = replace(first, session_creation_identity="second")
    old_receipt = memory.observe(first)
    memory.flush()
    memory.prepare_session_delete("s", "delete", "first")
    memory.finish_session_delete("s", "delete")
    new_receipt = memory.observe(second)
    memory.flush()
    assert new_receipt.observation_id != old_receipt.observation_id
    assert store.extraction_status(new_receipt.observation_id).status == "committed"
    memory.prepare_source_rewrite("s", "rewrite", {"0"}, creation_identity="second")
    memory.finish_source_rewrite("s", "rewrite")
    assert [r.summary for r in store.list_episodic(owner_user_id="local", persona_id="p")] == [
        "first generation"
    ]
    memory.close()


def test_disabled_memory_opens_only_existing_private_store(tmp_path: Path) -> None:
    missing = tmp_path / "absent" / "memory.db"
    assert existing_memory_sources(missing) is None
    assert not missing.parent.exists()
    wrong = tmp_path / "other.db"
    with sqlite3.connect(wrong) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.close()
    with pytest.raises(sqlite3.DatabaseError):
        existing_memory_sources(wrong)
    with sqlite3.connect(wrong) as conn:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [("unrelated",)]
    conn.close()

    path = tmp_path / "memory.db"
    store = SqliteMemoryStore(path)
    ops = existing_memory_sources(path)
    assert ops is not None
    ops.prepare_source_rewrite("s", "edit", {"10"})
    ops.close()
    assert store.sources.pending() == [("s", "rewrite", "edit")]
    ops = existing_memory_sources(path)
    assert ops is not None
    ops.finish_source_rewrite("s", "edit")
    assert len(store.sources.matching("s", ["s#10"], None)) == 1
    ops.close()
    store.close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE schema_meta SET value='999' WHERE key='schema_version'")
    with pytest.raises(sqlite3.DatabaseError):
        existing_memory_sources(path)
    assert conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone() == (
        "999",
    )
    conn.close()
