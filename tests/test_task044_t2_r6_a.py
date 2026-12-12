"""Check detailed admission through the fixed SDK and isolated chat routes."""

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend.rag import product_candidate_admission as admission
from backend.rag import product_evidence as rag
from backend.database import database
from tests import test_task044_t2_r3_admission as harness, test_task044_t2_r5_a1 as a1
from tests.test_task044_t2_r5_a import manual, spec


SCOPE = ("metrology-lab", "CA", "NX-806")
VERSION, OLD = "bench-current", "bench-old"
BODY = "活动脚宽度为 27 mm，活动脚厚度为 8 mm。承托脚宽度为 35 mm。"
WIDTH, THICK = "活动脚宽度为 27 mm", "活动脚厚度为 8 mm"
OTHER = "承托脚宽度为 35 mm"
EN_WIDTH = "What is the width of the moving foot?"
ZH_WIDTH = "活动脚的宽度是多少？"
EN_CLEARANCE = "What is the travel clearance of the locking carriage?"
ZH_CLEARANCE = "锁定滑架的活动间隙是多少？"
SPAN = "定位尺行程范围"
MODE = "检测架闭合"
RANGE_ASK = f"{MODE}，{SPAN}是多少？"
RANGE_MIXED = "What is the locator travel range with the test stand closed?"
LINK = "适用条件见「检验前准备」"
ADVISE = "试用时建议先加约 13 g 抛光剂，再按表面状况增减。"
TRY = "抛光剂试用建议起始用量是几克？"
MINIMUM = "厂家规定的抛光剂硬性最低用量是几克？"
DOCS = {
    "geometry": manual("定位脚", BODY),
    "clearance": spec("锁定滑架活动间隙\t21\tmm\t装入状态\t平直测量"),
    "clearance-en": spec("Locking carriage travel clearance\t21\tmm\tInstalled position\tStraight measurement"),
    "width-copy": spec("活动脚宽度\t27\tmm\t以整机安装态为准\t位置标识向上"),
    "width-qualified": spec(f"活动脚宽度\t27\tmm\t以整机安装态为准\t{LINK}"),
    "prep-a": manual("检验前准备", "先把两只定位销插到底，再锁住基准挡块。"),
    "prep-b": manual("另一份检验前准备", "先把两只定位销插到底，再锁住基准挡块。"),
    "range-a": spec(f"{SPAN}\t15–40\tmm\t{MODE}\t条件详见《prep-a.txt》的「检验前准备」"),
    "range-b": spec(f"{SPAN}\t15–45\tmm\t{MODE}\t条件详见《prep-b.txt》的「另一份检验前准备」"),
    "range-converted": spec(f"{SPAN}\t1.5–4\tcm\t{MODE}\t条件详见《prep-b.txt》的「另一份检验前准备」"),
    "range-mode": spec(f"{SPAN}\t15–45\tmm\t检测架开启\t条件详见《prep-b.txt》的「另一份检验前准备」"),
    "range-other": spec(f"移动尺行程范围\t15–45\tmm\t{MODE}\t条件详见《prep-b.txt》的「另一份检验前准备」"),
    "range-secondary": spec(f"{SPAN}\t15–45\tmm\t{MODE}\t优先级：低；条件详见《prep-b.txt》的「另一份检验前准备」"),
    "advice": manual("抛光剂试用", ADVISE),
    "dose": manual("抛光剂工作规程", "抛光剂硬性最低用量为 9 g。"),
}


