"""R5-A1 paired SDK replays and citation readbacks via both chat routes."""

from contextlib import ExitStack, closing
import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import test_task044_t2_r3_admission as harness
from tests.test_task044_t2_r5_a import manual, spec


SCOPE = ("feeder-service", "CA", "FXP-607")
VERSION = "current"
MODE = "干态运行"
LINK = "适用条件见「装配准备」。"
DECLARE = "对象：导料槽 / chute"
STANDARD = "干态运行时导料槽的静压上限是多少？"
MIXED = "干态运行时 chute 的静压上限是多少？"
SHORT = "干态运行时那个料槽儿的静压上限是多少？"
MATERIAL = "缓冲条的材质是什么？"
WIDTH = "缓冲条有多宽？"
UNKNOWN = "缓冲条的配方成分是什么？"
MATERIAL_CLAUSE = "缓冲条采用硅胶制成"
WIDTH_CLAUSE = "缓冲条宽度为 46 mm"
PARAGRAPH = f"{MATERIAL_CLAUSE}，{WIDTH_CLAUSE}。{LINK}"
MODED_READING = f"导料槽静压上限为 52 kPa。\n工况：{MODE}。\n"
DOCS = {
    "table": spec(f"导料槽静压上限\t41\tkPa\t{MODE}\t{DECLARE}；{LINK}"),
    "manual": manual("导料槽压力", MODED_READING + DECLARE + "\n" + LINK),
    "wrong-object": manual("回粉槽压力", MODED_READING.replace("导料槽", "回粉槽") + LINK),
    "same-short-name": manual("分料槽压力", MODED_READING.replace("导料槽", "分料槽") + LINK),
    "same-english-name": manual("回粉槽材质", "对象：回粉槽 / chute\n回粉槽采用不锈钢。"),
    "wrong-location": manual("导料槽出口压力", MODED_READING.replace("导料槽", "导料槽出口") + LINK),
    "wrong-property": manual("导料槽动压", MODED_READING.replace("静压", "动压") + LINK),
    "wrong-mode": manual("导料槽湿态压力", MODED_READING.replace(MODE, "湿态运行") + LINK),
    "lower": manual("导料槽压力下限", MODED_READING.replace("上限", "下限") + LINK),
    "equivalent": manual("导料槽等值读数", MODED_READING.replace("52 kPa", "41000 Pa") + LINK),
    "panel": manual("缓冲条装配", PARAGRAPH),
    "neighbor": manual("缓冲条与锁片", f"{WIDTH_CLAUSE}，锁片采用硅胶制成。{LINK}"),
    "material-only": manual("缓冲条材质", f"{MATERIAL_CLAUSE}。{LINK}"),
    "duplicate-clause": manual("双轴缓冲条", f"进料轴{MATERIAL_CLAUSE}，{WIDTH_CLAUSE}。"
                               f"出料轴缓冲条采用尼龙制成，{WIDTH_CLAUSE}。{LINK}"),
    "prep": manual("装配准备", "先拆下运输固定块，再紧固防尘挡片。"),
    "surface-table": spec(f"挡门静载上限\t31\tkg\t台架调平，闭门后均匀静载\t{LINK}"),
    "surface-manual": manual("挡门静载", f"台架调平时，闭门后均匀静载不得超过 35 kg。{LINK}"),
    "platform": manual("维护底板静载", f"维护底板静载上限为 35 kg。\n工况：台架调平。\n对象：维护底板 / platform\n{LINK}"),
    "platform-material": manual("维护底板材质", "对象：维护底板 / platform\n维护底板采用不锈钢。"),
    "platform-other-mode": manual("收纳时的维护底板", "对象：维护底板 / platform\n仅适用于折叠收纳：维护底板静载上限为 12 kg。"),
}


