"""R5-A paired HTTP replay using synthetic pump service documentation."""

from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_task044_t2_r3_admission as harness


SCOPE = ("service-bench", "CA", "NXR-526")
ACTIVE, NEXT = "service-current", "service-next"
LOAD = "台面调平且护罩合拢后均匀静压时检修盖的静压上限是多少？"
WIDTH = "面板的净宽是多少？"
WIDTH_PARAPHRASE = "那块面板有多宽呀？"
THICKNESS = "面板的净厚是多少？"
COMPOSITION = "减振垫的配方成分是什么？"
LINK = "适用条件见「加压准备」。"
PREP = "先拆下调试软管，再将旋钮锁在定位槽内。"
CAP = "护罩合拢后均匀静压不得超过 34 kPa。"


def spec(row):
    return "specs", "规格\t数值\t单位\t工况\t备注\n" + row + "\n", row


def manual(title, body, anchor=None):
    return "manual", f"## 1 | {title}\n{body}\n", anchor or body


DOCS = {
    "limit": spec("检修盖允许静压\t27\tkPa\t台面调平，护罩合拢后均匀静压\t" + LINK),
    "inline": manual("检修盖静压限制", "台面调平时，" + CAP + LINK, CAP),
    "paragraph": manual("检修盖静压限制", "检修盖静压上限为 34 kPa。\n适用工况：台面调平，护罩合拢后均匀静压。\n" + LINK,
                        "检修盖静压上限为 34 kPa。"),
    "paragraph-open": manual("检修盖静压限制", "检修盖静压上限为 34 kPa。\n适用工况：台面调平，护罩打开后均匀静压。\n" + LINK,
                              "检修盖静压上限为 34 kPa。"),
    "equivalent": manual("检修盖静压限制", "台面调平时，" + CAP.replace("34 kPa", "27000 Pa") + LINK,
                         CAP.replace("34 kPa", "27000 Pa")),
    "lower": manual("检修盖静压限制", "台面调平时，" + CAP.replace("不得超过", "不得低于") + LINK,
                    CAP.replace("不得超过", "不得低于")),
    "other-object": manual("泵体外壳静压限制", "台面调平时，" + CAP + LINK, CAP),
    "other-mode": manual("检修盖静压限制", "台面调平时，" + CAP.replace("合拢", "打开") + LINK,
                         CAP.replace("合拢", "打开")),
    "other-dimension": manual("检修盖静压限制", "台面调平时，" + CAP.replace("kPa", "kg") + LINK,
                              CAP.replace("kPa", "kg")),
    "width": spec("面板净宽\t63\tmm\t安装后\t实测"),
    "width-next": spec("面板净宽\t69\tmm\t安装后\t实测"),
    "prep": manual("加压准备", PREP),
    "prep-equivalent": manual("加压步骤", PREP),
    "prep-changed": manual("另一加压步骤", "保留调试软管并使旋钮保持自由转动。"),
    "faq": ("faq", "## packing | 随箱减振垫\nQ: 随箱减振垫有多厚？\nA: 随箱减振垫的厚度是 3 mm。\n",
            "随箱减振垫的厚度是 3 mm。"),
    "faq-withheld": ("faq", "## composition | 减振垫\nQ: 减振垫的配方成分是什么？\nA: 该减振垫的配方成分未公开。\n",
                     "该减振垫的配方成分未公开。"),
}
for key, heading in (("prep-equivalent", "加压步骤"), ("prep-changed", "另一加压步骤")):
    DOCS["inline-" + key] = manual("检修盖静压限制", "台面调平时，" + CAP + LINK.replace("加压准备", heading), CAP)


@dataclass(frozen=True)
class Case:
    question: str
    rank: tuple
    proposals: tuple
    verified: tuple = ()
    resolved: tuple = ()
    invalid_json: bool = False
    finish: str = "stop"


