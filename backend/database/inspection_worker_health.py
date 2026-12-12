"""Shared, volume-bound admission records for inspection workers."""

from contextlib import closing
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from socket import gethostname
import sqlite3
import sys
from time import monotonic_ns

from backend.database import database, storage_identity


ORDINARY = "ordinary"
PUBLICATION = "publication"
REPORT = "report"
CAPABILITIES = (ORDINARY, PUBLICATION, REPORT)
PROTOCOL = 1
ACTIVATION_ENV = "STOREPILOT_INSPECTION_ACTIVATION_ID"
SECOND = 1_000_000_000
IDLE_TTL = 10 * SECOND
INTERVAL = 2 * SECOND


class WorkerUnavailable(RuntimeError):
    code = "inspection_worker_unavailable"


def upgrade_sqlite(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS inspection_worker_health (
        worker_id TEXT PRIMARY KEY, authority TEXT NOT NULL, protocol_version INTEGER NOT NULL,
        task_types TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('ready','busy','degraded','stopping')),
        observed_ns INTEGER NOT NULL, expires_ns INTEGER NOT NULL,
        step_deadline_ns INTEGER, run_deadline_ns INTEGER
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS inspection_worker_health_authority
        ON inspection_worker_health(authority,protocol_version)""")


@lru_cache(maxsize=1)
def _clock_domain():
    if sys.platform.startswith("linux"):
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        # Containers can have distinct time namespaces while sharing the exact
        # same CLOCK_MONOTONIC origin. The boot and actual offset define the clock.
        offsets = Path("/proc/self/timens_offsets").read_text(encoding="ascii").splitlines()
        for line in offsets:
            clock, seconds, nanoseconds = line.split()
            if clock == "monotonic" and boot_id:
                return boot_id, int(seconds), int(nanoseconds)
    elif sys.platform == "win32":
        # Windows QPC is host-wide. The isolated deployment activation is replaced on host restart.
        return ("windows-qpc", gethostname())
    return None


def identity(conn):
    """Identify the actual main file and the active deployment, never a stored marker alone."""
    activation = os.getenv(ACTIVATION_ENV, "").strip()
    if not activation or len(activation) > 128:
        return None
    try:
        domain = _clock_domain()
        configured = database.sandbox_db_path()
        main = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
        if not domain or configured is None or not main or Path(main).resolve(strict=True) != configured:
            return None
        file, directory = configured.stat(), configured.parent.stat()
        if not file.st_ino or not directory.st_ino:
            return None
        if storage_identity.enabled():
            pin = Path(os.environ[storage_identity.ENV])
            if not pin.is_absolute() or pin.resolve(strict=True).is_relative_to(configured.parent):
                return None
            expected = json.loads(pin.read_bytes())
            storage_identity.verify_open(conn, configured, expected)
        payload = [activation, domain, os.path.normcase(str(configured)), file.st_dev, file.st_ino,
                   directory.st_dev, directory.st_ino]
        return sha256(json.dumps(payload).encode("utf-8")).hexdigest()
    except (OSError, ValueError, IndexError):
        return None


def require(conn, task_type, *, worker_id=None):
    authority = identity(conn)
    if authority is None:
        raise WorkerUnavailable
    query = """SELECT task_types,state,observed_ns,expires_ns,step_deadline_ns,run_deadline_ns
        FROM inspection_worker_health WHERE authority=? AND protocol_version=? AND state IN ('ready','busy')"""
    args = (authority, PROTOCOL)
    if worker_id is not None:
        query += " AND worker_id=?"
        args += (worker_id,)
    rows = conn.execute(query, args).fetchall()
    now = monotonic_ns()
    for encoded, state, observed, expires, step, run in rows:
        if not 0 <= observed <= now < expires:
            continue
        if state == "busy" and (step is None or run is None or now >= min(step, run)):
            continue
        try:
            types = json.loads(encoded)
        except ValueError:
            continue
        if isinstance(types, list) and task_type in types:
            return
    raise WorkerUnavailable


def publish(conn, worker_id, *, task_types=CAPABILITIES, protocol=PROTOCOL, state="ready",
            step_deadline_ns=None, run_deadline_ns=None):
    authority = identity(conn)
    if authority is None:
        return False
    now = monotonic_ns()
    if state == "ready":
        expires = now + IDLE_TTL
    elif state == "busy":
        if step_deadline_ns is None or run_deadline_ns is None:
            raise ValueError("busy worker requires both deadlines")
        expires = min(step_deadline_ns, run_deadline_ns)
    else:
        expires = now
    conn.execute("""INSERT INTO inspection_worker_health
        (worker_id,authority,protocol_version,task_types,state,observed_ns,expires_ns,step_deadline_ns,run_deadline_ns)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(worker_id) DO UPDATE SET authority=excluded.authority,
        protocol_version=excluded.protocol_version, task_types=excluded.task_types, state=excluded.state,
        observed_ns=excluded.observed_ns, expires_ns=excluded.expires_ns,
        step_deadline_ns=excluded.step_deadline_ns, run_deadline_ns=excluded.run_deadline_ns""",
                 (worker_id, authority, protocol, json.dumps(sorted(set(task_types))), state, now, expires,
                  step_deadline_ns, run_deadline_ns))
    return True


class Reporter:
    def __init__(self, worker_id):
        self.worker_id = worker_id
        self.state = None
        self.next_ready = 0
        self.registered = False

    def update(self, state, *, step_deadline_ns=None, run_deadline_ns=None):
        now = monotonic_ns()
        if state == self.state == "ready" and now < self.next_ready:
            return
        if state == "stopping" and not self.registered:
            return
        try:
            with closing(database.get_db(must_exist=True, timeout=0.25)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if not self.registered:
                    authority = identity(conn)
                    if authority:
                        conn.execute("DELETE FROM inspection_worker_health WHERE authority=? AND expires_ns<=?",
                                     (authority, now))
                registered = publish(conn, self.worker_id, state=state, step_deadline_ns=step_deadline_ns,
                                     run_deadline_ns=run_deadline_ns)
        except (sqlite3.Error, OSError, ValueError):
            self.state = None
            return
        if registered:
            self.registered = True
            self.state = state
            self.next_ready = now + INTERVAL
