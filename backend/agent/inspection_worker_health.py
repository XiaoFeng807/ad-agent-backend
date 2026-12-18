"""Start the inspection worker or check this process's durable health record."""

import argparse
from contextlib import closing
from pathlib import Path
import signal
import sqlite3
from uuid import uuid4

from backend.database import database, inspection_worker_health as health


WORKER_ID = Path("/run/storepilot-inspection/worker-id")


def check():
    try:
        worker_id = WORKER_ID.read_text(encoding="ascii").strip()
        with closing(database.get_db(must_exist=True, timeout=0.25)) as conn:
            for task_type in health.CAPABILITIES:
                health.require(conn, task_type, worker_id=worker_id)
    except (health.WorkerUnavailable, OSError, sqlite3.Error, ValueError):
        raise SystemExit("inspection worker is not ready") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    if parser.parse_args().check:
        check()
        return

    from backend.agent.background_inspection import serve

    def stop(_signal, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    worker_id = uuid4().hex
    WORKER_ID.write_text(worker_id, encoding="ascii")
    serve(worker_id=worker_id)


if __name__ == "__main__":
    main()
