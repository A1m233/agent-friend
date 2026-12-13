"""Maintain conversation visibility in the existing indexed text projection."""

import sqlite3

# A hidden trigger affects its entire run, including messages written before it.
# NULL run IDs retain SQLite's original non-matching semantics.
_CANDIDATE = (
    "active_position IS NOT NULL AND kind IN ('user_message','user_input_received','assistant_message') "
    "AND partial=0 AND NOT (kind='user_message' AND request_source=1)"
)
_HIDDEN_RUN = "active_position IS NOT NULL AND hidden_trigger=1"
_HIDDEN_LOOKUP = f"SELECT 1 FROM text_views h WHERE {_HIDDEN_RUN} AND h.run_id=?"
INDEXES = (
    "CREATE INDEX IF NOT EXISTS visible_message_order ON text_views(active_position) WHERE visible=1",
    f"CREATE INDEX IF NOT EXISTS hidden_message_runs ON text_views(run_id) WHERE {_HIDDEN_RUN}",
    f"CREATE INDEX IF NOT EXISTS message_visibility_by_run ON text_views(run_id,visible) WHERE {_CANDIDATE}",
)
# The caller supplies an already normalized candidate flag and the same run ID
# written to text_views. Only actual candidates consult the active hidden markers.
INSERT_VISIBLE = f"CASE WHEN ? THEN NOT EXISTS({_HIDDEN_LOOKUP}) ELSE 0 END"


def upgrade(db: sqlite3.Connection) -> None:
    # Backfill normalized facts from the existing database. An interrupted
    # upgrade rolls the columns, rows and schema revision back together.
    columns = {r[1] for r in db.execute("PRAGMA table_info(text_views)")}
    if "active_position" not in columns:
        db.execute("ALTER TABLE text_views ADD COLUMN active_position INTEGER")
    if "visible" not in columns:
        db.execute("ALTER TABLE text_views ADD COLUMN visible INTEGER NOT NULL DEFAULT 0")
    db.execute(
        "UPDATE text_views SET visible=0,active_position=("
        "SELECT e.position FROM events e WHERE e.uuid=text_views.uuid AND e.active=1)"
    )
    for statement in INDEXES:
        db.execute(statement)
    db.execute(
        f"UPDATE text_views AS v SET visible=1 WHERE {_CANDIDATE} AND NOT EXISTS("
        f"SELECT 1 FROM text_views h WHERE {_HIDDEN_RUN} AND h.run_id=v.run_id)"
    )


def hide_run(db: sqlite3.Connection, run_id: object) -> None:
    db.execute(
        f"UPDATE text_views SET visible=0 WHERE run_id=? AND visible=1 AND {_CANDIDATE}",
        (run_id,),
    )


def deactivate(db: sqlite3.Connection, ids: list[tuple[str]]) -> None:
    for start in range(0, len(ids), 500):
        batch = [item[0] for item in ids[start : start + 500]]
        params = ",".join("?" for _ in batch)
        runs = list(
            db.execute(
                f"SELECT DISTINCT run_id FROM text_views WHERE uuid IN ({params}) "
                f"AND {_HIDDEN_RUN} AND run_id IS NOT NULL",
                batch,
            )
        )
        db.execute(
            f"UPDATE text_views SET active_position=NULL,visible=0 WHERE uuid IN ({params})", batch
        )
        for (run_id,) in runs:
            if not db.execute(_HIDDEN_LOOKUP + " LIMIT 1", (run_id,)).fetchone():
                db.execute(
                    f"UPDATE text_views SET visible=1 WHERE run_id=? AND visible=0 AND {_CANDIDATE}",
                    (run_id,),
                )
