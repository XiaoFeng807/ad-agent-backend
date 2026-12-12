"""Offline synthetic ASGI comparison for the R6 scope gate."""
import json
import os
import re
import unittest
from collections import Counter
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import observability
from backend.agent.llm_provider import ProviderFactory
from backend.database import chat_groups, chat_storage, database, listing_operations as listing
from backend.rag import product_candidate_admission as admission, product_chat_search as search, product_evidence as rag
from scripts import eval_product_sealed as evaluator, product_generation_guard as guard
from scripts.product_evidence import setup_fixture
from scripts.sealed_product_fixture import evaluation_access
from tests import test_task044_t2_r3_scope as r3

MAIN = ("quartz-ridge", "US", "NIM-510")
SHOP = ("lumen-depot", "US", MAIN[2])
SITE = (MAIN[0], "CA", MAIN[2])
NEAR = (*MAIN[:2], "NIM-510S")
UNRELATED = (*MAIN[:2], "BOX-821")
PRIVATE = ("sable-dock", "US", MAIN[2])
PRIVATE_SITE = (MAIN[0], "FR", MAIN[2])
PRIVATE_OPTION = (*MAIN[:2], "NIM-510R")
DUPLICATE = ("opal-kiosk", "US", MAIN[2])
TITLE = "Nimbus Flux Gauge"
ASK = "常温下标定工作压力是多少？"
FORMAT = "请按「商品资料：店铺 站点 SKU 问题」指定商品。"
VERSION, NEXT = "synthetic-r6-v1", "synthetic-r6-v2"
MARKET_ALIAS = "Polar Bench"
CATALOG = (
    (MAIN, "owner", TITLE), (SHOP, "owner", TITLE), (SITE, "owner", TITLE),
    (NEAR, "owner", TITLE), (UNRELATED, "owner", "Unrelated Packing Case"),
    (PRIVATE, "other", "Hidden Dock Gauge"), (PRIVATE_SITE, "other", "Hidden France Gauge"),
    (DUPLICATE, "owner", TITLE),
    (PRIVATE_OPTION, "owner", "Hidden Calibration Gauge"),
)
ALIASES = (
    ((*SHOP[:2], ""), MARKET_ALIAS), ((*SHOP[:2], ""), "Twin Counter"),
    ((*DUPLICATE[:2], ""), "Twin Counter"), ((*PRIVATE[:2], ""), "Hidden Counter"),
    (MAIN, "Blue Needle"), (NEAR, "Blue Needle"),
)