class AdmissionR5ATests(unittest.TestCase):
    fixed_ranking = harness.AdmissionTests.fixed_ranking

    @classmethod
    def setUpClass(cls):
        cls.phase = os.environ.get("AD_PRODUCT_R5A_PHASE")
        if os.environ.get("AD_PRODUCT_AUDIT_GUARD") != "1" or cls.phase not in {"before", "after"}:
            raise unittest.SkipTest("Use the R5-A offline runner")
        import probes

        cls.probes = probes
        cls.baseline = {}
        if cls.phase == "before":
            from backend.rag import product_candidate_admission as admission

            path = Path(os.environ["AD_PRODUCT_R5A_BASELINE"])
            cls.baseline = {"__name__": admission.__name__}
            exec(compile(path.read_bytes(), str(path), "exec"), cls.baseline)

    def audit(self, name):
        from backend.agent.llm_provider import ProviderFactory
        from backend.database import database
        from backend.rag import product_evidence as rag

        audit = self.probes.Audit(self.probes.ROOT, name, None)
        ctx = self.enterContext(ExitStack())
        audit.setup(ctx)
        files = audit.path / "sources"
        with closing(database.get_db()) as conn:
            with conn:
                conn.execute("INSERT INTO listing_test_shops VALUES (?, ?, 1)", SCOPE[:2])
                conn.execute("INSERT INTO listing_test_products VALUES (?, ?, ?, 1, ?, '[]', 3500, 6)",
                             (*SCOPE, "检修台试验泵"))
            for version in (ACTIVE, NEXT):
                documents = []
                for name, (kind, content, _) in DOCS.items():
                    if (name == "width-next") != (version == NEXT):
                        continue
                    filename = name + ".txt"
                    (files / filename).write_bytes(content.encode())
                    documents.append({"id": name, "kind": kind, "file": filename})
                rag.import_release(conn, {"target": self.probes.target(SCOPE), "version": version,
                                          "documents": documents}, files)
            rag.activate(conn, self.probes.target(SCOPE), ACTIVE)
        audit.seed = audit.read_db()
        audit.raw = []
        self.addCleanup(audit.save)

        def complete(**kwargs):
            response = audit.complete(**kwargs)
            record = audit.calls[-1]
            choice = response.choices[0]
            if record["stage"] == "verification":
                choice = SimpleNamespace(finish_reason=audit.case.finish, message=SimpleNamespace(
                    content='{"verified": [1]' if audit.case.invalid_json else choice.message.content))
            raw = {"stage": record["stage"], "finish_reason": choice.finish_reason,
                   "content": choice.message.content, "request": record["request"]}
            audit.raw.append(raw)
            return SimpleNamespace(choices=[choice])

        ctx.enter_context(patch.object(ProviderFactory.create().chat.completions, "create", complete))
        return audit

    @staticmethod
    def provider(case):
        def response(_, stage, payload):
            ids = {source["document"]: source["id"] for source in payload["sources"]}

            def excerpt(doc):
                return {"id": ids[doc], "quote": DOCS[doc][2]}

            if stage == "selection":
                return {"parts": [{"clauses": [idx], "status": "supported" if docs else "missing",
                                   "sources": [excerpt(doc) for doc in docs]}
                                  for idx, docs in enumerate(case.proposals, 1)]}
            return {"verified": list(case.verified), "resolved": [
                {"id": idx, "status": status, "claims": [{**excerpt(doc), "requires": [excerpt(link) for link in links]}
                                                             for doc, links in claims]}
                for idx, status, claims in case.resolved]}

        return response

    def run_case(self, audit, tag, case, before, after, *, group=False):
        from backend.rag import product_candidate_admission as admission

        audit.case, audit.plan = case, self.provider(case)
        group_id = audit.group() if group else None
        diagnostics = []
        capture = admission.observe_evaluation(diagnostics.append) if self.phase == "after" else nullcontext()
        with ExitStack() as stack:
            stack.enter_context(capture)
            stack.enter_context(self.fixed_ranking(case.rank))
            if self.phase == "before":
                stack.enter_context(patch.object(admission, "select", self.baseline["select"]))
            answer, terminal, ids = audit.chat(tag, scope=SCOPE, question=case.question, group=group_id)
        trace = audit.traces[-1]
        history = audit.history(tag + "-history", group=group_id)
        checks = next(step["evidence"] for step in trace["trace"]["steps"] if step["action"] == "chat_retrieval")
        chunks = {doc: audit.chunk(SCOPE, ACTIVE, doc)["chunk_id"] for doc in case.rank}
        docs = {cid: doc for doc, cid in chunks.items()}
        observed = [(fact["status"], tuple(docs[cid] for cid in fact["chunk_ids"])) for fact in checks["fact_checks"]]
        sdk = [call for call in audit.calls if call["request"] == tag]
        self.assertEqual([doc for doc in case.rank], [docs[cid] for cid in checks["candidate_ids"]])
        self.assertEqual([call["stage"] for call in sdk], ["selection", "verification"])
        self.assertEqual(terminal["type"], "done")
        self.assertEqual(history["status"], 200)
        receipt = history["response"] if group else history["response"]["data"][-1]
        self.assertEqual(list(dict.fromkeys(self.probes.IDS.findall(self.probes.serialized(receipt)))), ids)
        self.assertEqual(next(step["evidence"]["final_citation_ids"] for step in trace["trace"]["steps"]
                              if step["action"] == "save_reply"), ids)
        originals = {}
        for cid in ids:
            entry = audit.original(f"{tag}-get-{docs[cid]}", cid)
            other = audit.original(f"{tag}-denied-{docs[cid]}", cid, "other")
            body = entry["response"]
            self.assertEqual((entry["status"], entry["cache_control"], other["status"]), (200, "no-store", 404))
            self.assertEqual(body["original"][body["start_offset"]:body["end_offset"]], body["content"])
            self.assertIn(body["content"], answer)
            originals[docs[cid]] = {"status": 200, "url": entry["request"]["path"],
                                    "location": body["locations"][0]["location"]}
        raw = [item for item in audit.raw if item["request"] == tag]
        if self.phase == "after":
            internal_raw = [(event["finish_reason"], event["content"]) for event in diagnostics
                            if event["event"] == "raw_response"]
            self.assertEqual(internal_raw, [(item["finish_reason"], item["content"]) for item in raw])
            finalized = next(event for event in diagnostics if event["event"] == "admission_finalized")
            self.assertEqual(finalized["requests"], checks["fact_checks"])
            client_output = self.probes.serialized([receipt, next(entry["response"] for entry in audit.http
                                                                  if entry["label"] == tag)])
            self.assertNotIn("raw_response", client_output)
            self.assertNotIn("review_parsed", client_output)
        row = {"phase": self.phase, "trace_id": trace["trace_id"], "entry": "group" if group else "ordinary",
               "candidate_order": checks["candidate_ids"], "selection_payload": sdk[0]["payload"],
               "review_payload": sdk[-1]["payload"],
               "raw": raw, "diagnostics": diagnostics, "fact_checks": checks["fact_checks"], "originals": originals,
               "adopted": ids, "observed": observed, "history_receipt": receipt}
        (audit.path / (tag + ".json")).write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(observed, before if self.phase == "before" else after)
        for fact in checks["fact_checks"]:
            if fact["status"] == "missing":
                self.assertIn(fact["question"], answer.split("缺少以下依据：", 1)[1])
                if ids:
                    self.assertGreater(answer.index("缺少以下依据："), answer.index("原文回查"))
            else:
                for claim in fact["claims"]:
                    for ref in (claim["source"], *claim["requires"]):
                        marker = f"{docs[ref['chunk_id']]}.txt · {ref['location']}"
                        block = next(block for block in answer.split("\n\n") if marker in block)
                        self.assertIn(fact["question"], block)
                        if fact["status"] == "conflict":
                            self.assertIn("冲突来源", block)
        return row

    @staticmethod
    def pair(doc):
        return (("limit", ("prep",)), (doc, ("prep",)))

    def test_mixed_and_conflict_controls(self):
        audit = self.audit("mixed")
        missing, width = ("missing", ()), ("verified", ("width",))
        for group in (False, True):
            doc = "paragraph" if group else "inline"
            case = Case(LOAD + WIDTH + COMPOSITION, ("width", doc, "faq", "limit", "prep"),
                        (("limit", doc), ("width",), ()), (2,),
                        ((1, "conflict", self.pair(doc)), (3, "supported", (("faq", ()),))))
            with self.subTest(doc=doc):
                self.run_case(audit, doc, case, [missing, width, ("verified", ("faq",))],
                              [("conflict", ("limit", "prep", doc)), width, missing], group=group)
        for doc in ("equivalent", "lower", "other-object", "other-mode", "paragraph-open", "other-dimension"):
            with self.subTest(doc=doc):
                case = Case(LOAD, ("limit", doc, "prep"), (("limit",),), (1,), ((1, "conflict", self.pair(doc)),))
                self.run_case(audit, doc, case, [missing], [missing])
        for dependency in ("prep-equivalent", "prep-changed"):
            with self.subTest(dependency=dependency):
                doc = "inline-" + dependency
                case = Case(LOAD, ("limit", doc, "prep", dependency), (("limit", doc),), (),
                            ((1, "conflict", (("limit", ("prep",)), (doc, (dependency,)))),))
                expected = [("conflict", ("limit", "prep", doc, dependency))] if dependency == "prep-equivalent" else [missing]
                self.run_case(audit, dependency, case, [missing], expected, group=True)
        self.run_case(audit, "prep-equivalent-shorthand", Case(
            LOAD, ("limit", "inline-prep-equivalent", "prep", "prep-equivalent"), (("limit",),), (1,),
        ), [("verified", ("limit", "prep"))],
            [("conflict", ("limit", "prep", "inline-prep-equivalent", "prep-equivalent"))], group=True)

    def test_recovery_and_attribution(self):
        audit = self.audit("review")
        missing, width = ("missing", ()), ("verified", ("width",))
        cases = (
            ("confirm", Case(WIDTH, ("width",), (("width",),), (1,)), [width], [width]),
            ("omit", Case(WIDTH, ("width",), (("width",),)), [missing], [missing]),
            ("wrong-request", Case(WIDTH + COMPOSITION, ("width", "faq"), (("width",), ("faq",)), (1, 2),
                                   ((2, "supported", (("width", ()),)),)), [width, missing], [width, missing]),
            ("malformed", Case(WIDTH, ("width",), (("width",),), (1,), invalid_json=True), [missing], [missing]),
            ("truncated", Case(WIDTH, ("width",), (("width",),), (1,), finish="length"), [missing], [missing]),
            ("same-unit", Case(THICKNESS, ("width",), ((),), (), ((1, "supported", (("width", ()),)),)),
             [width], [missing]),
            ("replace", Case(WIDTH, ("faq", "width"), (("faq",),), (), ((1, "supported", (("width", ()),)),)),
             [width], [width]),
            ("supplement", Case(WIDTH_PARAPHRASE, ("faq", "width"), ((),), (), ((1, "supported", (("width", ()),)),)),
             [width], [width]),
            ("faq-supported", Case("那块随箱减振垫有多厚呀？", ("faq",), ((),), (),
                                   ((1, "supported", (("faq", ()),)),)),
             [("verified", ("faq",))], [("verified", ("faq",))]),
            ("faq-withheld", Case(COMPOSITION, ("faq-withheld",), ((),), (),
                                  ((1, "supported", (("faq-withheld", ()),)),)),
             [("verified", ("faq-withheld",))], [missing]),
        )
        for tag, case, before, after in cases:
            with self.subTest(tag=tag):
                row = self.run_case(audit, tag, case, before, after)
                if self.phase == "after":
                    event, rid, reason = {
                        "confirm": ("shorthand_checked", 1, None),
                        "omit": ("model_did_not_confirm", 1, None),
                        "wrong-request": ("detail_checked", 2, "excerpt_answers_other_request"),
                        "malformed": ("review_unavailable", None, "invalid_json"),
                        "truncated": ("review_unavailable", None, "incomplete_decision"),
                        "same-unit": ("detail_checked", 1, "request_property_mismatch"),
                        "replace": ("detail_checked", 1, None),
                        "supplement": ("detail_checked", 1, None),
                        "faq-supported": ("detail_checked", 1, None),
                        "faq-withheld": ("detail_checked", 1, "supplement_support_unproven"),
                    }[tag]
                    self.assertIn((event, rid, reason), [(item["event"], item.get("request_id"), item.get("reason"))
                                                         for item in row["diagnostics"]])

    def test_dispatch_and_save_gates(self):
        if self.phase == "before":
            return
        for group in (False, True):
            for gate, change in (("dispatch", "version"), ("dispatch", "owner"), ("save", "version"),
                                 ("save", "owner"), ("save", "session")):
                route = "group" if group else "ordinary"
                tag = f"{route}-{gate}-{change}"
                with self.subTest(gate=tag):
                    self.scope_gate(tag, group, gate, change)

    def scope_gate(self, tag, group, gate, change):
        from backend.agent.request_budget import RequestBudget
        from backend.database import chat_groups, chat_storage, database
        from backend.rag import product_candidate_admission as admission, product_evidence as rag

        prepare = RequestBudget.prepare
        audit = self.audit(tag)
        audit.case = Case(WIDTH, ("width", "width-next"), (("width",),), (1,))
        audit.plan = self.provider(audit.case)
        group_id = audit.group() if group else None
        old = audit.chunk(SCOPE, ACTIVE, "width")["chunk_id"]
        new = audit.chunk(SCOPE, NEXT, "width-next")["chunk_id"]
        self.assertEqual(audit.original("active-before", old)["status"], 200)
        self.assertEqual(audit.original("inactive-before", new)["status"], 404)
        timeline = []

        def mutate():
            with closing(database.get_db()) as conn, conn:
                if change == "version":
                    rag.activate(conn, self.probes.target(SCOPE), NEXT)
                elif change == "owner":
                    conn.execute("UPDATE listing_test_shops SET user_id=2 WHERE shop_id=? AND marketplace_id=?", SCOPE[:2])
                else:
                    conn.execute("DELETE FROM sessions WHERE user_id=1")
            timeline.append({"event": "mutation_committed", "gate": gate, "change": change,
                             "sdk_calls_before_commit": [entry["stage"] for entry in audit.calls]})

        def prepare_then_change(budget, payload, **kwargs):
            prepared = prepare(budget, payload, **kwargs)
            if kwargs["step"] == admission._VERIFY_STEP:
                mutate()
            return prepared

        save_owner, save_method = (chat_groups.GroupRun, "save_reply") if group else (chat_storage, "save_message")
        save = getattr(save_owner, save_method)

        def save_after_change(*args, **kwargs):
            if kwargs.get("validate") is not None:
                mutate()
            return save(*args, **kwargs)

        diagnostics = []
        with ExitStack() as context:
            context.enter_context(self.fixed_ranking(audit.case.rank))
            context.enter_context(admission.observe_evaluation(diagnostics.append))
            if gate == "dispatch":
                context.enter_context(patch.object(RequestBudget, "prepare", prepare_then_change))
            else:
                context.enter_context(patch.object(save_owner, save_method, save_after_change))
            answer, terminal, adopted = audit.chat(tag, scope=SCOPE, question=WIDTH, group=group_id)
        history = audit.history("after", group=group_id)
        old_get = audit.original("old-after", old)
        new_get = audit.original("new-after", new if change == "version" else old,
                                 "reader" if change == "version" else "other")
        state = audit.read_db()
        serialized_history = self.probes.serialized(history["response"])
        persisted = self.probes.serialized([state["group_entries"], state["ordinary_turns"]])
        self.assertEqual(len(timeline), 1)
        self.assertEqual([entry["stage"] for entry in audit.calls], timeline[0]["sdk_calls_before_commit"])
        self.assertEqual((adopted, old in serialized_history, old in persisted), ([], False, False))
        self.assertNotIn(DOCS["width"][2], answer)
        self.assertEqual((history["status"], old_get["status"]), (401, 401) if change == "session" else (200, 404))
        if change != "session":
            self.assertEqual(new_get["status"], 200)
        if gate == "dispatch":
            self.assertEqual([item["stage"] for item in audit.calls], ["selection"])
            self.assertEqual([(event["stage"], event["request_ids"]) for event in diagnostics
                              if event["event"] == "authorization_denied"], [(admission._VERIFY_STEP, [1])])
            self.assertEqual(terminal["type"], "done")
        else:
            self.assertEqual([item["stage"] for item in audit.calls], ["selection", "verification"])
            code = "chat_session_invalid" if change == "session" else "product_evidence_scope_changed"
            self.assertEqual((terminal["type"], terminal["error_code"]), ("error", code))
        row = {"trace_id": audit.traces[-1]["trace_id"], "route": "group" if group else "ordinary", "gate": gate,
               "change": change, "events": [*timeline, *diagnostics], "terminal": terminal, "adopted": adopted,
               "raw": audit.raw, "history_status": history["status"], "get_old": old_get["status"],
               "get_new": new_get["status"]}
        (audit.path / "gate.json").write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
