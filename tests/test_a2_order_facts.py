"""Order fact transitions through the real sync and Listing confirmation routes."""

from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from requests import Response

from backend import observability
from backend.agent import background_inspection as worker
from backend.agent.operations_inspection import publication_draft
from backend.config.config import settings
from backend.database import database, listing_evidence, listing_operations as listing, order_sales, orders
from backend.routes.amazon_orders import LWA_URL, ORDERS_URL, US_MARKETPLACE
from scripts import orders_import


SHOP = "a2-source-us"
OTHER_SHOP = "a2-control-us"
UNMAPPED_SHOP = "a2-unmapped-us"
SKU = "A2-BASIC-SKU"
CONTROL = "A2-CONTROL-SKU"
DAY1, DAY2, MISSING = "2026-01-02", "2026-01-03", "2026-01-04"
REV1, REV2, REV3 = "2026-01-03T15:00:00Z", "2026-01-04T15:00:00Z", "2026-01-05T15:00:00Z"
WINDOW = {"updated_after": "2026-01-01T00:00:00Z", "updated_before": "2026-01-06T00:00:00Z"}
PUBLICATIONS = "/api/orders/sales/publications"


class OrderFactsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory(prefix="a2-order-facts-"))).resolve()
        self.db = root / "business.sqlite3"
        self.http = []
        self.sql = []
        self.sales_reads = []
        self.inspection = []
        self.fixture = json.loads((Path(__file__).parent / "orders_amazon_fixture.json").read_text(encoding="utf-8"))
        for name, value in {
            "DIAGNOSIS_SANDBOX_DB_PATH": str(self.db),
            "DIAGNOSIS_MYSQL_ENABLED": False,
            "JWT_SECRET": token_urlsafe(32),
            "APP_STARTUP_MODE": "business",
            "PLAN_METRICS_DB_PATH": "",
            "LLM_PROVIDER": "mock",
            "AMAZON_ORDERS_SHOP_ID": SHOP,
            "AMAZON_LWA_CLIENT_ID": SecretStr("fixture-client"),
            "AMAZON_LWA_CLIENT_SECRET": SecretStr("fixture-secret"),
            "AMAZON_LWA_REFRESH_TOKEN": SecretStr("fixture-refresh"),
        }.items():
            self.enterContext(patch.object(settings, name, value))
        self.enterContext(patch.object(observability, "TRACE_LOG_FILE", root / "trace.jsonl"))
        self.enterContext(patch.object(observability, "_traces", {}))
        self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("offline fixture")))
        from fast_server import app

        database.init_db()
        with self.writer() as conn:
            conn.executemany(
                "INSERT INTO users (id, username, password) VALUES (?, ?, ?)",
                [(uid, username, database.hash_password("synthetic-pass"))
                 for uid, username in ((17, "owner"), (18, "other"))],
            )
        with closing(database.get_db()) as conn:
            for shop, owner in ((SHOP, "owner"), (OTHER_SHOP, "other"), (UNMAPPED_SHOP, "owner")):
                orders_import.provision(conn, orders.AMAZON, shop, owner)
        with self.writer() as conn:
            for shop, uid, skus in ((SHOP, 17, (SKU, CONTROL)), (OTHER_SHOP, 18, (SKU,))):
                for sku in skus:
                    listing.seed_test_product(conn, uid, **self.target(shop, sku))
                order_sales.register_site(
                    conn, uid, orders.AMAZON, shop, US_MARKETPLACE, timezone="UTC",
                    mappings=[(None, sku) for sku in skus], coverage={
                        "as_of": REV3, "reference": f"a2-coverage-{shop}",
                        "sha256": sha256(f"cover-{shop}".encode()).hexdigest(),
                        "days": {DAY1: 1, DAY2: 2},
                    },
                )
        self.client = await self.enterAsyncContext(AsyncClient(transport=ASGITransport(app=app), base_url="http://test"))
        self.owner = await self.login("owner")
        self.other = await self.login("other")
        self.addCleanup(self.save_evidence)

    @contextmanager
    def writer(self):
        with closing(database.get_db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    @contextmanager
    def reader(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    @staticmethod
    def target(shop=SHOP, sku=SKU):
        return {"shop_id": shop, "marketplace_id": US_MARKETPLACE, "sku": sku}

    def save_evidence(self):
        if name := os.environ.get("STOREPILOT_A2_ORDER_FACTS_EVIDENCE"):
            target = Path(name) / f"{self._testMethodName}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(
                {"case": self.id(), "http": self.http, "sql": self.sql,
                 "sales_reads": self.sales_reads, "inspection": self.inspection},
                ensure_ascii=False, indent=2,
            ) + "\n", encoding="utf-8")

    async def login(self, username):
        reply = await self.client.post("/api/login", json={"username": username, "password": "synthetic-pass"})
        self.assertEqual(reply.status_code, 200)
        return {"Authorization": "Bearer " + reply.json()["data"]["token"]}

    async def call(self, method, path, label, *, principal="owner", **kwargs):
        reply = await self.client.request(method, path, headers=getattr(self, principal), **kwargs)
        self.record(label, method, path, reply, principal)
        return reply

    def record(self, label, method, path, reply, principal, **extra):
        self.http.append({"label": label, "method": method, "path": path, "principal": principal,
                          "status": reply.status_code, "body": reply.json(), **extra})

    def order(self, number, units, *, sku=SKU, day=DAY1, revision=REV1):
        row = deepcopy(self.fixture["pages"][0]["orders"][0])
        row.update(orderId=f"111-9999999-{number:07d}", createdTime=f"{day}T10:00:00Z", lastUpdatedTime=revision)
        row["orderItems"][0]["quantityOrdered"] = units
        row["orderItems"][0]["product"]["sellerSku"] = sku
        return row

    async def sync(self, label, rows, *, shop=SHOP, principal="owner", key=None, expect_replay=False):
        path = f"/api/orders/shops/{orders.AMAZON}/{shop}/sync"
        seen = []

        def send(_, request, **kwargs):
            self.assertFalse(kwargs["allow_redirects"])
            url = request.url.partition("?")[0]
            if url == LWA_URL:
                self.assertEqual(request.method, "POST")
                kind, body = "token", self.fixture["lwa"]
            else:
                self.assertEqual((url, request.method), (ORDERS_URL, "GET"))
                kind, body = "orders", {"orders": rows}
            seen.append(kind)
            reply = Response()
            reply.status_code = 200
            reply._content = json.dumps(body).encode("utf-8")
            return reply

        headers = getattr(self, principal)
        if key is not None:
            headers = {**headers, "Idempotency-Key": key}
        with patch.object(settings, "AMAZON_ORDERS_SHOP_ID", shop), patch(
            "requests.sessions.Session.send", new=send,
        ):
            reply = await self.client.post(path, headers=headers, json=WINDOW)
        self.record(label, "POST", path, reply, principal, upstream=seen, key=key,
                    normalized_input=[{"id": row["orderId"], "createdTime": row["createdTime"],
                                       "revision": row["lastUpdatedTime"], "items": row["orderItems"]} for row in rows])
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(seen, [] if expect_replay else ["token", "orders"])
        return reply.json()["data"]

    def rows(self, query, params=()):
        with self.reader() as conn:
            result = [dict(row) for row in conn.execute(query, params)]
        self.sql.append({"query": query, "params": params, "rows": result})
        return result

    def snapshots(self, shop=SHOP, sku=SKU):
        return self.rows(
            """SELECT s.version,s.snapshot_id,s.source_revision,s.series,p.publication_id,p.sequence,p.batch_id,p.evidence
               FROM listing_order_sales_snapshots s JOIN order_sales_publications p USING(snapshot_id)
               WHERE s.shop_id=? AND s.marketplace_id=? AND s.sku=? ORDER BY s.version""",
            (shop, US_MARKETPLACE, sku),
        )

    def batch_inputs(self, batch):
        return self.rows(
            """SELECT id,source,shop_id,order_id,source_updated_at,stored_updated_at,outcome,original,issues
               FROM order_sales_inputs WHERE batch_id=? ORDER BY id""", (batch["id"],),
        )

    def sales(self, start, end=None, *, comparison=False, shop=SHOP, sku=SKU):
        windows = ((DAY1, DAY1, start, end or start) if comparison else (None, None, start, end or start))
        with self.reader() as conn:
            result = listing.read_sales(conn, 18 if shop == OTHER_SHOP else 17, shop, US_MARKETPLACE, sku, *windows)
        self.assertIsNotNone(result)
        self.sales_reads.append(result)
        return result

    def assert_day(self, day, state, units, **target):
        window = self.sales(day, **target)["current"]
        actual_window = window.get("state", "missing" if window["units"] is None else "known")
        self.assertEqual((actual_window, window["units"]), (state, units))
        point = window["days"][0]
        actual_point = point.get("state", "missing" if point["units"] is None else "known")
        self.assertEqual((point["date"], actual_point, point["units"]), (day, state, units))
        self.assertEqual(window.get("unresolved_days", []), [day] if state == "unresolved" else [])

    async def publication(self, snapshot, label, *, principal="owner", status=200):
        reply = await self.call("GET", f"{PUBLICATIONS}/{snapshot['publication_id']}", label, principal=principal)
        self.assertEqual(reply.status_code, status, reply.text)
        if status == 200:
            data = reply.json()["data"]
            self.assertEqual(data["series"], json.loads(snapshot["series"]))
            self.assertEqual(data["evidence"], json.loads(snapshot["evidence"]))
            return data

    def unresolved(self, snapshot, *days):
        evidence = json.loads(snapshot["evidence"])
        if days:
            self.assertEqual(evidence.get("unresolved_days"), list(days))
            self.assertEqual(set(evidence["unresolved_inputs"]), set(days))
            self.assertTrue(all(evidence["unresolved_inputs"].values()))
            self.assertTrue(all(day not in json.loads(snapshot["series"]) for day in days))
        else:
            self.assertNotIn("unresolved_days", evidence)
            self.assertNotIn("unresolved_inputs", evidence)
        return evidence

    async def test_first_conflict_preserves_known_zero_and_missing(self):
        first = await self.sync("first revision in conflict", [self.order(1, 3), self.order(1, 5)], key="first-a2")
        inputs = self.batch_inputs(first)
        self.assertEqual([row["outcome"] for row in inputs], ["conflicting_revision", "conflicting_revision"])
        self.assertTrue(all(row["stored_updated_at"] is None for row in inputs))
        self.assertEqual(first["orders_written"], 0)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        versions = self.snapshots()
        self.assertEqual([row["version"] for row in versions], [1])
        await self.publication(versions[0], "first publication original")
        evidence = self.unresolved(versions[0], DAY1)
        self.assertEqual(sorted(evidence["unresolved_inputs"][DAY1]), sorted(row["id"] for row in inputs))
        self.assertEqual(json.loads(versions[0]["series"]), {DAY2: 0})
        self.assert_day(DAY1, "unresolved", None)
        self.assert_day(DAY2, "known", 0)
        self.assert_day(MISSING, "missing", None)
        merged = self.sales(DAY1, MISSING)["current"]
        self.assertEqual((merged["units"], merged["state"], merged["unresolved_days"]), (None, "unresolved", [DAY1]))
        await self.publication(versions[0], "unrelated user's exact original", principal="other", status=404)

    async def test_same_revision_one_side_and_refresh_do_not_resolve(self):
        original = await self.sync("first revision conflict", [self.order(1, 3), self.order(1, 5)], key="a2-same")
        before = self.snapshots()
        retry = await self.sync("same-key one-sided replay", [self.order(1, 3)], key="a2-same", expect_replay=True)
        self.assertEqual(retry, original)
        refresh = await self.sync("new-key one-sided refresh", [self.order(1, 5)], key="a2-refresh")
        late = await self.sync("late lower revision", [self.order(1, 4, revision="2026-01-03T13:00:00Z")])
        self.assertLess(retry["id"], refresh["id"])
        for batch in (retry, refresh, late):
            self.assertEqual(batch["orders_written"], 0)
            self.assertTrue(all(row["stored_updated_at"] is None for row in self.batch_inputs(batch)))
        self.assertEqual(self.snapshots(), before)
        self.assert_day(DAY1, "unresolved", None)
        corrected = await self.sync("unique higher revision", [self.order(1, 7, revision=REV2)], key="a2-corrected")
        self.assertEqual(corrected["orders_written"], 1)
        versions = self.snapshots()
        self.assertEqual(versions[:-1], before)
        self.assertEqual(versions[-1]["version"], 2)
        self.unresolved(versions[-1])
        self.assert_day(DAY1, "known", 7)
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_items"), [{"quantity": 7}])
        await self.publication(before[0], "historical conflict remains")
        await self.publication(versions[-1], "corrected publication")

    async def test_existing_value_cross_day_recovery_and_unrelated_scope(self):
        await self.sync("other store baseline", [self.order(1, 9)], shop=OTHER_SHOP, principal="other")
        await self.sync("known values", [self.order(1, 3), self.order(2, 8, sku=CONTROL)])
        before, other, control = self.snapshots(), self.snapshots(OTHER_SHOP), self.snapshots(sku=CONTROL)
        self.unresolved(before[0])
        self.assert_day(DAY1, "known", 3)
        conflict = await self.sync("conflict changes claimed sales day",
                                   [self.order(1, 4, day=DAY2, revision=REV2), self.order(1, 5, day=DAY2, revision=REV2)])
        self.assertEqual(conflict["orders_written"], 0)
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_items WHERE shop_id=? ORDER BY order_id", (SHOP,)),
                         [{"quantity": 3}, {"quantity": 8}])
        self.assertEqual(self.snapshots()[:1], before)
        self.unresolved(self.snapshots()[-1], DAY1, DAY2)
        self.assert_day(DAY1, "unresolved", None)
        self.assert_day(DAY2, "unresolved", None)
        corrected = await self.sync("higher cross-day correction", [self.order(1, 7, day=DAY2, revision=REV3)])
        self.assertEqual(corrected["orders_written"], 1)
        self.assertEqual([row["version"] for row in self.snapshots()], [1, 2, 3])
        self.assert_day(DAY1, "known", 0)
        self.assert_day(DAY2, "known", 7)
        self.assertEqual(self.snapshots(OTHER_SHOP), other)
        self.assertEqual(self.snapshots(sku=CONTROL), control)
        for scope, qty in (({"shop": OTHER_SHOP}, 9), ({"sku": CONTROL}, 8)):
            self.assert_day(DAY1, "known", qty, **scope)
        await self.publication(before[0], "old known original still readable")
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])

    async def test_unattributable_conflict_retains_raw_inputs_without_publication(self):
        await self.sync("mapped shop positive", [self.order(1, 9)])
        before = self.snapshots()
        conflict = await self.sync("no registered site or sku map", [self.order(1, 3), self.order(1, 5)], shop=UNMAPPED_SHOP)
        inputs = self.batch_inputs(conflict)
        self.assertEqual([(r["shop_id"], r["outcome"]) for r in inputs],
                         [(UNMAPPED_SHOP, "conflicting_revision")] * 2)
        self.assertTrue(all("unmapped_item" in json.loads(r["issues"]).values() for r in inputs))
        self.assertEqual(self.snapshots(UNMAPPED_SHOP), [])
        self.assertEqual(self.snapshots(), before)
        self.assert_day(DAY1, "known", 9)
        reply = await self.call("GET", f"/api/orders/shops/{orders.AMAZON}/{UNMAPPED_SHOP}/sales-imports/{conflict['id']}",
                                "read quarantined audit under current rights")
        self.assertEqual(reply.status_code, 200, reply.text)
        reply = await self.call("GET", f"/api/orders/shops/{orders.AMAZON}/{UNMAPPED_SHOP}/sales-imports/{conflict['id']}",
                                "out-of-scope audit", principal="other")
        self.assertEqual(reply.status_code, 404)

    def proposal(self, name):
        target = self.target()
        with self.writer() as conn:
            original, facts = listing.read_listing(conn, 17, **target), listing.read_facts(conn, 17, **target)
            sale = listing.read_sales(conn, 17, *target.values(), DAY1, DAY1, DAY2, DAY2)
            refs = {key: f"{name}-{key}" for key in ("sales", "facts", "listing")}
            choices = [{"fact_id": fact["fact_id"], "text": fact["options"][1]} for fact in facts["facts"][:5]]
            draft = listing.build_proposal(original, facts, choices, sales=sale, artifact_refs=refs)
            evidence = {"kind": listing.KIND, "target": target, "proposal": draft,
                        "listing": original, "facts": facts, "metrics": sale, "artifacts": {
                            tool: {"artifact_id": refs[key]} for key, tool in (
                                ("listing", "get_listing_current"), ("facts", "get_listing_facts"),
                                ("sales", "get_listing_sales"),
                            )}}
            conn.execute("INSERT INTO chat_groups (conversation_id,user_id,title) VALUES (?,17,'fixture')", (name,))
            conn.execute("INSERT INTO chat_group_runs VALUES (?,?,'trace-fixture','running')", (name, name))
            entry = conn.execute(
                "INSERT INTO chat_group_entries(run_id,kind,content,details) VALUES (?,'assistant','draft',?)",
                (name, json.dumps(evidence)),
            ).lastrowid
            action = listing.create_group_proposal(
                conn, SimpleNamespace(user_id=17, run_id=name, conversation_id=name), entry, evidence,
            )
            self.assertTrue(action)
            conn.execute("UPDATE chat_group_runs SET status='completed' WHERE run_id=?", (name,))
        return f"/api/chat/conversations/{name}/runs/{name}/listing-actions/{action}"

    async def test_unresolved_stops_inspection_and_first_approval(self):
        await self.sync("known comparison window", [self.order(1, 10), self.order(2, 3, day=DAY2)])
        action = self.proposal("pending")
        query = "SELECT sku,version FROM listing_test_products WHERE shop_id=? ORDER BY sku"
        receipt_query = "SELECT action_id,receipt_id FROM listing_change_receipts ORDER BY action_id"
        before = self.rows(query, (SHOP,))
        await self.sync("same revision disagrees with committed current window", [self.order(2, 5, day=DAY2)])
        self.assert_day(DAY2, "unresolved", None)
        sales = self.sales(DAY2, comparison=True)
        self.assertEqual(sales["baseline"]["units"], 10)
        self.assertFalse(listing_evidence.complete_sales(sales))
        self.assertIsNone(sales["current"]["units"])
        target = self.target()
        inputs = {"sales": sales, "threshold_pct": 10, "document_version": "fixture",
                  "listing": {}, "facts": {}, "report": {
                      "items": [], "coverage": [{"complete": True}], "report": {},
                      "window": [DAY2, DAY2], "rows": [],
                  }}
        authorize_draft = Mock(side_effect=AssertionError("unresolved evidence reached draft authorization"))
        answer = publication_draft(
            {"run_id": "frozen-inspection", "user_id": 17, "spec": {
                "publication": {"target": target}, "windows": [DAY1, DAY1, DAY2, DAY2],
                "statistics_date": "2026-01-05", "input_digest": "fixture",
            }}, inputs, "fixture-artifact", None, None, authorize_draft=authorize_draft,
        )
        self.inspection.append({"answer": answer, "draft_calls": authorize_draft.call_count})
        self.assertIsNone(answer["evidence"]["proposal"])
        self.assertTrue(any("未决" in gap and DAY2 in gap for gap in answer["evidence"]["gaps"]))
        authorize_draft.assert_not_called()
        blocked = await self.call("POST", action + "/confirm", "blocked first approval")
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(self.rows(query, (SHOP,)), before)
        self.assertEqual(self.rows(receipt_query), [])
        await self.sync("correct current window", [self.order(2, 4, day=DAY2, revision=REV2)])
        self.assert_day(DAY2, "known", 4)
        corrected = self.proposal("corrected")
        approved = await self.call("POST", corrected + "/confirm", "authorize corrected evidence")
        self.assertEqual(approved.status_code, 200, approved.text)
        after = self.rows(query, (SHOP,))
        self.assertEqual(after, [{**row, "version": row["version"] + (row["sku"] == SKU)} for row in before])
        receipt = self.rows(receipt_query)
        self.assertEqual(len(receipt), 1)
        await self.sync("conflict after completed approval", [self.order(2, 5, day=DAY2, revision=REV2)])
        self.assert_day(DAY2, "unresolved", None)
        replay = await self.call("POST", corrected + "/confirm", "replay committed receipt after conflict")
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["data"]["receipt"], approved.json()["data"]["receipt"])
        read = await self.call("GET", corrected, "authorized read of committed receipt after conflict")
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.json()["data"]["receipt"], approved.json()["data"]["receipt"])
        denied = await self.call("GET", corrected, "foreign user cannot read committed receipt", principal="other")
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(self.rows(query, (SHOP,)), after)
        self.assertEqual(self.rows(receipt_query), receipt)

    async def test_worker_delivers_conflict_and_only_advances_cursor_for_outside_window(self):
        outside = "2026-01-01"
        with self.writer() as conn:
            order_sales.register_site(
                conn, 17, orders.AMAZON, SHOP, US_MARKETPLACE, timezone="UTC",
                mappings=[(None, SKU)], coverage={
                    "as_of": "2026-01-05T18:00:00Z", "reference": "a2-subscription-coverage",
                    "sha256": sha256(b"subscription-coverage").hexdigest(),
                    "days": {outside: 1, DAY1: 2, DAY2: 3},
                },
            )
        group = await self.call("POST", "/api/chat/conversations", "create subscription group", json={"title": "A2 facts"})
        group_path = "/api/chat/conversations/" + group.json()["data"]["conversation_id"]
        self.enterContext(patch.dict(os.environ, {"STOREPILOT_BACKGROUND_MODEL": "fixture-model"}))
        subscription = await self.call(
            "POST", group_path + "/background-inspections/subscriptions", "register real subscription",
            json={**self.target(), "source": orders.AMAZON, "windows": [DAY1, DAY1, DAY2, DAY2],
                  "allow_listing_proposal": True},
        )
        self.assertEqual(subscription.status_code, 201, subscription.text)
        sub_id = subscription.json()["data"]["subscription_id"]
        cursor = "SELECT order_after,report_after,order_basis FROM inspection_subscriptions WHERE subscription_id=?"
        deliveries = """SELECT kind,position,event_id,outcome,run_id FROM inspection_subscription_deliveries
                        WHERE subscription_id=? ORDER BY position"""
        runs = """SELECT r.run_id,r.status,b.finalized FROM chat_group_runs r
                  JOIN background_inspections b USING(run_id) ORDER BY r.run_id"""
        self.assertEqual(self.rows(cursor, (sub_id,)), [{"order_after": 0, "report_after": 0, "order_basis": None}])
        provider = Mock()

        class EndPoll(Exception):
            pass

        def poll_once():
            iterations = iter((True,))

            def before_poll():
                if next(iterations, None) is None:
                    raise EndPoll

            with patch.object(worker.ProviderFactory, "create", return_value=provider), self.assertRaises(EndPoll):
                worker.serve(on_poll=before_poll)

        await self.sync("publish only unresolved in-window order", [self.order(1, 3), self.order(1, 5)])
        first = self.snapshots()[-1]
        poll_once()
        accepted = self.rows(deliveries, (sub_id,))
        self.assertEqual(len(accepted), 1)
        self.assertEqual((accepted[0]["kind"], accepted[0]["position"], accepted[0]["outcome"]),
                         ("order", first["sequence"], "accepted"))
        self.assertEqual(accepted[0]["event_id"], first["publication_id"])
        run_id = accepted[0]["run_id"]
        self.assertTrue(run_id)
        terminal = self.rows(runs)
        self.assertEqual(terminal, [{"run_id": run_id, "status": "completed", "finalized": 1}])
        read = await self.call("GET", f"{group_path}/runs/{run_id}/evidence", "read worker result")
        self.assertEqual(read.status_code, 200, read.text)
        self.assertIsNone(read.json()["data"]["proposal"])
        first_cursor = self.rows(cursor, (sub_id,))[0]
        self.assertEqual((first_cursor["order_after"], first_cursor["report_after"]), (first["sequence"], 0))
        self.assertTrue(first_cursor["order_basis"])

        detail = self.order(2, 6, day=outside, revision=REV2)
        initial = await self.sync("same SKU change outside both windows", [detail], key="outside-repeat")
        latest = self.snapshots()[-1]
        self.assertGreater(latest["sequence"], first["sequence"])
        self.assertEqual(json.loads(latest["series"])[outside], 6)
        self.assertEqual(self.unresolved(latest, DAY1)["unresolved_inputs"],
                         json.loads(first["evidence"])["unresolved_inputs"])
        poll_once()
        final = self.rows(deliveries, (sub_id,))
        self.assertEqual(final, [*accepted, {"kind": "order", "position": latest["sequence"],
                                            "event_id": latest["publication_id"], "outcome": "outside_window",
                                            "run_id": None}])
        final_cursor = [{**first_cursor, "order_after": latest["sequence"]}]
        self.assertEqual(self.rows(cursor, (sub_id,)), final_cursor)
        self.assertEqual(self.rows(runs), terminal)

        repeated = await self.sync("network replay still keeps business state stable", [detail], key="outside-repeat",
                                   expect_replay=True)
        self.assertEqual(repeated, initial)
        poll_once()
        self.assertEqual(self.snapshots()[-1], latest)
        self.assertEqual(self.rows(deliveries, (sub_id,)), final)
        self.assertEqual(self.rows(cursor, (sub_id,)), final_cursor)
        self.assertEqual(self.rows(runs), terminal)
        self.assertEqual(self.rows("SELECT action_id FROM listing_change_proposals"), [])
        self.assertEqual(provider.mock_calls, [])