CASES = {
    "cross_shop_display": (MAIN, f"按 Polar Bench 美国店在售的 {MAIN[2]} 回答。{ASK}", "sku_conflict", ()),
    "cross_site_en": (MAIN, f"Please use the Quartz Ridge Canada offer of {MAIN[2]}. {ASK}", "sku_conflict", ()),
    "cross_site_zh": (MAIN, f"请按加拿大站的 {MAIN[2]} 回答。{ASK}", "sku_conflict", ()),
    "cross_site_possessive": (MAIN, f"请按加拿大的 {MAIN[2]} 回答。{ASK}", "sku_conflict", ()),
    "cross_shop_normalized": (MAIN, f"按 ＬＵＭＥＮ·Ｄｅｐｏｔ 美国店在售的 {MAIN[2]}，{ASK}", "sku_conflict", ()),
    "ambiguous_display": (SHOP, f"按 Twin Counter 美国店在售的 {MAIN[2]} 回答。{ASK}", "denied", ()),
    "denied_display": (MAIN, f"按 Hidden Counter 美国店在售的 {MAIN[2]} 回答。{ASK}", "denied", ()),
    "unknown_display": (MAIN, f"按 Unknown Counter 美国店在售的 {MAIN[2]} 回答。{ASK}", "denied", ()),
    "qualified_unknown_site": (MAIN, f"店铺 {MAIN[0]} 站点 ZZ 的 SKU {MAIN[2]}。{ASK}", "denied", ()),
    "bound_display": (SHOP, f"按 Polar Bench 美国店在售的 {MAIN[2]} 回答。{ASK}", "supported", ()),
    "bound_natural_site": (SITE, f"Use the Quartz Ridge Canada offer of {MAIN[2]}. {ASK}", "supported", ()),
    "bound_ids": (MAIN, f"{'/'.join(MAIN)} 的{ASK}", "supported", ()),
    "normal_sku": (MAIN, f"SKU is {MAIN[2].lower()}。{ASK}", "supported", ()),
    "ordinary_country": (MAIN, f"{MAIN[2]} 标签印有 Canada 及美国制造字样。{ASK}", "supported", ()),
    "country_before_sku": (MAIN, f"Made in Canada {MAIN[2]} serial label. {ASK}", "supported", ()),
    "other_sku": (MAIN, f"{NEAR[2]} 的{ASK}", "sku_conflict", ()),
    "unbound_sku": (MAIN[:2], f"{MAIN[2]} 或 {NEAR[2]} 的{ASK}", "sku_clarification", (MAIN[2], NEAR[2])),
    "unbound_exact": (MAIN[:2], f"{MAIN[2]} 的{ASK}", "sku_clarification", (MAIN[2],)),
    "unbound_title": (MAIN[:2], f"Nimbus, Flux Gauge 的{ASK}", "sku_clarification", (MAIN[2], NEAR[2])),
    "unbound_alias": (MAIN[:2], f"Blue Needle 的{ASK}", "sku_clarification", (MAIN[2], NEAR[2])),
    "unbound_no_match": (MAIN[:2], ASK, "sku_clarification", ()),
    "unbound_denied_scope": (PRIVATE[:2], f"{MAIN[2]} 的{ASK}", "sku_clarification", ()),
    "unbound_unknown_scope": (("no-counter", "US"), f"{MAIN[2]} 的{ASK}", "sku_clarification", ()),
    "unbound_denied_sku": (MAIN[:2], f"SKU {PRIVATE_OPTION[2]} 的{ASK}", "sku_clarification", ()),
    "unbound_unknown_sku": (MAIN[:2], f"SKU NIM-510X 的{ASK}", "sku_clarification", ()),
    "unbound_other_site": (MAIN[:2], f"加拿大站的 {MAIN[2]} 的{ASK}", "sku_clarification", ()),
    "cross_shop_only": (MAIN, f"按 Polar Bench 店在售的 {MAIN[2]} 回答。{ASK}", "sku_conflict", ()),
    "denied_natural_site": (MAIN, f"Please use the Quartz Ridge France offer of {MAIN[2]}. {ASK}", "denied", ()),
    "unknown_natural_site": (MAIN, f"Please use the Quartz Ridge Atlantis offer of {MAIN[2]}. {ASK}", "denied", ()),
    "unknown_with_title": (MAIN[:2], f"{TITLE}，SKU NIM-510X 的{ASK}", "sku_clarification", ()),
    "bound_labeled_site": (MAIN, f"Shop: Quartz Ridge marketplace: United States SKU {MAIN[2]}. {ASK}", "supported", ()),
    "bound_normalized_ids": (MAIN, f"QUARTZ-RIDGE ／ us ／ nim‑510 的{ASK}", "supported", ()),
    "bound_site_code_alias": (MAIN, f"{MAIN[0]}/USA/{MAIN[2]} 的{ASK}", "supported", ()),
    "site_after_sku": (MAIN, f"What about {MAIN[2]} on the Canadian marketplace? {ASK}", "sku_conflict", ()),
    "ordinary_number_path": (MAIN, f"标签格式为 ratio/spec/42。{ASK}", "supported", ()),
    "unlisted_path": (MAIN, f"{MAIN[0]}/{MAIN[1]}/UNKNOWN 的{ASK}", "denied", ()),
}


