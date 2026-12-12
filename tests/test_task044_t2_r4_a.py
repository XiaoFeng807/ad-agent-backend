"""R4-A SDK, SSE, original GET, Trace and SQLite regression on a synthetic deposition tool."""

from contextlib import ExitStack, closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import mkdtemp
import unittest
from unittest.mock import patch

from tests import test_task044_t2_r3_admission as harness


SCOPE = ("carbon-bench", "GB", "PVDX-382")
OLD, ACTIVE = "coat-v1", "coat-v2"
GAP = "探头收回时喷头的回零间隙是多少？"
LATCH = "guard door 的 latch 怎么合呀？"
GASKET = "guard door 的 gasket 用啥料呀？"
WRONG = "探头收回时喷头的内孔直径是多少？"
UNRELATED = "冷阱的报警阈值是几度？"
HISTORIC = "旧版资料写喷头回零间隙为 16 mm，现在探头收回时是多少？"
TAIL = "分别按探头收回工况和检修门关闭前的操作"
ROW = "喷头回零间隙\t24\tmm\t探头收回\t适用条件见「探头准备」"
OLD_ROW = "喷头回零间隙\t16\tmm\t探头收回\t台架记录"
ORIFICE = "喷头内孔直径\t9\tmm\t探头收回\t台架记录"
CONDITION = "将校验块取下并固定定位销，确认探头已完全收回。"
LATCH_TEXT = "Guard door latch: press and rotate clockwise until the catch clicks."
GASKET_TEXT = "Guard door gasket is silicone rubber."
MANUAL = "喷头的回零间隙是 31 mm"
MIDDLE = "在探头收回时，"
END = "。适用条件见「探头准备」。"


def spec(row):
    return "specs", "属性\t数值\t单位\t条件\t备注\n" + row + "\n", row.strip()


def manual(title, body, anchor=None):
    return "manual", f"## 1 | {title}\n{body}\n", anchor or body


DOCS = {
    "gap": spec(ROW),
    "old": spec(OLD_ROW),
    "orifice": spec(ORIFICE),
    "latch": manual("Closing the guard door", LATCH_TEXT + "\n" + GASKET_TEXT, LATCH_TEXT),
    "condition": manual("探头准备", CONDITION),
    "manual-gap": manual("喷头校验", MIDDLE + MANUAL + END, MANUAL),
    "inline-manual-gap": manual("回零校验", "喷头的回零间隙在探头收回时为 34 mm。" + END[1:],
                                "喷头的回零间隙在探头收回时为 34 mm"),
    "equivalent": manual("间隙单位换算", MIDDLE + MANUAL.replace("31 mm", "2.4 cm") + END,
                         MANUAL.replace("31 mm", "2.4 cm")),
    "other-mode": manual("展开探头的测量", "在探头伸出时，" + MANUAL + END, MANUAL),
    "other-mode-tail": manual("展开探头的测量", MANUAL + "，此数据仅适用于探头伸出。", MANUAL),
    "other-mode-paragraph": manual("喷头校验", MIDDLE + MANUAL + END + "\n气动测量时必须锁定外壳。", MANUAL),
    "other-object": manual("喷口外壳的测量", MIDDLE + MANUAL.replace("喷头", "喷口外壳") + END,
                           MANUAL.replace("喷头", "喷口外壳")),
}
MISSING = ("missing", ())


def supported(*docs):
    return "verified", docs


def conflict(*docs):
    return "conflict", docs


@dataclass(frozen=True)
class Case:
    question: str
    rank: tuple
    selection: tuple
    before: tuple
    after: tuple
    verified: tuple = ()
    resolved: tuple = ()
    group: bool = False


