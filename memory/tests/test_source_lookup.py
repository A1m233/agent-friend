"""Edit-time provenance lookup, including interrupted upgrades and independent writers."""

import json
import sqlite3
from pathlib import Path

import pytest
from memory.store import SqliteMemoryStore, source_lookup


def fact(conn: sqlite3.Connection, item: str, ref: str) -> None:
    conn.execute(
        "INSERT INTO semantic(id,statement,provenance,persona_id,created_at,updated_at) "
        "VALUES (?,'fact',?,'p','2026-01-01','2026-01-01')",
        (item, json.dumps([ref])),
    )


def held(store: SqliteMemoryStore) -> set[str]:
    return {r[0] for r in store._conn.execute("SELECT item_id FROM memory_source_hold")}


def edit(store: SqliteMemoryStore, operation: str = "edit") -> None:
    store.sources.prepare(
        "s",
        operation,
        "rewrite",
        event_uuids={"middle"},
        source_order=["first", "middle", "last"],
        creation_identity="original",
    )


def test_exact_members_replace_legacy_ranges_and_transactional_aliases(tmp_path: Path) -> None:
    path = tmp_path / "memory.db"
    first = SqliteMemoryStore(path)
    second = SqliteMemoryStore(path)
    conn = second._conn
    with conn:
        conn.execute("""INSERT INTO episodic(id,summary,source_ref,persona_id,occurred_at,created_at)
            VALUES ('e','summary','s#first..last','p','2026-01-01','2026-01-01')""")
        conn.execute("INSERT INTO memory_episode_source VALUES ('e','s#first')")
        fact(conn, "alias", "e")
        fact(conn, "range", "s#first..last")
        fact(conn, "modern", "s#middle")
        conn.execute(
            "INSERT INTO memory_fact_generation VALUES ('semantic','modern','new-generation')"
        )
    edit(first)
    assert held(first) == {"range"}
    first.sources.resolve("s", "edit", "rewrite", commit=False)
    with conn:
        conn.execute("DELETE FROM memory_episode_source WHERE episode_id='e'")
        conn.execute("UPDATE semantic SET provenance='[]' WHERE id='range'")
    edit(first)
    assert held(first) == {"alias", "e"}
    first.sources.resolve("s", "edit", "rewrite", commit=False)
    conn.execute("UPDATE semantic SET provenance='[]' WHERE id='alias'")
    conn.rollback()
    with conn:
        conn.execute("UPDATE episodic SET source_ref='s#first' WHERE id='e'")
        conn.execute("INSERT INTO memory_episode_source VALUES ('e','other#middle')")
        conn.execute("UPDATE memory_episode_source SET source_ref='s#middle' WHERE episode_id='e'")
    edit(first)
    assert held(first) == {"alias", "e"}
    first.close()
    second.close()


def test_old_rows_resume_after_interruption_and_recheck_concurrent_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "memory.db"
    old = SqliteMemoryStore(path)
    conn = old._conn
    with conn:
        conn.execute("DROP TRIGGER memory_rewrite_semantic_insert")
        for i in range(6):
            fact(conn, f"old-{i}", "s#middle")
    old.close()
    store = SqliteMemoryStore(path)
    other = SqliteMemoryStore(path)
    assert store._conn.execute("SELECT count(*) FROM memory_rewrite_lookup").fetchone()[0] == 0
    assert tuple(store._conn.execute("SELECT * FROM memory_rewrite_backfill").fetchone()) == (
        "semantic",
        None,
    )
    monkeypatch.setattr(source_lookup, "_BATCH_ROWS", 2)
    read_batch = source_lookup._batch

    def interrupted(conn: sqlite3.Connection, layer: str, through: str | None) -> list[str]:
        ids = read_batch(conn, layer, through)
        if through is not None:
            raise RuntimeError("test interrupted build")
        with other._conn:
            other._conn.execute("UPDATE semantic SET provenance='[]' WHERE id='old-0'")
            fact(other._conn, "before-old-key", "s#middle")
            other._conn.execute("DELETE FROM semantic WHERE id='old-1'")
        return ids

    # A caller inspecting the partially covered index still sees all original rows.
    targets, _ = store.sources.rewrite_targets("s", "inspect", {"s#middle"}, (), "original")
    assert {item for _, item in targets} == {f"old-{i}" for i in range(6)}
    monkeypatch.setattr(source_lookup, "_batch", interrupted)
    with pytest.raises(RuntimeError, match="interrupted build"):
        edit(store)
    assert not held(store)
    assert tuple(store._conn.execute("SELECT * FROM memory_rewrite_backfill").fetchone()) == (
        "semantic",
        "old-1",
    )
    store.close()
    other.close()
    resumed = SqliteMemoryStore(path)
    visited = []

    def trace(conn: sqlite3.Connection, layer: str, through: str | None) -> list[str]:
        ids = read_batch(conn, layer, through)
        visited.extend(ids)
        return ids

    monkeypatch.setattr(source_lookup, "_batch", trace)
    edit(resumed)
    assert visited == ["old-2", "old-3", "old-4", "old-5"]
    assert held(resumed) == {"before-old-key", "old-2", "old-3", "old-4", "old-5"}
    resumed.close()
    healthy = SqliteMemoryStore(path)
    visited.clear()
    healthy.sources.resolve("s", "edit", "rewrite", commit=False)
    edit(healthy)
    assert not visited
    healthy.close()


