"""Cold-restore the full SQLite application with deterministic, synthetic data."""

import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
from secrets import token_urlsafe
import shutil
import socket
import sqlite3
import subprocess
import sys
from threading import Thread
from time import monotonic, perf_counter, sleep
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx

from scripts.sqlite_store_backup import (
    BUSINESS, METRICS, backup, dumps, files, read_sqlite, restore, sha, sqlite_inventory, verify, write_json,
)


CHAT = "/api/chat/stream"
GROUP = "/api/chat/conversations"
OWNER, OTHER = 17, 18
PASSWORD = "demo-password"  # Synthetic fixture only.
KNOWLEDGE = "/api/knowledge/chunks/r6-rule"
PRODUCT = "/api/product-evidence/chunks/"
ORDER = "/api/orders/shops/olist-v2/r6-shop/orders/r6-order"
FIXED_MODEL = "fixed-t45-three-sku"
REVIEW_TEXT = "R6 合成跨窗复核，覆盖计划 #101 和 #102。"
REVIEW = {"review_status": "completed", "gap": [], "scope": {"plan_ids": [101, 102], "rule": "r6-fixture"},
          "metrics": [{"plan_id": 101}, {"plan_id": 102}],
          "details": [{"id": 101}], "missing_detail_plan_ids": [], "failed_detail_plan_ids": [], "rule": {}}


def sql(path, query, params=()):
    with closing(read_sqlite(path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(query, params)]


def change(path, query, params=()):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(query, params)


def environment(root, secret):
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "AD_OFFLINE_ACCEPTANCE": "1",
            "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "ANONYMIZED_TELEMETRY": "False",
            "API_KEY": "", "DEEPSEEK_API_KEY": "", "OPENAI_API_KEY": "", "GLM_API_KEY": "",
            "AMAZON_ORDERS_SHOP_ID": "", "AMAZON_LWA_CLIENT_ID": "", "AMAZON_LWA_CLIENT_SECRET": "",
            "AMAZON_LWA_REFRESH_TOKEN": "", "APP_STARTUP_MODE": "business", "LLM_PROVIDER": "mock",
            "JWT_SECRET": secret, "DIAGNOSIS_MYSQL_ENABLED": "0", "DIAGNOSIS_MYSQL_PAUSE_ENABLED": "0",
            "MYSQL_CHAT_MEMORY_ROOT": "", "DIAGNOSIS_SANDBOX_DB_PATH": str(root / BUSINESS),
            "PLAN_METRICS_DB_PATH": str(root / METRICS), "RAG_DB_PATH": str(root / "knowledge"),
            "STOREPILOT_GROUP_INFLIGHT": "8:16", "STOREPILOT_BACKGROUND_MODEL": FIXED_MODEL,
            "PRODUCT_RERANK_ENABLED": "0"}
    env.pop("STOREPILOT_STARTS_PER_SECOND", None)
    return env


def app_logging(directory):
    from backend import observability

    directory.mkdir(exist_ok=True)
    for attribute, filename in (("TRACE_LOG_FILE", "traces.jsonl"), ("FUNC_LOG_FILE", "functions.jsonl"),
                                ("ERROR_LOG_FILE", "errors.jsonl"), ("PRODUCT_RERANK_LATE_FILE", "rerank.jsonl")):
        setattr(observability, attribute, directory / filename)