class AdmissionR4ATests(unittest.TestCase):
    catalog = harness.AdmissionTests.catalog
    fixed_ranking = harness.AdmissionTests.fixed_ranking

    @classmethod
    def setUpClass(cls):
        if os.environ.get("AD_PRODUCT_AUDIT_GUARD") != "1" or "AD_PRODUCT_R4A_CARD" not in os.environ:
            raise unittest.SkipTest("Use the R4-A offline runner")
        import probes

        cls.probes = probes
        cls.output = Path(mkdtemp(prefix="r4a-", dir=probes.ROOT))
        cls.card = Path(os.environ["AD_PRODUCT_R4A_CARD"])
        cls.before_only = os.environ["AD_PRODUCT_R4A_BEFORE_ONLY"] == "1"
        cls.matrix = []
        print(f"Evidence directory: {cls.output}", flush=True)

    @classmethod
    def tearDownClass(cls):
        (cls.output / "matrix.json").write_text(json.dumps(cls.matrix, ensure_ascii=False, indent=2) + "\n",
                                               encoding="utf-8")

    def import_docs(self, audit, documents, version):
        from backend.database import database
        from backend.rag import product_evidence as rag

        directory = audit.path / "sources"
        manifest = {"target": self.probes.target(SCOPE), "version": version, "documents": []}
        for name in documents:
            kind, content, _ = DOCS[name]
            filename = f"{name}.txt"
            (directory / filename).write_text(content, encoding="utf-8", newline="\n")
            manifest["documents"].append({"id": name, "kind": kind, "file": filename})
        with closing(database.get_db()) as conn:
            with conn:
                conn.execute("INSERT OR IGNORE INTO listing_test_shops VALUES (?, ?, 31)", SCOPE[:2])
                conn.execute("INSERT OR IGNORE INTO listing_test_products VALUES (?, ?, ?, 1, ?, '[]', 2600, 15)",
                             (*SCOPE, "碳片沉积仪"))
            rag.import_release(conn, manifest, directory)
            rag.activate(conn, manifest["target"], version)
        audit.seed = audit.read_db()

    def setup_catalog(self, name):
        audit = self.catalog(name)
        self.import_docs(audit, ("old",), OLD)
        self.import_docs(audit, (name for name in DOCS if name != "old"), ACTIVE)
        original = audit.complete

        def complete(**kwargs):
            try:
                return original(**kwargs)
            finally:
                audit.calls[-1]["options"] = {key: kwargs[key] for key in
                                             ("max_tokens", "temperature", "timeout", "response_format")}

        from backend.agent.llm_provider import ProviderFactory
        self.enterContext(patch.object(ProviderFactory.create().chat.completions, "create", complete))
        return audit

    @staticmethod
    def provider(case):
        def response(_, stage, payload):
            ids = {source["document"]: source["id"] for source in payload["sources"]}

            def anchor(doc):
                doc, excerpt = doc if isinstance(doc, tuple) else (doc, DOCS[doc][2])
                return {"id": ids.get(doc, 99999), "quote": excerpt}

            if stage == "selection":
                return {"parts": [
                    {"clauses": list(indices), "status": status, "sources": [anchor(doc) for doc in docs]}
                    for indices, status, docs in case.selection
                ]}
            return {"verified": list(case.verified), "resolved": [
                {"id": idx, "status": status, "claims": [
                    {**anchor(doc), "requires": [anchor(link) for link in links]} for doc, links in claims]}
                for idx, status, claims in case.resolved
            ]}

        return response

    def compare(self, audit, name, case):
        from backend.agent import product_evidence_reply as reply
        from backend.rag import product_candidate_admission as admission

        audit.plan = self.provider(case)
        runs = []
        evidence_path = audit.path / "evidence.json"
        for phase, expected in (("before", case.before), ("after", case.after)):
            if phase == "after" and self.before_only:
                break
            tag = name + "-" + phase
            with ExitStack() as stack:
                stack.enter_context(self.fixed_ranking(case.rank))
                if phase == "before":
                    for module, member in ((admission, "select"), (reply, "reply")):
                        path = self.card / "baseline" / (module.__name__.split(".")[-1] + ".py")
                        namespace = {"__name__": module.__name__}
                        exec(compile(path.read_bytes(), str(path), "exec"), namespace)
                        stack.enter_context(patch.object(module, member, namespace[member]))
                group = audit.group() if case.group else None
                answer, terminal, ids = audit.chat(tag, scope=SCOPE, question=case.question, group=group)
            trace = audit.traces[-1]["trace"]
            retrieval, saved = (next(step["evidence"] for step in trace["steps"] if step["action"] == action)
                                for action in ("chat_retrieval", "save_reply"))
            ids_by_doc = {doc: audit.chunk(SCOPE, OLD if doc == "old" else ACTIVE, doc)["chunk_id"]
                          for doc in case.rank}
            docs_by_id = {cid: doc for doc, cid in ids_by_doc.items()}
            calls = [call for call in audit.calls if call["request"] == tag]
            turn = audit.read_db()["group_entries" if group else "ordinary_turns"][-1]
            receipt = turn["content" if group else "answer"]
            originals = []
            for cid in ids:
                doc = docs_by_id[cid]
                item = audit.original(tag + "-" + doc, cid)
                denied = audit.original(tag + "-" + doc + "-other", cid, "other")
                self.assertEqual((item["status"], denied["status"], item["cache_control"]), (200, 404, "no-store"))
                body = item["response"]
                self.assertEqual(body["original"][body["start_offset"]:body["end_offset"]], body["content"])
                self.assertIn(body["content"], answer)
                originals.append({"document": doc, "path": item["request"]["path"], "status": 200,
                                  "denied": 404, "location": body["locations"][0]["location"]})
            observed = tuple((check["status"], tuple(docs_by_id[cid] for cid in check["chunk_ids"]))
                             for check in retrieval["fact_checks"])
            runs.append({"stage": phase, "label": tag, "observed": observed, "answer": answer, "receipt": receipt,
                         "candidate_documents": [docs_by_id[cid] for cid in retrieval["candidate_ids"]],
                         "checks": retrieval["fact_checks"], "sdk": calls, "links": originals,
                         "trace_id": audit.traces[-1]["trace_id"]})
            self.assertEqual((terminal["type"], saved["final_citation_ids"]), ("done", ids))
            self.assertEqual(self.probes.IDS.findall(receipt), ids)
            self.assertEqual(runs[-1]["candidate_documents"], [doc for doc in case.rank if doc != "old"])
            self.assertEqual([call["stage"] for call in calls], ["selection", "verification"])
            self.assertEqual([call["options"]["max_tokens"] for call in calls], [1800, 256])
            self.assertEqual(observed, expected)
            if phase == "after":
                for check in retrieval["fact_checks"]:
                    request = next(item for item in calls[1]["payload"]["requests"] if item["id"] == check["id"])
                    self.assertEqual((check["clauses"], check["question"]), (request["clauses"], request["text"]))
                    question = " ".join(check["question"].split())
                    if check["status"] == "missing":
                        self.assertIn(question, answer.split("缺少以下依据：", 1)[1])
                        continue
                    for claim in check["claims"]:
                        doc = docs_by_id[claim["source"]["chunk_id"]]
                        source = next(block for block in answer.split("\n\n") if f"{doc}.txt ·" in block)
                        self.assertIn(question, source)
                        block = next(block for block in receipt.split("\n\n") if f"{doc}.txt ·" in block)
                        self.assertIn(question, block)
                        for condition in claim["requires"]:
                            condition_doc = docs_by_id[condition["chunk_id"]]
                            self.assertIn(question, next(block for block in receipt.split("\n\n")
                                                         if f"{condition_doc}.txt ·" in block))
                self.assertEqual(ids, list(dict.fromkeys(cid for check in retrieval["fact_checks"]
                                                        for cid in check["chunk_ids"])))
        self.matrix.append({"scenario": name, "question": case.question, "runs": runs, "evidence": str(evidence_path)})
        return runs

    def test_swap_reuse_replacement_and_partial(self):
        audit = self.setup_catalog("bindings")
        rank = ("orifice", "latch", "gap", "condition")
        selected = (((1,), "supported", ("gap",)), ((2,), "supported", ("latch",)))
        correct = (supported("gap", "condition"), supported("latch"))
        for name, case in (
            # Reject the swapped detail and keep independently confirmed attributions.
            ("full-swap", Case(GAP + LATCH, rank, selected, (supported("latch"), supported("gap", "condition")),
                               correct, (1, 2),
                               ((1, "supported", (("latch", ()),)), (2, "supported", (("gap", ("condition",)),))))),
            ("partial-swap-with-shorthand", Case(GAP + LATCH, rank, selected,
                                                  (supported("latch"), supported("latch")),
                                                  correct, (1, 2),
                                                  ((1, "supported", (("latch", ()),)),))),
            ("ordered-correct", Case(GAP + LATCH, rank, selected, correct, correct, (1, 2), group=True)),
            ("substitute-correct-evidence", Case(GAP + LATCH, rank,
                                                  (((1,), "supported", ("orifice",)), selected[1]),
                                                  correct, correct, (2,),
                                                  ((1, "supported", (("gap", ("condition",)),)),))),
            ("adjacent-property", Case(WRONG, rank, (selected[0],), (supported("gap", "condition"),), (MISSING,),
                                       (1,), ((1, "supported", (("gap", ("condition",)),)),))),
            ("adjacent-property-without-correct-candidate", Case(
                WRONG, ("gap", "condition"), (selected[0],), (supported("gap", "condition"),), (MISSING,), (1,))),
            ("partial-missing", Case(GAP + UNRELATED, rank, (selected[0], ((2,), "missing", ())),
                                     (correct[0], MISSING), (correct[0], MISSING), (1,))),
            ("reuse-with-specific-excerpts", Case(LATCH + GASKET, rank,
                  (((1,), "supported", ("latch",)), ((2,), "supported", (("latch", GASKET_TEXT),))),
                  (supported("latch"), supported("latch")), (supported("latch"), supported("latch")), (),
                  ((1, "supported", (("latch", ()),)), (2, "supported", ((("latch", GASKET_TEXT), ()),))))),
            ("same-region-wrong-excerpt", Case(LATCH + GASKET, rank,
                  (((1,), "supported", ("latch",)), ((2,), "supported", (("latch", GASKET_TEXT),))),
                  (supported("latch"), supported("latch")), (supported("latch"), MISSING), (1,),
                  ((2, "supported", (("latch", ()),)),))),
        ):
            with self.subTest(scenario=name):
                self.compare(audit, name, case)

    def test_conflict_cross_format_and_negative_controls(self):
        audit = self.setup_catalog("conflict")
        selected = (((1,), "supported", ("gap", "manual-gap")),)
        rank = ("gap", "manual-gap", "condition")
        pair = (("gap", ("condition",)), ("manual-gap", ("condition",)))
        expected = (conflict("gap", "condition", "manual-gap"),)
        self.compare(audit, "cross-format-explicit", Case(GAP, rank, selected, (MISSING,), expected, (),
                                                          ((1, "conflict", pair),)))
        self.compare(audit, "cross-format-review-abstains", Case(GAP, rank, selected, (MISSING,), expected))
        inline_pair = (("gap", ("condition",)), ("inline-manual-gap", ("condition",)))
        self.compare(audit, "cross-format-condition-in-prose-subject", Case(
            GAP, ("gap", "inline-manual-gap", "condition"), (((1,), "supported", ("gap", "inline-manual-gap")),),
            (MISSING,), (conflict("gap", "condition", "inline-manual-gap"),), (),
            ((1, "conflict", inline_pair),)))
        root = (((1,), "supported", ("gap",)),)
        single = (supported("gap", "condition"),)
        self.compare(audit, "review-confirms-only-one-side", Case(GAP, rank, root, single, expected, (1,)))
        self.compare(audit, "invalid-detail-remains-missing", Case(GAP, rank, selected, (MISSING,), (MISSING,), (1,),
                                                                   ((1, "conflict", pair[:1]),)))
        latch = supported("latch")
        self.compare(audit, "conflict-before-other-supported-question", Case(
            GAP + LATCH, (*rank, "latch"), (*selected, ((2,), "supported", ("latch",))),
            (MISSING, latch), (*expected, latch), (2,), group=True))
        for document in ("equivalent", "other-mode", "other-object", "other-mode-tail", "other-mode-paragraph"):
            with self.subTest(document=document):
                self.compare(audit, "no-conflict-" + document, Case(
                    GAP, ("gap", document, "condition"), (((1,), "supported", ("gap",)),), (MISSING,), (MISSING,),
                    (1,), ((1, "conflict", (("gap", ("condition",)), (document, ("condition",) if
                                          document != "other-mode-tail" else ()))),)))
                self.compare(audit, "keep-valid-" + document, Case(
                    GAP, ("gap", document, "condition"), (((1,), "supported", ("gap",)),), single, single, (1,)))
        self.compare(audit, "reject-supported-wrong-mode-replacement", Case(
            GAP, ("gap", "other-mode", "condition"), root, (supported("other-mode", "condition"),), (MISSING,), (),
            ((1, "supported", (("other-mode", ("condition",)),)),)))
        self.compare(audit, "reject-supported-wrong-mode-without-correct-peer", Case(
            GAP, ("other-mode", "condition"), (((1,), "supported", ("other-mode",)),),
            (supported("other-mode", "condition"),), (MISSING,), (1,)))

    def test_context_and_version(self):
        audit = self.setup_catalog("context")
        for name, case in (
            ("old-setup-with-current-request", Case(
                HISTORIC, ("gap", "old", "condition"),
                (((1,), "context", ()), ((2,), "supported", ("gap",))),
                (MISSING,), (supported("gap", "condition"),))),
            ("current-explicit-topic-after-old-claim", Case(
                "旧版资料写喷头内孔直径 16 mm，现在" + GAP, ("gap", "old", "condition", "orifice"),
                (((1,), "context", ()), ((2,), "supported", ("gap",))),
                (MISSING,), (supported("gap", "condition"),))),
            ("scope-is-part-of-question", Case(
                "只看探头收回工况，" + GAP + LATCH,
                ("gap", "latch", "condition"),
                (((1,), "supported", ("latch",)), ((2,), "supported", ("gap",)), ((3,), "supported", ("latch",))),
                (supported("latch"), supported("gap", "condition"), supported("latch")),
                (supported("gap", "condition"), supported("latch")), (1, 2, 3))),
            ("suffix-condition-is-part-of-question", Case(
                "喷头的回零间隙是多少，只看探头收回工况？" + LATCH,
                ("gap", "latch", "condition"),
                (((1,), "supported", ("gap",)), ((2,), "supported", ("latch",)), ((3,), "supported", ("latch",))),
                (supported("gap", "condition"), supported("latch"), supported("latch")),
                (supported("gap", "condition"), supported("latch")), (1, 2, 3))),
        ):
            with self.subTest(scenario=name):
                self.compare(audit, name, case)
        old_id = audit.chunk(SCOPE, OLD, "old")["chunk_id"]
        self.assertEqual(audit.original("old-inactive", old_id)["status"], 404)
        if not self.before_only:
            gap_id = audit.chunk(SCOPE, ACTIVE, "gap")["chunk_id"]
            self.assertEqual(audit.original("current-active", gap_id)["status"], 200)
            self.import_docs(audit, ("old",), OLD)
            history = self.probes.serialized(audit.history("after-version-switch")["response"])
            self.assertNotIn(gap_id, history)
            self.assertNotIn("gap.txt", history)
            self.assertIn("部分或全部商品资料引用已失效", history)
            self.assertIn(gap_id, self.probes.serialized(audit.read_db()["ordinary_turns"]))

    def test_unreadable_conflict_peer_never_reaches_sdk(self):
        from backend.database import database
        from scripts import sealed_product_fixture as fixture

        audit = self.setup_catalog("unreadable-peer")
        with closing(database.get_db()) as conn, conn:
            conn.execute("CREATE TABLE sealed_product_readers (source_id INT, user_id INT, PRIMARY KEY(source_id,user_id))")
            conn.execute("""INSERT INTO sealed_product_readers
                            SELECT d.id, CASE WHEN d.document_id='manual-gap' THEN 32 ELSE 31 END
                            FROM product_documents d JOIN product_document_releases r ON r.id=d.release_id
                            WHERE r.shop_id=? AND r.marketplace_id=? AND r.sku=?""", SCOPE)
        self.enterContext(fixture.evaluation_access())
        single = (supported("gap", "condition"),)
        runs = self.compare(audit, "unreadable-peer", Case(
            GAP, ("gap", "condition"), (((1,), "supported", ("gap",)),), single, single, (1,)))
        for run in runs:
            self.assertTrue(all("manual-gap" not in self.probes.serialized(call["payload"]) for call in run["sdk"]))
        other = audit.chunk(SCOPE, ACTIVE, "manual-gap")["chunk_id"]
        self.assertEqual(audit.original("unreadable-peer-get", other)["status"], 404)
        self.assertEqual(audit.original("owner-peer-get", other, "other")["status"], 200)

    def test_conflict_peer_is_revalidated_at_verification_handoff(self):
        if self.before_only:
            return
        from backend.agent.request_budget import RequestBudget
        from backend.database import database
        from backend.rag import product_candidate_admission as admission
        from scripts import sealed_product_fixture as fixture

        audit = self.setup_catalog("revoke-on-handoff")
        with closing(database.get_db()) as conn, conn:
            conn.execute("CREATE TABLE sealed_product_readers (source_id INT, user_id INT, PRIMARY KEY(source_id,user_id))")
            conn.execute("""INSERT INTO sealed_product_readers
                            SELECT d.id,31 FROM product_documents d JOIN product_document_releases r ON r.id=d.release_id
                            WHERE r.shop_id=? AND r.marketplace_id=? AND r.sku=?""", SCOPE)
        self.enterContext(fixture.evaluation_access())
        rank = ("gap", "manual-gap", "condition")
        audit.plan = self.provider(Case(GAP, rank, (((1,), "supported", rank[:2]),), (), (), (1,)))
        prepare = RequestBudget.prepare

        def revoke(budget, payload, **kwargs):
            result = prepare(budget, payload, **kwargs)
            if kwargs["step"] == admission._VERIFY_STEP:
                sources = json.loads(result["messages"][-1]["content"])["sources"]
                self.assertEqual([source["document"] for source in sources], list(rank))
                with closing(database.get_db()) as conn, conn:
                    conn.execute("""UPDATE sealed_product_readers SET user_id=32 WHERE source_id IN
                                    (SELECT id FROM product_documents WHERE document_id=?)""", (rank[1],))
                audit.timeline.append({"event": "peer_read_revoked_after_budget", "sources": sources})
            return result

        with self.fixed_ranking(rank), patch.object(RequestBudget, "prepare", revoke):
            answer, terminal, ids = audit.chat("revoke-after-prepare", scope=SCOPE, question=GAP)
        self.assertEqual([call["stage"] for call in audit.calls], ["selection"])
        self.assertEqual((terminal["type"], ids), ("done", []))
        self.assertNotIn("原文回查", answer)
        chunk = audit.chunk(SCOPE, ACTIVE, rank[1])["chunk_id"]
        self.assertEqual(audit.original("peer-no-longer-readable", chunk)["status"], 404)
        self.assertEqual(audit.original("peer-new-owner-read", chunk, "other")["status"], 200)
        trace = next(step["evidence"] for step in audit.traces[-1]["trace"]["steps"] if step["action"] == "chat_retrieval")
        self.assertEqual(trace["status"], "denied")
        self.assertNotIn(chunk, self.probes.serialized(audit.read_db()["ordinary_turns"]))
        self.matrix.append({"scenario": "revoke-peer-after-budget", "question": GAP,
                            "runs": [{"stage": "after", "sdk": audit.calls, "trace_id": audit.traces[-1]["trace_id"]}],
                            "evidence": str(audit.path / "evidence.json")})
