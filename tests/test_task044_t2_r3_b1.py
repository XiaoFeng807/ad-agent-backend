"""Replay condition bundles and wrong-subquestion conflicts through the SDK and HTTP routes."""

from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import mkdtemp
import unittest
from unittest.mock import patch

from tests import test_task044_t2_r3_admission as r3b


OPTICS = ("spectra-lab", "CA", "QZF-71")
RECORDER = ("cycle-lab", "CA", "TWX-86")
VERSION = "bench-v1"
OPTIC_ROW = "校正用环片\t3 片\t按手册 M12 安放"
OPTIC_NOTE = "遮光盖闭合后，将刻线朝向窗口，然后旋紧锁圈。"
COAT = "观察窗采用氧化铝镀层。"
FOCUS_A = "滑台归零时，调焦框的焦面回程为 4 mm。"
FOCUS_B = "滑台归零时，调焦框的焦面回程为 7 mm。"
RECORDER_ROW = 'Probe equilibration\t12\tmin\tSee "Probe preparation" for prerequisites\tBench log'
RECORDER_NOTE = "Flush the cup and seat the sensor fully before starting equilibration."
CYCLE_A = "In low-flow mode, the drain valve cycle duration is 90 s."
CYCLE_B = "In low-flow mode, the drain valve cycle duration is 120 s."
CLEARANCE_A = "The exhaust clearance is 14 cm."
CLEARANCE_B = "The exhaust clearance is 18 cm."
TAGS_FOCUS = "对象：调焦框；测量属性：焦面回程；工况：滑台归零\n"
TAGS_CYCLE = "Component: drain valve; Measured property: cycle duration; Operating mode: low-flow mode\n"
DOCUMENTS = {
    "rings": ("specs", "属性\t数值\t条件\r\n" + OPTIC_ROW + "\r\n", OPTIC_ROW),
    "alignment": ("manual", "## M12 环片对位\n" + OPTIC_NOTE + "\n", OPTIC_NOTE),
    "duplicate": ("manual", "## M12 安放操作\n请先把屏幕旋至背面。\n", "请先把屏幕旋至背面。"),
    "coating": ("manual", "## 1 | 光窗材料\n" + COAT + "\n", COAT),
    "travel-a": ("manual", "## M03 焦面数据\n" + TAGS_FOCUS + FOCUS_A + "\n", FOCUS_A),
    "travel-b": ("manual", "## M04 往返量\n" + TAGS_FOCUS + FOCUS_B + "\n", FOCUS_B),
    "soak": ("specs", "Attribute\tValue\tUnit\tCondition\tNote\n" + RECORDER_ROW + "\n", RECORDER_ROW),
    "probe": ("faq", "## F09 Probe preparation\nQ: How do I prepare the probe?\nA: " + RECORDER_NOTE + "\n",
              RECORDER_NOTE),
    "cycle-a": ("manual", "## M02 Drain tests\n" + TAGS_CYCLE + CYCLE_A + "\n", CYCLE_A),
    "cycle-b": ("manual", "## M06 Valve timing\n" + TAGS_CYCLE + CYCLE_B + "\n", CYCLE_B),
    "clearance-a": ("manual", "## M07 Setup\n" + CLEARANCE_A + "\n", CLEARANCE_A),
    "clearance-b": ("manual", "## M08 Mounting\n" + CLEARANCE_B + "\n", CLEARANCE_B),
}
RINGS_ASK = "校正时环片要放几片呀？"
TRAVEL_ASK = "滑台归零以后调焦框的焦面回程有多大？"
FLICKER_ASK = "调焦框在滑台归零时的最大闪烁频率是多少？"
COAT_ASK = "观察窗用的啥镀层？"
CYCLE_ASK = "low-flow mode 下 drain valve 的 cycle duration 得等多久？"


@dataclass(frozen=True)
class Case:
    question: str
    rank: tuple
    before: tuple
    after: tuple
    propose: tuple = ()
    verify: tuple = ()
    resolve: tuple = ()