def seed(root, scratch):
    from backend.database import chat_groups, chat_storage, database, listing_operations as listing, orders
    from backend.memory import conversation_memory, memory_manager
    from backend.rag import product_evidence, rag_knowledge
    from backend.rag.review_rule_demo import seed_review_rules
    from scripts import accept_search_terms as search, task45_t3_fixture
    from scripts.eval_review_retrieval import FixedReviewEmbedding
    from scripts.product_evidence import FIXTURES, import_pack
    from tests.home_diagnosis_server import prepare_pause_sandbox
    from tests.test_product_evidence import FixedEmbedding

    prepare_pause_sandbox(scratch)
    shutil.copyfile(scratch / "synthetic.sqlite3", root / METRICS)
    database.settings.PLAN_METRICS_DB_PATH = str(root / METRICS)
    shutil.copytree(FIXTURES / "sources", root / "product-sources" / "sources")
    shutil.copyfile(FIXTURES / "manifest.json", root / "product-sources" / "manifest.json")
    with closing(database.get_db()) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        for product in task45_t3_fixture.source("base"):
            target = product["target"]
            listing.seed_test_product(conn, OWNER, **target)
            scope = product_evidence._scope(target)
            conn.execute("UPDATE listing_test_products SET version=?,title=?,bullets=?,price_cents=?,inventory_units=? "
                         "WHERE shop_id=? AND marketplace_id=? AND sku=?",
                         (product["listing_version"], product["title"], json.dumps(product["bullets"]),
                          product["price_cents"], product["inventory_units"], *scope))
            conn.execute("UPDATE listing_test_sales SET version=?,series=? WHERE shop_id=? AND marketplace_id=? AND sku=?",
                         (product["sales_version"], json.dumps(product["series"]), *scope))
            conn.execute("UPDATE listing_test_facts SET version=?,facts=? WHERE shop_id=? AND marketplace_id=? AND sku=?",
                         (product["facts_version"], json.dumps(product["facts"]), *scope))
        listing.seed_test_product(conn, OWNER, current_end=(datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)).isoformat())
        search_db = scratch / "search.sqlite3"
        with patch.object(database.settings, "DIAGNOSIS_SANDBOX_DB_PATH", str(search_db)):
            search.seed(database, json.loads((search.FIXTURES / "frozen.json").read_bytes()), PASSWORD)
        conn.execute("ATTACH DATABASE ? AS search", (str(search_db),))
        for table in ("listing_test_shops", "listing_test_products", "listing_test_facts", "search_term_ad_groups",
                      "search_term_amazon_membership"):
            conn.execute(f"INSERT INTO main.{table} SELECT * FROM search.{table}")
        for shop in ((orders.OLIST, "r6-shop"), (orders.AMAZON, "r6-fbm")):
            conn.execute("INSERT INTO order_shops VALUES (?,?)", shop)
            conn.execute("INSERT INTO order_shop_access VALUES (?,?,?)", (*shop, OWNER))
            when = "2026-10-01T00:00:00Z"
            item = orders.Item("r6-line", "SP-LUNCH", "r6-product", 2, None)
            order = orders.Order("r6-order", "delivered", when, when, None, None, False, (item,))
            written = orders.write_orders(conn, *shop, (order,), synced_at=when)
            orders.record_run(conn, *shop, "synthetic-import", written=written)
            orders.record_run(conn, *shop, "synthetic-failure", error_code="fixed_upstream_failure")
        # Exercise a deleted high ID and older SQL tables without introducing an external account.
        conn.execute("INSERT INTO ad_accounts(id,account_name,platform,user_id) VALUES (51,'R6 ads','synthetic',17)")
        conn.execute("UPDATE ad_plans SET account_id=51 WHERE id IN (101,102)")
        conn.execute("INSERT INTO daily_reports(id,report_date,user_id) VALUES (1200,'2026-10-01',17)")
        conn.execute("DELETE FROM daily_reports WHERE id=1200")
        conn.execute("INSERT INTO daily_reports(id,report_date,impressions,clicks,user_id) VALUES (71,'2026-10-01',300,27,17)")
        conn.execute("INSERT INTO decision_logs(user_id,category,suggestion) VALUES (17,'r6-fixture','R6 synthetic suggestion')")
        conn.execute("INSERT INTO materials(name,user_id) VALUES ('r6 synthetic',17)")
        conn.execute("INSERT INTO messages(user_id,role,content) VALUES (17,'user','R6 synthetic retired message')")
        conn.execute("INSERT INTO operation_logs(user_id,action,detail) VALUES (17,'r6-fixture','synthetic')")
        conn.execute("INSERT INTO alerts(type,message,level,user_id) VALUES ('fixture','R6 旧告警','info',17)")
        conn.execute("INSERT INTO alerts(type,message,level,user_id,plan_id,ctr_check_key,ctr_check_evidence) "
                     "VALUES ('ctr','R6 绑定告警','warning',17,102,'r6-ctr-key','{}')")

    with patch.object(product_evidence, "BGEEmbedding", FixedEmbedding), closing(database.get_db()) as conn:
        import_pack(conn, root / "product-sources" / "manifest.json", seed=True)
        product_evidence.activate(conn, {"shop_id": "evidence-main", "marketplace_id": "US", "sku": "METRO-500"},
                                  "v2")
        with conn:
            conn.execute("UPDATE listing_test_shops SET user_id=17 WHERE shop_id='evidence-main'")

    user_message = chat_storage.save_message(OWNER, "user", "R6 比较两个计划", 1, "r6-history")
    assistant_message = chat_storage.save_message(OWNER, "assistant", REVIEW_TEXT, 1, "r6-history",
                                                  user_message_id=user_message, review_receipt=REVIEW)
    with patch.object(rag_knowledge, "BGEEmbedding", FixedReviewEmbedding):
        knowledge = rag_knowledge.get_rag_knowledge()
        seed_review_rules(knowledge)
        knowledge.add_text("R6 固定知识原文：保留证据引用。", {"source": "r6"}, "r6-rule")
    with patch.object(conversation_memory, "BGEEmbedding", FixedReviewEmbedding):
        conversation_memory.store_conversation(OWNER, "R6 比较两个计划", REVIEW_TEXT,
                                               user_message_id=user_message, assistant_message_id=assistant_message)
    memory_manager.update_business_memory(OWNER, "decision", {"text": "R6 固定经营记忆"})
    history_group = chat_groups.create(OWNER, "R6 复核历史")["conversation_id"]
    review_request = "R6 已提交跨窗复核"
    identity = chat_groups.RunRequest.from_payload("group_chat", "r6-review", {"message": review_request,
                                                                             "listing_operations": None})
    run, _ = chat_groups.accept(OWNER, history_group, "r6-review-trace", review_request, 1, identity=identity)
    run.save_reply(REVIEW_TEXT, 1, evidence=REVIEW)
    write_json(scratch / "review.json", {"group": history_group, "run": run.run_id, "request": review_request})


