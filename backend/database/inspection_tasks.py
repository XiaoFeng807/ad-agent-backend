"""Durable task transitions on the caller's SQLite write transaction."""

from sqlite3 import IntegrityError
from uuid import uuid4


def upgrade_sqlite(conn):
    existed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inspection_tasks'").fetchone()
    conn.execute("""CREATE TABLE IF NOT EXISTS inspection_tasks (
        task_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
        conversation_id TEXT NOT NULL REFERENCES chat_groups(conversation_id),
        scope_key TEXT NOT NULL, current_run_id TEXT NOT NULL UNIQUE REFERENCES background_inspections(run_id),
        state TEXT NOT NULL CHECK (state IN
            ('ready','running','waiting_report','pending_approval','retryable','completed')),
        dependency TEXT, action_id TEXT UNIQUE, receipt_id TEXT UNIQUE, outcome TEXT,
        CHECK ((state='pending_approval')=(action_id IS NOT NULL AND receipt_id IS NULL)),
        CHECK (receipt_id IS NULL OR (state='completed' AND action_id IS NOT NULL))
    )""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS inspection_tasks_open_scope
        ON inspection_tasks(user_id,conversation_id,scope_key) WHERE state!='completed'""")
    conn.execute("""CREATE TABLE IF NOT EXISTS inspection_task_rounds (
        run_id TEXT PRIMARY KEY REFERENCES background_inspections(run_id),
        task_id TEXT NOT NULL REFERENCES inspection_tasks(task_id),
        round INTEGER NOT NULL, UNIQUE (task_id,round)
    )""")
    return existed is None


def active(conn, user_id, conversation_id, scope_key):
    return conn.execute("""SELECT * FROM inspection_tasks
        WHERE (user_id,conversation_id,scope_key)=(?,?,?) AND state!='completed'""",
                        (user_id, conversation_id, scope_key)).fetchone()


def for_run(conn, run_id):
    return conn.execute("""SELECT task.*, r.round FROM inspection_task_rounds r
        JOIN inspection_tasks task USING (task_id) WHERE r.run_id=?""", (run_id,)).fetchone()


def enqueue(conn, user_id, conversation_id, scope_key, run_id, task):
    if task is None:
        task_id, number = uuid4().hex, 1
        conn.execute("""INSERT INTO inspection_tasks
            (task_id,user_id,conversation_id,scope_key,current_run_id,state) VALUES (?,?,?,?,?,'ready')""",
                     (task_id, user_id, conversation_id, scope_key, run_id))
    else:
        task_id = task["task_id"]
        number = conn.execute("SELECT max(round)+1 FROM inspection_task_rounds WHERE task_id=?",
                              (task_id,)).fetchone()[0]
        updated = conn.execute("""UPDATE inspection_tasks
            SET current_run_id=?,state='ready',dependency=NULL,action_id=NULL,outcome=NULL
            WHERE task_id=? AND current_run_id=? AND state IN ('waiting_report','pending_approval','retryable')""",
                               (run_id, task_id, task["current_run_id"]))
        if updated.rowcount != 1:
            raise RuntimeError("inspection_task_not_resumable")
    conn.execute("INSERT INTO inspection_task_rounds VALUES (?,?,?)", (run_id, task_id, number))
    return task_id, number


def claimed(conn, run_id):
    conn.execute("""UPDATE inspection_tasks SET state='running'
        WHERE current_run_id=? AND state IN ('ready','running')""", (run_id,))


def finish(conn, run_id, state, outcome, dependency, action_id):
    conn.execute("""UPDATE inspection_tasks SET state=?,outcome=?,dependency=?,action_id=?
        WHERE current_run_id=? AND state IN ('ready','running')""", (state, outcome, dependency, action_id, run_id))


def action_superseded(conn, run_id, action_id):
    task = for_run(conn, run_id)
    return task is not None and (task["current_run_id"], task["action_id"]) != (run_id, action_id)


def record_receipt(conn, run_id, action_id, receipt_id):
    updated = conn.execute("""UPDATE inspection_tasks SET state='completed',outcome='approved',receipt_id=?
        WHERE current_run_id=? AND action_id=? AND state='pending_approval'""", (receipt_id, run_id, action_id))
    if updated.rowcount != 1 and for_run(conn, run_id) is not None:
        raise IntegrityError("inspection_task_receipt_mismatch")