class AdmissionB1Tests(unittest.TestCase):
    catalog = r3b.AdmissionTests.catalog
    fixed_ranking = r3b.AdmissionTests.fixed_ranking

    @classmethod
    def setUpClass(cls):
        if os.environ.get("AD_PRODUCT_AUDIT_GUARD") != "1" or "AD_PRODUCT_R3B1_CARD" not in os.environ:
            raise unittest.SkipTest("Use the R3-B run_offline.py --b1 runner")
        import probes

        cls.probes = probes
        cls.output = Path(mkdtemp(prefix="b1-", dir=probes.ROOT))
        path = Path(os.environ["AD_PRODUCT_R3B1_CARD"]) / "baseline" / "product_candidate_admission.py"
        namespace = {"__name__": "backend.rag.product_candidate_admission"}
        exec(compile(path.read_bytes(), str(path), "exec"), namespace)
        cls.baseline = staticmethod(namespace["select"])
        cls.matrix = []
        print(f"Evidence directory: {cls.output}", flush=True)

    @classmethod
    def tearDownClass(cls):
        (cls.output / "matrix.json").write_text(json.dumps(cls.matrix, ensure_ascii=False, indent=2) + "\n",
                                               encoding="utf-8")

    def add_release(self, audit, scope, version, docs, *, activate=False):
        from backend.database import database
        from backend.rag import product_evidence as rag
        from scripts import sealed_product_fixture as fixture

        directory = audit.path / "sources"
        manifest = {"target": self.probes.target(scope), "version": version, "documents": []}
        for document in docs:
            kind, original, _ = DOCUMENTS[document]
            filename = f"{document}.txt"
            (directory / filename).write_bytes(original.encode("utf-8"))
            manifest["documents"].append({"id": document, "kind": kind, "file": filename})
        with closing(database.get_db()) as conn:
            with conn:
                conn.execute("INSERT OR IGNORE INTO listing_test_shops VALUES (?, ?, 31)", scope[:2])
                conn.execute("INSERT OR IGNORE INTO listing_test_products VALUES (?, ?, ?, 1, ?, '[]', 2300, 14)",
                             (*scope, {OPTICS: "纤维光谱采样器", RECORDER: "便携发酵记录器"}[scope]))
            with patch.object(rag, "source_regions", fixture.source_regions):
                rag.import_release(conn, manifest, directory)
            if activate:
                rag.activate(conn, manifest["target"], version)
        audit.seed = audit.read_db()

    def setup_doc_access(self, scope):
        from backend.database import database
        from scripts import sealed_product_fixture as fixture

        with closing(database.get_db()) as conn, conn:
            conn.execute("CREATE TABLE sealed_product_readers (source_id INT, user_id INT, PRIMARY KEY(source_id,user_id))")
            conn.execute("""INSERT INTO sealed_product_readers
                            SELECT d.id,31 FROM product_documents d JOIN product_document_releases r ON r.id=d.release_id
                            WHERE r.shop_id=? AND r.marketplace_id=? AND r.sku=?""", scope)
        self.enterContext(fixture.evaluation_access())

    def transfer_condition(self, document):
        from backend.database import database

        with closing(database.get_db()) as conn, conn:
            conn.execute("""UPDATE sealed_product_readers SET user_id=32 WHERE source_id IN
                            (SELECT id FROM product_documents WHERE document_id=?)""", (document,))

    @staticmethod
    def fixed_provider(case):
        def response(_, stage, payload):
            ids = {source["document"]: source["id"] for source in payload["sources"]}

            def anchor(doc):
                return {"id": ids[doc], "quote": DOCUMENTS[doc][2]}

            if stage == "selection":
                proposed = dict(case.propose)
                parts = []
                for clause in payload["clauses"]:
                    idx = clause["id"]
                    doc = proposed.get(idx)
                    parts.append({"clauses": [idx], "status": "supported" if doc else "missing",
                                  "sources": [anchor(doc)] if doc else []})
                return {"parts": parts}
            return {"verified": list(case.verify), "resolved": [
                {"id": index, "status": status, "claims": [
                    {**anchor(doc), "requires": [anchor(link) for link in links]} for doc, links in claims]}
                for index, status, claims in case.resolve]}

        return response

    def compare(self, audit, name, scope, case, *, version=VERSION):
        from backend.rag import product_candidate_admission as admission

        audit.plan = self.fixed_provider(case)
        outcomes = []
        for phase, expected in (("before", case.before), ("after", case.after)):
            label = f"{name}-{phase}"
            selector = self.baseline if phase == "before" else admission.select
            with self.fixed_ranking(case.rank), patch.object(admission, "select", selector):
                answer, terminal, citations = audit.chat(label, scope=scope, question=case.question)
            self.assertEqual(terminal["type"], "done")
            trace = next(item for item in audit.traces if item["request"] == label)
            retrieval = next(step["evidence"] for step in trace["trace"]["steps"] if step["action"] == "chat_retrieval")
            saved = next(step["evidence"] for step in trace["trace"]["steps"] if step["action"] == "save_reply")
            self.assertEqual([check["status"] for check in retrieval["fact_checks"]], [status for status, _ in expected])
            cited = list(dict.fromkeys(doc for _, docs in expected for doc in docs))
            cid_by_doc = {doc: audit.chunk(scope=scope, version=version, document=doc)["chunk_id"] for doc in case.rank}
            self.assertEqual(retrieval["candidate_ids"], list(cid_by_doc.values()))
            self.assertEqual(citations, [cid_by_doc[doc] for doc in cited])
            self.assertEqual(saved["final_citation_ids"], citations)
            turn = audit.read_db()["ordinary_turns"][-1]
            self.assertTrue(turn["question"].endswith(case.question))
            self.assertEqual(self.probes.IDS.findall(turn["answer"]), citations)
            checks = retrieval["fact_checks"]
            for check, (_, docs) in zip(checks, expected, strict=True):
                self.assertEqual(check["chunk_ids"], [cid_by_doc[doc] for doc in docs])
                if check["status"] == "missing":
                    self.assertIn(check["question"], answer.split("缺少以下依据：", 1)[1])
                elif check["status"] == "conflict":
                    self.assertIn(f"对「{check['question']}」存在冲突", answer)
            originals = []
            for doc, cid in zip(cited, citations, strict=True):
                original = audit.original(f"{label}-{doc}", cid)
                body = original["response"]
                start, end = body["start_offset"], body["end_offset"]
                self.assertEqual((original["status"], original["cache_control"]), (200, "no-store"))
                self.assertEqual(body["content"], body["original"][start:end])
                self.assertIn(DOCUMENTS[doc][2], answer)
                self.assertEqual(audit.original(f"{label}-{doc}-denied", cid, "other")["status"], 404)
                originals.append({"document": doc, "path": original["request"]["path"], "http": original["status"],
                                  "location": body["locations"][0]["location"], "offsets": [start, end]})
            model_calls = [call for call in audit.calls if call["request"] == label]
            self.assertEqual([call["stage"] for call in model_calls], ["selection", "verification"])
            outcomes.append({"stage": phase, "ranking": retrieval["candidate_ids"], "trace_id": trace["trace_id"],
                             "answer": answer, "receipt": turn["answer"], "checks": checks, "links": originals,
                             "calls": [call["stage"] for call in model_calls], "sdk": model_calls})
        self.matrix.append({"scenario": name, "question": case.question, "candidate_documents": case.rank,
                            "runs": outcomes, "evidence": str(audit.path / "evidence.json")})
        return outcomes

    def test_condition_pair_and_missing_targets(self):
        audit = self.catalog("conditions")
        self.add_release(audit, OPTICS, VERSION, ("rings", "alignment", "duplicate"), activate=True)
        missing = ("missing", ())
        bound = ("verified", ("rings", "alignment"))
        for name, case in (
            ("numbered-shorthand", Case(RINGS_ASK, ("rings", "alignment"), (missing,), (bound,),
                                         ((1, "rings"),), (1,))),
            ("numbered-explicit", Case(RINGS_ASK, ("rings", "alignment"), (bound,), (bound,), ((1, "rings"),),
                                        resolve=((1, "supported", (("rings", ("alignment",)),)),))),
            ("review-abstains", Case(RINGS_ASK, ("rings", "alignment"), (missing,), (missing,), ((1, "rings"),))),
            ("condition-not-recalled", Case(RINGS_ASK, ("rings",), (missing,), (missing,), ((1, "rings"),), (1,))),
            ("ambiguous-number", Case(RINGS_ASK, ("rings", "alignment", "duplicate"), (missing,), (missing,),
                                      ((1, "rings"),), (1,))),
        ):
            with self.subTest(case=name):
                before, after = self.compare(audit, name, OPTICS, case)
                if name == "numbered-shorthand":
                    old, new = [run["sdk"][1]["payload"] for run in (before, after)]
                    self.assertEqual(old["requests"][0]["proposed"], [1])
                    self.assertEqual(new["requests"][0]["proposed"], [1, 2])
                    self.assertEqual(new["sources"][0]["requires"], [2])
                    self.assertEqual(after["checks"][0]["claims"][0]["requires"][0]["location"], "page:M12")
                elif name in ("condition-not-recalled", "ambiguous-number"):
                    self.assertIsNone(after["sdk"][1]["payload"]["sources"][0]["requires"])
                    self.assertEqual(after["sdk"][1]["payload"]["requests"][0]["proposed"], [])

    def test_conflict_belongs_to_its_own_subquestion(self):
        audit = self.catalog("conflicts")
        self.add_release(audit, OPTICS, VERSION, ("travel-a", "coating", "travel-b"), activate=True)
        rank = ("travel-a", "coating", "travel-b")
        pair = (("travel-a", ()), ("travel-b", ()))
        coat, clash, missing = ("verified", ("coating",)), ("conflict", ("travel-a", "travel-b")), ("missing", ())
        for name, question in (
            ("wrong-property", FLICKER_ASK),
            ("wrong-object", "滑台归零时接目环的焦面回程有多大？"),
            ("wrong-mode", "滑台停靠时调焦框的焦面回程有多大？"),
        ):
            with self.subTest(case=name):
                self.compare(audit, name, OPTICS, Case(COAT_ASK + question, rank, (coat, clash), (coat, missing),
                                                       ((1, "coating"),), (1,), ((2, "conflict", pair),)))
        self.compare(audit, "true-conflict-and-partial", OPTICS,
                     Case(COAT_ASK + TRAVEL_ASK + FLICKER_ASK, rank, (coat, clash, clash), (coat, clash, missing),
                          ((1, "coating"),), (1,), ((2, "conflict", pair), (3, "conflict", pair))))

    def test_other_category_and_mixed_language(self):
        audit = self.catalog("mixed")
        self.add_release(audit, RECORDER, VERSION, ("soak", "probe", "cycle-a", "cycle-b", "clearance-a", "clearance-b"),
                         activate=True)
        query = "probe equilibration 要等几分钟呀？" + CYCLE_ASK
        clash = ("conflict", ("cycle-a", "cycle-b"))
        self.compare(audit, "mixed-five-column-faq", RECORDER,
                     Case(query, ("soak", "cycle-a", "cycle-b", "probe"), (("missing", ()), clash),
                          (("verified", ("soak", "probe")), clash), ((1, "soak"),), (1,),
                          ((2, "conflict", (("cycle-a", ()), ("cycle-b", ()))),)))
        pair = (("clearance-a", ()), ("clearance-b", ()))
        rank = ("clearance-a", "clearance-b")
        clear = (("conflict", rank),)
        self.compare(audit, "literal-prose-conflict", RECORDER,
                     Case("What is the exhaust clearance?", rank, clear, clear, resolve=((1, "conflict", pair),)))
        self.compare(audit, "literal-prose-wrong-property", RECORDER,
                     Case("What is the inlet clearance?", rank, clear, (("missing", ()),),
                          resolve=((1, "conflict", pair),)))

    def test_inactive_or_other_account_condition(self):
        from backend.database import database, product_receipt_history
        from backend.rag import product_evidence as rag

        audit = self.catalog("condition-access")
        self.add_release(audit, OPTICS, VERSION, ("rings", "alignment"), activate=True)
        self.add_release(audit, OPTICS, "bench-v2", ("rings",))
        self.setup_doc_access(OPTICS)
        condition = audit.chunk(scope=OPTICS, version=VERSION, document="alignment")["chunk_id"]
        good = Case(RINGS_ASK, ("rings", "alignment"), (("missing", ()),),
                    (("verified", ("rings", "alignment")),), ((1, "rings"),), (1,))
        self.compare(audit, "authorized-condition", OPTICS, good)
        self.transfer_condition("alignment")
        missing = Case(RINGS_ASK, ("rings",), (("missing", ()),), (("missing", ()),), ((1, "rings"),), (1,))
        self.compare(audit, "different-account-condition", OPTICS, missing)
        self.assertEqual(audit.original("condition-after-revoke", condition)["status"], 404)
        self.assertEqual(audit.original("condition-other-account", condition, "other")["status"], 200)
        visible = self.probes.serialized(audit.history("condition-history")["response"])
        self.assertNotIn(condition, visible)
        self.assertIn(product_receipt_history.UNAVAILABLE, visible)
        self.assertIn(condition, self.probes.serialized(audit.read_db()["ordinary_turns"]))
        with closing(database.get_db()) as conn:
            rag.activate(conn, self.probes.target(OPTICS), "bench-v2")
        self.compare(audit, "inactive-version-condition", OPTICS, missing, version="bench-v2")
        self.assertEqual(audit.original("inactive-condition", condition, "other")["status"], 404)

    def test_condition_acl_change_before_sdk(self):
        from backend.agent.request_budget import RequestBudget
        from backend.rag import product_candidate_admission as admission, product_chat_search as search

        audit = self.catalog("condition-handoff")
        self.add_release(audit, OPTICS, VERSION, ("rings", "alignment"), activate=True)
        self.setup_doc_access(OPTICS)
        case = Case(RINGS_ASK, ("rings", "alignment"), (), (), ((1, "rings"),), (1,))
        audit.plan = self.fixed_provider(case)
        original_prepare, original_current = RequestBudget.prepare, search.current
        changed = False
        final = []

        def prepare(budget, payload, **kwargs):
            nonlocal changed
            result = original_prepare(budget, payload, **kwargs)
            if kwargs["step"] == admission._VERIFY_STEP and not changed:
                request = json.loads(result["messages"][-1]["content"])
                self.assertEqual(request["requests"][0]["proposed"], [1, 2])
                self.transfer_condition("alignment")
                changed = True
                audit.timeline.append({"event": "condition_access_changed", "proposed": [1, 2]})
            return result

        def current(user_id, target, check_session, result, sources):
            allowed = original_current(user_id, target, check_session, result, sources)
            if changed:
                event = {"event": "final_scope", "chunks": search.chunk_ids(sources), "allowed": allowed}
                audit.timeline.append(event)
                final.append(event)
            return allowed

        with (self.fixed_ranking(case.rank), patch.object(RequestBudget, "prepare", prepare),
              patch.object(search, "current", current)):
            answer, terminal, citations = audit.chat("revoked-before-sdk", scope=OPTICS, question=RINGS_ASK)
        root, condition = [audit.chunk(scope=OPTICS, version=VERSION, document=doc)["chunk_id"] for doc in case.rank]
        self.assertEqual(final, [{"event": "final_scope", "chunks": [root, condition], "allowed": False}])
        self.assertEqual([call["stage"] for call in audit.calls], ["selection"])
        self.assertEqual((terminal["type"], citations), ("done", []))
        saved, = audit.read_db()["ordinary_turns"]
        self.assertEqual(saved["answer"], answer)
        self.assertNotIn("原文回查", saved["answer"])
        self.assertEqual(audit.original("root-still-readable", root)["status"], 200)
        self.assertEqual(audit.original("condition-no-longer-readable", condition)["status"], 404)