def serve(root, port, profile):
    """Run the actual lifespan and application over loopback with offline test doubles."""
    from contextvars import ContextVar
    import faulthandler
    from types import SimpleNamespace
    import uvicorn
    from backend.agent.llm_provider import ProviderFactory
    from backend.agent.tests.test_plan_metrics_flow import PlanMetricsDiagnosisModel
    from backend.memory import conversation_memory
    from backend.rag import product_evidence, rag_knowledge
    from scripts.accept_search_terms import FIXTURES, Replay
    from scripts.eval_review_retrieval import FixedReviewEmbedding
    from tests.test_listing_workgroup import ListingModel
    from tests.test_product_evidence import FixedEmbedding

    app_logging(root)
    default_mode = "diagnosis" if profile in {"seed", "mysql-diagnosis"} else "deny"
    active = ContextVar("r6_fixture_model", default=default_mode)
    models = {"diagnosis": PlanMetricsDiagnosisModel(), "listing": ListingModel(),
              "search": Replay(json.loads((FIXTURES / "frozen.json").read_bytes()))}

    def create(**payload):
        mode = active.get()
        messages = payload.get("messages") or []
        if profile == "seed" and len(messages) > 1 and messages[1].get("content") == models["search"].contract["question"]:
            mode = "search"
        with (root / "fixed-model.jsonl").open("a", encoding="utf-8") as out:
            out.write(dumps({"profile": mode, "stream": bool(payload.get("stream"))}) + "\n")
        if mode not in models:
            raise AssertionError("Unexpected model call during recovery read or same-key replay")
        try:
            return models[mode].chat.completions.create(**payload)
        except Exception:
            import traceback
            traceback.print_exc()
            raise

    provider = SimpleNamespace(name="Mock", model="r6-fixed", chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with ExitStack() as stack:
        stack.enter_context(patch.object(ProviderFactory, "create", return_value=provider))
        stack.enter_context(patch.object(product_evidence, "BGEEmbedding", FixedEmbedding))
        stack.enter_context(patch.object(rag_knowledge, "BGEEmbedding", FixedReviewEmbedding))
        stack.enter_context(patch.object(conversation_memory, "BGEEmbedding", FixedReviewEmbedding))
        if profile.startswith("mysql"):
            connect = sqlite3.connect
            metrics_uri = Path(os.environ["PLAN_METRICS_DB_PATH"]).as_uri() + "?mode=ro"

            def metrics_only(file, *args, **kwargs):
                if file != metrics_uri or not kwargs.get("uri"):
                    (root / "sqlite-denied.txt").write_text("Unexpected SQLite access\n", encoding="utf-8")
                    raise AssertionError("MySQL route tried to open SQLite business storage")
                with (root / "sqlite-reads.log").open("a", encoding="utf-8") as stream:
                    stream.write("read-only metrics artifact\n")
                return connect(file, *args, **kwargs)

            stack.enter_context(patch.object(sqlite3, "connect", metrics_only))
        from fast_server import app

        async def wire(scope, receive, send):
            headers = dict(scope.get("headers", []))
            mode = headers.get(b"x-r6-fixture", default_mode.encode()).decode() if profile == "seed" else default_mode
            token = active.set(mode)
            try:
                await app(scope, receive, send)
            finally:
                active.reset(token)

        service = uvicorn.Server(uvicorn.Config(wire, host="127.0.0.1", port=port, lifespan="on", access_log=False))

        def shutdown():
            sys.stdin.readline()
            service.should_exit = True

        if os.getenv("R6_SHUTDOWN_PIPE") == "1":
            Thread(target=shutdown, daemon=True).start()
            faulthandler.dump_traceback_later(40)
        try:
            service.run()
        finally:
            faulthandler.cancel_dump_traceback_later()


@contextmanager
def server(root, log, env, profile):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    started = perf_counter()
    with log.open("wb") as stream:
        child = subprocess.Popen([sys.executable, "-u", "-B", "-X", "utf8", "-m", __spec__.name, "serve", str(root),
                                  str(port), profile], env={**env, "R6_SHUTDOWN_PIPE": "1"}, stdin=subprocess.PIPE,
                                 stdout=stream, stderr=subprocess.STDOUT)
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=35, trust_env=False) as client:
                deadline = monotonic() + 35
                last = None
                while child.poll() is None and monotonic() < deadline:
                    try:
                        probe = client.get("/api/ready", timeout=1)
                        if probe.status_code == 200:
                            break
                        last = (probe.status_code, probe.text[:200])
                    except httpx.TransportError as error:
                        last = str(error)
                    sleep(0.1)
                else:
                    raise RuntimeError(f"Loopback server failed readiness: {log}, exit={child.poll()}, last={last}")
                yield client, {"pid": child.pid, "port": port, "ready_seconds": round(perf_counter() - started, 3)}
        finally:
            if child.poll() is None:
                child.stdin.write(b"stop\n")
                child.stdin.flush()
                try:
                    child.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            child.stdin.close()
        if child.returncode != 0:
            raise RuntimeError(f"Loopback server exited {child.returncode}: {log}")