class AdmissionR6ATests(unittest.TestCase):
    fixed_ranking = harness.AdmissionTests.fixed_ranking

    @classmethod
    def setUpClass(cls):
        if os.getenv("AD_PRODUCT_AUDIT_GUARD") != "1":
            raise unittest.SkipTest("Use the R6-A offline runner")
        import probes

        cls.probes = probes

    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.audit = self.probes.Audit(self.probes.ROOT, self._testMethodName, None)
        self.audit.setup(stack)
        self.addCleanup(self.audit.save)
        with closing(database.get_db()) as conn:
            with conn:
                conn.execute("INSERT INTO listing_test_shops VALUES (?, ?, 1)", SCOPE[:2])
                conn.execute("INSERT INTO listing_test_products VALUES (?, ?, ?, 1, ?, '[]', 1500, 4)",
                             (*SCOPE, "定位检验台"))
            directory = self.audit.path / "sources"
            documents = []
            for doc, (kind, content, _) in DOCS.items():
                filename = doc + ".txt"
                (directory / filename).write_bytes(content.encode())
                documents.append({"id": doc, "kind": kind, "file": filename})
            target = self.probes.target(SCOPE)
            rag.import_release(conn, {"target": target, "version": VERSION, "documents": documents}, directory)
            filename = "obsolete.txt"
            (directory / filename).write_text(DOCS["range-b"][1], encoding="utf-8")
            rag.import_release(conn, {"target": target, "version": OLD, "documents": [
                {"id": "obsolete", "kind": "specs", "file": filename},
            ]}, directory)
            rag.activate(conn, target, VERSION)
        self.audit.seed = self.audit.read_db()

    def exercise(self, label, question, ranking, *, proposals=(), review=(), verified=(), accepted=(),
                 expected, group=False, finish="stop", invalid_body=None, binding_finish="stop",
                 subjects=None):
        diagnostics, captured = [], []
        group_id = self.audit.group() if group else None

        def complete(**kwargs):
            payload = json.loads(kwargs["messages"][-1]["content"])
            by_document = {source["document"]: source for source in payload["sources"]}
            labels = {source["id"]: name for name, source in by_document.items()}

            def excerpt(choice):
                doc, quote = choice
                source = by_document[doc]
                return {"id": source["id"], "quote": quote or source["text"]}

            def claim(choice):
                doc, quote, requires = choice
                return {**excerpt((doc, quote)), "requires": [excerpt((link, None)) for link in requires]}

            end = "stop"
            if "clauses" in payload:
                stage = "selection"
                value = {"parts": [{"clauses": clauses, "status": "supported" if choices else "missing",
                                    "sources": [excerpt(choice) for choice in choices]}
                                   for clauses, choices in proposals]}
            elif "requests" in payload:
                stage, end = "verification", finish
                value = {"verified": list(verified), "resolved": [
                    {"id": rid, "status": status, "claims": [claim(choice) for choice in choices]}
                    for rid, status, choices in review]}
            else:
                stage, end = "binding", binding_finish
                value = {"confirmed": [{"request": rid, "source": by_document[doc]["id"]}
                                       for rid, doc in accepted]}
                for item, decision in zip(value["confirmed"], accepted, strict=True):
                    if subjects and decision in subjects:
                        item["subject"] = subjects[decision]
                actual = {(check["request"], labels[check["source"]]) for check in payload["checks"]}
                self.assertTrue(set(accepted) <= actual)
                for check in payload["checks"]:
                    self.assertIn(check["quote"], by_document[labels[check["source"]]]["text"])
            text = invalid_body if stage == "verification" and invalid_body is not None else json.dumps(value, ensure_ascii=False)
            captured.append({"stage": stage, "payload": payload, "finish_reason": end, "content": text})
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason=end, message=SimpleNamespace(content=text))])

        client = admission.ProviderFactory.create()
        with (patch.object(client.chat.completions, "create", side_effect=complete),
              self.fixed_ranking(ranking), admission.observe_evaluation(diagnostics.append)):
            answer, terminal, ids = self.audit.chat(label, SCOPE, question, group_id)
        self.assertEqual(terminal["type"], "done")
        steps = {step["action"]: step["evidence"] for step in self.audit.traces[-1]["trace"]["steps"]
                 if "evidence" in step}
        trace = steps["chat_retrieval"]
        self.assertEqual(ids, steps["save_reply"]["final_citation_ids"])
        self.assertEqual(trace["candidate_ids"], [self.audit.chunk(SCOPE, VERSION, doc)["chunk_id"]
                                                  for doc in ranking if doc != "obsolete"])
        history = self.audit.history(label + "-refresh", group=group_id)
        self.assertEqual(history["status"], 200)
        refreshed = history["response"] if group else history["response"]["data"][-1]
        self.assertEqual(list(dict.fromkeys(self.probes.IDS.findall(self.probes.serialized(refreshed)))), ids)
        checks, adopted, reads = trace["fact_checks"], [], {}
        for fact in checks:
            documents = []
            for assertion in fact["claims"]:
                for ref in (assertion["source"], *assertion["requires"]):
                    cid = ref["chunk_id"]
                    if cid not in reads:
                        original = self.audit.original(label + "-get-" + cid[:10], cid)
                        denied = self.audit.original(label + "-denied-" + cid[:10], cid, "other")
                        self.assertEqual((original["status"], original["cache_control"], denied["status"]),
                                         (200, "no-store", 404))
                        reads[cid] = {"original": original, "denied_status": denied["status"]}
                    body = reads[cid]["original"]["response"]
                    quote = body["original"][ref["start_offset"]:ref["end_offset"]]
                    self.assertEqual(quote, body["content"])
                    self.assertIn(quote, answer)
                    documents.append(ref["document_id"])
            if fact["status"] == "missing":
                self.assertIn(fact["question"], answer.split("缺少以下依据：", 1)[1])
            adopted.append((fact["status"], tuple(documents)))
        self.assertEqual(adopted, expected)
        raw = [event for event in diagnostics if event["event"] == "raw_response"]
        self.assertEqual([(event["finish_reason"], event["content"]) for event in raw],
                         [(call["finish_reason"], call["content"]) for call in captured])
        sse = next(entry for entry in self.audit.http if entry["label"] == label)
        self.assertNotIn("raw_response", self.probes.serialized([sse, refreshed]))
        row = {"entry": "group" if group else "ordinary", "sdk": captured, "diagnostics": diagnostics,
               "candidate_ids": trace["candidate_ids"], "facts": checks, "adopted": ids,
               "sse": sse, "refreshed_history": history, "originals": reads}
        if any(fact["status"] == "conflict" for fact in checks):
            from scripts import eval_product_sealed

            def generate(_, budget, **kwargs):
                row["generation_input"] = json.loads(kwargs["messages"][-1]["content"])
                return SimpleNamespace(choices=[SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content='{"answer":"Fixture draft","citations":[]}'),
                )], usage=None, model="fixed-sdk")

            evidence = [{"ok": True, "quote": reads[cid]["original"]["response"]["content"]} for cid in ids]
            generation_row = {"done": True, "ranking_attested": True, "input": {"query": question},
                              "retrieval_trace": trace}
            with patch.object(eval_product_sealed, "create_completion", side_effect=generate):
                draft = eval_product_sealed.generate(SimpleNamespace(model="fixed-sdk"), generation_row, evidence, {})
            self.assertEqual(draft["status"], "generated")
            self.assertEqual([entry["text"] for entry in row["generation_input"]["evidence"]],
                             [entry["quote"] for entry in evidence])
        (self.audit.path / (label + ".json")).write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n",
                                                       encoding="utf-8")
        return row

    def test_precedence_and_failed_detail(self):
        fabricated = ("geometry", "活动脚宽度为 900 mm", ())
        for label, status, choices, expected in (
            ("forged", "supported", (fabricated,), ("geometry",)),
            ("forged-conflict", "conflict", (fabricated, ("width-copy", None, ())), ("geometry",)),
            ("other-attribute", "supported", (("geometry", THICK, ()),), ("geometry",)),
            ("missing-dependency", "supported", (("width-qualified", None, ()),), ("geometry",)),
            ("replacement", "supported", (("width-copy", None, ()),), ("width-copy",)),
            ("added-condition", "supported", (("width-qualified", None, ("prep-a",)),), ("width-qualified", "prep-a")),
        ):
            with self.subTest(label=label):
                row = self.exercise(label, ZH_WIDTH, ("geometry", "width-copy", "width-qualified", "prep-a"),
                                    proposals=(([1], (("geometry", WIDTH),)),),
                                    verified=(1,), review=((1, status, choices),),
                                    expected=[("verified", expected)], group=label == "added-condition")
                detail = next(event for event in row["diagnostics"] if event["event"] == "detail_checked")
                self.assertEqual(detail.get("retained_shorthand"), expected == ("geometry",))

    def test_bilingual_full_clause_and_neighbor(self):
        for label, quote, supported in (("paragraph", None, True), ("supporting-clause", WIDTH, True),
                                        ("adjacent-attribute", THICK, False), ("adjacent-object", OTHER, False)):
            with self.subTest(label=label):
                row = self.exercise(label, EN_WIDTH + ZH_CLEARANCE, ("geometry", "clearance"),
                                    proposals=(([1], ()), ([2], (("clearance", None),))), verified=(2,),
                                    review=((1, "supported", (("geometry", quote, ()),)),),
                                    accepted=((1, "geometry"),) if supported else (),
                                    subjects={(1, "geometry"): "活动脚宽度"} if label == "supporting-clause" else None,
                                    expected=[("verified", ("geometry",)) if supported else ("missing", ()),
                                              ("verified", ("clearance",))], group=label != "paragraph")
                if label == "adjacent-object":
                    self.assertEqual(row["sdk"][-1]["stage"], "binding")
                    self.assertEqual(row["sdk"][-1]["content"], '{"confirmed": []}')
        for label, question, doc in (("english-to-chinese-spec", EN_CLEARANCE, "clearance"),
                                     ("chinese-to-english-spec", ZH_CLEARANCE, "clearance-en")):
            self.exercise(label, question, (doc,), proposals=(([1], ()),),
                          review=((1, "supported", ((doc, None, ()),)),), accepted=((1, doc),),
                          expected=[("verified", (doc,))])

    def test_neighbor_confirmation_cannot_override_claim_subject(self):
        for group in (False, True):
            for label, quote, subjects, status in (
                ("archived-confirmation", OTHER, None, "missing"),
                ("different-subject-confirmed", OTHER, {(1, "geometry"): "活动脚宽度"}, "missing"),
                ("right-subject-confirmed", WIDTH, {(1, "geometry"): "活动脚宽度"}, "verified"),
            ):
                with self.subTest(group=group, label=label):
                    row = self.exercise(f"subject-{group}-{label}", EN_WIDTH + ZH_CLEARANCE, ("geometry", "clearance"),
                                        proposals=(([1], ()), ([2], (("clearance", None),))), verified=(2,),
                                        review=((1, "supported", (("geometry", quote, ()),)),),
                                        accepted=((1, "geometry"),), subjects=subjects, group=group,
                                        expected=[(status, ("geometry",) if status == "verified" else ()),
                                                  ("verified", ("clearance",))])
                    self.assertEqual(row["sdk"][-1]["payload"]["checks"][0]["subjects"],
                                     ["承托脚宽度", "活动脚宽度"])
                    answer = self.probes.serialized(row["sse"])
                    if status == "verified":
                        self.assertIn("依据摘录：" + WIDTH, answer)
                    else:
                        self.assertNotIn(OTHER, answer)

    def test_same_format_intervals_and_conditions(self):
        for label, doc, reason in (("real", "range-b", None), ("equivalent", "range-converted", "conflict_equivalent_value"),
                                   ("other-mode", "range-mode", "conflict_condition_mismatch"),
                                   ("other-object", "range-other", "conflict_fact_identity_mismatch"),
                                   ("lower-precedence", "range-secondary", "conflict_priority_mismatch")):
            with self.subTest(label=label):
                claims = (("range-a", None, ("prep-a",)), (doc, None, ("prep-b",)))
                row = self.exercise(label, RANGE_ASK, ("range-a", doc, "prep-a", "prep-b", "obsolete"),
                                    proposals=(([1, 2], (("range-a", None), (doc, None))),),
                                    review=((1, "conflict", claims),),
                                    expected=[("missing", ())] if reason else [
                                        ("conflict", ("range-a", "prep-a", doc, "prep-b"))], group=reason is None)
                detail = next(event for event in row["diagnostics"] if event["event"] == "detail_checked")
                if reason:
                    self.assertEqual(detail["peer_checks"][0]["reason"], reason)
                else:
                    self.assertEqual(len(row["facts"][0]["claims"]), 2)
                    self.assertEqual(len(row["originals"]), 4)
        pair = (("range-a", None, ("prep-a",)), ("range-b", None, ("prep-b",)))
        self.exercise("conflict-overrides-single-conclusion", RANGE_ASK,
                      ("range-a", "range-b", "prep-a", "prep-b"),
                      proposals=(([1, 2], (("range-a", None),)),), verified=(1,),
                      review=((1, "supported", (pair[1],)),),
                      expected=[("conflict", ("range-b", "prep-b", "range-a", "prep-a"))])
        self.exercise("same-requested-endpoint", f"{MODE}，{SPAN}下限是多少？",
                      ("range-a", "range-b", "prep-a", "prep-b"), proposals=(([1, 2], ()),),
                      review=((1, "conflict", pair),), expected=[("missing", ())])
        for label, accepted, expected in (
            ("translated-conflict", ((1, "range-a"), (1, "range-b")),
             [("conflict", ("range-a", "prep-a", "range-b", "prep-b"))]),
            ("one-side-unconfirmed", ((1, "range-a"),), [("missing", ())]),
        ):
            self.exercise(label, RANGE_MIXED, ("range-a", "range-b", "prep-a", "prep-b"),
                          proposals=(([1], ()),), review=((1, "conflict", pair),), accepted=accepted,
                          expected=expected, group=True)
        old = self.audit.chunk(SCOPE, OLD, "obsolete")["chunk_id"]
        self.assertEqual(self.audit.original("old-original", old)["status"], 404)

    def test_trial_and_mandatory_minimum(self):
        for label, question, doc, expected in (
            ("trial", TRY, "advice", [("verified", ("advice",))]),
            ("required-from-advice", MINIMUM, "advice", [("missing", ())]),
            ("actual-minimum", MINIMUM, "dose", [("verified", ("dose",))]),
            ("unrelated-quantity", "环孔孔径是多少毫米？", "advice", [("missing", ())]),
        ):
            self.exercise(label, question, (doc,), proposals=(([1], ((doc, None),)),), verified=(1,),
                          review=((1, "supported", ((doc, None, ()),)),), expected=expected,
                          group=label == "required-from-advice")

    def test_protocol_errors_and_model_abstention(self):
        for label, options, event, reason in (
            ("no-confirmation", {}, "model_did_not_confirm", None),
            ("truncated", {"verified": (1,), "finish": "length"}, "review_unavailable", "incomplete_decision"),
            ("invalid-json", {"invalid_body": "{invalid json"}, "review_unavailable", "invalid_json"),
            ("duplicate-json-field", {"invalid_body": '{"verified":[],"verified":[1]}'},
             "review_unavailable", "duplicate_response_field"),
        ):
            row = self.exercise(label, ZH_WIDTH, ("geometry",), proposals=(([1], (("geometry", WIDTH),)),),
                                expected=[("missing", ())], **options)
            self.assertIn((event, reason), [(item["event"], item.get("reason")) for item in row["diagnostics"]])
        row = self.exercise("binding-truncated", EN_CLEARANCE, ("clearance",), proposals=(([1], ()),),
                            review=((1, "supported", (("clearance", None, ()),)),), accepted=((1, "clearance"),),
                            binding_finish="length", expected=[("missing", ())])
        self.assertIn("binding_unavailable", [event["event"] for event in row["diagnostics"]])


