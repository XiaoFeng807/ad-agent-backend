"""Isolated ASGI replays for the product-chat scope gate."""

import hashlib
import json
import os
import re
import unittest
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

from backend import observability
from backend.agent.llm_provider import ProviderFactory
from backend.agent.request_budget import RequestBudget
from backend.database import chat_groups, chat_storage, database, listing_operations as listing
from backend.rag import product_candidate_admission as admission
from backend.rag import product_chat_search as search, product_evidence as rag
from scripts.product_evidence import PASSWORD, setup_fixture
from scripts.sealed_product_fixture import evaluation_access

MAIN = ("cedar-lab", "US", "VANTA-Q410")
SIBLING = (*MAIN[:2], "VANTA-Q420")
SHOP = ("balsa-lab", "US", "KESTREL-A87")
SITE = (MAIN[0], "CA", MAIN[2])
SAME_CODE_OTHER_SHOP = (SHOP[0], SHOP[1], MAIN[2])
RESTRICTED = ("willow-lab", "GB", "PRIVATE-Z83")
UNKNOWN = (*RESTRICTED[:2], "ABSENT-X79")
ASK = "常温下标定工作压力是多少？"
VERSION = "scope-v1"
NEXT = "scope-v2"
NEUTRAL = "当前账号无法访问该范围的商品资料，请核对店铺、站点和 SKU。"
ORIGINAL = "/api/product-evidence/chunks/"
BASELINE = os.getenv("AD_R3_PHASE") == "before"
OUTPUT = os.getenv("AD_R3_EVIDENCE")


def target(scope):
    return dict(zip(("shop_id", "marketplace_id", "sku"), scope))


class FixedEmbedding:
    def __init__(self, *, device=None):
        pass

    def __call__(self, texts):
        return [[1.0, 0.0] for _ in texts]

    embed_query = __call__


