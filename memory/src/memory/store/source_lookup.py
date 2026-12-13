"""Transactionally maintained candidates for edit-time source withdrawal."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import Any

LAYERS = ("episodic", "semantic", "core_profile_entry")
_BATCH_ROWS = 128
_BATCH_BYTES = 256 * 1024
_RANGE_TAIL = 128

# A member of a modern episode only matches its exact event. Historical range
# strings and Semantic/Core provenance can also match an interior event.
_SCHEMA = {
    "memory_rewrite_lookup": """CREATE TABLE memory_rewrite_lookup (
        layer TEXT NOT NULL, item_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
        range_session TEXT GENERATED ALWAYS AS (CASE
            WHEN kind IN ('legacy','provenance') AND instr(ref,'#')>0
              AND instr(substr(ref,instr(ref,'#')+1),'..')>0
            THEN substr(ref,1,instr(ref,'#')-1) END) VIRTUAL,
        range_first TEXT GENERATED ALWAYS AS (CASE WHEN range_session IS NOT NULL THEN
            substr(ref,instr(ref,'#')+1,instr(substr(ref,instr(ref,'#')+1),'..')-1) END) VIRTUAL,
        range_last TEXT GENERATED ALWAYS AS (CASE WHEN range_session IS NOT NULL THEN
            substr(ref,instr(ref,'#')+instr(substr(ref,instr(ref,'#')+1),'..')+2) END) VIRTUAL,
        PRIMARY KEY(layer,item_id,kind,ref)) WITHOUT ROWID""",
    "memory_rewrite_by_ref": """CREATE INDEX memory_rewrite_by_ref
        ON memory_rewrite_lookup(layer,ref,item_id)""",
    "memory_rewrite_by_start": """CREATE INDEX memory_rewrite_by_start
        ON memory_rewrite_lookup(layer,range_session,range_first) WHERE range_session IS NOT NULL""",
    "memory_rewrite_by_end": """CREATE INDEX memory_rewrite_by_end
        ON memory_rewrite_lookup(layer,range_session,range_last) WHERE range_session IS NOT NULL""",
    "memory_rewrite_unparsed": """CREATE INDEX memory_rewrite_unparsed
        ON memory_rewrite_lookup(layer,item_id) WHERE kind='unparsed'""",
    "memory_maintenance_recheck": """CREATE TABLE memory_maintenance_recheck (
        semantic_id TEXT PRIMARY KEY)""",
    "memory_maintenance_track_origin": """CREATE TRIGGER memory_maintenance_track_origin
        AFTER INSERT ON memory_maintenance_origin BEGIN
        INSERT OR IGNORE INTO memory_maintenance_recheck VALUES (NEW.semantic_id); END""",
    "memory_maintenance_move_origin": """CREATE TRIGGER memory_maintenance_move_origin
        AFTER UPDATE OF origin_id,semantic_id ON memory_maintenance_origin BEGIN
        INSERT OR IGNORE INTO memory_maintenance_recheck VALUES (OLD.semantic_id), (NEW.semantic_id); END""",
    "memory_maintenance_remove_origin": """CREATE TRIGGER memory_maintenance_remove_origin
        AFTER DELETE ON memory_maintenance_origin BEGIN
        INSERT OR IGNORE INTO memory_maintenance_recheck VALUES (OLD.semantic_id); END""",
    "memory_rewrite_backfill": """CREATE TABLE memory_rewrite_backfill (
        layer TEXT PRIMARY KEY, through_id TEXT)""",
}


def _material(layer: str, condition: str) -> str:
    """The same SELECT serves same-transaction writes and pre-upgrade records."""
    if layer == "episodic":
        return f"""SELECT 'episodic',t.id,'legacy',t.source_ref FROM episodic t
            WHERE {condition} AND NOT EXISTS (
                SELECT 1 FROM memory_episode_source m WHERE m.episode_id=t.id)
            UNION ALL
            SELECT 'episodic',t.id,'member',m.source_ref FROM episodic t
            JOIN memory_episode_source m ON m.episode_id=t.id WHERE {condition}"""
    array = (
        "CASE WHEN json_valid(t.provenance) THEN "
        "CASE WHEN json_type(t.provenance)='array' THEN t.provenance END END"
    )
    return f"""SELECT '{layer}',t.id,'provenance',j.value FROM {layer} t
        CROSS JOIN json_each({array}) j WHERE {condition} AND j.type='text'
        UNION ALL SELECT '{layer}',t.id,'unparsed','' FROM {layer} t
        WHERE {condition} AND ({array}) IS NULL"""


_INSERT = "INSERT OR IGNORE INTO memory_rewrite_lookup(layer,item_id,kind,ref) "


def _add_triggers() -> None:
    for layer in LAYERS:
        column = "source_ref" if layer == "episodic" else "provenance"
        delete = f"DELETE FROM memory_rewrite_lookup WHERE layer='{layer}' AND item_id="
        refresh = delete + "NEW.id; " + _INSERT + _material(layer, "t.id=NEW.id") + ";"
        # Clear a previous item even for INSERT OR REPLACE with recursive triggers off.
        for operation, event, body in [
            ("insert", "INSERT", refresh),
            ("update", f"UPDATE OF id,{column}", delete + "OLD.id; " + refresh),
            ("delete", "DELETE", delete + "OLD.id;"),
        ]:
            name = f"memory_rewrite_{layer}_{operation}"
            _SCHEMA[name] = f"CREATE TRIGGER {name} AFTER {event} ON {layer} BEGIN {body} END"
    remove_member = """DELETE FROM memory_rewrite_lookup WHERE layer='episodic'
        AND item_id=OLD.episode_id AND kind='member' AND ref=OLD.source_ref;
        INSERT OR IGNORE INTO memory_rewrite_lookup(layer,item_id,kind,ref)
        SELECT 'episodic',id,'legacy',source_ref FROM episodic WHERE id=OLD.episode_id
        AND NOT EXISTS (SELECT 1 FROM memory_episode_source WHERE episode_id=OLD.episode_id);"""
    add_member = """DELETE FROM memory_rewrite_lookup WHERE layer='episodic'
        AND item_id=NEW.episode_id AND kind='legacy';
        INSERT OR IGNORE INTO memory_rewrite_lookup(layer,item_id,kind,ref)
        VALUES ('episodic',NEW.episode_id,'member',NEW.source_ref);"""
    for operation, body in [
        ("insert", add_member),
        ("delete", remove_member),
        ("update", remove_member + add_member),
    ]:
        name = f"memory_rewrite_member_{operation}"
        _SCHEMA[name] = (
            f"CREATE TRIGGER {name} AFTER {operation} ON memory_episode_source BEGIN {body} END"
        )


_add_triggers()


def _existing(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(
        conn.execute(
            "SELECT name,type FROM sqlite_master WHERE name IN (SELECT value FROM json_each(?))",
            (json.dumps(list(_SCHEMA)),),
        )
    )


def install(
    conn: sqlite3.Connection, transaction: Callable[[], AbstractContextManager[None]]
) -> None:
    """Install change tracking without reading old facts during application startup."""
    if _existing(conn).keys() == _SCHEMA.keys():
        return
    with transaction():
        present = _existing(conn)
        if present.keys() == _SCHEMA.keys():
            return
        # A missing derivative/trigger invalidates previous progress. Only these
        # private structures are discarded, together in the installing transaction.
        for name in reversed(_SCHEMA):
            if kind := present.get(name):
                conn.execute(f'DROP {kind} IF EXISTS "{name}"')
        conn.execute("DROP INDEX IF EXISTS memory_maintenance_by_origin")
        for ddl in _SCHEMA.values():
            conn.execute(ddl)
        for layer in LAYERS:
            conn.execute(
                f"INSERT INTO memory_rewrite_backfill SELECT ?,NULL "
                f"WHERE EXISTS (SELECT 1 FROM {layer})",
                (layer,),
            )


def _batch(conn: sqlite3.Connection, layer: str, through: str | None) -> list[str]:
    column = "source_ref" if layer == "episodic" else "provenance"
    size_expr = f"length(CAST({column} AS BLOB))"
    if layer == "episodic":
        size_expr += (
            "+COALESCE((SELECT sum(length(CAST(m.source_ref AS BLOB))) "
            "FROM memory_episode_source m WHERE m.episode_id=episodic.id),0)"
        )
    after = "" if through is None else "WHERE id>?"
    args = () if through is None else (through,)
    ids: list[str] = []
    used = 0
    for item, size in conn.execute(
        f"SELECT id,{size_expr} FROM {layer} {after} ORDER BY id LIMIT ?",
        (*args, _BATCH_ROWS),
    ):
        if not isinstance(item, str) or not isinstance(size, int):
            raise sqlite3.DatabaseError("invalid memory source material")
        if ids and used + size > _BATCH_BYTES:
            break
        ids.append(item)
        used += size
    return ids


def complete_backfill(
    conn: sqlite3.Connection,
    lock: AbstractContextManager[Any],
    transaction: Callable[[], AbstractContextManager[None]],
) -> None:
    """The first rewrite pays for legacy records. Progress survives interruption."""
    while True:
        with lock:
            state = conn.execute(
                "SELECT layer,through_id FROM memory_rewrite_backfill LIMIT 1"
            ).fetchone()
            if state is None:
                return
            layer, through = state
            if layer not in LAYERS:
                raise sqlite3.DatabaseError("invalid memory source lookup progress")
            ids = _batch(conn, layer, through)
        with transaction():
            row = conn.execute(
                "SELECT through_id FROM memory_rewrite_backfill WHERE layer=?", (layer,)
            ).fetchone()
            if row is None or row[0] != through:
                continue
            if not ids:
                conn.execute("DELETE FROM memory_rewrite_backfill WHERE layer=?", (layer,))
                continue
            # Reread selected facts under the write lock. Inserts/updates outside
            # this batch already have triggers, including keys behind the checkpoint.
            window = "IN (SELECT value FROM json_each(:ids))"
            params = {"ids": json.dumps(ids), "layer": layer}
            conn.execute(
                f"DELETE FROM memory_rewrite_lookup WHERE layer=:layer AND item_id {window}", params
            )
            conn.execute(_INSERT + _material(layer, f"t.id {window}"), params)
            conn.execute(
                "UPDATE memory_rewrite_backfill SET through_id=? WHERE layer=?", (ids[-1], layer)
            )


# Drive the equality lookup by the withdrawn ids. Reversing this join scans the
# whole layer for misses on some SQLite versions.
_EXACT = """SELECT r.item_id FROM json_each(:wanted) j CROSS JOIN memory_rewrite_lookup r
    WHERE r.layer=:layer AND r.ref=j.value
    UNION SELECT item_id FROM memory_rewrite_lookup WHERE layer=:layer AND kind='unparsed'"""


def candidates(
    conn: sqlite3.Connection,
    session: str,
    refs: set[str],
    order: Sequence[str],
    args: dict[str, object],
) -> str | None:
    """Most edits touch the tail. An old range crossing that cut must end there."""
    if conn.execute("SELECT 1 FROM memory_rewrite_backfill LIMIT 1").fetchone():
        # Callers inspecting targets mid-upgrade still have the authoritative rows.
        return None
    exists = conn.execute(
        "SELECT 1 FROM memory_rewrite_lookup INDEXED BY memory_rewrite_by_start WHERE layer IN ('episodic','semantic','core_profile_entry') "
        "AND range_session=? LIMIT 1",
        (session,),
    ).fetchone()
    if not exists:
        return _EXACT
    cut = {ref.partition("#")[2] for ref in refs}
    tail = order[-_RANGE_TAIL:]
    if order and not cut.issubset(tail):
        # A cut outside the measured tail can cross an older interval with
        # either endpoint outside the slice. Match all old ranges of this session.
        return (
            _EXACT
            + " UNION SELECT item_id FROM memory_rewrite_lookup INDEXED BY memory_rewrite_by_start WHERE layer=:layer AND range_session=:session"
        )
    ending = set(cut)
    for i, uid in enumerate(tail):
        if uid in cut:
            ending.update(tail[i:])
            break
    args["cut"] = json.dumps(sorted(cut))
    args["ending"] = json.dumps(sorted(ending))
    return (
        _EXACT
        + """ UNION SELECT r.item_id FROM json_each(:cut) j CROSS JOIN memory_rewrite_lookup r INDEXED BY memory_rewrite_by_start
            WHERE r.layer=:layer AND r.range_session=:session AND r.range_first=j.value
        UNION SELECT r.item_id FROM json_each(:ending) j CROSS JOIN memory_rewrite_lookup r INDEXED BY memory_rewrite_by_end
            WHERE r.layer=:layer AND r.range_session=:session AND r.range_last=j.value"""
    )


def revoke_maintenance(
    conn: sqlite3.Connection, session: str, operation: str, timestamp: str | None
) -> int:
    """A finished hold or a newly discovered lineage can remove the final supporting fact."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='memory_maintenance_by_origin'"
    ).fetchone():
        # This native index scans old lineage once, on withdrawal rather than startup.
        conn.execute(
            "CREATE INDEX memory_maintenance_by_origin ON memory_maintenance_origin(origin_id,semantic_id)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO memory_maintenance_recheck SELECT DISTINCT semantic_id FROM memory_maintenance_origin"
        )
    cur = conn.execute(
        """UPDATE semantic SET deleted_at=?, updated_at=? WHERE deleted_at IS NULL AND id IN (
            WITH touched(id) AS (
                SELECT semantic_id FROM memory_maintenance_recheck UNION
                SELECT o.semantic_id FROM memory_source_hold h CROSS JOIN memory_maintenance_origin o
                    WHERE h.session_id=? AND h.operation_id=? AND h.layer='semantic'
                      AND o.origin_id=h.item_id
            )
            SELECT o.semantic_id FROM touched CROSS JOIN memory_maintenance_origin o ON o.semantic_id=touched.id
            GROUP BY o.semantic_id HAVING COUNT(*)=SUM(EXISTS (
                SELECT 1 FROM memory_source_hold h JOIN memory_source_operation op USING(session_id,operation_id)
                WHERE h.layer='semantic' AND h.item_id=o.origin_id AND op.state='finished'))
        )""",
        (timestamp, timestamp, session, operation),
    )
    conn.execute("DELETE FROM memory_maintenance_recheck")
    return cur.rowcount