def call(client, method, url, *, headers=None, status=200, **kwargs):
    response = client.request(method, url, headers=headers, **kwargs)
    assert response.status_code == status, (method, url, response.status_code, response.text[:900])
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    return response.json()


def login(client, username):
    response = call(client, "POST", "/api/login", json={"username": username, "password": PASSWORD})
    return {"Authorization": "Bearer " + response["data"]["token"]}


def group(client, owner, title):
    return GROUP + "/" + call(client, "POST", GROUP, headers=owner, status=201, json={"title": title})["data"]["conversation_id"]


def fixture_http(client, owner, review):
    from backend.database.diagnosis_pauses import PAUSE_RULE_ID
    from scripts import accept_search_terms as search, task45_t3_fixture
    from tests.test_listing_workgroup import MESSAGE

    probes = {"committed": [], "pending": []}
    for position, (plan, days) in enumerate(((101, (1, 2)), (102, (3, 4)))):
        windows = {k: {"start_date": f"2026-10-{day:02}", "end_date": f"2026-10-{day:02}"}
                   for k, day in zip(("baseline", "current"), days)}
        events = call(client, "POST", CHAT, headers={**owner, "x-r6-fixture": "diagnosis"},
                      json={"diagnosis": {"plan_id": str(plan) if position == 0 else plan, "rule_id": PAUSE_RULE_ID, **windows}})
        done = events[-1]
        assert done["type"] == "done", done
        probes["pending"].append(f"/api/diagnosis/tasks/{done['task_id']}")
        if position == 0:
            assert "pause_proposal" in done, events
            action = f"/api/diagnosis/review-proposals/{done['review_proposal']['action_id']}/confirm"
            confirmed = call(client, "POST", action, headers=owner)["data"]
            probes["committed"].append(f"/api/diagnosis/reviews/{confirmed['review_id']}")
            pause = f"/api/diagnosis/pause-actions/{done['pause_proposal']['action_id']}"
            call(client, "POST", pause + "/confirm", headers=owner)
            probes["committed"].append(pause)

    replays = []
    first_action = None
    for number in range(2):
        base = group(client, owner, f"R6 Listing {number}")
        body = {"conversation_id": base.rsplit("/", 1)[-1], "message": MESSAGE, "listing_operations": True}
        key = f"r6-listing-{number}"
        done = call(client, "POST", CHAT, headers={**owner, "x-r6-fixture": "listing", "Idempotency-Key": key}, json=body)[-1]
        assert done["type"] == "done", done
        history = call(client, "GET", base + "/history", headers=owner)["data"]
        entry = next(item for item in history["entries"] if item["kind"] == "assistant")
        assert entry["listing_actions"], (number, entry)
        action_id = entry["listing_actions"][0]["action_id"]
        run = f"{base}/runs/{done['run_id']}"
        action = f"{run}/listing-actions/{action_id}"
        probes["pending" if number else "committed"].extend((action, run + "/evidence"))
        if not number:
            first_action = action
        replays.append({"endpoint": CHAT, "body": body, "key": key, "run": done["run_id"], "status": "completed"})
    call(client, "POST", first_action + "/confirm", headers=owner)

    base = group(client, owner, "R6 搜索词") + "/search-terms"
    fixture = search.FIXTURES / "amazon-daily.xlsx"
    report = call(client, "POST", base + "/reports", params={"filename": fixture.name, "shop_id": "search-terms-test"},
                  headers=owner, status=201,
                  content=fixture.read_bytes())["report"]
    body = {"import_id": report["import_id"], "sku": "SP-LUNCH",
            "message": json.loads((search.FIXTURES / "frozen.json").read_bytes())["question"]}
    run = call(client, "POST", base + "/runs", headers={**owner, "x-r6-fixture": "search", "Idempotency-Key": "r6-search"}, json=body)
    replays.append({"endpoint": base + "/runs", "body": body, "key": "r6-search", "run": run["run_id"], "status": "completed"})
    probes["committed"].extend((base + "/reports/" + report["import_id"], f"{base}/runs/{run['run_id']}/items/1"))
    replays.append({"endpoint": CHAT, "body": {"message": review["request"], "conversation_id": review["group"]},
                    "key": "r6-review", "run": review["run"], "status": "completed"})
    bg = []
    for state in ("running", "failed"):
        url = group(client, owner, f"R6 后台 {state}") + "/background-inspections"
        body = {"message": task45_t3_fixture.QUESTION}
        key = "r6-bg-" + state
        run_id = call(client, "POST", url, status=202, headers={**owner, "Idempotency-Key": key}, json=body)["data"]["run_id"]
        bg.append({"url": url, "body": body, "key": key, "run": run_id, "state": state})
    return {"probes": probes, "replays": replays, "background": bg, "confirmed_listing": first_action}


