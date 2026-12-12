"""Durable identity, fenced attempts and original receipts for keyed order reads."""

from dataclasses import dataclass
from hashlib import sha256
import json
import time
from uuid import uuid4


LEASE_SECONDS = 300
MAX_GENERATIONS = 3

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS order_sync_requests (
        request_id TEXT PRIMARY KEY NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id),
        source TEXT NOT NULL,
        shop_id TEXT NOT NULL,
        operation TEXT NOT NULL CHECK(operation='sync'),
        key_digest TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('running','completed','needs_review')),
        generation INTEGER NOT NULL CHECK(generation > 0),
        executor_id TEXT NOT NULL,
        lease_until INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        batch_id INTEGER UNIQUE REFERENCES order_ingestion_runs(id),
        http_status INTEGER,
        retry_after TEXT,
        receipt TEXT,
        UNIQUE(user_id,source,shop_id,operation,key_digest),
        FOREIGN KEY(source,shop_id) REFERENCES order_shops(source,shop_id),
        CHECK((state='completed' AND batch_id IS NOT NULL AND http_status IS NOT NULL AND receipt IS NOT NULL)
              OR (state!='completed' AND batch_id IS NULL AND http_status IS NULL AND receipt IS NULL))
    )""",
    """CREATE TABLE IF NOT EXISTS order_sync_attempts (
        request_id TEXT NOT NULL REFERENCES order_sync_requests(request_id),
        generation INTEGER NOT NULL,
        executor_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('running','finished','lease_expired')),
        started_at INTEGER NOT NULL,
        ended_at INTEGER,
        lwa_dispatches INTEGER NOT NULL DEFAULT 0,
        orders_dispatches INTEGER NOT NULL DEFAULT 0,
        read_finished_at INTEGER,
        PRIMARY KEY(request_id,generation)
    )""",
)


class RequestMismatch(Exception):
    pass


class AttemptExpired(Exception):
    pass


@dataclass(frozen=True)
class Attempt:
    request_id: str
    generation: int
    executor_id: str


@dataclass(frozen=True)
class Reply:
    data: dict
    status: int
    retry_after: str | None = None


def _now():
    return int(time.time())


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _existing_reply(row, now):
    if row["state"] == "completed":
        return Reply(json.loads(row["receipt"]), row["http_status"], row["retry_after"])
    data = {"request_id": row["request_id"], "generation": row["generation"]}
    if row["state"] == "needs_review":
        return Reply({"state": "needs_review", **data, "reason_code": "sync_attempt_limit"}, 503)
    return Reply({"state": "in_progress", **data}, 202, str(max(1, min(5, row["lease_until"] - now))))


def _lookup(conn, identity, payload):
    row = conn.execute("""SELECT * FROM order_sync_requests
        WHERE (user_id,source,shop_id,operation,key_digest)=(?,?,?,?,?)""", identity).fetchone()
    if row is not None and row["payload_digest"] != payload:
        raise RequestMismatch
    return row


def _request_identity(user_id, source, shop_id, key, window):
    return (user_id, source, shop_id, "sync", _digest(key)), _digest(json.dumps(window, separators=(",", ":")))


def peek(conn, user_id, source, shop_id, key, window):
    """Let a replay observe the committed attempt even while import holds the write lock."""
    row = _lookup(conn, *_request_identity(user_id, source, shop_id, key, window))
    now = _now()
    if row is not None and (row["state"] != "running" or now < row["lease_until"]):
        return _existing_reply(row, now)


def begin(conn, user_id, source, shop_id, key, window):
    """Select a replay or register a generation inside the authorization write transaction."""
    now = _now()
    identity, payload = _request_identity(user_id, source, shop_id, key, window)
    row = _lookup(conn, identity, payload)
    executor = uuid4().hex
    if row is None:
        request_id, generation = uuid4().hex, 1
        conn.execute("""INSERT INTO order_sync_requests
            (request_id,user_id,source,shop_id,operation,key_digest,payload_digest,state,generation,executor_id,
             lease_until,created_at) VALUES (?,?,?,?,?,?,?,'running',?,?,?,?)""",
                     (request_id, *identity, payload, generation, executor, now + LEASE_SECONDS, now))
    else:
        if row["state"] != "running" or now < row["lease_until"]:
            return _existing_reply(row, now)
        request_id, generation = row["request_id"], row["generation"]
        conn.execute("""UPDATE order_sync_attempts SET state='lease_expired',ended_at=?
            WHERE request_id=? AND generation=? AND state='running'""", (now, request_id, generation))
        if generation >= MAX_GENERATIONS:
            row = conn.execute("""UPDATE order_sync_requests SET state='needs_review' WHERE request_id=?
                RETURNING *""", (request_id,)).fetchone()
            return _existing_reply(row, now)
        generation += 1
        conn.execute("""UPDATE order_sync_requests SET generation=?,executor_id=?,lease_until=?
            WHERE request_id=?""", (generation, executor, now + LEASE_SECONDS, request_id))
    conn.execute("""INSERT INTO order_sync_attempts (request_id,generation,executor_id,state,started_at)
        VALUES (?,?,?,'running',?)""", (request_id, generation, executor, now))
    return Attempt(request_id, generation, executor)


def require_active(conn, attempt):
    now = _now()
    active = conn.execute("""SELECT 1 FROM order_sync_requests WHERE request_id=? AND generation=? AND executor_id=?
        AND state='running' AND lease_until>?""",
                          (attempt.request_id, attempt.generation, attempt.executor_id, now)).fetchone()
    if active is None:
        raise AttemptExpired
    return now


def reserve_dispatch(conn, attempt, kind):
    require_active(conn, attempt)
    conn.execute("""UPDATE order_sync_attempts SET lwa_dispatches=lwa_dispatches+?,orders_dispatches=orders_dispatches+?
        WHERE request_id=? AND generation=?""", (int(kind == "lwa"), int(kind == "orders"),
                                                  attempt.request_id, attempt.generation))


def note_read_finished(conn, attempt):
    now = require_active(conn, attempt)
    conn.execute("UPDATE order_sync_attempts SET read_finished_at=? WHERE request_id=? AND generation=?",
                 (now, attempt.request_id, attempt.generation))


def finish(conn, attempt, receipt, status, retry_after):
    """Fence the original business transaction again immediately before committing its receipt."""
    now = require_active(conn, attempt)
    conn.execute("""UPDATE order_sync_requests SET state='completed',batch_id=?,http_status=?,retry_after=?,receipt=?
        WHERE request_id=?""", (receipt["id"], status, retry_after,
                                json.dumps(receipt, ensure_ascii=False, separators=(",", ":")), attempt.request_id))
    conn.execute("""UPDATE order_sync_attempts SET state='finished',ended_at=?
        WHERE request_id=? AND generation=?""", (now, attempt.request_id, attempt.generation))
