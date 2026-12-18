"""Order request identities, failure boundaries, and receipts through the actual ASGI route."""

import asyncio
from collections import Counter
from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from requests import Response, Timeout

from backend.config.config import settings
from backend.database import database, listing_operations as listing, order_sales, orders
from backend.routes.amazon_orders import LWA_URL, ORDERS_URL, US_MARKETPLACE
from scripts import orders_import


SHOP, OTHER_SHOP, SKU = "ledger-fixture", "ledger-fixture-other", "LEDGER-SKU"
DAY = "2026-01-02"
FIRST_REV, NEXT_REV = "2026-01-03T10:00:00Z", "2026-01-04T10:00:00Z"
WINDOW = {"updated_after": "2026-01-01T00:00:00Z", "updated_before": "2026-01-06T00:00:00Z"}
EQUIVALENT = {"updated_before": "2026-01-06T08:00:00+08:00", "updated_after": "2025-12-31T19:00:00-05:00"}
DIFFERENT = dict(WINDOW, updated_before="2026-01-07T00:00:00Z")
FIXTURE = json.loads(Path(__file__).with_name("orders_amazon_fixture.json").read_text(encoding="utf-8"))
ACTIVE_CALL = ContextVar("a2_ledger_fixture_call")


def configuration(db, secret, shop):
    return {"DIAGNOSIS_SANDBOX_DB_PATH": str(db), "DIAGNOSIS_MYSQL_ENABLED": False,
            "JWT_SECRET": secret, "APP_STARTUP_MODE": "business", "PLAN_METRICS_DB_PATH": "",
            "LLM_PROVIDER": "mock", "AMAZON_ORDERS_SHOP_ID": shop,
            "AMAZON_LWA_CLIENT_ID": SecretStr("fixture-client"),
            "AMAZON_LWA_CLIENT_SECRET": SecretStr("fixture-secret"),
            "AMAZON_LWA_REFRESH_TOKEN": SecretStr("fixture-refresh")}


def order(units=3, revision=FIRST_REV):
    row = deepcopy(FIXTURE["pages"][0]["orders"][0])
    row.update(orderId="111-9999999-0000001", createdTime=f"{DAY}T09:00:00Z", lastUpdatedTime=revision)
    row["orderItems"][0]["product"]["sellerSku"] = SKU
    row["orderItems"][0]["quantityOrdered"] = units
    return row


def endpoint(shop):
    return f"/api/orders/shops/{orders.AMAZON}/{shop}/sync"


def transport_response(request, options, row):
    assert not options["allow_redirects"]
    location = request.url.partition("?")[0]
    if (request.method, location) == ("POST", LWA_URL):
        kind, payload = "token", FIXTURE["lwa"]
    elif (request.method, location) == ("GET", ORDERS_URL):
        kind, payload = "orders", {"orders": [row]}
    else:
        raise AssertionError(f"unexpected outbound route: {request.method}")
    response = Response()
    response.status_code = 200
    response._content = json.dumps(payload).encode()
    return kind, response


class LostResponse(Exception):
    pass


class OrderRequestLedgerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory(prefix="a203-"))).resolve()
        self.db = self.folder / "business.sqlite3"
        self.secret = "synthetic-only-a203-fixture-signing-secret-32"
        self.http = []
        self.upstream = []
        self.sql = []
        for name, value in configuration(self.db, self.secret, SHOP).items():
            self.enterContext(patch.object(settings, name, value))
        self.enterContext(patch("requests.sessions.Session.send", new=self.send))
        from fast_server import app

        self.app = app
        database.init_db()
        with self.writer() as conn:
            conn.executemany("INSERT INTO users (id, username, password) VALUES (?, ?, ?)",
                             [(uid, name, database.hash_password("synthetic-pass"))
                              for uid, name in ((17, "owner"), (18, "other"))])
        with closing(database.get_db()) as conn:
            for shop, name in ((SHOP, "owner"), (OTHER_SHOP, "other")):
                orders_import.provision(conn, orders.AMAZON, shop, name)
        with self.writer() as conn:
            for shop, uid in ((SHOP, 17), (OTHER_SHOP, 18)):
                listing.seed_test_product(conn, uid, shop_id=shop, marketplace_id=US_MARKETPLACE, sku=SKU)
                order_sales.register_site(conn, uid, orders.AMAZON, shop, US_MARKETPLACE, timezone="UTC",
                                          mappings=[(None, SKU)], coverage={
                                              "as_of": NEXT_REV, "reference": f"fixed-{shop}",
                                              "sha256": sha256(shop.encode()).hexdigest(), "days": {DAY: 1},
                                          })
        self.client = await self.enterAsyncContext(AsyncClient(transport=ASGITransport(app=app), base_url="http://test"))
        self.owner = await self.login("owner")
        self.other = await self.login("other")
        self.addCleanup(self.archive)

    @contextmanager
    def writer(self):
        with closing(database.get_db()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    async def login(self, name):
        response = await self.client.post("/api/login", json={"username": name, "password": "synthetic-pass"})
        self.assertEqual(response.status_code, 200)
        return response.json()["data"]["token"]

    def send(self, request, **options):
        label, row, on_send = ACTIVE_CALL.get()
        kind, response = transport_response(request, options, row)
        self.upstream.append({"label": label, "request": kind})
        replacement = on_send(kind) if on_send else None
        return response if replacement is None else replacement

    async def post(self, label, *, key="fixed-key", body=None, row=None, principal="owner", shop=SHOP,
                   on_send=None, lose=False):
        headers = {"Authorization": "Bearer " + getattr(self, principal)}
        if key is not None:
            headers["Idempotency-Key"] = key
        message = {"label": label, "endpoint": endpoint(shop), "principal": principal,
                   "key": key, "input": WINDOW if body is None else body}
        token = ACTIVE_CALL.set((label, order() if row is None else row, on_send))
        app = self.app

        async def drop_response(scope, receive, send):
            async def drop(message):
                if message["type"] == "http.response.start":
                    raise LostResponse(message["status"])
                await send(message)

            await app(scope, receive, drop)

        try:
            if lose:
                async with AsyncClient(transport=ASGITransport(app=drop_response), base_url="http://test") as client:
                    with self.assertRaises(LostResponse) as raised:
                        await client.post(endpoint(shop), headers=headers, json=message["input"])
                    self.http.append({**message, "status_at_send_boundary": raised.exception.args[0], "delivered": False})
            else:
                response = await self.client.post(endpoint(shop), headers=headers, json=message["input"])
                self.http.append({**message, "status": response.status_code, "body": response.json(),
                                  "retry_after": response.headers.get("Retry-After"), "delivered": True})
                return response
        finally:
            ACTIVE_CALL.reset(token)

    def record_sql(self, label, *, tracked=True):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            result = {}
            for table in ("order_ingestion_runs", "order_sales_inputs", "shop_orders", "listing_order_sales_snapshots",
                          "order_sales_publications", "order_sync_requests", "order_sync_attempts"):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                    result[table] = [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            result["foreign_key_check"] = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")]
            result["integrity_check"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
        self.sql.append({"label": label, **result})
        self.assertEqual(result["foreign_key_check"], [])
        self.assertEqual(result["integrity_check"], "ok")
        if tracked and "order_sync_attempts" in result:
            self.assertEqual(sum(row["lwa_dispatches"] for row in result["order_sync_attempts"]), self.counts()["token"])
            self.assertEqual(sum(row["orders_dispatches"] for row in result["order_sync_attempts"]), self.counts()["orders"])
            batches = {row["id"] for row in result["order_ingestion_runs"]}
            for request in result["order_sync_requests"]:
                stored = request["receipt"]
                if stored is not None:
                    self.assertEqual(json.loads(stored)["id"], request["batch_id"])
                    self.assertIn(request["batch_id"], batches)
        return result

    def archive(self):
        if name := os.environ.get("STOREPILOT_A2_ORDER_REQUEST_EVIDENCE"):
            path = Path(name) / f"{self._testMethodName}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"case": self.id(), "http": self.http, "upstream": self.upstream,
                                        "sql": self.sql}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def counts(self):
        return Counter(item["request"] for item in self.upstream)

    def assert_business(self, stage, runs, snapshots, positions):
        self.assertEqual(len(stage["order_ingestion_runs"]), runs)
        self.assertEqual(len(stage["listing_order_sales_snapshots"]), snapshots)
        self.assertEqual([row["sequence"] for row in stage["order_sales_publications"]], positions)

    async def test_canonical_replay_and_conflicting_input(self):
        first = await self.post("initial")
        before = self.record_sql("after initial commit")
        same = await self.post("canonical replay", body=EQUIVALENT, row=order(9))
        different = await self.post("same key different parameters", body=DIFFERENT)
        stranger = await self.post("unauthorized replay", principal="other")
        after = self.record_sql("after all replays")
        self.assertEqual((first.status_code, same.status_code, different.status_code, stranger.status_code),
                         (200, 200, 409, 404))
        self.assertEqual(first.content, same.content)
        self.assertEqual(dict(self.counts()), {"token": 1, "orders": 1})
        self.assertEqual(after, before)
        self.assert_business(after, 1, 1, [1])

    async def test_concurrent_replay_reports_in_progress_then_reads_original(self):
        entered, release = Event(), Event()

        def hold(kind):
            if kind == "orders":
                entered.set()
                assert release.wait(7), "concurrent response did not arrive"

        active = asyncio.create_task(self.post("first execution", on_send=hold))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            pending = await asyncio.wait_for(self.post("in progress"), 5)
            self.assertEqual(pending.status_code, 202)
            self.assert_business(self.record_sql("while upstream still in flight"), 0, 0, [])
        finally:
            release.set()
            initial = await active
        recovered = await self.post("committed result")
        self.assertEqual((initial.status_code, recovered.status_code), (200, 200))
        self.assertEqual(initial.content, recovered.content)
        self.assertEqual(dict(self.counts()), {"token": 1, "orders": 1})
        self.assert_business(self.record_sql("after first completion"), 1, 1, [1])

    async def test_replay_returns_pending_while_first_writer_has_uncommitted_order(self):
        entered, release = Event(), Event()
        real_import = order_sales.import_sync

        def held_import(*args, **kwargs):
            result = real_import(*args, **kwargs)
            entered.set()
            assert release.wait(7), "second HTTP request got held by the import transaction"
            return result

        with patch.object(order_sales, "import_sync", new=held_import):
            active = asyncio.create_task(self.post("order writes held uncommitted"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                pending = await asyncio.wait_for(self.post("concurrent same-key sees committed claim"), 3)
                self.assertEqual(pending.status_code, 202)
                self.assertGreater(int(pending.headers["Retry-After"]), 0)
                self.assertEqual(pending.json()["data"]["state"], "in_progress")
                self.assert_business(self.record_sql("reader sees committed ledger only"), 0, 0, [])
            finally:
                release.set()
                initial = await active
        recovered = await self.post("same-key reads completed import")
        self.assertEqual((initial.status_code, recovered.status_code), (200, 200))
        self.assertEqual(initial.content, recovered.content)
        self.assertEqual(dict(self.counts()), {"token": 1, "orders": 1})
        self.assert_business(self.record_sql("writer finished once"), 1, 1, [1])

    async def test_commit_survives_losing_http_response_before_first_byte(self):
        await self.post("drop HTTP response after transaction", lose=True)
        before = self.record_sql("independent read after transport loss")
        self.assertEqual(self.http[0]["status_at_send_boundary"], 200)
        response = await self.post("recover original receipt after loss", row=order(7, NEXT_REV))
        after = self.record_sql("after recovery")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["id"], before["order_ingestion_runs"][0]["id"])
        self.assertEqual(response.json(), {"code": 200, "data": json.loads(before["order_sync_requests"][0]["receipt"])})
        self.assertEqual(after, before)
        self.assertEqual(dict(self.counts()), {"token": 1, "orders": 1})

    async def test_refresh_reopens_intent_preserves_stable_revision_and_accepts_correction(self):
        initial = await self.post("initial keyed read", key="before")
        refresh = await self.post("explicit refresh unchanged", key="refresh")
        correction = await self.post("explicit refresh with correction", key="correction", row=order(7, NEXT_REV))
        replay = await self.post("old key after correction", key="before", row=order(7, NEXT_REV))
        self.assertEqual([r.status_code for r in (initial, refresh, correction, replay)], [200] * 4)
        self.assertEqual(len({r.json()["data"]["id"] for r in (initial, refresh, correction)}), 3)
        self.assertEqual(initial.content, replay.content)
        result = self.record_sql("after explicit refresh and real correction")
        self.assert_business(result, 3, 2, [1, 2])
        self.assertEqual([json.loads(row["series"])[DAY] for row in result["listing_order_sales_snapshots"]], [3, 7])
        self.assertEqual(dict(self.counts()), {"token": 3, "orders": 3})

    async def test_request_identity_scoped_to_account_shop_and_current_authorization(self):
        original = await self.post("original owner intent")
        with patch.object(settings, "AMAZON_ORDERS_SHOP_ID", OTHER_SHOP):
            other_scope = await self.post("same key valid for newly configured shop", principal="other", shop=OTHER_SHOP)
        with self.writer() as conn:
            conn.execute("DELETE FROM order_shop_access WHERE user_id=17 AND shop_id=?", (SHOP,))
        forbidden = await self.post("owner lost current shop grant")
        self.assertEqual((original.status_code, other_scope.status_code, forbidden.status_code), (200, 200, 404))
        self.assertNotEqual(original.content, other_scope.content)
        self.assertEqual(dict(self.counts()), {"token": 2, "orders": 2})
        self.assert_business(self.record_sql("after separate orders and grant removal"), 2, 2, [1, 2])

    async def test_handled_read_timeout_replays_original_failure_receipt(self):
        def interrupt(kind):
            if kind == "orders":
                raise Timeout("synthetic upstream read deadline")

        before = await self.post("network timeout returned to application", on_send=interrupt)
        after = await self.post("same-key timeout receipt replay")
        self.assertEqual((before.status_code, after.status_code), (502, 502))
        self.assertEqual(before.content, after.content)
        self.assertEqual(dict(self.counts()), {"token": 1, "orders": 1})
        self.assert_business(self.record_sql("timeout is a known failed read"), 1, 0, [])

    async def test_rate_limited_replay_preserves_original_retry_after(self):
        def throttled(kind):
            if kind == "orders":
                response = Response()
                response.status_code = 429
                response.headers["Retry-After"] = "23"
                return response
            return None

        first = await self.post("provider rate limit", on_send=throttled)
        repeat = await self.post("same key after provider rate limit")
        self.assertEqual((first.status_code, repeat.status_code), (429, 429))
        self.assertEqual((first.headers["Retry-After"], repeat.headers["Retry-After"]), ("23", "23"))
        self.assertEqual(first.content, repeat.content)
        self.assertEqual(dict(self.counts()), {"token": 1, "orders": 1})
        self.assert_business(self.record_sql("rate-limit receipt preserved"), 1, 0, [])

    async def test_revocation_after_lwa_blocks_order_dispatch_and_reply(self):
        def revoke(kind):
            if kind == "token":
                with self.writer() as conn:
                    conn.execute("DELETE FROM order_shop_access WHERE user_id=17 AND shop_id=?", (SHOP,))

        active = await self.post("grant revoked during token request", on_send=revoke)
        replay = await self.post("replay after revoked grant")
        self.assertEqual((active.status_code, replay.status_code), (404, 404))
        self.assertEqual(dict(self.counts()), {"token": 1})
        denied = self.record_sql("revocation prevents further dispatch and commit")
        self.assert_business(denied, 0, 0, [])
        self.assertIsNone(denied["order_sync_requests"][0]["receipt"])

    async def test_unkeyed_compatibility_keeps_repeated_reads_without_new_ledger_rows(self):
        first = await self.post("unkeyed first", key=None)
        second = await self.post("unkeyed repeat", key=None)
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertNotEqual(first.content, second.content)
        self.assertEqual(dict(self.counts()), {"token": 2, "orders": 2})
        result = self.record_sql("legacy unkeyed behavior", tracked=False)
        self.assert_business(result, 2, 1, [1])
        self.assertEqual((result["order_sync_requests"], result["order_sync_attempts"]), ([], []))

    def ledger_clock(self, epoch):
        return self.enterContext(patch("backend.database.order_sync_ledger._now", return_value=epoch))

    async def test_expired_takeover_fences_late_predecessor(self):
        clock = self.ledger_clock(2_000_000_000)
        entered, release = Event(), Event()

        def hold(kind):
            if kind == "orders":
                entered.set()
                assert release.wait(7), "replacement did not complete"

        old_request = asyncio.create_task(self.post("old executor holds unread response", row=order(19), on_send=hold))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            first = self.record_sql("old executor's confirmed database lease")
            clock.return_value = first["order_sync_requests"][0]["lease_until"] + 1
            replacement = await asyncio.wait_for(self.post("takeover uses a new read-only executor"), 5)
            self.assertEqual(replacement.status_code, 200, replacement.text)
            self.assert_business(self.record_sql("new executor committed before old one may return"), 1, 1, [1])
        finally:
            release.set()
            stale = await old_request
        replay = await self.post("replay winner receipt")
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(replay.content, replacement.content)
        result = self.record_sql("old completion cannot change current state")
        self.assert_business(result, 1, 1, [1])
        request, = result["order_sync_requests"]
        self.assertEqual((request["request_id"], request["generation"]),
                         (first["order_sync_requests"][0]["request_id"], 2))
        self.assertEqual([row["generation"] for row in result["order_sync_attempts"]], [1, 2])
        self.assertEqual(json.loads(result["listing_order_sales_snapshots"][0]["series"])[DAY], 3)
        self.assertEqual(dict(self.counts()), {"token": 2, "orders": 2})

    async def hard_exit(self, point, epoch):
        output = self.folder / f"{point}-{epoch}.txt"
        command = [sys.executable, "-B", "-X", "utf8", "-c",
                   "from tests.test_a2_order_request_ledger import crash_child; crash_child()"]
        args = {"db": str(self.db), "output": str(output), "mode": point,
                "secret": self.secret, "token": self.owner, "clock": epoch}
        completed = await asyncio.to_thread(subprocess.run, command, input=json.dumps(args),
                                             text=True, capture_output=True, timeout=20)
        self.http.append({"label": point, "endpoint": endpoint(SHOP), "key": "fixed-key", "input": WINDOW,
                          "process_exit": completed.returncode, "delivered": False})
        self.assertEqual(completed.returncode, {"in-upstream": 71, "precommit": 72}[point], completed.stderr)
        seen = output.read_text(encoding="utf-8").splitlines()
        self.assertEqual(seen, ["token", "orders"] + (["uncommitted"] if point == "precommit" else []))
        self.upstream.extend({"label": point, "request": value} for value in seen[:2])

    async def check_crash_and_takeover(self, point, epoch):
        clock = self.ledger_clock(epoch)
        await self.hard_exit(point, epoch)
        crashed = self.record_sql("fresh connection after actual process exit")
        self.assert_business(crashed, 0, 0, [])
        self.assertEqual(crashed["shop_orders"], [])
        request, = crashed["order_sync_requests"]
        self.assertIsNone(request["http_status"])
        self.assertIsNone(request["batch_id"])
        pending = await self.post("replay before lease expires")
        self.assertEqual(pending.status_code, 202)
        self.assertEqual(dict(self.counts()), {"token": 1, "orders": 1})
        clock.return_value = request["lease_until"] + 1
        completion = await self.post("same-key bounded takeover after lease expiry")
        self.assertEqual(completion.status_code, 200, completion.text)
        reopened = await self.post("read back the original intent's receipt")
        self.assertEqual(reopened.content, completion.content)
        clean = self.record_sql("after successful read-only reconciliation")
        self.assert_business(clean, 1, 1, [1])
        current, = clean["order_sync_requests"]
        self.assertEqual((current["request_id"], current["generation"], current["batch_id"]),
                         (request["request_id"], 2, completion.json()["data"]["id"]))
        self.assertEqual(dict(self.counts()), {"token": 2, "orders": 2})

    async def test_process_exit_during_upstream_preserves_unfinished_request(self):
        await self.check_crash_and_takeover("in-upstream", 2_000_000_100)

    async def test_process_exit_after_upstream_and_local_writes_rolls_back(self):
        await self.check_crash_and_takeover("precommit", 2_000_000_200)

    async def test_takeover_budget_stops_with_needs_review_without_recording_failure(self):
        from backend.database import order_sync_ledger

        epoch = 2_000_000_300
        clock = self.ledger_clock(epoch)
        for generation in range(1, order_sync_ledger.MAX_GENERATIONS + 1):
            await self.hard_exit("in-upstream", epoch)
            stage = self.record_sql(f"process exited on attempt {generation}")
            self.assert_business(stage, 0, 0, [])
            request, = stage["order_sync_requests"]
            self.assertEqual(request["generation"], generation)
            self.assertIsNone(request["receipt"])
            epoch = request["lease_until"] + 1
            clock.return_value = epoch
        exhausted = await self.post("after permitted takeovers are exhausted")
        continued = await self.post("remaining stopped on same replay key")
        self.assertEqual((exhausted.status_code, continued.status_code), (503, 503))
        self.assertEqual(exhausted.json()["data"]["state"], "needs_review")
        self.assertEqual(exhausted.content, continued.content)
        result = self.record_sql("exhausted read-only attempts need reconciliation")
        self.assert_business(result, 0, 0, [])
        self.assertEqual(result["order_sync_requests"][0]["state"], "needs_review")
        self.assertEqual(dict(self.counts()), {"token": order_sync_ledger.MAX_GENERATIONS,
                                             "orders": order_sync_ledger.MAX_GENERATIONS})


def crash_child():
    """Run one request in a real process and exit while it owns the attempt."""
    args = json.load(sys.stdin)
    for label, value in configuration(args["db"], args["secret"], SHOP).items():
        setattr(settings, label, value)
    from fast_server import app

    output = Path(args["output"])

    def append(value):
        with output.open("a", encoding="utf-8") as audit:
            audit.write(value + "\n")
            audit.flush()
            os.fsync(audit.fileno())

    def send(_, request, **options):
        kind, reply = transport_response(request, options, order(19))
        append(kind)
        if args["mode"] == "in-upstream" and kind == "orders":
            os._exit(71)
        return reply

    real_import = order_sales.import_sync

    def uncommitted(*values, **kwargs):
        real_import(*values, **kwargs)
        append("uncommitted")
        os._exit(72)

    async def run_child():
        headers = {"Authorization": "Bearer " + args["token"], "Idempotency-Key": "fixed-key"}
        with patch("requests.sessions.Session.send", new=send), patch(
            "backend.database.order_sync_ledger._now", return_value=args["clock"],
        ):
            if args["mode"] == "precommit":
                with patch.object(order_sales, "import_sync", new=uncommitted):
                    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                        await client.post(endpoint(SHOP), json=WINDOW, headers=headers)
            else:
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    await client.post(endpoint(SHOP), json=WINDOW, headers=headers)
        raise RuntimeError("origin finished without reaching the expected process-exit point")

    asyncio.run(run_child())