def prepare_interrupted(root, state):
    from backend.agent import background_inspection as worker, listing_run
    from backend.database import background_inspections as storage, chat_groups, listing_operations as listing
    from backend.database import database
    from backend.observability import start_trace

    for bg in state["background"]:
        trace = start_trace(source="background_inspection")
        with worker.executor_lock(worker._lock_directory(), bg["run"]) as locked:
            assert locked
            job = storage.claim(bg["run"], "r6-source-executor", trace)
            if bg["state"] == "failed":
                storage.finish(job, "failed", "R6 合成执行失败")
            else:
                candidate = job["spec"]["candidates"][0]
                args = {key: candidate[key] for key in listing._TARGET_KEYS}
                with closing(database.get_db(read_only=True)) as conn:
                    result = listing.read_listing(conn, OWNER, **args)
                artifact = storage.checkpoint(job, f"{candidate['sku']}/{listing_run.CURRENT}", result,
                                              tool=listing_run.CURRENT, runtime_call_id="r6-checkpoint-call")
                state["checkpoint"] = {"artifact_id": artifact, "step": f"{candidate['sku']}/{listing_run.CURRENT}"}

    # Ordinary SSE interrupted after admission has no surviving producer or checkpoint.
    plain = chat_groups.create(OWNER, "R6 前台未完成")["conversation_id"]
    message = "R6 前台进程中断样本"
    identity = chat_groups.RunRequest.from_payload("group_chat", "r6-stuck", {"message": message, "listing_operations": None})
    run, _ = chat_groups.accept(OWNER, plain, "r6-stuck-trace", message, 1, identity=identity)
    state["stuck"] = {"group": plain, "run": run.run_id, "body": {"conversation_id": plain, "message": message}}


def recover_one(state):
    from backend.agent import background_inspection as worker
    from backend.database import background_inspections as storage
    from backend.observability import start_trace
    from scripts.storepilot_g3 import fixed_provider

    bg = state["background"][0]
    calls = []
    assert storage.pending() == [(bg["run"], 1)]
    with worker.executor_lock(worker._lock_directory(), bg["run"]) as locked:
        assert locked
        job = storage.claim(bg["run"], "r6-restored-executor", start_trace(source="background_inspection"))
        assert job["generation"] == 2
        worker.execute(job, fixed_provider(calls.append))
    assert not storage.pending()
    return calls


def inspect_bundle(bundle):
    manifest = verify(bundle)
    db = bundle / BUSINESS
    documents = sql(db, "SELECT filename,original FROM product_documents ORDER BY id")
    for row in documents:
        assert (bundle / "product-sources" / "sources" / row["filename"]).read_bytes().decode("utf-8") == row["original"]
    chunks = sql(db, "SELECT c.start_offset,c.end_offset,c.content,d.original FROM product_document_chunks c "
                     "JOIN product_documents d ON d.id=c.source_id")
    assert chunks and all(row["original"][row["start_offset"]:row["end_offset"]] == row["content"] for row in chunks)
    reports = sql(db, "SELECT import_id AS id,version,sha256,raw_csv FROM search_term_report_imports")
    for row in reports:
        raw = row.pop("raw_csv")
        assert sha256(raw).hexdigest() == row["sha256"]
        row["bytes"] = len(raw)
    keys = {table: sql(db, f"SELECT count(*) AS n FROM {table}")[0]["n"] for table in (
        "chat_group_run_requests", "conversation_turns", "conversation_review_receipts", "listing_change_receipts",
        "diagnosis_pause_receipts", "background_inspection_checkpoints",
    )}
    metrics = json.loads(sql(bundle / METRICS, "SELECT manifest FROM metadata")[0]["manifest"])
    chroma = {}
    for name in ("knowledge/chroma.sqlite3", BUSINESS + ".memory/conv_memory/chroma.sqlite3"):
        assert sql(bundle / name, "PRAGMA integrity_check") == [{"integrity_check": "ok"}]
        chroma[name] = {"embeddings": sql(bundle / name, "SELECT count(*) AS n FROM embeddings")[0]["n"],
                        "sha256": sha(bundle / name), "integrity": "ok"}
    groups = {}
    for name, file in manifest["files"].items():
        groups.setdefault(name.split("/")[0], {})[name] = file
    return {"product_originals_equal_files": len(documents), "product_chunk_offsets_match": len(chunks),
            "raw_search_reports": reports, "durable_records": keys,
            "metric_identity": {name: metrics[name] for name in ("source_id", "data_version")},
            "chroma_sql": chroma, "bundle_scope_fingerprints": {
                scope: {"files": len(group), "sha256": sha256(dumps(group).encode()).hexdigest()}
                for scope, group in groups.items()
            }}