class AdmissionR5A1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.phase = os.getenv("AD_PRODUCT_R5A1_PHASE")
        if os.getenv("AD_PRODUCT_AUDIT_GUARD") != "1" or cls.phase not in {"before", "after"}:
            raise unittest.SkipTest("Use the A1 offline runner")
        import probes
        from backend.rag import product_candidate_admission as admission

        cls.probes = probes
        cls.admission = admission
        if cls.phase == "before":
            path = os.environ["AD_PRODUCT_R5A1_BASELINE"]
            spec = importlib.util.spec_from_file_location("baseline_r5a_admission", path)
            cls.admission = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.admission)

    def audit(self, name):
        ctx = self.enterContext(ExitStack())
        audit = self.probes.Audit(self.probes.ROOT, name, None)
        audit.setup(ctx)
        self.addCleanup(audit.save)
        return audit

    @staticmethod
    def add_catalog_item(conn, scope):
        conn.execute("INSERT INTO listing_test_shops VALUES (?, ?, 1)", scope[:2])
        conn.execute("INSERT INTO listing_test_products VALUES (?, ?, ?, 1, ?, '[]', 3500, 6)",
                     (*scope, "送料机构离线验收"))

    def seed_archive(self, audit, fixture):
        from backend.database import database

        scope = fixture["scope"][:3]
        with closing(database.get_db()) as conn, conn:
            self.add_catalog_item(conn, scope)
            release = conn.execute("""INSERT INTO product_document_releases
                (shop_id, marketplace_id, sku, version, active, fingerprint, embedding_model, evidence_rules)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", fixture["release"][1:]).lastrowid
            documents = {}
            for old_id, _, *values in fixture["documents"]:
                documents[old_id] = conn.execute("""INSERT INTO product_documents
                    (release_id, document_id, kind, filename, original, regions) VALUES (?, ?, ?, ?, ?, ?)""",
                                                 (release, *values)).lastrowid
            for cid, doc, strategy, start, end, content, embedding in fixture["chunks"]:
                conn.execute("""INSERT INTO product_document_chunks
                    (chunk_id, source_id, strategy, start_offset, end_offset, content, embedding)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""", (cid, documents[doc], strategy, start, end, content,
                                                        bytes.fromhex(embedding)))
        audit.seed = audit.read_db()

    def seed_synthetic(self, audit):
        from backend.database import database
        from backend.rag import product_evidence as rag

        directory = audit.path / "sources"
        documents = []
        for doc, (kind, content, _) in DOCS.items():
            filename = doc + ".txt"
            (directory / filename).write_bytes(content.encode())
            documents.append({"id": doc, "kind": kind, "file": filename})
        with closing(database.get_db()) as conn:
            with conn:
                self.add_catalog_item(conn, SCOPE)
            rag.import_release(conn, {"target": self.probes.target(SCOPE), "version": VERSION,
                                      "documents": documents}, directory)
            rag.activate(conn, self.probes.target(SCOPE), VERSION)
        audit.seed = audit.read_db()

    def run_case(self, audit, name, scope, question, ranking, propose, review, *, group=False):
        from backend.rag import product_candidate_admission as admission

        diagnostics = []
        group_id = audit.group() if group else None
        audit.plan = lambda _, stage, payload: (propose if stage == "selection" else review)(payload)
        with ExitStack() as context:
            context.enter_context(self.admission.observe_evaluation(diagnostics.append))
            context.enter_context(patch.object(admission, "select", self.admission.select))
            context.enter_context(ranking)
            answer, terminal, ids = audit.chat(name, scope, question, group_id)
        self.assertEqual(terminal["type"], "done")
        trace = audit.traces[-1]["trace"]
        evidence = next(step["evidence"] for step in trace["steps"] if step["action"] == "chat_retrieval")
        self.assertEqual(ids, next(step["evidence"]["final_citation_ids"] for step in trace["steps"]
                                   if step["action"] == "save_reply"))
        history = audit.history(name + "-history", group=group_id)
        self.assertEqual(history["status"], 200)
        refreshed = history["response"] if group else history["response"]["data"][-1]
        state = audit.read_db()
        saved = ([entry for entry in state["group_entries"] if entry["conversation_id"] == group_id] if group
                 else state["ordinary_turns"][-1:])
        for receipt in (refreshed, saved):
            self.assertEqual(list(dict.fromkeys(self.probes.IDS.findall(self.probes.serialized(receipt)))), ids)
        checks = evidence["fact_checks"]
        originals, outcomes = {}, []
        for fact in checks:
            docs = []
            for claim in fact["claims"]:
                for ref in (claim["source"], *claim["requires"]):
                    cid = ref["chunk_id"]
                    if cid not in originals:
                        read = audit.original(name + "-get-" + cid[:8], cid)
                        denied = audit.original(name + "-denied-" + cid[:8], cid, "other")
                        self.assertEqual((read["status"], read["cache_control"], denied["status"]), (200, "no-store", 404))
                        originals[cid] = read
                    body = originals[cid]["response"]
                    quote = body["original"][ref["start_offset"]:ref["end_offset"]]
                    self.assertEqual(quote, body["content"])
                    self.assertIn(quote, answer)
                    marker = f"{body['filename']} · {ref['location']}"
                    block = next(block for block in answer.split("\n\n") if marker in block and fact["question"] in block)
                    if fact["status"] == "conflict":
                        self.assertIn("冲突来源", block)
                    docs.append(ref["document_id"])
            if fact["status"] == "missing":
                self.assertIn(fact["question"], answer.split("缺少以下依据：", 1)[1])
            outcomes.append([fact["status"], list(dict.fromkeys(docs))])
        sdk = [call for call in audit.calls if call["request"] == name]
        self.assertEqual([call["stage"] for call in sdk], ["selection", "verification"])
        raw = [event for event in diagnostics if event["event"] == "raw_response"]
        self.assertEqual(len(raw), 2)
        for item, call in zip(raw, sdk):
            self.assertEqual(item["finish_reason"], "stop")
            self.assertEqual(json.loads(item["content"]), call["output"])
        sse = next(entry["response"] for entry in audit.http if entry["label"] == name)
        self.assertNotIn("raw_response", self.probes.serialized([sse, saved, refreshed]))
        row = {"entry": "group" if group else "ordinary", "candidate_order": evidence["candidate_ids"],
               "selection_payload": sdk[0]["payload"], "review_payload": sdk[1]["payload"], "raw": raw,
               "diagnostics": diagnostics, "checks": checks, "outcomes": outcomes, "adopted": ids,
               "sse": sse, "sqlite": saved, "refreshed": refreshed, "originals": originals}
        (audit.path / f"case-{name}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return row

    def test_archived_replays(self):
        from backend.rag import product_evidence as rag

        archive = json.loads(Path(os.environ["AD_PRODUCT_R5A1_FIXTURE"]).read_bytes())["cases"]
        for qid, fixture in archive.items():
            with self.subTest(qid=qid):
                audit = self.audit("archive-" + qid)
                self.seed_archive(audit, fixture)
                candidates = fixture["candidates"]
                def fixed(_, conn, user, target, query, **options):
                    rows = rag.store.scoped_chunks(conn, user, rag._scope(target), options.get("strategy", "structured"))
                    eligible = {row["chunk_id"]: rag._hit(row) for row in rows}
                    captured = [eligible[hit["chunk_id"]] for hit in candidates]
                    for old, replay in zip(candidates, captured):
                        self.assertEqual(old, replay)
                    return {"target": target, "version": rows[0]["version"], "candidates": captured, "evidence": [],
                            "status": "insufficient_evidence", "reason": "no_active_sources"}, rows

                ordered = list(self.admission._sources({"candidates": candidates}).items())
                sources = {cite["chunk_id"]: {"id": sid, "quote": cite["quote"]} for sid, cite in ordered}
                facts = fixture["facts"]
                parts = [{"clauses": fact["clauses"], "status": "supported" if fact["proposed_chunk_ids"] else "missing",
                          "sources": [sources[cid] for cid in fact["proposed_chunk_ids"]]} for fact in facts]
                review = {"verified": [fact["id"] for fact in facts if fact["proposed_chunk_ids"]], "resolved": []}
                if qid == "Q19":
                    review = {"verified": [], "resolved": [{"id": 1, "status": "conflict", "claims": [
                        {**excerpt, "requires": []} for excerpt in parts[0]["sources"]]}]}
                elif qid == "Q06":
                    review["resolved"] = [{"id": 3, "status": "supported", "claims": [
                        {**sources[cid], "requires": []} for cid in facts[2]["chunk_ids"]]}]
                row = self.run_case(audit, qid, fixture["scope"][:3], fixture["query"],
                                    patch.object(rag.ProductEvidence, "retrieve", fixed), lambda _: {"parts": parts},
                                    lambda _: review)
                expected = {"Q19": ["missing"] if self.phase == "before" else ["conflict"],
                            "Q06": ["verified", "missing" if self.phase == "before" else "verified", "missing"],
                            "Q07": ["verified", "verified"], "Q15": ["verified", "verified"]}[qid]
                self.assertEqual([status for status, _ in row["outcomes"]], expected)
                if qid == "Q19" and self.phase == "after":
                    self.assertEqual(row["adopted"], facts[0]["proposed_chunk_ids"])
                    self.assertTrue(all("干燥室内" in read["response"]["content"] for read in row["originals"].values()))

    def synthetic(self, audit, name, question, requests, *, group=False, extra=()):
        # Each request fixes its proposed and reviewed excerpts independently.
        ordered = list(dict.fromkeys([*extra, *(doc for _, selected, _, checked in requests
                                                 for doc, _ in (*selected, *checked)), "prep"]))

        def excerpts(payload, choices, *, links=False):
            by_doc = {item["document"]: item for item in payload["sources"]}
            result = []
            for doc, text in choices:
                source = by_doc[doc]
                excerpt = {"id": source["id"], "quote": text or source["text"]}
                if links:
                    prep = by_doc["prep"]
                    excerpt["requires"] = ([{"id": prep["id"], "quote": prep["text"]}]
                                           if LINK in source["text"] else [])
                result.append(excerpt)
            return result

        def propose(payload):
            return {"parts": [{"clauses": clauses, "status": "supported" if selected else "missing",
                               "sources": excerpts(payload, selected)} for clauses, selected, _, _ in requests]}

        def review(payload):
            return {"verified": [i for i, (_, _, status, _) in enumerate(requests, 1) if status == "verified"],
                    "resolved": [{"id": i, "status": status, "claims": excerpts(payload, checked, links=True)}
                                 for i, (_, _, status, checked) in enumerate(requests, 1)
                                 if status in ("conflict", "supported")]}

        row = self.run_case(audit, name, SCOPE, question, harness.AdmissionTests.fixed_ranking(self, ordered), propose, review,
                            group=group)
        expected_candidates = [audit.chunk(SCOPE, VERSION, doc)["chunk_id"] for doc in ordered]
        self.assertEqual(row["candidate_order"], expected_candidates)
        return row

    def test_measured_object_and_conditions(self):
        audit = self.audit("object")
        self.seed_synthetic(audit)
        for name, question, peer, expected in (
            ("standard", STANDARD, "manual", None), ("mixed", MIXED, "manual", None),
            ("colloquial", SHORT, "manual", None),
            ("short-name", SHORT.replace("儿", ""), "manual", None),
            ("wrong-object", MIXED, "wrong-object", "conflict_fact_identity_mismatch"),
            ("wrong-location", MIXED, "wrong-location", "conflict_fact_identity_mismatch"),
            ("wrong-property", MIXED, "wrong-property", "conflict_fact_identity_mismatch"),
            ("wrong-mode", MIXED, "wrong-mode", "conflict_condition_mismatch"),
            ("lower", MIXED, "lower", "conflict_bound_mismatch"),
            ("equivalent", MIXED, "equivalent", "conflict_equivalent_value"),
            ("unknown-object", "干态运行时它的静压上限是多少？", "manual", "conflict_fact_identity_mismatch"),
            ("ambiguous-short-name", SHORT, "manual", "conflict_fact_identity_mismatch"),
            ("ambiguous-english-name", MIXED, "manual", "conflict_fact_identity_mismatch"),
            ("other-request-object", "导料槽处于干态运行时回粉槽的静压上限是多少？", "manual",
             "conflict_fact_identity_mismatch"),
            ("other-request-mode", "湿态运行时 chute 的静压上限是多少？", "manual", "conflict_condition_mismatch"),
            ("other-request-property", "干态运行时 chute 的动压上限是多少？", "manual", "conflict_fact_identity_mismatch"),
        ):
            with self.subTest(case=name):
                pair = (("table", None), (peer, None))
                extra = {"ambiguous-short-name": "same-short-name", "ambiguous-english-name": "same-english-name"}.get(
                    name, "wrong-location",
                )
                row = self.synthetic(audit, name, question, [([1], pair, "conflict", pair)], extra=(extra,))
                if self.phase == "after":
                    if expected:
                        self.assertEqual(row["outcomes"], [["missing", []]])
                        self.assertEqual(next(event for event in row["diagnostics"] if event["event"] == "detail_checked")
                                         ["peer_checks"][0]["reason"], expected)
                    else:
                        self.assertEqual(row["outcomes"], [["conflict", ["table", "prep", "manual"]]])

    def test_surface_attribution_requires_confirmed_claims_and_no_competing_object(self):
        audit = self.audit("surface")
        self.seed_synthetic(audit)
        pair = (("surface-table", None), ("surface-manual", None))
        prefix = "台架调平，扣合门，门面均匀受力时 hatch 的静载上限是多少？"
        wrong = prefix.replace("hatch", "platform")
        for name, question, status, extra, expected in (
            ("grounded-surface", prefix, "conflict", "platform", "conflict"),
            ("different-surface", prefix.replace("门面", "门边面"), "conflict", "platform", "missing"),
            ("different-object", wrong, "conflict", "platform", "missing"),
            ("different-object-material", wrong, "conflict", "platform-material", "missing"),
            ("different-object-other-mode", wrong, "conflict", "platform-other-mode", "missing"),
            ("missing-closure", prefix.replace("扣合门，", ""), "conflict", "platform", "missing"),
            ("no-review", prefix, "missing", "platform", "missing"),
        ):
            with self.subTest(case=name):
                clauses = list(range(1, question.count("，") + 2))
                row = self.synthetic(audit, name, question, [(clauses, pair, status, pair)], extra=(extra,))
                if self.phase == "after":
                    self.assertEqual(row["outcomes"], [[expected, ["surface-table", "prep", "surface-manual"]
                                                        if expected == "conflict" else []]])

    def test_prose_properties_and_mixed_routes(self):
        audit = self.audit("properties")
        self.seed_synthetic(audit)
        panel = (("panel", None),)
        for name, question, review, status, expected in (
            ("material-full", MATERIAL, panel, "verified", "verified"),
            ("width-full", WIDTH, panel, "supported", "verified"),
            ("material-clause", MATERIAL, (("panel", MATERIAL_CLAUSE),), "supported", "verified"),
            ("width-clause", WIDTH, (("panel", WIDTH_CLAUSE),), "supported", "verified"),
            ("material-width-clause", MATERIAL, (("panel", WIDTH_CLAUSE),), "supported", "missing"),
            ("width-material-clause", WIDTH, (("panel", MATERIAL_CLAUSE),), "supported", "missing"),
            ("unknown-full", UNKNOWN, panel, "supported", "missing"),
            ("unknown-clause", UNKNOWN, (("panel", MATERIAL_CLAUSE),), "supported", "missing"),
            ("unknown-neighbor-clause", UNKNOWN, (("panel", WIDTH_CLAUSE),), "supported", "missing"),
            ("unlisted-property", "缓冲条的耐火等级是什么？", panel, "verified", "missing"),
            ("other-component-material", MATERIAL, (("neighbor", None),), "supported", "missing"),
        ):
            with self.subTest(case=name):
                row = self.synthetic(audit, name, question, [([1], panel, status, review)])
                if self.phase == "after":
                    self.assertEqual(row["outcomes"], [[expected, ["panel", "prep"] if expected == "verified" else []]])
        duplicate = (("duplicate-clause", None),)
        for name, excerpt, expected in (("duplicate-full", duplicate, ["verified", ["duplicate-clause", "prep"]]),
                                        ("duplicate-short", (("duplicate-clause", WIDTH_CLAUSE),), ["missing", []])):
            row = self.synthetic(audit, name, "进料轴缓冲条的宽度是多少？", [([1], duplicate, "supported", excerpt)])
            if self.phase == "after":
                self.assertEqual(row["outcomes"], [expected])
        material = (("material-only", None),)
        for name, question, expected in (
            ("single-material-right-object", "缓冲条采用什么材料？", ["verified", ["material-only", "prep"]]),
            ("single-material-wrong-object", "锁片的材质是什么？", ["missing", []]),
        ):
            row = self.synthetic(audit, name, question, [([1], material, "verified", ())])
            if self.phase == "after":
                self.assertEqual(row["outcomes"], [expected])
        pair = (("table", None), ("manual", None))
        for group in (False, True):
            row = self.synthetic(audit, "mixed-group" if group else "mixed-ordinary", MIXED + MATERIAL + WIDTH + UNKNOWN,
                                 [([1], pair, "conflict", pair), ([2], panel, "verified", ()),
                                  ([3], panel, "supported", (("panel", WIDTH_CLAUSE),)),
                                  ([4], (), "supported", panel)], group=group, extra=("wrong-location",))
            if self.phase == "after":
                self.assertEqual(row["outcomes"], [["conflict", ["table", "prep", "manual"]],
                                                  ["verified", ["panel", "prep"]], ["verified", ["panel", "prep"]],
                                                  ["missing", []]])
