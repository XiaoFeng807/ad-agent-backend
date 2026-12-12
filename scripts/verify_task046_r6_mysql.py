"""Verify AD-066, the explicit R2 projection and real MySQL loopback routes."""

import argparse
from contextlib import closing
from functools import partial
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter

import pymysql

from backend.database.mysql_r2_schema import R2_COLUMNS, R2_SCHEMA
from scripts.migrate_mysql_r2 import DDL, MigrationError, import_copy, read_allocators, source_digest, target_metadata
from scripts.project_mysql_r2 import project
from scripts.sqlite_store_backup import BUSINESS, METRICS, restore, write_json
from scripts.verify_mysql_r2 import runtime_env, target_snapshot
from scripts.verify_mysql_t0 import _change, _query, isolated_mysql
from scripts.verify_task046_r6 import CHAT, GROUP, KNOWLEDGE, ORDER, PRODUCT, REVIEW, REVIEW_TEXT, call, environment, group, login, server


def allocators(connect):
    with closing(connect()) as conn, conn.cursor() as cursor:
        cursor.execute("SET SESSION information_schema_stats_expiry=0")
        return read_allocators(cursor)


def apply_addon(connect, filename):
    text = Path(__file__).with_name(filename).read_text(encoding="utf-8")
    sql = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    with closing(connect()) as conn, conn.cursor() as cursor:
        for statement in sql.split(";"):
            if statement.strip():
                cursor.execute(statement)