def readback(client, db, auth, other, state, *, replay):
    rows = sql(db, "SELECT chunk_id,version,active FROM product_document_chunks JOIN product_documents "
                   "ON source_id=product_documents.id JOIN product_document_releases ON release_id=product_document_releases.id "
                   "WHERE shop_id='evidence-main' AND sku='METRO-500' AND strategy='structured' ORDER BY chunk_id")
    active = next(row for row in rows if row["active"])
    old = next(row for row in rows if not row["active"])
    reads = {}

    def observe(method, url, expected, principal, **kwargs):
        body = call(client, method, url, status=expected, headers=principal, **kwargs)
        key = f"{method} {url} {expected} {len(reads)}"
        reads[key] = {"http": expected, "body": body}
        return body

    for url in [ORDER, ORDER.replace("olist-v2/r6-shop", "amazon-us-fbm/r6-fbm"),
                *state["probes"]["committed"], *state["probes"]["pending"],
                f"{GROUP}/{state['review']['group']}/runs/{state['review']['run']}/evidence"]:
        observe("GET", url, 200, auth)
        observe("GET", url, 404, other)
    observe("GET", KNOWLEDGE, 200, auth)
    chunk = observe("GET", PRODUCT + active["chunk_id"], 200, auth)
    assert chunk["version"] == active["version"] and chunk["original"][chunk["start_offset"]:chunk["end_offset"]] == chunk["content"]
    observe("GET", PRODUCT + active["chunk_id"], 404, other)
    observe("GET", PRODUCT + old["chunk_id"], 404, auth)
    target = {"shop_id": "evidence-main", "marketplace_id": "US", "sku": "METRO-500"}
    observe("POST", "/api/product-evidence/search", 200, auth, json={**target, "query": "接触饮料的内胆是什么材质？"})
    for bg in state["background"]:
        url = f"{bg['url']}/{bg['run']}"
        record = observe("GET", url, 200, auth)["data"]
        assert record["status"] == bg["state"], record
        observe("GET", url, 404, other)
    history = observe("GET", "/api/chat/history", 200, auth)["data"]
    assert REVIEW_TEXT in str(history)
    assert REVIEW_TEXT not in str(observe("GET", "/api/chat/history", 200, other))
    observe("GET", f"{GROUP}/{state['stuck']['group']}/history", 200, auth)
    if replay:
        for row in state["replays"]:
            reply = observe("POST", row["endpoint"], 200, {**auth, "Idempotency-Key": row["key"]}, json=row["body"])
            if isinstance(reply, list):
                assert len(reply) == 1
                reply = reply[0]
            assert reply["run_id"] == row["run"] and reply["status"] == row["status"] and reply["replayed"], reply
        for row in state["background"]:
            reply = observe("POST", row["url"], 200, {**auth, "Idempotency-Key": row["key"]}, json=row["body"])
            assert reply["data"]["run_id"] == row["run"]
        reply = observe("POST", CHAT, 200, {**auth, "Idempotency-Key": "r6-stuck"}, json=state["stuck"]["body"])
        assert reply[0]["status"] == "running" and reply[0]["replayed"] and reply[0]["run_id"] == state["stuck"]["run"]
        observe("POST", state["confirmed_listing"] + "/confirm", 200, auth)
        observe("POST", state["confirmed_listing"] + "/confirm", 404, other)
    return reads


