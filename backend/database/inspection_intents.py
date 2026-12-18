"""Local storage for a separately authorized test adapter. No external writer or automatic dispatch."""

from dataclasses import dataclass, astuple
from sqlite3 import IntegrityError

_TABLE = """CREATE TABLE IF NOT EXISTS inspection_action_intents (
    scope_key TEXT NOT NULL, action_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES background_inspections(run_id), generation INTEGER NOT NULL,
    effect TEXT NOT NULL, receipt_ref TEXT, PRIMARY KEY(scope_key, action_key),
    CHECK (generation > 0 AND length(scope_key)>0 AND length(action_key)>0 AND length(fingerprint)>0),
    CHECK ((effect='outcome_unknown' AND receipt_ref IS NULL)
        OR (effect IN ('applied','not_applied') AND receipt_ref IS NOT NULL AND length(receipt_ref)>0))
)"""
_PENDING = """CREATE UNIQUE INDEX IF NOT EXISTS inspection_intents_unresolved
    ON inspection_action_intents(scope_key) WHERE effect='outcome_unknown'"""


def upgrade_sqlite(conn):
    conn.execute(_TABLE)
    conn.execute(_PENDING)
    cols = {r[1]: (r[2], r[3], r[4], r[5]) for r in conn.execute("PRAGMA table_info(background_inspections)")}
    for name in ("business_status", "reason_code", "predecessor_run_id"):
        if cols.get(name) != ("TEXT", 0, None, 0):
            raise IntegrityError("inspection_result_column_mismatch")
    foreign = [r for r in conn.execute("PRAGMA foreign_key_list(background_inspections)")
               if r[3] == "predecessor_run_id"]
    if len(foreign) != 1 or tuple(foreign[0])[2:7] != (
            "background_inspections", "predecessor_run_id", "run_id", "NO ACTION", "NO ACTION"):
        raise IntegrityError("inspection_predecessor_constraint_mismatch")
    # IF NOT EXISTS alone silently accepts a stale schema with an ineffective index.
    for name, ddl in (("inspection_action_intents", _TABLE), ("inspection_intents_unresolved", _PENDING)):
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        if not row or row[0] != ddl.replace("IF NOT EXISTS ", ""):
            raise IntegrityError("inspection_intent_schema_mismatch")
    if (conn.execute("PRAGMA foreign_key_check(inspection_action_intents)").fetchone()
            or conn.execute("PRAGMA foreign_key_check(background_inspections)").fetchone()):
        raise IntegrityError("inspection_history_link_missing")


def blocked(conn, scope_key):
    return conn.execute("""SELECT 1 FROM inspection_action_intents
        WHERE scope_key=? AND effect='outcome_unknown'""", (scope_key,)).fetchone() is not None


@dataclass(frozen=True)
class Intent:
    scope_key: str
    action_key: str
    fingerprint: str
    run_id: str
    generation: int


def reserve(conn, intent):
    """Caller holds the authorized execution transaction. Commit before the first handoff."""
    row = conn.execute("""SELECT generation,finalized FROM background_inspections
        WHERE run_id=?""", (intent.run_id,)).fetchone()
    if not conn.in_transaction or not row or tuple(row) != (intent.generation, 0):
        raise IntegrityError("inactive_intent_owner")
    conn.execute("""INSERT INTO inspection_action_intents
        (scope_key,action_key,fingerprint,run_id,generation,effect)
        VALUES (?,?,?,?,?,'outcome_unknown')""", astuple(intent))


_MATCH = """scope_key=? AND action_key=? AND fingerprint=? AND run_id=? AND generation=?"""


def state(conn, intent):
    row = conn.execute("SELECT effect,receipt_ref FROM inspection_action_intents WHERE " + _MATCH,
                       astuple(intent)).fetchone()
    return tuple(row) if row else None


def confirm(conn, intent, effect, reference):
    """The test adapter revalidates independent reconciliation rights and evidence before this CAS."""
    if (not conn.in_transaction or effect not in ("applied", "not_applied")
            or not isinstance(reference, str) or not reference.strip()):
        raise IntegrityError("unverified_intent_receipt")
    return conn.execute("""UPDATE inspection_action_intents SET effect=?,receipt_ref=?
        WHERE effect='outcome_unknown' AND """ + _MATCH, (effect, reference, *astuple(intent))).rowcount == 1