class ScopeGateTests(unittest.TestCase):
    def setUp(self):
        from fast_server import app

        root = Path(self.enterContext(TemporaryDirectory()))
        settings = database.settings
        self.enterContext(patch.multiple(settings, DIAGNOSIS_SANDBOX_DB_PATH=str(root / "catalog.sqlite3"),
                                        DIAGNOSIS_MYSQL_ENABLED=False, PRODUCT_RERANK_ENABLED=False,
                                        PRODUCT_R4_CPU_ENABLED=True, JWT_SECRET="synthetic-r3-scope-asgi-signing-key"))
        self.enterContext(patch.object(observability, "TRACE_LOG_FILE", root / "traces.jsonl"))
        self.enterContext(patch.object(rag, "BGEEmbedding", FixedEmbedding))
        self.enterContext(patch.object(admission, "enabled", return_value=True))
        self.client = self.enterContext(closing(TestClient(app)))
        self.payloads = []
        self.rows = {}
        self.addCleanup(self.write_evidence)
        self.embed = self.enterContext(patch.object(FixedEmbedding, "embed_query", autospec=True,
                                                    side_effect=FixedEmbedding.embed_query))
        self.retrieve = self.enterContext(patch.object(rag.ProductEvidence, "retrieve", autospec=True,
                                                        side_effect=rag.ProductEvidence.retrieve))
        self.rerank = self.enterContext(patch.object(search, "get_queue"))
        self.provider = self.enterContext(patch.object(ProviderFactory.create().chat.completions, "create",
                                                        side_effect=self.complete))
        self.sources = {}
        self.quotes = {}
        catalog = [(MAIN, "owner"), (SIBLING, "owner"), (SITE, "owner"), (SHOP, "owner"),
                   (SAME_CODE_OTHER_SHOP, "owner"), (RESTRICTED, "other")]
        database.init_db()
        with closing(database.get_db()) as conn:
            self.users = setup_fixture(conn, {"catalog": [{"target": target(scope), "principal": principal,
                                                           "title": f"合成商品标题-{scope[2]}"}
                                                          for scope, principal in catalog]})
            for index, (scope, _) in enumerate([*catalog, (MAIN, "owner")], start=1):
                version = NEXT if index > len(catalog) else VERSION
                filename = f"synthetic-pressure-{index}.txt"
                quote = f"常温下标定工作压力为 {41 + index}.2 kPa。"
                (root / filename).write_text(f"## 1 | 合成常温标定\n{quote}\n", encoding="utf-8")
                rag.import_release(conn, {"target": target(scope), "version": version, "documents": [
                    {"id": "pressure", "kind": "manual", "file": filename},
                ]}, root)
                if version == VERSION:
                    rag.activate(conn, target(scope), version)
                self.quotes[scope, version] = quote
                self.sources[scope, version] = dict(conn.execute(
                    """SELECT c.chunk_id, d.filename, d.id AS source_id FROM product_document_chunks c
                       JOIN product_documents d ON d.id=c.source_id JOIN product_document_releases r ON r.id=d.release_id
                       WHERE c.strategy='structured' AND r.shop_id=? AND r.marketplace_id=? AND r.sku=? AND r.version=?""",
                    (*scope, version),
                ).fetchone())
        self.reader = self.login("owner")
        self.other = self.login("other")

    def login(self, name):
        response = self.client.post("/api/login", json={"username": f"product-evidence-{name}", "password": PASSWORD})
        return {"Authorization": "Bearer " + response.raise_for_status().json()["data"]["token"]}

    def complete(self, **kwargs):
        self.payloads.append(kwargs["messages"])
        payload = json.loads(kwargs["messages"][-1]["content"])
        if "requests" in payload:
            result = {"verified": [item["id"] for item in payload["requests"]]}
        else:
            source = payload["sources"][0]
            quote = next(line for line in source["text"].splitlines()
                         if "工作压力为" in line or line.count("\t") == 4)
            result = {"parts": [{"clauses": [part["id"]], "status": "supported",
                                 "sources": [{"id": source["id"], "quote": quote}]} for part in payload["clauses"]]}
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
                                                       message=SimpleNamespace(content=json.dumps(result)))])

    def group(self):
        response = self.client.post("/api/chat/conversations", headers=self.reader, json={"title": "合成范围回放"})
        return response.raise_for_status().json()["data"]["conversation_id"]

    def original(self, scope, headers, version=VERSION):
        source = self.sources[scope, version]
        response = self.client.get(ORIGINAL + source["chunk_id"], headers=headers)
        return {"path": ORIGINAL + source["chunk_id"], "status": response.status_code, "response": response.json()}

    def chat(self, label, scope, question, *, group=None, headers=None, view=None):
        auth = self.reader if headers is None else headers
        message = f"商品资料：{' '.join(scope)} {question}"
        body = {"message": message, "chat_view_id": view or label}
        if group:
            body["conversation_id"] = group
        before = len(self.payloads)
        for counter in (self.retrieve, self.embed, self.rerank, self.provider):
            counter.reset_mock()
        response = self.client.post("/api/chat/stream", headers=auth, json=body)
        if response.status_code == 200:
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            answer = "\n".join(event.get("content", "") for event in events if event["type"] == "text")
            trace_id = events[-1]["trace_id"]
            trace = observability.get_trace(trace_id)
            step = next((step["evidence"] for step in trace["steps"] if step["action"] == "chat_retrieval"), {})
        else:
            events, answer, trace, step = response.json(), "", None, {}
        history_url = f"/api/chat/conversations/{group}/history" if group else "/api/chat/history"
        history = self.client.get(history_url, headers=auth)
        payloads = self.payloads[before:]
        stages = Counter("selection" if "clauses" in payload else "verification" if "requests" in payload
                         else "generation" for payload in (json.loads(p[-1]["content"]) for p in payloads))
        row = {"request": body, "http_status": response.status_code, "response": events, "answer": answer,
               "history": {"status": history.status_code, "response": history.json()}, "trace": trace,
               "chat_retrieval": step, "provider_payloads": payloads,
               "counts": {"retrieval": self.retrieve.call_count, "embedding": self.embed.call_count,
                          "rerank": self.rerank.call_count, "provider": self.provider.call_count,
                          **{stage: stages[stage] for stage in ("selection", "verification", "generation")}}}
        self.rows[label] = row
        return row

    def write_evidence(self):
        if OUTPUT:
            out = Path(OUTPUT)
            out.mkdir(parents=True, exist_ok=True)
            files = ("backend/rag/product_chat_search.py", "backend/agent/product_evidence_reply.py",
                     "backend/database/listing_operations.py", "scripts/sealed_product_fixture.py")
            evidence = {"source_sha256": {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in files},
                        "rows": self.rows}
            (out / f"{self._testMethodName}.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                                                              encoding="utf-8")

    def assert_blocked(self, row, status):
        self.assertEqual(row["response"][-1]["type"], "done", row["response"])
        self.assertEqual(row["chat_retrieval"]["status"], status, row["answer"])
        self.assertFalse(any(row["counts"].values()), row["counts"])
        self.assertNotIn(ORIGINAL, row["answer"])

    def assert_supported(self, row, scope=MAIN):
        self.assertEqual(row["response"][-1]["type"], "done", row["response"])
        self.assertEqual(row["counts"]["retrieval"], 1, row["counts"])
        self.assertGreater(row["counts"]["embedding"], 0)
        self.assertGreater(row["counts"]["selection"], 0)
        self.assertGreater(row["counts"]["verification"], 0)
        present = re.findall(re.escape(ORIGINAL) + r"([a-f0-9]+)", row["answer"])
        self.assertEqual(present, [self.sources[scope, VERSION]["chunk_id"]], row["answer"])
        row["original"] = self.original(scope, self.reader)
        self.assertEqual(row["original"]["status"], 200)

    def test_scope_matrix(self):
        cases = {
            "same_shop": (MAIN, f"{MAIN[2]} 和 {SIBLING[2]} 的{ASK}", "sku_conflict", "sku_conflict"),
            "different_shop": (MAIN, f"{MAIN[2]} 和 {SHOP[2]} 的{ASK}", "supported", "sku_conflict"),
            "different_site": (MAIN, f"{MAIN[0]} US {MAIN[2]} 和 {MAIN[0]} CA {SITE[2]} 的{ASK}",
                               "supported", "sku_conflict"),
            "same_code_other_shop": (MAIN, f"{'/'.join(MAIN)} 与 {'/'.join(SAME_CODE_OTHER_SHOP)} 的{ASK}",
                                     "supported", "sku_conflict"),
            "single_sku": (MAIN, ASK, "supported", "supported"),
            "repeated_bound": (MAIN, f"SKU is {MAIN[2].lower()}，{MAIN[2]} 的{ASK}", "supported", "supported"),
            "ordinary_units": (MAIN, f"标有 120 kPa、45.5 mm 和 12 V 的读数标签。{ASK}", "supported", "supported"),
            "substring": (MAIN, f"附件标注 {SHOP[2]}-CASE。{ASK}", "supported", "supported"),
            "explicit_unknown_model": (MAIN, f"型号 COMET-U72 的{ASK}", "sku_conflict", "denied"),
            "denied_scope": (RESTRICTED, ASK, "denied", "denied"),
            "unknown_scope": (UNKNOWN, ASK, "denied", "denied"),
            "resubmit": (SHOP, f"{SHOP[2]} 的{ASK}", "supported", "supported"),
        }
        for entry, group in (("ordinary", None), ("workgroup", self.group())):
            replies = {}
            for case, (scope, question, before, after) in cases.items():
                with self.subTest(entry=entry, case=case):
                    view = f"{entry}-different_shop" if case == "resubmit" else None
                    row = self.chat(f"{entry}-{case}", scope, question, group=group, view=view)
                    replies[case] = row["answer"]
                    expected = before if BASELINE else after
                    if expected == "supported":
                        self.assert_supported(row, scope)
                    else:
                        self.assert_blocked(row, expected)
                        if expected == "sku_conflict":
                            self.assertEqual(row["chat_retrieval"]["blocked_at"], "before_retrieval")
                            self.assertEqual(row["chat_retrieval"]["selected_sku"], MAIN[2])
                            self.assertIn("SKU", row["answer"])
                            self.assertIn(MAIN[2] if BASELINE else "重新提交", row["answer"])
                        else:
                            self.assertEqual(row["answer"], "商品不存在。" if BASELINE else NEUTRAL)
                            row["original"] = self.original(RESTRICTED, self.reader)
                            self.assertEqual(row["original"]["status"], 404)
                    visible = json.dumps([row["response"], row["history"], row["provider_payloads"]], ensure_ascii=False)
                    for restricted in (*self.sources[RESTRICTED, VERSION].values(), self.quotes[RESTRICTED, VERSION],
                                       f"合成商品标题-{RESTRICTED[2]}"):
                        if isinstance(restricted, str):
                            self.assertNotIn(restricted, visible)
            self.assertEqual(replies["denied_scope"], replies["unknown_scope"])

    def test_qualified_scope_and_rejection_with_rerank_enabled(self):
        settings = database.settings
        with patch.multiple(settings, PRODUCT_RERANK_ENABLED=True, PRODUCT_RERANK_USER_IDS={self.users["owner"]}):
            for entry, group in (("ordinary", None), ("workgroup", self.group())):
                tests = {
                    "site_label": (MAIN, f"US 站的 {MAIN[2]} 和 CA 站的 SKU {SITE[2]} 的{ASK}", "sku_conflict"),
                    "shared_sku_sites": (MAIN, f"CA 站和 US 站的 SKU {MAIN[2]} 的{ASK}", "sku_conflict"),
                    "shared_sku_shops": (MAIN, f"{SHOP[0]} US 和 {MAIN[0]} US {MAIN[2]} 的{ASK}", "sku_conflict"),
                    "only_other_sku_named": (MAIN, f"{SHOP[2]} 的{ASK}", "sku_conflict"),
                    "shop_site_labels": (MAIN, f"店铺 {SHOP[0]} 站点 {SHOP[1]} 型号 {SHOP[2]} 的{ASK}", "sku_conflict"),
                    "restricted_reference": (MAIN, f"与商品资料：{' '.join(RESTRICTED)} 比较。{ASK}", "denied"),
                    "missing_reference": (MAIN, f"与商品资料：{' '.join(UNKNOWN)} 比较。{ASK}", "denied"),
                    "missing_sku": (MAIN[:2], f"\n{ASK}", "sku_clarification"),
                    "denied_missing_sku": (RESTRICTED[:2], f"\n{ASK}", "sku_clarification"),
                    "unknown_missing_sku": (("random-absent-shop", "GB"), f"\n{ASK}", "sku_clarification"),
                }
                for case, (scope, question, status) in tests.items():
                    with self.subTest(entry=entry, case=case):
                        row = self.chat(f"{entry}-{case}", scope, question, group=group)
                        self.assert_blocked(row, status)
                        self.assertEqual(row["chat_retrieval"]["blocked_at"], "before_retrieval")
                        self.assertTrue(row["chat_retrieval"].get("eligible", True))
                        if case == "missing_sku":
                            self.assertEqual(row["chat_retrieval"]["sku_option_count"], 0)
                            self.assertIn("指定商品", row["answer"])
                            self.assertNotIn(SIBLING[2], row["answer"])
                        elif status != "sku_conflict":
                            self.assertEqual(row["answer"], NEUTRAL)
                            self.assertNotIn(RESTRICTED[2], row["answer"])
        self.rows["original_get"] = {"unauthorized": self.original(RESTRICTED, self.reader),
                                     "authorized": self.original(RESTRICTED, self.other)}
        self.assertEqual([item["status"] for item in self.rows["original_get"].values()], [404, 200])

    def test_production_and_evaluation_catalog_authorization(self):
        with closing(database.get_db()) as conn, conn:
            conn.execute("""CREATE TABLE sealed_product_readers (
                source_id INTEGER NOT NULL REFERENCES product_documents(id),
                user_id INTEGER NOT NULL REFERENCES users(id), PRIMARY KEY (source_id, user_id)
            )""")
            conn.executemany("INSERT INTO sealed_product_readers VALUES (?, ?)", [
                (self.sources[scope, VERSION]["source_id"], self.users[principal])
                for scope, principal in ((MAIN, "owner"), (SHOP, "owner"), (SITE, "owner"), (SIBLING, "other"))
            ])
            conn.execute("UPDATE product_document_releases SET active=0 WHERE shop_id=? AND marketplace_id=? AND sku=?",
                         SITE)
        skus = (MAIN[2].lower(), SIBLING[2], SHOP[2], RESTRICTED[2], UNKNOWN[2])
        user = self.users["owner"]
        with closing(database.get_db()) as conn:
            production = set(listing.readable_product_scopes(conn, user, skus))
            self.assertEqual(production, {MAIN, SIBLING, SHOP, SITE, SAME_CODE_OTHER_SHOP})
        self.assert_supported(self.chat("production-sibling", SIBLING, ASK), SIBLING)
        with evaluation_access(), closing(database.get_db()) as conn:
            evaluation = set(listing.readable_product_scopes(conn, user, skus))
            self.assertEqual(evaluation, {MAIN, SHOP})
            self.assertEqual(set(listing.readable_product_scopes(conn, self.users["other"], skus)), {SIBLING})
            for case, scope, question, status in (
                ("readable-cross-shop", MAIN, f"{MAIN[2]} 和 {SHOP[2]} 的{ASK}", "sku_conflict"),
                ("same-shop-denied", SIBLING, ASK, "denied"),
                ("same-shop-denied-reference", MAIN, f"与商品资料：{' '.join(SIBLING)} 比较。{ASK}", "denied"),
                ("inactive-version-reference", MAIN, f"与商品资料：{' '.join(SITE)} 比较。{ASK}", "denied"),
            ):
                row = self.chat(case, scope, question)
                self.assert_blocked(row, status)
                if status == "denied":
                    self.assertEqual(row["answer"], NEUTRAL)
            self.rows["catalog_authorization"] = {"production": sorted(production), "evaluation": sorted(evaluation),
                                                  "denied_get": self.original(SIBLING, self.reader),
                                                  "authorized_get": self.original(SIBLING, self.other),
                                                  "inactive_get": self.original(SITE, self.reader)}
            self.assertEqual([self.rows["catalog_authorization"][key]["status"] for key in
                              ("denied_get", "authorized_get", "inactive_get")], [404, 200, 404])

    def change(self, change):
        with closing(database.get_db()) as conn, conn:
            if change == "version":
                rag.activate(conn, target(MAIN), NEXT)
            elif change == "owner":
                conn.execute("UPDATE listing_test_shops SET user_id=? WHERE shop_id=? AND marketplace_id=?",
                             (self.users["other"], *MAIN[:2]))
            else:
                conn.execute("DELETE FROM sessions WHERE user_id=?", (self.users["owner"],))

    def restore(self):
        with closing(database.get_db()) as conn, conn:
            rag.activate(conn, target(MAIN), VERSION)
            conn.execute("UPDATE listing_test_shops SET user_id=? WHERE shop_id=? AND marketplace_id=?",
                         (self.users["owner"], *MAIN[:2]))
        self.reader = self.login("owner")

    def test_authorization_checkpoints(self):
        for entry in ("ordinary", "workgroup"):
            for stage in ("retrieval", "selection", "verification", "save"):
                for change in ("version", "owner", "session"):
                    with self.subTest(entry=entry, stage=stage, change=change):
                        self.restore()
                        group = self.group() if entry == "workgroup" else None
                        hook, committed = self.checkpoint(stage, change, group)
                        with hook:
                            row = self.chat(f"{entry}-{stage}-{change}", MAIN, ASK, group=group)
                        self.assertEqual(committed, [change])
                        reached = row["counts"]
                        old = self.sources[MAIN, VERSION]["chunk_id"]
                        if stage == "retrieval" and change == "version":
                            self.assertIn(self.sources[MAIN, NEXT]["chunk_id"], row["answer"])
                            self.assertEqual(reached["retrieval"], 1)
                        elif stage == "retrieval" and change == "session":
                            terminal = row["response"][-1]
                            self.assertEqual((terminal["type"], terminal.get("error_code")),
                                             ("error", "chat_session_invalid"))
                            self.assertFalse(row["answer"])
                            self.assertEqual(reached["retrieval"], 0)
                            self.assertEqual(row["chat_retrieval"]["blocked_at"], "before_retrieval")
                        elif stage == "retrieval":
                            self.assert_blocked(row, "denied")
                            self.assertEqual(row["chat_retrieval"]["blocked_at"], "before_retrieval")
                        elif stage == "save":
                            code = "chat_session_invalid" if change == "session" else "product_evidence_scope_changed"
                            self.assertEqual(row["response"][-1].get("error_code"), code)
                            self.assertEqual((reached["selection"], reached["verification"]), (1, 1))
                        else:
                            self.assertEqual((reached["selection"], reached["verification"]),
                                             (int(stage == "verification"), 0))
                            self.assertEqual(row["chat_retrieval"]["status"], "denied")
                        self.assertEqual(reached["generation"], 0)
                        self.assertNotIn(old, json.dumps([row["response"], row["history"]]))
                        row["old_original"] = self.original(MAIN, self.reader)
                        self.assertEqual(row["old_original"]["status"], 401 if change == "session" else 404)
                        if change == "version":
                            row["new_original"] = self.original(MAIN, self.reader, NEXT)
                            self.assertEqual(row["new_original"]["status"], 200)

    def test_ordinary_session_revoked_before_reply_commit(self):
        self.reply_commit_session_contract(workgroup=False, after_commit=False)

    def test_ordinary_session_revoked_after_reply_commit(self):
        self.reply_commit_session_contract(workgroup=False, after_commit=True)

    def test_workgroup_session_revoked_before_reply_commit(self):
        self.reply_commit_session_contract(workgroup=True, after_commit=False)

    def test_workgroup_session_revoked_after_reply_commit(self):
        self.reply_commit_session_contract(workgroup=True, after_commit=True)

    def reply_commit_specification(self):
        # This exact, unconditional specification can also seed a derived fact receipt.
        root = Path(database.settings.DIAGNOSIS_SANDBOX_DB_PATH).parent
        filename = "transaction-width.tsv"
        quote = "滑槽宽度\t27\tmm\t通用\t滑槽宽度"
        (root / filename).write_text(f"参数\t值\t单位\t工况\t说明\n{quote}\n", encoding="utf-8")
        with closing(database.get_db()) as conn:
            rag.import_release(conn, {"target": target(MAIN), "version": "transaction-v3", "documents": [
                {"id": "slide-width", "kind": "specs", "file": filename},
            ]}, root)
            rag.activate(conn, target(MAIN), "transaction-v3")
            (chunk_id,) = conn.execute(
                "SELECT c.chunk_id FROM product_document_chunks c JOIN product_documents d ON d.id=c.source_id "
                "WHERE d.filename=? AND c.strategy='structured'", (filename,),
            ).fetchone()
        return chunk_id

    def reply_commit_session_contract(self, *, workgroup, after_commit):
        from fast_server import agent_pool, auth_instance

        chunk_id = self.reply_commit_specification()
        group = self.group() if workgroup else None
        old_headers = {**self.reader, **({"Idempotency-Key": "reply-commit-session"} if group else {})}
        slot_baseline = agent_pool.stats["in_use"]
        target_save, method = ((chat_groups.GroupRun, "save_reply") if group
                               else (chat_storage, "save_message"))
        save = getattr(target_save, method)
        fence = []

        def replace_session():
            snapshot = self.reply_commit_store()
            sdk_calls = len(self.payloads)
            new_token = auth_instance.login("product-evidence-owner", PASSWORD)["token"]
            fence.append((snapshot, sdk_calls, {**old_headers, "Authorization": f"Bearer {new_token}"}))

        def save_at_fence(*args, **kwargs):
            if not kwargs.get("validate"):
                return save(*args, **kwargs)
            if not after_commit:
                replace_session()
            result = save(*args, **kwargs)
            if after_commit:
                replace_session()
            return result

        with (patch.object(target_save, method, autospec=True, side_effect=save_at_fence),
              patch.object(chat_groups, "INFLIGHT_LIMITS", (1, 1)),
              patch.object(database.settings, "PRODUCT_SPEC_FACT_REUSE_ENABLED", True),
              patch("backend.memory.conversation_memory.store_conversation") as indexer,
              patch("backend.memory.memory_manager.store_conversation_summary") as summarizer):
            row = self.chat("reply-commit-session", MAIN, "滑槽宽度是多少？", group=group, headers=old_headers)

        ((fence_store, sdk_calls, current_headers),) = fence
        self.assertNotEqual(old_headers["Authorization"], current_headers["Authorization"])
        self.assertEqual(row["http_status"], 200)
        self.assertEqual([event["type"] for event in row["response"]], ["thinking", "error"])
        self.assertEqual(row["response"][-1]["error_code"], "chat_session_invalid")
        self.assertFalse(row["answer"])
        self.assertNotIn(chunk_id, json.dumps(row["response"]))
        self.assertEqual((row["counts"]["selection"], row["counts"]["verification"], row["counts"]["generation"]),
                         (1, 1, 0))
        self.assertEqual(len(self.payloads), sdk_calls)
        self.assertEqual(row["history"]["status"], 401)
        self.assertEqual(self.client.get(ORIGINAL + chunk_id, headers=old_headers).status_code, 401)
        self.assertEqual(self.client.get(ORIGINAL + chunk_id, headers=current_headers).status_code, 200)
        indexer.assert_not_called()
        summarizer.assert_not_called()
        self.assertEqual(agent_pool.stats["in_use"], slot_baseline)

        stored = self.reply_commit_store()
        expected_count = int(after_commit)
        messages = "group_messages" if group else "ordinary_messages"
        role = "kind" if group else "role"
        for state in (fence_store, stored):
            self.assertEqual([message[role] for message in state[messages]], ["user"] + ["assistant"] * expected_count)
            self.assertEqual(len(state["ordinary_turns"]), expected_count if not group else 0)
            self.assertEqual([receipt["chunk_id"] for receipt in state["derived_facts"]], [chunk_id] * expected_count)
            self.assertEqual(state["other_receipts"], [])
        self.assertEqual(stored[messages], fence_store[messages])
        self.assertEqual(stored["ordinary_turns"], fence_store["ordinary_turns"])
        self.assertEqual(stored["derived_facts"], fence_store["derived_facts"])
        self.assertEqual(chunk_id in json.dumps(stored[messages]), after_commit)

        history_path = f"/api/chat/conversations/{group}/history" if group else "/api/chat/history"
        history = self.client.get(history_path, headers=current_headers).raise_for_status().json()["data"]
        entries = history["entries"] if group else history
        self.assertEqual([entry[role] for entry in entries], ["user"] + ["assistant"] * expected_count)
        self.assertEqual(chunk_id in json.dumps(entries), after_commit)

        if group:
            run_id = row["response"][-1]["run_id"]
            expected_status = "completed" if after_commit else "error"
            self.assertEqual(stored["runs"], [{"run_id": run_id, "status": expected_status}])
            (open_slot,), (released_slot,) = fence_store["slots"], stored["slots"]
            self.assertIsNone(open_slot["released_ns"])
            self.assertEqual(released_slot["run_id"], run_id)
            self.assertGreaterEqual(released_slot["released_ns"], released_slot["acquired_ns"])
            replay = self.client.post("/api/chat/stream", headers=current_headers, json=row["request"])
            event, = [json.loads(line[6:]) for line in replay.raise_for_status().text.splitlines()
                      if line.startswith("data: ")]
            self.assertEqual((event["type"], event["replayed"], event["run_id"], event["status"]),
                             ("done", True, run_id, expected_status))
        self.assertEqual(self.client.post("/api/chat/stream", headers=old_headers, json=row["request"]).status_code, 401)
        self.assertEqual(self.reply_commit_store(), stored)
        self.assertEqual(len(self.payloads), sdk_calls)
        row["commit_contract"] = {"before_revocation": fence_store, "after_revocation": stored,
                                  "new_session_history": history, "sdk_calls_before_revocation": sdk_calls}

    def test_ordinary_jwt_expires_during_reply_validation(self):
        self.jwt_expires_during_reply_validation(workgroup=False)

    def test_workgroup_jwt_expires_during_reply_validation(self):
        self.jwt_expires_during_reply_validation(workgroup=True)

    def jwt_expires_during_reply_validation(self, *, workgroup):
        chunk_id = self.reply_commit_specification()
        group = self.group() if workgroup else None
        token = self.reader["Authorization"].removeprefix("Bearer ")
        expiration = jwt.decode(token, options={"verify_signature": False})["exp"]
        owner, method = ((chat_groups.GroupRun, "save_reply") if group else (chat_storage, "save_message"))
        save = getattr(owner, method)
        offsets = []

        def save_with_expiring_session(*args, **kwargs):
            if validate := kwargs.get("validate"):
                def validate_while_expiring(conn):
                    validator_thread = get_ident()

                    class Clock(datetime):
                        @classmethod
                        def now(cls, tz=None):
                            if get_ident() != validator_thread:
                                return datetime.now(tz)
                            offset = 0 if offsets else -1
                            offsets.append(offset)
                            return cls.fromtimestamp(expiration + offset, tz)

                    # Keep real JWT signature/expiration validation while time crosses exp in the transaction.
                    with patch.object(jwt.api_jwt, "datetime", Clock):
                        return validate(conn)

                kwargs["validate"] = validate_while_expiring
            return save(*args, **kwargs)

        with (patch.object(owner, method, autospec=True, side_effect=save_with_expiring_session),
              patch.object(chat_groups, "INFLIGHT_LIMITS", (1, 1)),
              patch.object(database.settings, "PRODUCT_SPEC_FACT_REUSE_ENABLED", True)):
            row = self.chat("jwt-clock-expiration", MAIN, "滑槽宽度是多少？", group=group)

        state = self.reply_commit_store()
        row["expiry_contract"] = {"jwt_check_offsets_from_expiration": offsets, "store": state}
        self.assertEqual(offsets[:2], [-1, 0])
        self.assertEqual(row["http_status"], 200)
        self.assertEqual(row["chat_retrieval"]["citation_ids"], [chunk_id])
        self.assertEqual((row["counts"]["selection"], row["counts"]["verification"], row["counts"]["generation"]),
                         (1, 1, 0))
        self.assertEqual([event["type"] for event in row["response"]], ["thinking", "error"])
        self.assertEqual(row["response"][-1]["error_code"], "chat_session_invalid")
        self.assertNotIn(chunk_id, json.dumps(row["response"]))
        name, role = ("group_messages", "kind") if group else ("ordinary_messages", "role")
        self.assertEqual([message[role] for message in state[name]], ["user"])
        self.assertEqual((state["ordinary_turns"], state["derived_facts"], state["other_receipts"]), ([], [], []))
        if group:
            run_id = row["response"][-1]["run_id"]
            self.assertEqual(state["runs"], [{"run_id": run_id, "status": "error"}])
            (slot,) = state["slots"]
            self.assertEqual(slot["run_id"], run_id)
            self.assertGreaterEqual(slot["released_ns"], slot["acquired_ns"])

    def reply_commit_store(self):
        with closing(database.get_db(read_only=True)) as conn:
            return {name: [dict(row) for row in conn.execute(sql)] for name, sql in {
                "ordinary_messages": "SELECT * FROM conversations ORDER BY id",
                "ordinary_turns": "SELECT * FROM conversation_turns ORDER BY user_message_id",
                "group_messages": "SELECT * FROM chat_group_entries ORDER BY id",
                "derived_facts": "SELECT * FROM product_spec_fact_receipts ORDER BY id",
                "other_receipts": "SELECT * FROM conversation_review_receipts ORDER BY assistant_message_id",
                "runs": "SELECT run_id, status FROM chat_group_runs ORDER BY run_id",
                "slots": "SELECT * FROM chat_group_run_slots ORDER BY run_id",
            }.items()}

    def checkpoint(self, stage, change, group):
        committed = []

        def commit():
            self.change(change)
            committed.append(change)

        if stage == "retrieval":
            identify = search._conflicting_skus

            def after_gate(*args):
                result = identify(*args)
                commit()
                return result

            hook = patch.object(search, "_conflicting_skus", side_effect=after_gate)
        elif stage == "save":
            owner = chat_groups.GroupRun if group else chat_storage
            method = "save_reply" if group else "save_message"
            save = getattr(owner, method)

            def before_save(*args, **kwargs):
                if kwargs.get("validate"):
                    commit()
                return save(*args, **kwargs)

            hook = patch.object(owner, method, autospec=True, side_effect=before_save)
        else:
            prepare = RequestBudget.prepare
            step = admission._STEP if stage == "selection" else admission._VERIFY_STEP

            def after_prepare(*args, **kwargs):
                result = prepare(*args, **kwargs)
                if kwargs["step"] == step:
                    commit()
                return result

            hook = patch.object(RequestBudget, "prepare", autospec=True, side_effect=after_prepare)
        return hook, committed

    def test_unauthenticated_and_expired_entry(self):
        group = self.group()
        expired = self.reader
        self.reader = self.login("owner")
        for entry, conversation in (("ordinary", None), ("workgroup", group)):
            for auth_state, headers in (("anonymous", {}), ("expired", expired)):
                with self.subTest(entry=entry, auth_state=auth_state):
                    row = self.chat(f"{entry}-{auth_state}", MAIN, ASK, group=conversation, headers=headers)
                    self.assertEqual((row["http_status"], row["history"]["status"]), (401, 401))
                    self.assertFalse(any(row["counts"].values()))
                    self.assertIsNone(row["trace"])