def routes(connect, root, out):
    raw_env = runtime_env(connect, root / METRICS, root)
    env = {**environment(root, raw_env["JWT_SECRET"]), "DIAGNOSIS_MYSQL_ENABLED": "1", "DIAGNOSIS_SANDBOX_DB_PATH": "",
           "DIAGNOSIS_MYSQL_PORT": raw_env["DIAGNOSIS_MYSQL_PORT"], "DIAGNOSIS_MYSQL_SCHEMA_VERSION": "2",
           "DIAGNOSIS_MYSQL_PASSWORD": raw_env["DIAGNOSIS_MYSQL_PASSWORD"]}
    reviews = _query(connect, "SELECT review_id FROM diagnosis_reviews")
    pauses = _query(connect, "SELECT action_id FROM diagnosis_pause_receipts")
    tasks = _query(connect, "SELECT task_id FROM diagnosis_tasks WHERE user_id=17 ORDER BY task_id")
    test_reads = [f"/api/diagnosis/tasks/{row['task_id']}" for row in tasks]
    test_reads.extend(f"/api/diagnosis/reviews/{row['review_id']}" for row in reviews)

    report = {"basic": {}, "extended": {}}

    def checked(section, client, method, url, status=200, auth=None, **kwargs):
        body = call(client, method, url, status=status, headers=auth, **kwargs)
        report[section].setdefault(f"{method} {url}", []).append({"http": status, "body": body})
        return body

    with server(out / "mysql-base-audit", out / "mysql-base.log", env, "mysql-diagnosis") as (client, report["basic_process"]):
        owner = login(client, "diagnosis-demo")
        other = login(client, "second-demo")
        for path in ("/api/health", "/api/ready", "/api/diagnosis/tasks", KNOWLEDGE):
            checked("basic", client, "GET", path, auth=owner)
        for path in test_reads:
            checked("basic", client, "GET", path, auth=owner)
            checked("basic", client, "GET", path, 404, other)
        for path in ("/api/chat/history", "/api/orders/shops", ORDER, "/api/plans", PRODUCT + "r6-unknown",
                     f"{GROUP}/annex/search-terms/reports", f"{GROUP}/annex/background-inspections/r6",
                     f"{GROUP}/annex/runs/r6/listing-actions/r6", f"/api/diagnosis/pause-actions/{pauses[0]['action_id']}"):
            denied = checked("basic", client, "GET", path, 404, owner)
            assert denied["detail"] == "此接口未纳入 MySQL 诊断演练", (path, denied)
        days = {"baseline": {"start_date": "2026-10-05", "end_date": "2026-10-05"},
                "current": {"start_date": "2026-10-06", "end_date": "2026-10-06"}}
        sse = checked("basic", client, "POST", CHAT, auth=owner,
                      json={"diagnosis": {"task_id": tasks[0]["task_id"], **days}})
        assert [entry["type"] for entry in sse] == ["thinking", "text", "done"]
        assert sse[1]["metrics"]["current"]["clicks"] == 95

    apply_addon(connect, "mysql_task25_schema.sql")
    apply_addon(connect, "mysql_task27_schema.sql")
    with closing(connect()) as conn, conn.cursor() as cursor:
        for table in ("conversations", "conversation_turns", "conversation_review_receipts", "chat_groups", "chat_group_runs",
                      "chat_group_entries", "chat_group_run_requests", "diagnosis_pause_receipts", "operation_logs"):
            cursor.execute(f"GRANT INSERT ON mysql_r2.{table} TO 'mysql_r1_app'@'localhost'")
        for table in ("chat_groups", "chat_group_runs", "ad_plans"):
            cursor.execute(f"GRANT UPDATE ON mysql_r2.{table} TO 'mysql_r1_app'@'localhost'")
        cursor.execute("INSERT INTO conversations (user_id,role,content) VALUES (17,'user','R6 MySQL 合成复核问题')")
        user_id = cursor.lastrowid
        cursor.execute("INSERT INTO conversations (user_id,role,content) VALUES (17,'assistant',%s)", (REVIEW_TEXT,))
        assistant_id = cursor.lastrowid
        cursor.execute("INSERT INTO conversation_turns VALUES (%s,%s,17)", (user_id, assistant_id))
        cursor.execute("INSERT INTO conversation_review_receipts VALUES (%s,%s)", (assistant_id, json.dumps(REVIEW)))
        conn.commit()
    env.update(MYSQL_CHAT_MEMORY_ROOT=str(root / "mysql-memory"), DIAGNOSIS_MYSQL_PAUSE_ENABLED="1")
    with server(out / "mysql-extended-audit", out / "mysql-extended.log", env, "mysql") as (client, report["extended_process"]):
        for path in ("/api/ready", "/api/chat/history", GROUP):
            checked("extended", client, "GET", path, auth=owner)
        history = report["extended"]["GET /api/chat/history"][0]["body"]
        assert REVIEW_TEXT in str(history)
        assert REVIEW_TEXT not in str(checked("extended", client, "GET", "/api/chat/history", auth=other))
        _change(connect, "UPDATE ad_plans SET user_id=18 WHERE id=102")
        masked = checked("extended", client, "GET", "/api/chat/history", auth=owner)
        assert REVIEW_TEXT not in str(masked) and "当前无法查看该轮广告复核结果" in str(masked)
        _change(connect, "UPDATE ad_plans SET user_id=17 WHERE id=102")
        assert checked("extended", client, "GET", "/api/chat/history", auth=owner) == history
        new_group = group(client, owner, "R6 MySQL 新群")
        checked("extended", client, "GET", new_group + "/history", auth=owner)
        checked("extended", client, "GET", new_group + "/history", 404, other)
        checked("extended", client, "GET", new_group + "/runs/r6/evidence", 404, owner)
        checked("extended", client, "GET", f"/api/diagnosis/pause-actions/{pauses[0]['action_id']}", auth=owner)
        checked("extended", client, "GET", f"/api/diagnosis/pause-actions/{pauses[0]['action_id']}", 404, other)
        body = {"conversation_id": new_group.rsplit("/", 1)[-1], "message": "R6 合成 Listing", "listing_operations": True}
        checked("extended", client, "POST", CHAT, 404, owner, json=body)
    report["runtime_grants"] = _query(connect, "SHOW GRANTS FOR 'mysql_r1_app'@'localhost'")
    runtime = partial(pymysql.connect, **{**connect.keywords, "user": "mysql_r1_app", "password": env["DIAGNOSIS_MYSQL_PASSWORD"]})
    with closing(runtime()) as conn, conn.cursor() as cursor:
        try:
            cursor.execute("UPDATE users SET role='boss' WHERE id=17")
        except pymysql.MySQLError as error:
            assert error.args[0] == 1142
            report["runtime_user_write_denial_errno"] = error.args[0]
        else:
            conn.rollback()
            raise AssertionError("App principal had write access to users")
    report["mysql_server"] = _query(connect, "SELECT @@version AS version, @@version_comment AS edition")
    report["sqlite_business_accesses"] = 0
    report["readonly_metrics_sqlite_accesses"] = 0
    for name in ("mysql-base-audit", "mysql-extended-audit"):
        audit = out / name
        assert not (audit / "sqlite-denied.txt").exists()
        metrics_log = audit / "sqlite-reads.log"
        if metrics_log.exists():
            report["readonly_metrics_sqlite_accesses"] += len(metrics_log.read_text(encoding="utf-8").splitlines())
    assert report["readonly_metrics_sqlite_accesses"] > 0
    write_json(out / "mysql-http.json", report)
    return report