class ArchivedAdmissionR6ATests(unittest.TestCase):
    seed_archive = a1.AdmissionR5A1Tests.seed_archive
    add_catalog_item = staticmethod(a1.AdmissionR5A1Tests.add_catalog_item)

    def test_frozen_sdk_payloads_on_both_routes(self):
        if os.getenv("AD_PRODUCT_AUDIT_GUARD") != "1" or not os.getenv("AD_R6A_ARCHIVE_FIXTURE"):
            self.skipTest("Use the R6-A offline runner with the archived replay fixture")
        import probes

        cases = json.loads(Path(os.environ["AD_R6A_ARCHIVE_FIXTURE"]).read_bytes())
        for case, fixture in cases.items():
            with self.subTest(case=case), ExitStack() as stack:
                audit = probes.Audit(probes.ROOT, "archived-" + case, None)
                audit.setup(stack)
                self.seed_archive(audit, fixture)
                group_id = audit.group()
                try:
                    for phase, expected in fixture["phases"].items():
                        for group in (None, group_id):
                            label = phase + ("-group" if group else "-ordinary")
                            self.replay_http(audit, fixture, expected, label, group)
                finally:
                    audit.save()

    def replay_http(self, audit, fixture, expected, label, group):
        from backend.database import product_documents
        from probes import IDS

        scope = fixture["scope"]
        observations, received = [], []

        def retrieve(_, conn, user, target, query, **options):
            rows = product_documents.scoped_chunks(conn, user, rag._scope(target), "structured")
            visible = {row["chunk_id"]: rag._hit(row) for row in rows}
            ordered = [visible[hit["chunk_id"]] for hit in fixture["candidates"]]
            self.assertEqual(ordered, fixture["candidates"])
            return {"target": target, "version": fixture["version"], "candidates": ordered,
                    "evidence": [], "status": "insufficient_evidence", "reason": "no_active_sources"}, rows

        def complete(**kwargs):
            dispatch = expected["payloads"][len(received)]
            payload = json.loads(kwargs["messages"][-1]["content"])
            self.assertEqual((payload, kwargs["max_tokens"]), (dispatch["payload"], dispatch["max_tokens"]))
            stage = dispatch["stage"]
            event = expected["responses"].get(stage)
            received.append({"stage": stage, "payload": payload, "response": event})
            if event is None:
                raise ValueError("response not in archive")
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason=event["finish_reason"], message=SimpleNamespace(content=event["content"]),
            )])

        client = admission.ProviderFactory.create()
        with (patch.object(client.chat.completions, "create", side_effect=complete),
              patch.object(rag.ProductEvidence, "retrieve", retrieve),
              admission.observe_evaluation(observations.append)):
            answer, terminal, citation_ids = audit.chat(label, scope, fixture["query"], group)
        trace = audit.traces[-1]["trace"]
        stages = {step["action"]: step["evidence"] for step in trace["steps"] if "evidence" in step}
        self.assertEqual(terminal["type"], "done")
        self.assertEqual(len(received), len(expected["payloads"]))
        self.assertEqual(citation_ids, expected["expected_ids"])
        self.assertEqual(stages["save_reply"]["final_citation_ids"], citation_ids)
        self.assertEqual(stages["chat_retrieval"]["fact_checks"], expected["expected_facts"])
        history = audit.history(label + "-refresh", group=group)
        self.assertEqual(history["status"], 200)
        refreshed = history["response"]["data"]
        if group:
            history_text = [item["content"] for item in refreshed["entries"] if item["kind"] == "assistant"][-1]
        else:
            history_text = [item["content"] for item in refreshed if item["role"] == "assistant"][-1]
        self.assertEqual(IDS.findall(history_text), citation_ids)
        originals = {}
        for fact in expected["expected_facts"]:
            if fact["status"] == "missing":
                for text in (answer, history_text):
                    self.assertIn(fact["question"], text.split("缺少以下依据：", 1)[1])
            for claim in fact["claims"]:
                for ref in (claim["source"], *claim["requires"]):
                    cid = ref["chunk_id"]
                    if cid not in originals:
                        original = audit.original(label + "-get-" + cid[:10], cid)
                        denied = audit.original(label + "-denied-" + cid[:10], cid, "other")
                        self.assertEqual((original["status"], original["cache_control"], denied["status"]),
                                         (200, "no-store", 404))
                        originals[cid] = {"read": original, "denied_status": denied["status"]}
                    body = originals[cid]["read"]["response"]
                    self.assertIn(body["original"][ref["start_offset"]:ref["end_offset"]], answer)
                    self.assertTrue(any(fact["question"] in block and cid in block for block in history_text.split("\n\n")))
        sse = next(entry for entry in audit.http if entry["label"] == label)
        row = {"sdk": received, "diagnostics": observations, "facts": expected["expected_facts"],
               "sse": sse, "history": history, "originals": originals, "citations": citation_ids}
        (audit.path / (label + ".json")).write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n",
                                                   encoding="utf-8")