def run(directory):
    from tempfile import TemporaryDirectory

    directory.mkdir(parents=True)
    started = perf_counter()
    secret = token_urlsafe(48)
    with TemporaryDirectory(dir=directory, prefix=".fixture-") as temporary:
        scratch = Path(temporary)
        source = scratch / "source"
        source.mkdir()
        evidence = directory / "evidence"
        evidence.mkdir()
        env = environment(source, secret)
        child = [sys.executable, "-B", "-X", "utf8", "-m", __spec__.name]
        subprocess.run([*child, "seed", str(source), str(scratch)], env=env, check=True)
        review = json.loads((scratch / "review.json").read_bytes())
        # Seed sessions intentionally survive the exercise under a single ephemeral signing key.
        with server(source / "audit", evidence / "source.log", env, "seed") as (client, before_instance):
            owner, other = (login(client, name) for name in ("diagnosis-demo", "second-demo"))
            state = fixture_http(client, owner, review)
        state["review"] = review
        write_json(scratch / "state.json", state)
        subprocess.run([*child, "interrupt", str(source), str(scratch / "state.json")], env=env, check=True)
        state = json.loads((scratch / "state.json").read_bytes())
        write_json(evidence / "fixture.json", state)
        with server(evidence / "source-read-audit", evidence / "source-read.log", env, "restore") as (client, _):
            before = readback(client, source / BUSINESS, owner, other, state, replay=False)
        write_json(evidence / "source-http.json", before)
        manifest = backup(source, directory / "backup")
        restored = scratch / "restored"
        restored_result = restore(directory / "backup", restored)
        write_json(evidence / "restore.json", restored_result)
        assert restored_result["sql"] == manifest["sql"]
        assert files(restored) == manifest["files"]

        restored_env = environment(restored, secret)
        db = restored / BUSINESS
        with server(evidence / "restored-audit", evidence / "restored.log", restored_env, "restore") as (client, instance):
            startup = sqlite_inventory(db)
            assert startup == manifest["sql"][BUSINESS], "Business startup changed current-schema SQL"
            current_files = files(restored, source=True)
            startup_delta = {name: {"backup": manifest["files"].get(name), "after_ready": current_files.get(name)}
                             for name in sorted(manifest["files"].keys() | current_files.keys())
                             if manifest["files"].get(name) != current_files.get(name)}
            assert startup_delta.keys() <= {BUSINESS}, startup_delta
            after = readback(client, db, owner, other, state, replay=True)
            assert dict(list(after.items())[:len(before)]) == before, "Restored HTTP readback differs"
            assert sqlite_inventory(db) == startup, "Read/replay mutated restored SQL"
            assert not (evidence / "restored-audit" / "fixed-model.jsonl").exists()

            denied = {}
            transfer = "UPDATE ad_plans SET user_id=? WHERE id=102"
            change(db, transfer, (OTHER,))
            denied["ordinary"] = call(client, "GET", "/api/chat/history", headers=owner)
            assert REVIEW_TEXT not in str(denied["ordinary"]) and "当前无法查看该轮广告复核结果" in str(denied["ordinary"])
            group_path = f"{GROUP}/{review['group']}"
            denied["group"] = call(client, "GET", group_path + "/history", headers=owner)
            assert REVIEW_TEXT not in str(denied["group"])
            denied["evidence"] = call(client, "GET", group_path + f"/runs/{review['run']}/evidence", headers=owner, status=404)
            denied["replay"] = call(client, "POST", CHAT, status=404, headers={**owner, "Idempotency-Key": "r6-review"},
                                    json=state["replays"][-1]["body"])
            change(db, transfer, (OWNER,))
            assert call(client, "GET", "/api/chat/history", headers=owner) == before[next(k for k in before if k.startswith("GET /api/chat/history 200"))]["body"]

            chunk_path = next(k.split()[1] for k in before if k.startswith("GET " + PRODUCT) and " 200 " in k)
            change(db, "UPDATE product_document_releases SET active=0 WHERE shop_id='evidence-main' AND sku='METRO-500'")
            denied["inactive_release"] = call(client, "GET", chunk_path, headers=owner, status=404)
            old_chunk_path = next(k.split()[1] for k in before if k.startswith("GET " + PRODUCT) and " 404 " in k
                                  and k.split()[1] != chunk_path)
            change(db, "UPDATE product_document_releases SET active=1 WHERE shop_id='evidence-main' AND sku='METRO-500' AND version='v1'")
            denied["reactivated_v1"] = call(client, "GET", old_chunk_path, headers=owner)
            assert denied["reactivated_v1"]["version"] == "v1"
            change(db, "UPDATE product_document_releases SET active=0 WHERE shop_id='evidence-main' AND sku='METRO-500'")
            change(db, "UPDATE product_document_releases SET active=1 WHERE shop_id='evidence-main' AND sku='METRO-500' AND version='v2'")
            call(client, "GET", chunk_path, headers=owner)

            change(db, "DELETE FROM order_shop_access WHERE source='olist-v2' AND shop_id='r6-shop' AND user_id=17")
            denied["revoked_order_shop"] = call(client, "GET", ORDER, headers=owner, status=404)
            assert call(client, "GET", ORDER.replace("olist-v2/r6-shop", "amazon-us-fbm/r6-fbm"), headers=owner)["data"]
            change(db, "INSERT INTO order_shop_access VALUES ('olist-v2','r6-shop',17)")
            call(client, "GET", ORDER, headers=owner)

            search_run = next(row for row in state["replays"] if row["key"] == "r6-search")
            change(db, "UPDATE listing_test_shops SET user_id=18 WHERE shop_id='search-terms-test' AND marketplace_id='US'")
            denied["revoked_search_shop_replay"] = call(client, "POST", search_run["endpoint"], status=404,
                                                        headers={**owner, "Idempotency-Key": search_run["key"]}, json=search_run["body"])
            change(db, "UPDATE listing_test_shops SET user_id=17 WHERE shop_id='search-terms-test' AND marketplace_id='US'")
            call(client, "POST", search_run["endpoint"], headers={**owner, "Idempotency-Key": search_run["key"]}, json=search_run["body"])
            assert sqlite_inventory(db) == startup
            assert not (evidence / "restored-audit" / "fixed-model.jsonl").exists()

        write_json(evidence / "restored-http.json", after)
        write_json(evidence / "revoked-http.json", denied)
        write_json(evidence / "first-start.json", {"sql": startup, "files_changed_at_ready": startup_delta})
        subprocess.run([*child, "resume", str(restored), str(scratch / "state.json")], env=restored_env, check=True)
        bg = state["background"][0]
        assertions = sql(db, "SELECT r.status,b.generation,b.finalized,b.answer_id,s.released_ns "
                             "FROM chat_group_runs r JOIN background_inspections b USING(run_id) "
                             "JOIN chat_group_run_slots s USING(run_id) WHERE r.run_id=?", (bg["run"],))
        final, = assertions
        assert final["status"] == "completed" and final["generation"] == 2 and final["finalized"] == 1 and final["released_ns"]
        events = sql(db, "SELECT seq,kind,payload FROM background_inspection_events WHERE run_id=? ORDER BY seq", (bg["run"],))
        assert sum(row["kind"] == "finished" for row in events) == 1
        assert sql(db, "SELECT artifact_id FROM background_inspection_checkpoints WHERE run_id=? AND step=?",
                   (bg["run"], state["checkpoint"]["step"])) == [{"artifact_id": state["checkpoint"]["artifact_id"]}]
        assert sql(db, "SELECT count(*) AS n FROM chat_group_entries WHERE run_id=? AND kind='assistant'", (bg["run"],)) == [{"n": 1}]
        with server(evidence / "resumed-audit", evidence / "resumed.log", restored_env, "restore") as (client, _):
            result = call(client, "GET", f"{bg['url']}/{bg['run']}", headers=owner)["data"]
            assert result["status"] == "completed" and result["answer"]
            stopped = call(client, "POST", f"{GROUP}/{state['stuck']['group']}/stop", headers=owner,
                           json={"run_id": state["stuck"]["run"]})
        write_json(evidence / "resume.json", {"sqlite": assertions, "events": events, "http": result, "foreground_stop": stopped,
                                               "fixed_model_calls": json.loads((restored / "audit" / "resume-model.json").read_bytes())})
        write_json(directory / "summary.json", {"status": "passed", "platform": platform.platform(), "python": platform.python_version(),
                                                "sqlite": sqlite3.sqlite_version, "backup_seconds": manifest["backup_seconds"],
                                                "restore_seconds": restored_result["restore_seconds"], "source": before_instance,
                                                "restored": instance, "http_baseline": len(before), "http_restored": len(after),
                                                "external_model_calls": 0, "read_replay_model_calls": 0,
                                                "elapsed_seconds": round(perf_counter() - started, 3)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "seed", "serve", "interrupt", "resume", "inspect-bundle"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("extra", nargs="*")
    args = parser.parse_args()
    root = args.directory.resolve()
    if args.mode == "run":
        run(root)
    elif args.mode == "inspect-bundle":
        print(dumps(inspect_bundle(root)))
    elif args.mode == "serve":
        port, profile = args.extra
        serve(root, int(port), profile)
    elif args.mode == "seed":
        app_logging(root / "audit")
        seed(root, Path(args.extra[0]))
    else:
        app_logging(root / "audit")
        state_path = Path(args.extra[0])
        state = json.loads(state_path.read_bytes())
        if args.mode == "interrupt":
            prepare_interrupted(root, state)
            write_json(state_path, state)
        else:
            write_json(root / "audit" / "resume-model.json", recover_one(state))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    main()
