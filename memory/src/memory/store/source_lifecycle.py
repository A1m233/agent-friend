"""Coordinate source changes and extraction commits on their shared SQLite database."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from typing import Any

from . import source_lookup
from .schema import serialize_ts

LAYERS = ("episodic", "semantic", "core_profile_entry")

_VISIBLE_PROVENANCE = """, CASE WHEN t.source='maintenance' THEN (
    SELECT json_group_array(j.value) FROM json_each(t.provenance) j
    WHERE NOT EXISTS (SELECT 1 FROM memory_maintenance_ref_hold r WHERE r.semantic_id=t.id AND r.ref=j.value)
) ELSE t.provenance END AS visible_provenance"""

DDL = (
    """CREATE TABLE IF NOT EXISTS memory_source_operation (
        session_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        kind TEXT NOT NULL, creation_identity TEXT, state TEXT NOT NULL,
        PRIMARY KEY(session_id, operation_id))""",
    """CREATE TABLE IF NOT EXISTS memory_rewritten_source (
        session_id TEXT NOT NULL, source_ref TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(session_id, source_ref, operation_id),
        FOREIGN KEY(session_id,operation_id) REFERENCES memory_source_operation ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS memory_source_hold (
        layer TEXT NOT NULL, item_id TEXT NOT NULL, session_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(layer, item_id, session_id, operation_id),
        FOREIGN KEY(session_id,operation_id) REFERENCES memory_source_operation ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS extraction_pending_hold (
        observation_id TEXT NOT NULL REFERENCES extraction_pending(observation_id) ON DELETE CASCADE,
        session_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(observation_id, session_id, operation_id),
        FOREIGN KEY(session_id,operation_id) REFERENCES memory_source_operation ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS memory_withdrawn_reference (
        ref TEXT NOT NULL, session_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(ref,session_id,operation_id),
        FOREIGN KEY(session_id,operation_id) REFERENCES memory_source_operation ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS memory_maintenance_origin (
        semantic_id TEXT NOT NULL, origin_id TEXT NOT NULL,
        PRIMARY KEY(semantic_id, origin_id))""",
    """CREATE TABLE IF NOT EXISTS memory_maintenance_ref_hold (
        semantic_id TEXT NOT NULL, ref TEXT NOT NULL, session_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(semantic_id,ref,session_id,operation_id),
        FOREIGN KEY(session_id,operation_id) REFERENCES memory_source_operation ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS memory_fact_generation (
        layer TEXT NOT NULL, item_id TEXT NOT NULL, creation_identity TEXT NOT NULL,
        PRIMARY KEY(layer, item_id))""",
    """CREATE TABLE IF NOT EXISTS memory_episode_source (
        episode_id TEXT NOT NULL REFERENCES episodic(id) ON DELETE CASCADE, source_ref TEXT NOT NULL,
        PRIMARY KEY(episode_id, source_ref))""",
    """CREATE VIEW IF NOT EXISTS unsupported_maintenance_fact AS
       SELECT o.semantic_id FROM memory_maintenance_origin o GROUP BY o.semantic_id
       HAVING COUNT(*)=SUM(EXISTS(SELECT 1 FROM memory_source_hold h
                         WHERE h.layer='semantic' AND h.item_id=o.origin_id))""",
    """CREATE INDEX IF NOT EXISTS idx_extraction_pending_session ON extraction_pending(session_id)""",
    """CREATE INDEX IF NOT EXISTS idx_memory_deleted_generation
        ON memory_source_operation(session_id,creation_identity) WHERE kind='delete'""",
    """CREATE INDEX IF NOT EXISTS idx_memory_pending_operation
        ON memory_source_operation(session_id,operation_id) WHERE state='prepared'""",
    """CREATE INDEX IF NOT EXISTS idx_memory_source_hold_operation
        ON memory_source_hold(session_id,operation_id,layer,item_id)""",
    *(
        f"""CREATE VIEW IF NOT EXISTS available_{table} AS SELECT t.rowid AS rowid, t.*
            {_VISIBLE_PROVENANCE if table == "semantic" else ""}
            FROM {table} t WHERE NOT EXISTS (
                SELECT 1 FROM memory_source_hold h JOIN memory_source_operation op USING(session_id,operation_id)
                WHERE h.layer='{table}' AND h.item_id=t.id AND op.state='prepared')"""
        + (
            " AND (t.deleted_at IS NOT NULL OR t.id NOT IN (SELECT semantic_id FROM unsupported_maintenance_fact))"
            if table == "semantic"
            else ""
        )
        for table in LAYERS
    ),
)


def available_refs(conn: sqlite3.Connection, refs: Iterable[str]) -> list[str]:
    """Historic change records retain all refs; effective evidence omits withdrawn ones."""
    return [
        row[0]
        for row in conn.execute(
            "SELECT j.value FROM json_each(?) j WHERE NOT EXISTS "
            "(SELECT 1 FROM memory_withdrawn_reference r WHERE r.ref=j.value) ORDER BY j.key",
            (json.dumps(list(refs)),),
        )
    ]


class ExtractionSourceUnavailable(ValueError):
    """An extracted proposal cannot apply to its original source anymore."""


class SourceLifecycle:
    def __init__(self, conn: sqlite3.Connection, lock: AbstractContextManager[Any]) -> None:
        self.conn = conn
        self.lock = lock

    def pending(self, session_id: str | None = None) -> list[tuple[str, str, str]]:
        with self.lock:
            query = "SELECT session_id,kind,operation_id FROM memory_source_operation WHERE state='prepared'"
            args = () if session_id is None else (session_id,)
            if args:
                query += " AND session_id=?"
            return [(r[0], r[1], r[2]) for r in self.conn.execute(query, args)]

    def observation_identity(
        self, identity: str, session_id: str, creation_identity: str | None
    ) -> str:
        """Keep pre-upgrade receipts stable; distinguish a recreated session's identical source refs."""
        if not creation_identity:
            return identity
        with self.lock:
            previous = self.conn.execute(
                "SELECT 1 FROM memory_source_operation WHERE session_id=? AND kind='delete' "
                "AND creation_identity != ? LIMIT 1",
                (session_id, creation_identity),
            ).fetchone()
            if previous:
                return hashlib.sha256(f"{identity}:{creation_identity}".encode()).hexdigest()
            return identity

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self.lock:
            if self.conn.in_transaction:
                yield
            else:
                with self.conn:
                    self.conn.execute("BEGIN IMMEDIATE")
                    yield

    def matching(
        self, session_id: str, refs: Sequence[str], creation_identity: str | None
    ) -> list[sqlite3.Row]:
        """Must run inside the enqueue/commit transaction for a write decision."""
        return self.conn.execute(
            """SELECT operation_id,state FROM memory_source_operation op
               WHERE session_id=? AND kind='delete'
                 AND (? IS NULL OR creation_identity IS NULL OR creation_identity=?)
               UNION
               SELECT op.operation_id,op.state FROM json_each(?) j
               JOIN memory_rewritten_source r ON r.session_id=? AND r.source_ref=j.value
               JOIN memory_source_operation op USING(session_id,operation_id)
               WHERE (? IS NULL OR op.creation_identity IS NULL OR op.creation_identity=?)""",
            (
                session_id,
                creation_identity,
                creation_identity,
                json.dumps(refs),
                session_id,
                creation_identity,
                creation_identity,
            ),
        ).fetchall()

    def prepare(
        self,
        session_id: str,
        operation_id: str,
        kind: str,
        *,
        creation_identity: str | None = None,
        event_uuids: Iterable[str] = (),
        source_order: Sequence[str] = (),
    ) -> None:
        if not session_id or not operation_id or kind not in {"rewrite", "delete"}:
            raise ValueError("invalid memory source operation")
        refs = {f"{session_id}#{uid}" for uid in event_uuids}
        if kind == "rewrite":
            source_lookup.complete_backfill(self.conn, self.lock, self.transaction)
        with self.transaction():
            key = (session_id, operation_id)
            existing = self.conn.execute(
                "SELECT kind,creation_identity FROM memory_source_operation "
                "WHERE session_id=? AND operation_id=?",
                key,
            ).fetchone()
            if existing:
                saved = {
                    r[0]
                    for r in self.conn.execute(
                        "SELECT source_ref FROM memory_rewritten_source WHERE session_id=? AND operation_id=?",
                        key,
                    )
                }
                if tuple(existing) != (kind, creation_identity) or saved != refs:
                    raise ValueError("memory source operation identity conflict")
                return
            self.conn.execute(
                "INSERT INTO memory_source_operation VALUES (?,?,?,?,'prepared')",
                (*key, kind, creation_identity),
            )
            self.conn.executemany(
                "INSERT INTO memory_rewritten_source VALUES (?,?,?)",
                ((session_id, ref, operation_id) for ref in refs),
            )
            for row in self.conn.execute(
                """SELECT observation_id,source_refs,
                     CASE WHEN json_valid(payload) THEN json_extract(payload, '$.fragment.session_creation_identity') END
                   FROM extraction_pending WHERE session_id=?""",
                (session_id,),
            ):
                if kind == "delete":
                    matches = row[2] is None or row[2] == creation_identity
                else:
                    matches = (
                        creation_identity is None or row[2] in (None, creation_identity)
                    ) and bool(refs.intersection(json.loads(row[1])))
                if matches:
                    self.conn.execute(
                        "INSERT INTO extraction_pending_hold VALUES (?,?,?)", (row[0], *key)
                    )
            if kind == "rewrite":
                targets, aliases = self.rewrite_targets(
                    session_id, operation_id, refs, source_order, creation_identity
                )
                self.conn.executemany(
                    "INSERT INTO memory_withdrawn_reference VALUES (?,?,?)",
                    ((ref, *key) for ref in aliases),
                )
                for layer, item in targets:
                    self.conn.execute(
                        "INSERT INTO memory_source_hold VALUES (?,?,?,?)", (layer, item, *key)
                    )

    def rewrite_targets(
        self,
        session_id: str,
        operation_id: str,
        refs: set[str],
        source_order: Sequence[str],
        creation_identity: str | None,
    ) -> tuple[list[tuple[str, str]], set[str]]:
        """Legacy episode ranges include interior events. Never treat a maintenance approval as evidence."""
        positions: dict[str, int] | None = None
        cut: list[int] = []
        # Untagged historical rows predate the first generation-aware deletion.
        accept_legacy = not self.conn.execute(
            "SELECT 1 FROM memory_source_operation WHERE session_id=? AND kind='delete' "
            "AND state='finished' AND creation_identity != ? LIMIT 1",
            (session_id, creation_identity),
        ).fetchone()

        def touches(ref: str) -> bool:
            nonlocal positions, cut
            if ref in refs:
                return True
            prefix, sep, tail = ref.partition("#")
            first, interval, last = tail.partition("..")
            if not sep or prefix != session_id or not interval:
                return False
            if f"{session_id}#{first}" in refs or f"{session_id}#{last}" in refs:
                return True
            if positions is None:
                positions = {uid: i for i, uid in enumerate(source_order)}
                cut = sorted(
                    positions[uid] for ref in refs if (uid := ref.partition("#")[2]) in positions
                )
            if first not in positions or last not in positions:
                return False
            i = bisect_left(cut, positions[first])
            return i < len(cut) and cut[i] <= positions[last]

        args: dict[str, object] = {
            "layer": "episodic",
            "session": session_id,
            "prefix": session_id + "#%",
            "wanted": json.dumps(sorted(refs)),
            "identity": creation_identity,
            "legacy": accept_legacy,
        }
        candidates = source_lookup.candidates(self.conn, session_id, refs, source_order, args)
        episode_filter = f"e.id IN ({candidates}) AND " if candidates is not None else ""
        fact_filter = f"t.id IN ({candidates}) AND " if candidates is not None else ""
        episodes: dict[str, str] = {}
        for row in self.conn.execute(
            f"""SELECT e.id,e.source_ref,
                (SELECT json_group_array(s.source_ref) FROM memory_episode_source s WHERE s.episode_id=e.id)
               FROM episodic e LEFT JOIN memory_fact_generation g ON g.layer='episodic' AND g.item_id=e.id
               WHERE {episode_filter}e.source_ref LIKE :prefix
                   AND (:identity IS NULL OR g.creation_identity=:identity
                        OR (:legacy AND g.creation_identity IS NULL))""",
            args,
        ):
            direct = json.loads(row[2])
            if (direct and refs.intersection(direct)) or (not direct and touches(row[1])):
                episodes[row[0]] = row[1]
        targets = [("episodic", item) for item in episodes]

        aliases = refs.union(episodes, episodes.values())

        args["wanted"] = json.dumps(sorted(refs.union(episodes)))
        for layer in ("semantic", "core_profile_entry"):
            args["layer"] = layer
            semantic = layer == "semantic"
            include_maintained = " OR t.source='maintenance'" if semantic else ""
            source = "t.source" if semantic else "NULL"
            for row in self.conn.execute(
                f"SELECT id,provenance,{source} FROM {layer} t LEFT JOIN memory_fact_generation g "
                f"ON g.layer=:layer AND g.item_id=t.id WHERE {fact_filter}"
                "(:identity IS NULL OR g.creation_identity=:identity "
                f"OR (:legacy AND g.creation_identity IS NULL){include_maintained})",
                args,
            ):
                matched = {
                    r
                    for r in json.loads(row[1])
                    if isinstance(r, str) and (r in episodes or touches(r))
                }
                if not matched:
                    continue
                aliases.update(matched)
                if row[2] == "maintenance":
                    # Maintenance stores approvals together with material sources. Follow
                    # the facts used by its replacement to recover independent evidence.
                    origins = self.conn.execute(
                        """WITH RECURSIVE origins(id) AS (
                            VALUES (?) UNION SELECT retired.semantic_id FROM origins o
                            JOIN semantic_change_member introduced ON introduced.semantic_id=o.id AND introduced.role='introduced'
                            JOIN semantic_change c ON c.id=introduced.change_id AND c.origin='maintenance'
                            JOIN semantic_change_member retired ON retired.change_id=c.id AND retired.role='retired'
                        ) SELECT s.id,s.provenance,g.creation_identity FROM origins o JOIN semantic s ON s.id=o.id
                        LEFT JOIN memory_fact_generation g ON g.layer='semantic' AND g.item_id=s.id
                        WHERE s.source != 'maintenance' AND s.id != ?""",
                        (row[0], row[0]),
                    ).fetchall()
                    if origins:
                        # The public reference contains no generation. A merged fact
                        # may also have received that same reference from a recreated session.
                        if creation_identity is not None:
                            for origin in origins:
                                if origin[2] != creation_identity and (
                                    origin[2] or not accept_legacy
                                ):
                                    matched.difference_update(json.loads(origin[1]))
                        self.conn.executemany(
                            "INSERT INTO memory_maintenance_ref_hold VALUES (?,?,?,?)",
                            ((row[0], ref, session_id, operation_id) for ref in matched),
                        )
                        self.conn.executemany(
                            "INSERT OR IGNORE INTO memory_maintenance_origin VALUES (?,?)",
                            ((row[0], origin[0]) for origin in origins),
                        )
                        continue
                targets.append((layer, row[0]))
        return targets, aliases

    def resolve(
        self,
        session_id: str,
        operation_id: str,
        kind: str,
        *,
        commit: bool,
        deleted_at: datetime | None = None,
    ) -> dict[str, int]:
        counts = {"episodic": 0, "semantic": 0, "core": 0}
        key = (session_id, operation_id)
        with self.transaction():
            row = self.conn.execute(
                "SELECT kind,state,creation_identity FROM memory_source_operation WHERE session_id=? AND operation_id=?",
                key,
            ).fetchone()
            if row is None:
                if commit:
                    raise ValueError("memory source operation not prepared")
                return counts
            if row[0] != kind:
                raise ValueError("memory source operation kind conflict")
            if row[1] == "finished":
                if not commit:
                    raise ValueError("cannot abort a finished memory source operation")
                return counts
            if not commit:
                self.conn.execute(
                    "DELETE FROM memory_source_operation WHERE session_id=? AND operation_id=?", key
                )
                return counts
            self.conn.execute(
                """DELETE FROM extraction_pending WHERE observation_id IN (
                SELECT observation_id FROM extraction_pending_hold WHERE session_id=? AND operation_id=?)""",
                key,
            )
            if kind == "rewrite":
                timestamp = serialize_ts(deleted_at or datetime.now(UTC))
                for table in LAYERS:
                    updates = (
                        "deleted_at=?" if table == "episodic" else "deleted_at=?, updated_at=?"
                    )
                    args = (timestamp,) if table == "episodic" else (timestamp, timestamp)
                    cur = self.conn.execute(
                        f"UPDATE {table} SET {updates} WHERE deleted_at IS NULL AND id IN ("
                        "SELECT item_id FROM memory_source_hold WHERE layer=? AND session_id=? AND operation_id=?)",
                        (*args, table, *key),
                    )
                    counts["core" if table == "core_profile_entry" else table] = cur.rowcount
            self.conn.execute(
                "UPDATE memory_source_operation SET state='finished' WHERE session_id=? AND operation_id=?",
                key,
            )
            if kind == "delete":
                self.conn.execute(
                    "UPDATE memory_source_operation SET creation_identity=? WHERE session_id=? "
                    "AND kind='rewrite' AND creation_identity IS NULL AND state='finished'",
                    (row[2], session_id),
                )
            if kind == "rewrite":
                counts["semantic"] += source_lookup.revoke_maintenance(
                    self.conn, session_id, operation_id, timestamp
                )
            return counts
