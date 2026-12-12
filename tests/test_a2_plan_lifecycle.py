"""A2-01 plan lifecycle through actual routes and independent SQLite reads."""

import asyncio
from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from backend import observability
from backend.config.config import settings
from backend.database import database, diagnosis_pauses, listing_operations as listing
from scripts.bind_plan_metrics import bind


PLAN_IDS = (501, 502, 503, 504, 505, 506, 507, 508, 509, 510)
SCOPE = {"baseline": ("2026-10-01", "2026-10-01"), "current": ("2026-10-02", "2026-10-02")}


class PlanLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory(prefix="a2-01-"))).resolve()
        self.path = root / "business.sqlite3"
        self.metrics = root / "metrics.sqlite3"
        self.http = []
        self.sql = []
        self.races = []
        for name, value in {
            "DIAGNOSIS_SANDBOX_DB_PATH": str(self.path),
            "DIAGNOSIS_MYSQL_ENABLED": False,
            "JWT_SECRET": token_urlsafe(32),
            "APP_STARTUP_MODE": "business",
            "LLM_PROVIDER": "mock",
            "PLAN_METRICS_DB_PATH": "",
        }.items():
            self.enterContext(patch.object(settings, name, value))
        self.enterContext(patch.object(observability, "TRACE_LOG_FILE", root / "traces.jsonl"))
        self.enterContext(patch.object(observability, "_traces", {}))
        self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("offline fixture")))
        import fast_server

        database.init_db()
        with self.write_connection() as conn:
            conn.executemany(
                "INSERT INTO users (id, username, password) VALUES (?, ?, ?)",
                [(uid, name, database.hash_password("synthetic-pass"))
                 for uid, name in ((17, "owner"), (18, "other"))],
            )
            conn.executemany(
                "INSERT INTO ad_plans (id, plan_name, user_id) VALUES (?, ?, ?)",
                [(pid, listing.TEST_SKU if pid == 510 else f"Plan {pid}", 18 if pid == 509 else 17)
                 for pid in PLAN_IDS],
            )
        with closing(sqlite3.connect(self.metrics)) as conn, conn:
            conn.execute("CREATE TABLE metadata (manifest TEXT)")
            conn.execute("INSERT INTO metadata VALUES (?)",
                         (json.dumps({"source_id": "public-fixture", "data_version": "r1"}),))
            conn.execute("CREATE TABLE plan_daily_metrics (source_plan_id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO plan_daily_metrics VALUES ('campaign-fixture')")
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=fast_server.app), base_url="http://test",
        ))
        self.owner = await self.login("owner")
        self.other = await self.login("other")
        self.addCleanup(self.archive_evidence)

    @contextmanager
    def write_connection(self):
        with closing(database.get_db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def archive_evidence(self):
        if output := os.environ.get("STOREPILOT_A2_PLAN_EVIDENCE"):
            output = Path(output)
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{self._testMethodName}.json").write_text(json.dumps(
                {"case": self.id(), "http": self.http, "sql": self.sql, "transactions": self.races},
                ensure_ascii=False, indent=2,
            ) + "\n", encoding="utf-8")

    async def login(self, username):
        response = await self.client.post("/api/login", json={"username": username, "password": "synthetic-pass"})
        self.assertEqual(response.status_code, 200)
        return {"Authorization": "Bearer " + response.json()["data"]["token"]}

    async def call(self, method, path, *, headers=None, **kwargs):
        response = await self.client.request(method, path, headers=self.owner if headers is None else headers, **kwargs)
        self.http.append({"method": method, "path": path, "status": response.status_code, "body": response.json()})
        return response

    async def archive(self, pid, archived=True, **kwargs):
        return await self.call("PATCH", f"/api/plans/{pid}/archive", json={"archived": archived}, **kwargs)

    async def status(self, pid, status, **kwargs):
        return await self.call("PATCH", f"/api/plans/{pid}/status", json={"status": status}, **kwargs)

    async def delete(self, pid, **kwargs):
        return await self.call("DELETE", f"/api/plans/{pid}", **kwargs)

    def rows(self, sql, params=()):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            result = [dict(row) for row in conn.execute(sql, params)]
        self.sql.append({"query": sql, "params": params, "rows": result})
        return result

    def plan(self, pid):
        return self.rows("SELECT id, user_id, status, archived_at FROM ad_plans WHERE id=?", (pid,))[0]

    def receipts(self, lane):
        table = {"ordinary": "diagnosis_pause_receipts", "group": "chat_group_pause_receipts",
                 "listing": "listing_change_receipts"}[lane]
        return self.rows(f"SELECT action_id, receipt_id FROM {table} ORDER BY action_id")

    def bind_metric(self, pid):
        return bind(self.path, self.metrics, pid, 17, "campaign-fixture")

    def proposal(self, pid, lane):
        diagnosis_pauses.register_sandbox_target(17, pid)
        action = f"a2-plan-{pid}"
        cid, run = f"group-{pid}", f"run-{pid}"
        snapshot = json.dumps({"source_trace_id": f"fixture-trace-{pid}"})
        with self.write_connection() as conn:
            registration = conn.execute(
                "SELECT registration_id FROM diagnosis_sandbox_targets WHERE plan_id=?", (pid,),
            ).fetchone()[0]
            if lane == "ordinary":
                conn.execute(
                    """INSERT INTO diagnosis_tasks
                       (user_id, task_id, plan_id, rule_id, baseline_start, baseline_end, current_start, current_end)
                       VALUES (17, ?, ?, ?, ?, ?, ?, ?)""",
                    (run, pid, diagnosis_pauses.PAUSE_RULE_ID, *SCOPE["baseline"], *SCOPE["current"]),
                )
                turn = conn.execute(
                    "INSERT INTO diagnosis_turns (user_id, task_id, message, reply) VALUES (17, ?, 'fixture', 'evidence')",
                    (run,),
                ).lastrowid
                conn.execute("INSERT INTO diagnosis_review_proposals VALUES (?, ?, ?)", (action, turn, snapshot))
                conn.execute(
                    """INSERT INTO diagnosis_pause_proposals
                       (action_id, review_action_id, plan_id, registration_id, plan_name, expected_status)
                       VALUES (?, ?, ?, ?, ?, 'active')""",
                    (action, action, pid, registration, f"Plan {pid}"),
                )
                return f"/api/diagnosis/pause-actions/{action}"
            entry = self.completed_group_answer(conn, cid, run)
            conn.execute(
                """INSERT INTO chat_group_pause_proposals
                   (action_id, conversation_id, run_id, entry_id, plan_id, registration_id,
                    plan_name, expected_status, reason, snapshot)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 'fixture evidence', ?)""",
                (action, cid, run, entry, pid, registration, f"Plan {pid}", snapshot),
            )
        return f"/api/chat/conversations/{cid}/runs/{run}/pause-actions/{action}"

    @staticmethod
    def completed_group_answer(conn, cid, run, details="{}", status="completed"):
        conn.execute("INSERT INTO chat_groups (conversation_id, user_id, title) VALUES (?, 17, 'fixture')", (cid,))
        conn.execute("INSERT INTO chat_group_runs VALUES (?, ?, 'source-trace', ?)", (run, cid, status))
        return conn.execute(
            "INSERT INTO chat_group_entries (run_id, kind, content, details) VALUES (?, 'assistant', 'draft', ?)",
            (run, details),
        ).lastrowid

    def listing_proposal(self):
        cid, run = "same-sku-group", "same-sku-run"
        with self.write_connection() as conn:
            target = listing.seed_test_product(conn, 17)
            listing.seed_test_product(conn, 17, sku="OTHER-SKU-A2")
            original = listing.read_listing(conn, 17, **target)
            facts = listing.read_facts(conn, 17, **target)
            sales = listing.read_sales(conn, 17, *target.values(), *listing.TEST_BASELINE, *listing.TEST_CURRENT)
            refs = {name: f"{name}-artifact" for name in ("sales", "facts", "listing")}
            choices = [{"fact_id": fact["fact_id"], "text": fact["options"][1]} for fact in facts["facts"][:5]]
            draft = listing.build_proposal(original, facts, choices, sales=sales, artifact_refs=refs)
            evidence = {"kind": listing.KIND, "target": target, "proposal": draft,
                        "listing": original, "facts": facts, "metrics": sales, "artifacts": {
                            tool: {"artifact_id": refs[key]} for key, tool in (
                                ("listing", "get_listing_current"), ("facts", "get_listing_facts"),
                                ("sales", "get_listing_sales"),
                            )}}
            entry = self.completed_group_answer(conn, cid, run, json.dumps(evidence), status="running")
            action = listing.create_group_proposal(
                conn, SimpleNamespace(user_id=17, run_id=run, conversation_id=cid), entry, evidence,
            )
            self.assertTrue(action)
            conn.execute("UPDATE chat_group_runs SET status='completed' WHERE run_id=?", (run,))
        return f"/api/chat/conversations/{cid}/runs/{run}/listing-actions/{action}"

    async def committed_first(self, label, first_write, first, second):
        """Pause a real SQLite writer before its DML while another writer enters BEGIN."""
        tag = ContextVar("a2_transaction", default=None)
        connect = sqlite3.connect
        first_locked, second_begin, release = Event(), Event(), Event()
        sql_steps = []

        def traced_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            role = tag.get()
            if role is None:
                return conn

            def trace(statement):
                statement = " ".join(statement.upper().split())
                if statement == "BEGIN IMMEDIATE":
                    sql_steps.append([role, "BEGIN IMMEDIATE"])
                    if role == "second":
                        second_begin.set()
                if role == "first" and statement.startswith(first_write) and not first_locked.is_set():
                    sql_steps.append([role, "DML under writer lock"])
                    first_locked.set()
                    if not release.wait(8):
                        sql_steps.append([role, "trace wait expired"])
                if statement in ("COMMIT", "ROLLBACK"):
                    sql_steps.append([role, statement])

            conn.set_trace_callback(trace)
            return conn

        async def with_role(role, call):
            token = tag.set(role)
            try:
                return await call()
            finally:
                tag.reset(token)

        with patch("sqlite3.connect", side_effect=traced_connect):
            first_task = asyncio.create_task(with_role("first", first))
            second_task = None
            try:
                self.assertTrue(await asyncio.to_thread(first_locked.wait, 5), (label, sql_steps))
                second_task = asyncio.create_task(with_role("second", second))
                self.assertTrue(await asyncio.to_thread(second_begin.wait, 5), (label, sql_steps))
            finally:
                release.set()
                tasks = [first_task] if second_task is None else [first_task, second_task]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                self.races.append({"case": label, "steps": sql_steps,
                                   "outcomes": [getattr(result, "status_code", str(result)) for result in results]})
        self.assertIn(["first", "COMMIT"], sql_steps)
        self.assertNotIn(["first", "trace wait expired"], sql_steps)
        self.assertLess(sql_steps.index(["first", "DML under writer lock"]),
                        sql_steps.index(["second", "BEGIN IMMEDIATE"]))
        self.assertLess(sql_steps.index(["second", "BEGIN IMMEDIATE"]), sql_steps.index(["first", "COMMIT"]))
        return results

    def check_error(self, response, status, detail):
        self.assertEqual((response.status_code, response.json()["detail"]), (status, detail))

    async def test_metric_binding_prevents_orphan_in_actual_delete_route(self):
        self.bind_metric(501)
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])
        response = await self.delete(501)
        plans = self.rows("SELECT id FROM ad_plans WHERE id=501")
        bindings = self.rows("SELECT plan_id FROM plan_metric_bindings WHERE plan_id=501")
        violations = self.rows("PRAGMA foreign_key_check")
        self.assertEqual((response.status_code, response.json().get("detail")), (409, "plan_has_history"))
        self.assertEqual((plans, bindings, violations), ([{"id": 501}], [{"plan_id": 501}], []))

    async def test_history_refuses_delete_and_keeps_unbound_delete(self):
        diagnosis_pauses.register_sandbox_target(17, 502)
        self.proposal(503, "ordinary")
        self.proposal(504, "group")
        with self.write_connection() as conn:
            conn.execute(
                """INSERT INTO diagnosis_tasks
                   (user_id, task_id, plan_id, rule_id, baseline_start, baseline_end, current_start, current_end)
                   VALUES (17, 'task-only', 501, ?, ?, ?, ?, ?)""",
                (diagnosis_pauses.PAUSE_RULE_ID, *SCOPE["baseline"], *SCOPE["current"]),
            )
            conn.execute("INSERT INTO alerts (plan_id, user_id, message) VALUES (507, 17, 'retained')")
            conn.execute("INSERT INTO materials (plan_id, user_id, name) VALUES (508, 17, 'retained material')")
        for pid in (501, 503, 504, 507, 508):
            before = self.plan(pid)
            self.check_error(await self.delete(pid), 409, "plan_has_history")
            self.assertEqual(self.plan(pid), before)
        for pid in (502, 505):
            self.assertEqual((await self.delete(pid)).status_code, 200)
        self.assertEqual(self.rows("SELECT plan_id FROM diagnosis_sandbox_targets ORDER BY plan_id"),
                         [{"plan_id": 503}, {"plan_id": 504}])
        self.assertEqual((await self.archive(508)).status_code, 200)
        visible = (await self.call("GET", "/api/materials")).json()["data"]
        self.assertEqual([(row["plan_id"], row["name"]) for row in visible], [(508, "retained material")])
        self.assertEqual((await self.call("GET", "/api/materials", headers=self.other)).json()["data"], [])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])

    async def test_archive_lifecycle_and_visibility(self):
        first = await self.archive(501)
        self.assertEqual(first.status_code, 200, first.text)
        state = first.json()["data"]
        self.assertEqual((state["id"], state["status"]), (501, "paused"))
        self.assertTrue(state["archived_at"])
        self.assertEqual((await self.archive(501)).json()["data"], state)
        active = (await self.call("GET", "/api/plans")).json()["data"]
        all_owned = (await self.call("GET", "/api/plans?include_archived=true")).json()["data"]
        other_owned = (await self.call("GET", "/api/plans?include_archived=true", headers=self.other)).json()["data"]
        self.assertNotIn(501, {item["id"] for item in active})
        self.assertEqual(next(item["archived_at"] for item in all_owned if item["id"] == 501), state["archived_at"])
        self.assertNotIn(501, {item["id"] for item in other_owned})
        self.check_error(await self.status(501, "active"), 409, "plan_archived")
        self.check_error(await self.call("POST", "/api/plans/501/toggle"), 409, "plan_archived")
        self.assertEqual(self.plan(501)["archived_at"], state["archived_at"])
        unarchived = (await self.archive(501, False)).json()["data"]
        self.assertEqual((unarchived["status"], unarchived["archived_at"]), ("paused", None))
        restored = (await self.status(501, "active")).json()["data"]
        self.assertEqual((await self.status(501, "active")).json()["data"], restored)
        self.assertEqual(self.plan(501)["status"], "active")
        for expected in ("paused", "active"):
            self.assertEqual((await self.call("POST", "/api/plans/501/toggle")).status_code, 200)
            self.assertEqual(self.plan(501)["status"], expected)

    async def test_unauthenticated_and_foreign_mutations_are_neutral(self):
        self.bind_metric(501)
        self.assertEqual((await self.archive(501)).status_code, 200)
        before = self.rows("SELECT * FROM ad_plans ORDER BY id")
        new_owner = await self.login("owner")
        for operation in (self.archive, lambda pid, **opts: self.status(pid, "active", **opts), self.delete):
            foreign = await operation(501, headers=self.other)
            missing = await operation(9999, headers=self.other)
            self.assertEqual((foreign.status_code, foreign.json()), (404, missing.json()))
            self.assertEqual(missing.status_code, 404)
            self.assertEqual((await operation(501)).status_code, 401)
        self.assertEqual((await self.call("GET", "/api/plans?include_archived=true", headers=new_owner)).status_code, 200)
        self.assertEqual(self.rows("SELECT * FROM ad_plans ORDER BY id"), before)

    async def test_bind_and_delete_commit_in_both_orders(self):
        binding, deletion = await self.committed_first(
            "binding first", "INSERT INTO PLAN_METRIC_BINDINGS",
            lambda: asyncio.to_thread(self.bind_metric, 501), lambda: self.delete(501),
        )
        self.assertEqual(binding["plan_id"], 501)
        self.check_error(deletion, 409, "plan_has_history")
        deletion, binding = await self.committed_first(
            "delete first", "DELETE FROM AD_PLANS",
            lambda: self.delete(502), lambda: asyncio.to_thread(self.bind_metric, 502),
        )
        self.assertEqual(deletion.status_code, 200)
        self.assertIsInstance(binding, ValueError)
        self.assertEqual(self.rows("SELECT plan_id FROM plan_metric_bindings ORDER BY plan_id"), [{"plan_id": 501}])
        self.assertEqual(self.rows("SELECT id FROM ad_plans WHERE id IN (501,502) ORDER BY id"), [{"id": 501}])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])

    async def test_archive_and_explicit_enable_commit_in_both_orders(self):
        for pid in (501, 502):
            self.assertEqual((await self.status(pid, "paused")).status_code, 200)
        archive, enable = await self.committed_first(
            "archive before enable", "UPDATE AD_PLANS", lambda: self.archive(501), lambda: self.status(501, "active"),
        )
        self.assertEqual(archive.status_code, 200)
        self.check_error(enable, 409, "plan_archived")
        enable, archive = await self.committed_first(
            "enable before archive", "UPDATE AD_PLANS", lambda: self.status(502, "active"), lambda: self.archive(502),
        )
        self.assertEqual(enable.json()["data"]["status"], "active")
        self.assertEqual(archive.status_code, 200)
        for pid in (501, 502):
            plan = self.plan(pid)
            self.assertEqual(plan["status"], "paused")
            self.assertTrue(plan["archived_at"])

    async def test_archive_and_first_pause_approval_both_orders_and_unrelated(self):
        for lane, pids in (("ordinary", (501, 502, 503)), ("group", (504, 505, 506))):
            with self.subTest(lane=lane):
                rejected, approved, unrelated = pids
                blocked_path, replay_path, other_path = [self.proposal(pid, lane) for pid in pids]
                archive, approval = await self.committed_first(
                    f"{lane} archive first", "UPDATE AD_PLANS", lambda: self.archive(rejected),
                    lambda: self.call("POST", blocked_path + "/confirm"),
                )
                self.assertEqual(archive.status_code, 200)
                self.check_error(approval, 409, "plan_archived")
                self.assertEqual(self.receipts(lane), [])
                approval, archive = await self.committed_first(
                    f"{lane} approve first", "UPDATE AD_PLANS",
                    lambda: self.call("POST", replay_path + "/confirm"), lambda: self.archive(approved),
                )
                self.assertEqual((approval.status_code, archive.status_code), (200, 200))
                receipt = approval.json()["data"]
                self.assertEqual((await self.call("POST", replay_path + "/confirm")).json()["data"], receipt)
                self.assertEqual((await self.call("GET", replay_path)).json()["data"]["receipt"], receipt)
                self.assertEqual(self.receipts(lane), [{"action_id": receipt["action_id"], "receipt_id": receipt["receipt_id"]}])
                result = await self.call("POST", other_path + "/confirm")
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(self.plan(unrelated)["status"], "paused")
                self.assertIsNone(self.plan(unrelated)["archived_at"])
                self.assertEqual(len(self.receipts(lane)), 2)
                self.assertEqual((await self.call("GET", replay_path, headers=self.other)).status_code, 404)

    async def test_pause_receipt_failure_rolls_back_and_replay_is_unchanged(self):
        for lane, pid, table in (("ordinary", 501, "diagnosis_pause_receipts"),
                                 ("group", 502, "chat_group_pause_receipts")):
            with self.subTest(lane=lane):
                path = self.proposal(pid, lane)
                before = self.plan(pid)
                with self.write_connection() as conn:
                    conn.execute(f"""CREATE TRIGGER test_receipt_failure BEFORE INSERT ON {table}
                                      BEGIN SELECT RAISE(ABORT, 'synthetic receipt failure'); END""")
                self.assertEqual((await self.call("POST", path + "/confirm")).status_code, 503)
                self.assertEqual(self.plan(pid), before)
                self.assertEqual(self.receipts(lane), [])
                with self.write_connection() as conn:
                    conn.execute("DROP TRIGGER test_receipt_failure")
                first, second = await asyncio.gather(*(self.call("POST", path + "/confirm") for _ in range(2)))
                self.assertEqual((first.status_code, second.status_code), (200, 200))
                self.assertEqual(first.json(), second.json())
                self.assertEqual(self.plan(pid)["status"], "paused")
                self.assertEqual(len(self.receipts(lane)), 1)
                with self.write_connection() as conn:
                    conn.execute("UPDATE ad_plans SET user_id=18 WHERE id=?", (pid,))
                self.assertEqual((await self.call("GET", path)).status_code, 404)
                self.assertEqual((await self.call("POST", path + "/confirm")).status_code, 404)
                self.assertEqual(len(self.receipts(lane)), 1)

    async def test_same_sku_unbound_listing_remains_approvable(self):
        path = self.listing_proposal()
        self.assertEqual((await self.archive(510)).status_code, 200)
        products = "SELECT sku, version FROM listing_test_products ORDER BY sku"
        before = {row["sku"]: row["version"] for row in self.rows(products)}
        self.assertEqual(set(before), {listing.TEST_SKU, "OTHER-SKU-A2"})
        result = await self.call("POST", path + "/confirm")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((await self.call("POST", path + "/confirm")).json(), result.json())
        after = {row["sku"]: row["version"] for row in self.rows(products)}
        self.assertEqual(after, {**before, listing.TEST_SKU: before[listing.TEST_SKU] + 1})
        self.assertEqual(len(self.receipts("listing")), 1)