class ScopeReplay(unittest.TestCase):
    login = r3.ScopeGateTests.login
    group = r3.ScopeGateTests.group

    def setUp(self):
        from fast_server import app

        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(
            database.settings, DIAGNOSIS_SANDBOX_DB_PATH=str(root / "catalog.sqlite3"), DIAGNOSIS_MYSQL_ENABLED=False,
            LLM_PROVIDER="mock", PRODUCT_RERANK_ENABLED=False, PRODUCT_R4_CPU_ENABLED=True,
            JWT_SECRET="synthetic-r6-offline-signing-key",
        ))
        self.enterContext(patch.object(observability, "TRACE_LOG_FILE", root / "traces.jsonl"))
        self.enterContext(patch.object(rag, "BGEEmbedding", r3.FixedEmbedding))
        self.enterContext(patch.object(admission, "enabled", return_value=True))
        self.client = self.enterContext(closing(TestClient(app)))
        self.provider_client = ProviderFactory.create()
        self.provider = self.enterContext(patch.object(
            self.provider_client.chat.completions, "create", side_effect=self.complete,
        ))
        self.retrieve = self.enterContext(patch.object(rag.ProductEvidence, "retrieve", autospec=True,
                                                        side_effect=rag.ProductEvidence.retrieve))
        self.embed = self.enterContext(patch.object(r3.FixedEmbedding, "embed_query", autospec=True,
                                                    side_effect=r3.FixedEmbedding.embed_query))
        self.rerank = self.enterContext(patch.object(search, "get_queue"))
        self.payloads = []
        self.rows = {}
        self.sources = {}
        self.addCleanup(self.write_rows)
        database.init_db()
        with closing(database.get_db()) as conn:
            self.users = setup_fixture(conn, {"catalog": [
                {"target": r3.target(scope), "principal": principal, "title": title}
                for scope, principal, title in CATALOG
            ]})
            with conn:
                # Keep the fixture's metadata identical on both source revisions.
                conn.execute("""CREATE TABLE IF NOT EXISTS listing_test_catalog_aliases (
                    shop_id TEXT, marketplace_id TEXT, sku TEXT, alias TEXT,
                    PRIMARY KEY (shop_id, marketplace_id, sku, alias))""")
                conn.executemany("INSERT INTO listing_test_catalog_aliases VALUES (?, ?, ?, ?)",
                                 [(*scope, alias) for scope, alias in ALIASES])
                conn.execute("""CREATE TABLE sealed_product_readers (
                    source_id INTEGER, user_id INTEGER, PRIMARY KEY (source_id, user_id))""")
            for index, (scope, principal, _) in enumerate((*CATALOG, (MAIN, "owner", TITLE)), 1):
                version = NEXT if index > len(CATALOG) else VERSION
                filename = f"r6-synthetic-pressure-{index}.txt"
                quote = f"常温下标定工作压力为 {60 + index}.2 kPa。"
                (root / filename).write_text(f"## 1 | 工作压力\n{quote}\n", encoding="utf-8")
                rag.import_release(conn, {"target": r3.target(scope), "version": version, "documents": [
                    {"id": "gauge", "kind": "manual", "file": filename},
                ]}, root)
                if version == VERSION:
                    rag.activate(conn, r3.target(scope), version)
                self.sources[scope, version] = {
                    **dict(conn.execute(
                        """SELECT c.chunk_id, d.id AS source_id, d.filename FROM product_documents d
                           JOIN product_document_chunks c ON c.source_id=d.id
                           WHERE d.filename=? AND c.strategy='structured'""", (filename,),
                    ).fetchone()), "quote": quote,
                }
                with conn:
                    reader = "other" if scope == PRIVATE_OPTION else principal
                    conn.execute("INSERT INTO sealed_product_readers VALUES (?, ?)",
                                 (self.sources[scope, version]["source_id"], self.users[reader]))
        self.reader = self.login("owner")
        self.other = self.login("other")

    def complete(self, **kwargs):
        messages = kwargs["messages"]
        payload = json.loads(messages[-1]["content"])
        if "requests" in payload:
            stage = "verification"
            result = {"verified": [item["id"] for item in payload["requests"]]}
        elif "clauses" in payload:
            stage = "selection"
            source = payload["sources"][0]
            quote = next(line for line in source["text"].splitlines() if "工作压力为" in line)
            result = {"parts": [{"clauses": [part["id"]], "status": "supported",
                                 "sources": [{"id": source["id"], "quote": quote}]} for part in payload["clauses"]]}
        elif "answer" in payload:
            stage = "output_review"
            result = {"issues": [], "input_gaps": []}
        else:
            stage = "generation"
            evidence = payload["evidence"]
            result = {"answer": evidence[0]["text"] + " [1]" if evidence else "证据不足。",
                      "citations": [1] if evidence else []}
        self.payloads.append({"stage": stage, "payload": payload})
        return SimpleNamespace(model=kwargs.get("model"), usage=None, choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content=json.dumps(result, ensure_ascii=False)),
        )])

    def get_original(self, scope, headers=None, version=VERSION):
        path = r3.ORIGINAL + self.sources[scope, version]["chunk_id"]
        result = self.client.get(path, headers=self.reader if headers is None else headers)
        return {"path": path, "status": result.status_code, "body": result.json()}

    def history(self, group):
        path = f"/api/chat/conversations/{group}/history" if group else "/api/chat/history"
        response = self.client.get(path, headers=self.reader)
        return {"status": response.status_code, "body": response.json()}

    @staticmethod
    def assistants(history, group):
        data = history["body"].get("data") or {}
        if group:
            return [item["content"] for item in data.get("entries", ()) if item["kind"] == "assistant"]
        return [item["content"] for item in data if item["role"] == "assistant"]

    def chat(self, label, scope, query, group=None, *, evaluate=False, version=VERSION):
        header = f"商品资料：{' '.join(scope)}"
        request = {"message": header + ("\n" if len(scope) == 2 else " ") + query, "chat_view_id": label}
        if group:
            request["conversation_id"] = group
        self.payloads.clear()
        for counter in (self.retrieve, self.embed, self.rerank, self.provider):
            counter.reset_mock()
        response = self.client.post("/api/chat/stream", headers=self.reader, json=request)
        events = ([json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                  if response.status_code == 200 else [])
        trace = observability.get_trace(events[-1]["trace_id"]) if events else None
        step = next((s["evidence"] for s in trace["steps"] if s["action"] == "chat_retrieval"), {}) if trace else {}
        answer = "\n".join(event["content"] for event in events if event["type"] == "text")
        row = self.rows[label] = {
            "request": request, "http": response.status_code, "sse": events, "answer": answer,
            "history": self.history(group), "trace": trace, "retrieval_gate": step,
            "options": re.findall(r"^- [^\n]+ · ([^\n]+)$", answer, re.M),
        }
        chat_payloads = list(self.payloads)
        if evaluate:
            from fast_server import auth_instance

            source = self.sources.get((scope, version))
            checks = []
            if source and source["chunk_id"] in answer:
                row["original"] = self.get_original(scope, version=version)
                checks = [{"ok": row["original"]["status"] == 200, "quote": source["quote"],
                           "chunk_id": source["chunk_id"]}]
            capture = {"retrieval_trace": step, "done": bool(events and events[-1]["type"] == "done"),
                       "ranking_attested": True, "input": {"query": query}, "reply": answer}
            token = self.reader["Authorization"].removeprefix("Bearer ")

            def still_current():
                with closing(database.get_db(read_only=True)) as conn:
                    conn.execute("BEGIN")
                    return len(scope) == 3 and search.current_scope(
                        conn, self.users["owner"], r3.target(scope),
                        lambda read: bool(auth_instance.validate_token(token, connection=read)),
                        version, {item["chunk_id"] for item in checks},
                    )

            draft = evaluator.generate(self.provider_client, capture, checks,
                                       {"max_tokens": 900, "temperature": 0, "timeout": 30})
            review = guard.review_generation(self.provider_client, capture, checks, draft, still_current=still_current)
            row["evaluation"] = {"draft": draft, "output_review": review}
        counts = Counter(item["stage"] for item in self.payloads)
        row["calls"] = {"retrieval": self.retrieve.call_count, "embedding": self.embed.call_count,
                        "rerank": self.rerank.call_count, **{key: counts[key] for key in
                        ("selection", "verification", "generation", "output_review")}}
        row["chat_provider_calls"] = len(chat_payloads)
        row["provider_payloads"] = list(self.payloads)
        return row

    def write_rows(self):
        if directory := os.environ.get("AD_R6_EVIDENCE"):
            output = Path(directory)
            output.mkdir(parents=True, exist_ok=True)
            (output / f"{self._testMethodName}.json").write_text(
                json.dumps(self.rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )

    def test_matrix(self):
        before = os.environ.get("AD_R6_PHASE") == "before"
        with evaluation_access():
            for entry, group in (("ordinary", None), ("workgroup", self.group())):
                replies = {}
                for key, (scope, query, expected, options) in CASES.items():
                    with self.subTest(entry=entry, case=key):
                        row = self.chat(f"{entry}-{key}", scope, query, group, evaluate=True)
                        replies[key] = row["answer"]
                        self.assertEqual(row["sse"][-1]["type"], "done")
                        saved = self.assistants(row["history"], group)[-1]
                        citations = lambda text: re.findall(r3.ORIGINAL + r"[a-f0-9]{64}", text)
                        if citations(row["answer"]):
                            self.assertEqual(citations(saved), citations(row["answer"]))
                        else:
                            self.assertEqual(saved, row["answer"])
                        if before:
                            if key in {"cross_shop_display", "cross_site_en"}:
                                self.assertGreater(row["calls"]["retrieval"], 0)
                            if key in {"unbound_title", "unbound_sku"}:
                                self.assertIn(UNRELATED[2], row["options"])
                            continue
                        self.assertEqual(row["retrieval_gate"]["status"], expected)
                        self.assertEqual(row["options"], list(options))
                        generated = json.dumps([row["answer"], row["trace"], row["provider_payloads"],
                                                self.assistants(row["history"], group)], ensure_ascii=False)
                        for secret in ("Hidden Calibration Gauge", "Hidden Dock Gauge", "Hidden France Gauge", "Hidden Counter",
                                       self.sources[PRIVATE, VERSION]["chunk_id"],
                                       self.sources[PRIVATE_OPTION, VERSION]["chunk_id"],
                                       self.sources[PRIVATE_SITE, VERSION]["chunk_id"]):
                            self.assertNotIn(secret, generated)
                        if expected == "supported":
                            self.assertEqual(row["calls"], dict(retrieval=1, embedding=1, rerank=0, selection=1,
                                                                verification=1, generation=1, output_review=1))
                            self.assertEqual(row["original"]["status"], 200)
                            self.assertEqual(row["evaluation"]["output_review"]["review_status"], "passed")
                        else:
                            self.assertFalse(any(row["calls"].values()), row["calls"])
                            self.assertNotIn(r3.ORIGINAL, row["answer"])
                if not before:
                    self.assertEqual(replies["denied_display"], replies["unknown_display"])
                    self.assertEqual(replies["unbound_denied_scope"], replies["unbound_unknown_scope"])
                    self.assertEqual(replies["unbound_denied_sku"], replies["unbound_unknown_sku"])
                    self.assertEqual(replies["denied_natural_site"], replies["unknown_natural_site"])
                    self.assertEqual(replies["unbound_no_match"], FORMAT)

    def change(self, action):
        with closing(database.get_db()) as conn, conn:
            if action == "version":
                rag.activate(conn, r3.target(MAIN), NEXT)
            elif action == "session":
                conn.execute("DELETE FROM sessions WHERE user_id=?", (self.users["owner"],))
            elif action == "owner":
                conn.execute("UPDATE listing_test_shops SET user_id=? WHERE shop_id=? AND marketplace_id=?",
                             (self.users["other"], *MAIN[:2]))
            else:
                current = self.sources[NEAR, VERSION]["source_id"]
                conn.execute("DELETE FROM sealed_product_readers WHERE source_id=? AND user_id=?",
                             (current, self.users["owner"]))

    def restore(self):
        with closing(database.get_db()) as conn, conn:
            rag.activate(conn, r3.target(MAIN), VERSION)
            conn.execute("UPDATE listing_test_shops SET user_id=? WHERE shop_id=? AND marketplace_id=?",
                         (self.users["owner"], *MAIN[:2]))
            conn.execute("INSERT OR IGNORE INTO sealed_product_readers VALUES (?, ?)",
                         (self.sources[NEAR, VERSION]["source_id"], self.users["owner"]))
        self.reader = self.login("owner")

    def test_production_catalog(self):
        with closing(database.get_db(read_only=True)) as conn:
            production = listing.readable_product_catalog(conn, self.users["owner"])
            with evaluation_access():
                evaluation = listing.readable_product_catalog(conn, self.users["owner"])
        self.assertIn(PRIVATE_OPTION, production)
        self.assertNotIn(PRIVATE_OPTION, evaluation)
        self.assertNotIn(PRIVATE, production)
        self.assertNotIn(PRIVATE, evaluation)
        self.assertIn(MARKET_ALIAS, production[SHOP]["shop_aliases"])
        for entry, group in (("ordinary", None), ("workgroup", self.group())):
            for key in ("cross_shop_display", "cross_site_en", "unbound_title", "unbound_no_match"):
                scope, query, status, options = CASES[key]
                row = self.chat(f"{entry}-{key}", scope, query, group)
                self.assertEqual(row["retrieval_gate"]["status"], status)
                self.assertEqual(row["options"], list(options))
                self.assertFalse(any(row["calls"].values()))
                self.assertEqual(self.assistants(row["history"], group)[-1], row["answer"])
        self.rows["catalog"] = {"production": sorted(production), "evaluation": sorted(evaluation)}

    def test_rerank_eligible_gate_never_dispatches(self):
        with evaluation_access(), patch.multiple(database.settings, PRODUCT_RERANK_ENABLED=True,
                                                  PRODUCT_RERANK_USER_IDS={self.users["owner"]}):
            for entry, group in (("ordinary", None), ("workgroup", self.group())):
                for key in ("cross_shop_display", "cross_site_en", "ambiguous_display", "denied_display",
                            "unknown_display", "unbound_title", "unbound_no_match"):
                    scope, query, expected, _ = CASES[key]
                    row = self.chat(f"{entry}-{key}", scope, query, group, evaluate=True)
                    self.assertEqual(row["retrieval_gate"]["status"], expected)
                    self.assertFalse(any(row["calls"].values()))

    def test_permissions_and_versions(self):
        for entry in ("ordinary", "workgroup"):
            for action in ("owner", "grant", "version", "session"):
                with self.subTest(entry=entry, action=action):
                    self.restore()
                    with evaluation_access() if action == "grant" else nullcontext():
                        group = self.group() if entry == "workgroup" else None
                        label = f"{entry}-{action}"
                        before = self.chat(f"{label}-citation", MAIN, ASK, group)
                        self.assertEqual(before["sse"][-1]["type"], "done")
                        self.assertIn(self.sources[MAIN, VERSION]["chunk_id"], before["answer"])
                        choices = self.chat(f"{label}-options", MAIN[:2], TITLE + " 的" + ASK, group)
                        self.assertEqual(choices["options"], [MAIN[2], NEAR[2]])
                        private = self.get_original(PRIVATE)
                        private_authorized = self.get_original(PRIVATE, self.other)
                        old = self.get_original(MAIN)
                        near = self.get_original(NEAR)
                        next_before = self.get_original(MAIN, version=NEXT)
                        self.assertEqual([item["status"] for item in (private, private_authorized, old, near, next_before)],
                                         [404, 200, 200, 200, 404])
                        self.change(action)
                        after = self.get_original(MAIN)
                        near_after = self.get_original(NEAR)
                        next_after = self.get_original(MAIN, version=NEXT)
                        history = self.history(group)
                        expected = {"owner": (404, 404, 404, 200), "grant": (200, 404, 404, 200),
                                    "version": (404, 200, 200, 200), "session": (401, 401, 401, 401)}
                        self.assertEqual((after["status"], near_after["status"], next_after["status"], history["status"]),
                                         expected[action])
                        if action == "session":
                            denied = self.chat(f"{label}-expired", MAIN, ASK, group, evaluate=True)
                            self.assertEqual(denied["http"], 401)
                            self.assertFalse(any(denied["calls"].values()))
                        else:
                            saved = self.assistants(history, group)
                            self.assertEqual(self.sources[MAIN, VERSION]["chunk_id"] in saved[-2], action == "grant")
                            self.assertEqual(NEAR[2] in saved[-1], action == "version")
                            self.assertEqual(MAIN[2] in saved[-1], action in {"grant", "version"})
                        if action == "version":
                            current = self.chat(f"{label}-active", MAIN, ASK, group, version=NEXT)
                            self.assertIn(self.sources[MAIN, NEXT]["chunk_id"], current["answer"])
                            self.assertNotIn(self.sources[MAIN, VERSION]["chunk_id"],
                                             self.assistants(current["history"], group)[-1])
                        self.rows[f"{label}-get-history"] = {
                            "before": {"authorized": old, "neighbor": near, "inactive": next_before,
                                       "private": private, "private_authorized": private_authorized},
                            "after": {"old": after, "neighbor": near_after, "new": next_after}, "history": history,
                        }

    def test_clarification_save_recheck(self):
        with evaluation_access():
            for entry in ("ordinary", "workgroup"):
                for action in ("grant", "session"):
                    with self.subTest(entry=entry, action=action):
                        self.restore()
                        group = self.group() if entry == "workgroup" else None
                        owner, method = ((chat_groups.GroupRun, "save_reply") if group
                                         else (chat_storage, "save_message"))
                        saved = getattr(owner, method)
                        changes = []

                        def before_save(*args, **kwargs):
                            if kwargs.get("validate"):
                                self.change(action)
                                changes.append(action)
                            return saved(*args, **kwargs)

                        label = f"{entry}-save-{action}"
                        with patch.object(owner, method, autospec=True, side_effect=before_save):
                            row = self.chat(label, MAIN[:2], TITLE + " 的" + ASK, group, evaluate=True)
                        self.assertEqual(changes, [action])
                        code = "chat_session_invalid" if action == "session" else "product_evidence_scope_changed"
                        self.assertEqual(row["sse"][-1]["error_code"], code)
                        self.assertFalse(row["answer"])
                        self.assertFalse(any(row["calls"].values()))
                        self.assertNotIn(TITLE, json.dumps(row["trace"], ensure_ascii=False))
                        if action == "session":
                            self.assertEqual(self.get_original(MAIN)["status"], 401)
                            self.reader = self.login("owner")
                        row["refreshed_after_reauth"] = self.history(group)
                        row["neighbor_original"] = self.get_original(NEAR)
                        self.assertEqual(row["neighbor_original"]["status"], 404 if action == "grant" else 200)
                        self.assertFalse(any(TITLE in reply for reply in
                                             self.assistants(row["refreshed_after_reauth"], group)))


if __name__ == "__main__":
    unittest.main()