def run(bundle, out, mysqld):
    out.mkdir(parents=True)
    started = perf_counter()
    source = bundle / BUSINESS
    before = source_digest(source)
    projection = out / "projection"
    report = project(bundle, projection)
    eligible = projection / "diagnosis.sqlite3"
    with TemporaryDirectory(dir=out, prefix=".mysql-fixture-") as temporary:
        scratch = Path(temporary)
        root = scratch / "runtime"
        restore(bundle, root)
        server_instance = partial(isolated_mysql, mysqld, schema=DDL, schema_name=R2_SCHEMA)
        with server_instance() as connect:
            initial = target_snapshot(connect)
            initial_ids = allocators(connect)
            rejected = import_copy(source, connect)
            write_json(out / "full-source-rejected.json", rejected)
            assert rejected["status"] == "failed" and rejected["phase"] == "source_preflight"
            assert "Unsupported SQLite table set" in rejected["error"]["reason"]
            assert target_snapshot(connect) == initial and allocators(connect) == initial_ids

            orphan = scratch / "orphan.sqlite3"
            with closing(sqlite3.connect(eligible)) as reader, closing(sqlite3.connect(orphan)) as writer:
                reader.backup(writer)
                with writer:
                    writer.execute("INSERT INTO materials (name,user_id) VALUES ('R6 orphan',99999)")
            orphan_report = import_copy(orphan, connect)
            write_json(out / "orphan-rejected.json", orphan_report)
            assert orphan_report["phase"] == "source_preflight" and orphan_report["tables"]["materials"]["anomaly_rows"] == 1
            assert target_snapshot(connect) == initial and allocators(connect) == initial_ids

            with closing(connect()) as conn, conn.cursor() as cursor:
                _, constraints = target_metadata(cursor)
            write_json(out / "foreign-keys.json", [{"table": table, "parent": parent, "name": name, "columns": columns}
                                                     for (table, parent, name), columns in sorted(constraints.items())])
            mid = {}

            def interrupt(table, cursor):
                if table == "ad_plans":
                    cursor.execute("SELECT COUNT(*) AS n FROM ad_plans")
                    mid["writer_uncommitted_plans"] = cursor.fetchone()["n"]
                    mid["independent_target_empty"] = target_snapshot(connect) == initial
                    raise MigrationError("R6 synthetic interruption after ad_plans")

            interrupted = import_copy(eligible, connect, after_table=interrupt)
            write_json(out / "rollback.json", {**interrupted, **mid, "allocators_before": initial_ids,
                                                 "allocators_after": allocators(connect)})
            assert interrupted["status"] == "failed" and interrupted["rolled_back"] and interrupted["phase"] == "insert"
            assert mid["writer_uncommitted_plans"] > 0 and mid["independent_target_empty"] and target_snapshot(connect) == initial

            migrated = import_copy(eligible, connect)
            write_json(out / "import.json", migrated)
            assert migrated["status"] == "imported" and all(row["matches"] for row in migrated["tables"].values()), migrated.get("error")
            independent = target_snapshot(connect)
            assert independent == {table: row["source"] for table, row in migrated["tables"].items()}
            ids = allocators(connect)
            repeated = import_copy(eligible, connect)
            write_json(out / "repeat.json", repeated)
            assert repeated["status"] == "already_matched" and independent == target_snapshot(connect) and ids == allocators(connect)
            assert all(ids[table] >= entry["next_id_min"] for table, entry in migrated["watermarks"].items())
            with closing(connect()) as conn, conn.cursor() as cursor:
                cursor.execute("INSERT INTO daily_reports (report_date,user_id) VALUES ('2026-10-01',17)")
                allocated = cursor.lastrowid
                assert allocated >= migrated["watermarks"]["daily_reports"]["next_id_min"]
                conn.rollback()
            write_json(out / "allocator-probe.json", {"watermarks": migrated["watermarks"], "daily_reports_allocated": allocated,
                                                      "rolled_back": True})
            assert target_snapshot(connect) == independent
            assert _query(connect, "SELECT COUNT(*) AS n FROM sessions WHERE token IS NOT NULL") == [{"n": 0}]
            assert source_digest(source) == before
            http = routes(connect, root, out)
            version = http["mysql_server"][0]
    assert source_digest(source) == before
    write_json(out / "summary.json", {"status": "passed", "elapsed_seconds": round(perf_counter() - started, 3),
                                      "version": version, "mapped_tables": len(R2_COLUMNS), "rows": sum(row["row_count"] for row in independent.values()),
                                      "archived_tables": len(report["archived_tables"]), "foreign_keys": len(constraints),
                                      "full_source_sqlite_sha256": before, "real_model_calls": 0})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysqld", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run with asserts enabled")
    run(args.backup.resolve(strict=True), args.output_dir.resolve(), args.mysqld.resolve(strict=True))


if __name__ == "__main__":
    main()