def test_malformed_evidence_keeps_rewrite_uncommitted() -> None:
    store = SqliteMemoryStore(":memory:")
    with store._conn:
        fact(store._conn, "hit", "s#middle")
        fact(store._conn, "bad", "other#1")
        store._conn.execute("UPDATE semantic SET provenance='{' WHERE id='bad'")
    with pytest.raises(json.JSONDecodeError):
        edit(store)
    assert not held(store)
    assert not store.sources.pending()
    with store._conn:
        store._conn.execute("UPDATE semantic SET provenance='[]' WHERE id='bad'")
    edit(store)
    assert held(store) == {"hit"}
    store.close()


def test_edit_vm_work_is_bounded_as_unrelated_provenance_grows() -> None:
    def measure(size: int) -> int:
        store = SqliteMemoryStore(":memory:")
        conn = store._conn
        with conn:
            fact(conn, "hit", "s#middle")
            for index in range(size):
                fact(conn, f"other-{index}", f"s#first-{index}..last-{index}")
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1
            return 0

        order = [uid for index in range(size) for uid in (f"first-{index}", f"last-{index}")]
        order.extend(["first", "middle", "last"])
        conn.set_progress_handler(progress, 1)
        try:
            store.sources.prepare(
                "s", "edit", "rewrite", event_uuids={"middle"}, source_order=order
            )
        finally:
            conn.set_progress_handler(None, 0)
        assert held(store) == {"hit"}
        store.close()
        return steps

    small = measure(100)
    assert measure(5000) <= 2 * small


@pytest.mark.parametrize(
    "order,cut",
    [
        ([], "first"),
        ([], "last"),
        (["first", "middle", "last"] + [str(i) for i in range(180)], "middle"),
        (["first"] + [str(i) for i in range(180)] + ["middle", "last"], "middle"),
    ],
)
def test_range_edges_and_interior_survive_both_lookup_paths(order: list[str], cut: str) -> None:
    store = SqliteMemoryStore(":memory:")
    with store._conn:
        fact(store._conn, "range", "s#first..last")
        fact(store._conn, "other", "other#first..last")
    store.sources.prepare("s", "edit", "rewrite", event_uuids={cut}, source_order=order)
    assert held(store) == {"range"}
    store.close()


def test_rewrite_completion_rechecks_late_maintenance_lineage_once() -> None:
    store = SqliteMemoryStore(":memory:")
    conn = store._conn
    with conn:
        fact(conn, "forgotten", "s#middle")
        fact(conn, "replacement", "old#approval")
    edit(store)
    store.sources.resolve("s", "edit", "rewrite", commit=True)
    # A different operation discovers lineage after the old source was revoked.
    with conn:
        conn.execute("INSERT INTO memory_maintenance_origin VALUES ('replacement','forgotten')")
    store.sources.prepare("other", "next", "rewrite", event_uuids={"unused"})
    counts = store.sources.resolve("other", "next", "rewrite", commit=True)
    assert counts["semantic"] == 1
    assert store.semantic_by_ids(["replacement"])["replacement"].deleted_at is not None
    assert conn.execute("SELECT count(*) FROM memory_maintenance_recheck").fetchone()[0] == 0
    store.close()


def test_completed_edit_cost_tracks_new_holds_and_lineage() -> None:
    def measure(size: int) -> int:
        store = SqliteMemoryStore(":memory:")
        conn = store._conn
        with conn:
            conn.executemany(
                "INSERT INTO memory_maintenance_origin VALUES (?,?)",
                ((f"other-{i}", f"origin-{i}") for i in range(size)),
            )
            fact(conn, "original", "s#middle")
            fact(conn, "affected", "other#approval")
            conn.execute("INSERT INTO memory_maintenance_origin VALUES ('affected','original')")
        store.sources.prepare("other", "baseline", "rewrite", event_uuids={"ignored"})
        store.sources.resolve("other", "baseline", "rewrite", commit=True)
        edit(store)
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(progress, 1)
        try:
            counts = store.sources.resolve("s", "edit", "rewrite", commit=True)
        finally:
            conn.set_progress_handler(None, 0)
        assert counts["semantic"] == 2
        store.close()
        return steps

    assert measure(5000) <= 2 * measure(100)
