"""Fixed-SDK, fixed-ranking admission comparisons using an isolated synthetic catalog."""

from contextlib import ExitStack, closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import mkdtemp
import unittest
from unittest.mock import patch


SCOPE = ("r3b-lab", "CA", "AZR-615")
BASE, NEXT = "gauge-v1", "gauge-v2"
FACTS = {
    "rim": ("环口检测", "对象：导流环；测量属性：内口宽度\n导流环的内口净宽为 37 mm。"),
    "port": ("接嘴检测", "对象：回气接嘴；测量属性：内口宽度\n回气接嘴的内口净宽为 63 mm。"),
    "rim_outer": ("环外检测", "对象：导流环；测量属性：外沿直径\n导流环的外沿直径为 54 mm。"),
    "flush": ("湿式吹扫", "操作：吹扫；工况：注液\n注液吹扫的单次时长为 11 min。"),
    "dry": ("干式吹扫", "操作：吹扫；工况：干气\n干气吹扫的单次时长为 19 min。"),
    "dwell": ("干气保压", "操作：保压；工况：干气\n干气保压的单次时长为 23 min。"),
    "pressure": ("铰片压差", "对象：活动铰片；测量属性：允许压差；工况：检修架闭合\n检修架闭合时，活动铰片允许压差为 31 kPa。"),
    "opposed": ("装配压差", "对象：活动铰片；测量属性：允许压差；工况：检修架闭合\n检修架闭合时，活动铰片允许压差为 46 kPa。"),
    "opened": ("开启压差", "对象：活动铰片；测量属性：允许压差；工况：检修架开启\n检修架开启时，活动铰片允许压差为 17 kPa。"),
    "equivalent": ("单位换算", "对象：活动铰片；测量属性：允许压差；工况：检修架闭合\n检修架闭合时，活动铰片允许压差为 31000 Pa。"),
    "duplicate": ("压差备查", "对象：活动铰片；测量属性：允许压差；工况：检修架闭合\n活动铰片在检修架闭合时允许压差为 31 kPa。"),
    "secondary": ("说明附记", "资料优先级：低\n对象：活动铰片；测量属性：允许压差；工况：检修架闭合\n检修架闭合时，活动铰片允许压差为 27 kPa。"),
    "cartridges": ("滤芯装入数量", "一次可以放入 4 芯。装入条件参见《installation.txt》的「装入准备」。"),
    "installation": ("装入准备", "先将卡匣推至定位槽，四只滤芯须同向排列。"),
    "other_condition": ("存放准备", "临时存放时需要在上盖加防尘膜。"),
    "surface": ("铰片表层", "活动铰片表层是陶瓷涂层。"),
    "other_doc": ("装入准备", "重复利用纸筒时要先去掉外包装。"),
    "opposed_prose": ("运行限制", "仅适用于检修架闭合：活动铰片的允许压差上限为 46 kPa。"),
}
CLAIM = {doc: body.splitlines()[-1] for doc, (_, body) in FACTS.items()}
PRESSURE = "对象：活动铰片；测量属性：允许压差；工况：检修架闭合；是多少？"


@dataclass(frozen=True)
class Scenario:
    question: str
    ranked: tuple
    proposed: tuple
    after: tuple
    before: tuple
    resolved: tuple = ()
    conflict: bool = False
    missing: tuple = ()
    proposed_missing: tuple = ()
    force_verified: tuple = ()
    collapse_requests: bool = False


SCENARIOS = {
    "wrong-object": Scenario("对象：导流环；测量属性：内口宽度；是多少？",
                             ("port", "rim"), ((1, "port"),), (), ("port",), missing=(1,), force_verified=(1,)),
    "match-object": Scenario("对象：回气接嘴；测量属性：内口宽度；是多少？",
                             ("port", "rim"), ((1, "port"),), ("port",), ("port",)),
    "wrong-property": Scenario("对象：导流环；测量属性：外沿直径；是多少？",
                               ("rim", "rim_outer"), ((1, "rim"),), (), ("rim",), missing=(1,), force_verified=(1,)),
    "match-property": Scenario("对象：导流环；测量属性：外沿直径；是多少？",
                               ("rim", "rim_outer"), ((1, "rim_outer"),), ("rim_outer",), ("rim_outer",)),
    "wrong-mode": Scenario("操作：吹扫；工况：干气；单次多久？",
                           ("flush", "dry"), ((1, "flush"),), (), ("flush",), missing=(1,), force_verified=(1,)),
    "recover-mode": Scenario("操作：吹扫；工况：干气；单次多久？", ("flush", "dry"),
                             ((1, "flush"),), ("dry",), ("flush",), ((1, "supported", ("dry",), ()),)),
    "match-mode": Scenario("操作：吹扫；工况：注液；单次多久？",
                           ("flush", "dry"), ((1, "flush"),), ("flush",), ("flush",)),
    "wrong-operation": Scenario("操作：保压；工况：干气；单次多久？",
                                ("dry", "dwell"), ((1, "dry"),), (), ("dry",), missing=(1,), force_verified=(1,)),
    "match-operation": Scenario("操作：保压；工况：干气；单次多久？",
                                ("dry", "dwell"), ((1, "dwell"),), ("dwell",), ("dwell",)),
    "conflict": Scenario(PRESSURE, ("pressure", "opposed", "opened"),
                         ((1, "pressure"),), ("pressure", "opposed"), ("pressure",),
                         ((1, "conflict", ("pressure", "opposed"), ()),), conflict=True),
    "conflict-from-missing": Scenario(PRESSURE, ("pressure", "opposed", "opened"),
                                      (), ("pressure", "opposed"), (),
                                      ((1, "conflict", ("pressure", "opposed"), ()),), conflict=True),
    "conflict-wording": Scenario(PRESSURE, ("pressure", "opposed_prose"), ((1, "pressure"),),
                                  ("pressure", "opposed_prose"), ("pressure",),
                                  ((1, "conflict", ("pressure", "opposed_prose"), ()),), conflict=True),
    "conflict-incomplete": Scenario(PRESSURE, ("pressure", "opposed"), ((1, "pressure"),), (), ("pressure",),
                                    ((1, "conflict", ("pressure",), ()),), missing=(1,)),
    "conflict-unnoticed-by-review": Scenario(PRESSURE, ("pressure", "opposed"), ((1, "pressure"),), (),
                                              ("pressure",), missing=(1,)),
    "different-mode": Scenario(PRESSURE, ("pressure", "opened"), ((1, "pressure"),), ("pressure",), ("pressure",)),
    "equivalent-unit": Scenario(PRESSURE, ("pressure", "equivalent"), ((1, "pressure"),), (), ("pressure",),
                                ((1, "conflict", ("pressure", "equivalent"), ()),), missing=(1,)),
    "equivalent-unit-accepted": Scenario(PRESSURE, ("pressure", "equivalent"), ((1, "pressure"),),
                                         ("pressure",), ("pressure",)),
    "duplicate-value": Scenario(PRESSURE, ("pressure", "duplicate"), ((1, "pressure"),), (), ("pressure",),
                                 ((1, "conflict", ("pressure", "duplicate"), ()),), missing=(1,)),
    "duplicate-value-accepted": Scenario(PRESSURE, ("pressure", "duplicate"), ((1, "pressure"),),
                                        ("pressure",), ("pressure",)),
    "priority": Scenario(PRESSURE, ("secondary", "pressure"), ((1, "secondary"),), ("pressure",), ("secondary",),
                         ((1, "supported", ("pressure",), ()),)),
    "priority-unnoticed-by-review": Scenario(PRESSURE, ("secondary", "pressure"), ((1, "secondary"),), (),
                                              ("secondary",), missing=(1,)),
    "false-priority-conflict": Scenario(PRESSURE, ("secondary", "pressure"), ((1, "pressure"),), (), ("pressure",),
                                        ((1, "conflict", ("pressure", "secondary"), ()),), missing=(1,)),
    "linked-condition": Scenario("卡匣一次能放几只滤芯？", ("cartridges", "other_condition", "installation"),
                                 ((1, "cartridges"),), ("cartridges", "installation"), ("cartridges",),
                                 ((1, "supported", ("cartridges",), ("installation",)),)),
    "linked-incorrect": Scenario("卡匣一次能放几只滤芯？", ("cartridges", "other_condition", "installation"),
                                 ((1, "cartridges"),), (), ("cartridges",),
                                 ((1, "supported", ("cartridges",), ("other_condition",)),), missing=(1,)),
    "linked-absent": Scenario("卡匣一次能放几只滤芯？", ("cartridges", "other_condition"),
                               ((1, "cartridges"),), (), ("cartridges",), missing=(1,)),
    "linked-wrong-document": Scenario("卡匣一次能放几只滤芯？", ("cartridges", "other_doc"),
                                       ((1, "cartridges"),), (), ("cartridges",),
                                       ((1, "supported", ("cartridges",), ("other_doc",)),), missing=(1,)),
    "partial": Scenario("活动铰片表层是什么？顺便，卡匣的防尘等级是什么？", ("surface", "cartridges"),
                        ((1, "surface"),), ("surface",), ("surface",), missing=(2,)),
    "collapsed-requests": Scenario("铰片表层啥料，卡匣防尘等级是多少？", ("surface", "cartridges"),
                                    (), ("surface",), (), ((1, "supported", ("surface",), ()),),
                                    missing=(2,), collapse_requests=True),
    "colloquial-typo": Scenario("那导留环，里头的口儿多宽呀？", ("port", "rim", "rim_outer"),
                                (), ("rim",), (), ((1, "supported", ("rim",), ()),), proposed_missing=(1,)),
    "mixed-multi": Scenario("铰片 coating 啥料？顺便 dry gas 吹起来撑几分钟呀？", ("flush", "surface", "dry"),
                            ((1, "surface"),), ("surface", "dry"), ("surface",),
                            ((2, "supported", ("dry",), ()),), proposed_missing=(2,)),
    "unknown-id": Scenario("环上内口多宽？活动铰片表层是什么？", ("rim", "surface"),
                           ((1, "unknown"), (2, "surface")), ("surface",), ("surface",), missing=(1,)),
    "non-verbatim": Scenario("环上内口多宽？活动铰片表层是什么？", ("rim", "surface"),
                             ((1, "fabricated"), (2, "surface")), ("surface",), ("surface",), missing=(1,)),
    "bad-review-id": Scenario("环上内口多宽？活动铰片表层是什么？", ("rim", "surface"),
                              ((1, "rim"), (2, "surface")), ("surface",), ("rim", "surface"),
                              ((1, "supported", ("unknown",), ()),), missing=(1,)),
    "review-abstains": Scenario("活动铰片表层是什么？", ("surface",), ((1, "surface"),), (), (),
                                ((1, "skip", (), ()),), missing=(1,)),
}


class AdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("AD_PRODUCT_R3B") != "1" or os.environ.get("AD_PRODUCT_AUDIT_GUARD") != "1":
            raise unittest.SkipTest("Use artifacts/TASK-044-T2-R3-B/run_offline.py")
        import probes

        cls.probes = probes
        cls.output = Path(mkdtemp(prefix="admission-", dir=probes.ROOT))
        cls.card = Path(os.environ["AD_PRODUCT_R3B_CARD"])
        cls.rows = []
        print(f"Evidence directory: {cls.output}", flush=True)

    @classmethod
    def tearDownClass(cls):
        (cls.output / "matrix.json").write_text(json.dumps(cls.rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def catalog(self, name):
        from backend.agent.llm_provider import ProviderFactory
        from backend.database import database
        from backend.rag import product_candidate_admission as admission
        from backend.rag import product_evidence as rag

        probes = self.probes
        audit = probes.Audit(self.output, name, None)
        ctx = self.enterContext(ExitStack())
        ctx.enter_context(patch.object(database.settings, "DIAGNOSIS_SANDBOX_DB_PATH", str(audit.db)))
        ctx.enter_context(patch.object(probes.observability, "TRACE_LOG_FILE", audit.path / "trace.jsonl"))
        ctx.enter_context(patch.object(rag, "BGEEmbedding", probes.FixedEmbedding))
        ctx.enter_context(patch.object(admission, "enabled", return_value=True))
        ctx.enter_context(patch.object(ProviderFactory.create().chat.completions, "create", audit.complete))
        audit.client = ctx.enter_context(closing(probes.TestClient(probes.fast_server.app)))
        database.init_db()
        sources = audit.path / "sources"
        sources.mkdir()
        with closing(database.get_db()) as conn:
            with conn:
                for uid, name in ((31, "reader"), (32, "other")):
                    conn.execute("INSERT INTO users (id, username, password) VALUES (?, ?, ?)",
                                 (uid, name, database.hash_password("r3b-synthetic-only")))
                conn.execute("INSERT INTO listing_test_shops VALUES (?, ?, 31)", SCOPE[:2])
                conn.execute("INSERT INTO listing_test_products VALUES (?, ?, ?, 1, ?, '[]', 1800, 12)",
                             (*SCOPE, "转盘式露点校正器"))
            docs = []
            for document, (title, body) in FACTS.items():
                filename = f"{document}.txt"
                (sources / filename).write_bytes(f"## 1 | {title}\n{body}\n".encode())
                docs.append({"id": document, "kind": "manual", "file": filename})
            base = {"target": probes.target(SCOPE), "version": BASE, "documents": docs}
            rag.import_release(conn, base, sources)
            rag.import_release(conn, {**base, "version": NEXT, "documents": [docs[6]]}, sources)
            rag.activate(conn, base["target"], BASE)
        audit.seed = audit.read_db()
        audit.headers = {"anonymous": {}}
        for name in ("reader", "other"):
            login = audit.client.post("/api/login", json={"username": name, "password": "r3b-synthetic-only"})
            audit.headers[name] = {"Authorization": "Bearer " + login.raise_for_status().json()["data"]["token"]}
        self.addCleanup(audit.save)
        return audit

    def fixed_ranking(self, ranked):
        from backend.rag import product_evidence as rag

        retrieve = rag.ProductEvidence.retrieve

        def fixed(index, conn, user, target, query, **options):
            result, rows = retrieve(index, conn, user, target, query, **options)
            visible = {row["document_id"]: rag._hit(row) for row in rows if row["strategy"] == "structured"}
            return {**result, "candidates": [visible[document] for document in ranked if document in visible]}, rows

        return patch.object(rag.ProductEvidence, "retrieve", fixed)

    def plan(self, scenario):
        def provider(_, stage, payload):
            if stage == "selection":
                ids = {item.get("document"): item["id"] for item in payload["sources"]}
                answers = dict(scenario.proposed)
                parts = []
                # All semicolons in these questions qualify the same request. A second
                # ask (if any) starts at the second request's original clause number.
                clauses = [item["id"] for item in payload["clauses"]]
                first_count = len(clauses)
                if (not scenario.collapse_requests
                        and len(answers.keys() | set(scenario.proposed_missing) | set(scenario.missing)) > 1):
                    first_count = 1
                for idx, part in enumerate((clauses[:first_count], clauses[first_count:]), 1):
                    if not part:
                        continue
                    doc = answers.get(idx)
                    if doc in (None, "unknown", "fabricated"):
                        sid, quote = {"unknown": (9999, CLAIM["rim"]),
                                      "fabricated": (1, "导流环可以升至火山口。")}.get(doc, (None, None))
                    else:
                        sid, quote = ids.get(doc) or self.probes.source_id(payload, CLAIM[doc]), CLAIM[doc]
                    parts.append({"clauses": part, "status": "supported" if sid else "missing",
                                  "sources": [{"id": sid, "quote": quote}] if sid else []})
                return {"parts": parts}

            reviewed = {idx for idx, _, _, _ in scenario.resolved}
            if "sources" not in payload:
                skipped = {idx for idx, status, _, _ in scenario.resolved if status == "skip"}
                return {"verified": [request["id"] for request in payload["requests"] if request["id"] not in skipped]}
            pool = {source["document"]: source["id"] for source in payload["sources"]}

            def cite(document):
                return {"id": pool.get(document, 9999), "quote": CLAIM.get(document, CLAIM["rim"])}

            return {"verified": [request["id"] for request in payload["requests"]
                                 if (request["proposed"] or request["id"] in scenario.force_verified)
                                 and request["id"] not in reviewed],
                    "resolved": [{"id": idx, "status": status,
                                  "claims": [{**cite(doc), "requires": [cite(link) for link in links]} for doc in docs]}
                                 for idx, status, docs, links in scenario.resolved if status != "skip"]}
        return provider

    def baseline(self, ctx):
        from backend.agent import product_evidence_reply as reply
        from backend.rag import product_candidate_admission as admission

        for module, member in ((admission, "select"), (reply, "reply")):
            path = self.card / "baseline" / (module.__name__.split(".")[-1] + ".py")
            namespace = {"__name__": module.__name__}
            exec(compile(path.read_bytes(), str(path), "exec"), namespace)
            ctx.enter_context(patch.object(module, member, namespace[member]))

    def compared(self, audit, label, scenario):
        audit.plan = self.plan(scenario)
        with self.fixed_ranking(scenario.ranked), ExitStack() as before:
            self.baseline(before)
            prior = audit.chat(label + "-before", scope=SCOPE, question=scenario.question)
        with self.fixed_ranking(scenario.ranked):
            later = audit.chat(label + "-after", scope=SCOPE, question=scenario.question)
        ids = {doc: audit.chunk(scope=SCOPE, version=BASE, document=doc)["chunk_id"] for doc in scenario.ranked}
        expected_ranking = list(ids.values())
        turns = audit.read_db()["ordinary_turns"]
        runs = []
        for suffix, (answer, terminal, citations), expected in (
            ("before", prior, scenario.before), ("after", later, scenario.after),
        ):
            tag = label + "-" + suffix
            trace = next(item["trace"] for item in audit.traces if item["request"] == tag)
            retrieval = next(step["evidence"] for step in trace["steps"] if step["action"] == "chat_retrieval")
            save = next(step["evidence"] for step in trace["steps"] if step["action"] == "save_reply")
            paths = []
            for cid in citations:
                original = audit.original(f"{tag}-{cid[:10]}", cid)
                hit = original["response"]
                self.assertEqual((original["status"], original["cache_control"]), (200, "no-store"))
                start, end = hit["start_offset"], hit["end_offset"]
                self.assertEqual(hit["content"], hit["original"][start:end])
                self.assertIn(hit["content"], answer)
                self.assertTrue(hit["locations"][0]["complete"])
                self.assertEqual(audit.original(f"{tag}-{cid[:10]}-other", cid, "other")["status"], 404)
                paths.append({"http": original["status"], "path": original["request"]["path"],
                              "file": hit["filename"], "location": hit["locations"][0]["location"],
                              "start_offset": start, "end_offset": end})
                if suffix == "after":
                    anchors = [location for check in retrieval["fact_checks"] for claim in check["claims"]
                               for location in (claim["source"], *claim["requires"]) if location["chunk_id"] == cid]
                    self.assertTrue(anchors)
                    for anchor in anchors:
                        self.assertEqual(anchor["document_id"], hit["document_id"])
                        self.assertEqual((anchor["start_offset"], anchor["end_offset"]), (start, end))
                        self.assertEqual(anchor["location"], hit["locations"][0]["location"])
            self.assertEqual(expected_ranking, retrieval["candidate_ids"])
            self.assertEqual(citations, [ids[doc] for doc in expected])
            self.assertEqual(save["final_citation_ids"], citations)
            self.assertEqual(terminal["type"], "done")
            turn = turns[-2 if suffix == "before" else -1]
            self.assertTrue(turn["question"].endswith(scenario.question))
            receipt = turn["answer"]
            self.assertEqual(self.probes.IDS.findall(receipt), citations)
            counts = [call["stage"] for call in audit.calls if call["request"] == tag]
            self.assertEqual(counts[0], "selection")
            self.assertLessEqual(len(counts), 2)
            runs.append({"stage": suffix, "ranking": retrieval["candidate_ids"], "answer": answer, "receipt": receipt,
                         "checks": retrieval["fact_checks"], "links": paths, "calls": counts,
                         "trace_id": next(item["trace_id"] for item in audit.traces if item["request"] == tag)})
        after_checks = runs[1]["checks"]
        self.assertEqual([i for i, check in enumerate(after_checks, 1) if check["status"] == "missing"],
                         list(scenario.missing))
        self.assertEqual("存在冲突" in later[0], scenario.conflict)
        if scenario.conflict:
            self.assertIn("存在冲突", runs[1]["receipt"])
            if not scenario.missing:
                self.assertNotIn("证据不足", later[0])
        if scenario.missing:
            missing_notice = later[0].split("缺少以下依据：", 1)[1]
            for check in after_checks:
                self.assertEqual(check["question"] in missing_notice, check["status"] == "missing")
            if scenario.after:
                self.assertLess(later[0].index(CLAIM[scenario.after[0]]), later[0].index("证据不足"))
        self.rows.append({"scenario": label, "question": scenario.question, "candidate_documents": scenario.ranked,
                          "runs": runs, "evidence": str(audit.path / "evidence.json")})

    def test_fixed_provider_matrix(self):
        audit = self.catalog("matrix")
        for index, (label, scenario) in enumerate(SCENARIOS.items()):
            with self.subTest(scenario=label):
                self.compared(audit, f"{index:02d}-{label}", scenario)

    def test_three_column_specs_and_numbered_manual_condition(self):
        from backend.database import database
        from backend.rag import product_evidence as rag
        from scripts import sealed_product_fixture as fixture

        audit = self.catalog("three-column-specs")
        scope = self.probes.target(SCOPE)
        version = "gauge-tsv"
        row = "探针安装间距\t17 cm\t固定卡扣后测量"
        dependent = "探针安装间距\t17 cm\t按手册 M07 安装"
        note = "将探针与环座对齐，拧紧外环，再固定卡扣。"
        docs = [
            ("spacing", "specs", "属性\t数值\t条件\r\n" + row + "\r\n"),
            ("linked-spacing", "specs", "属性\t数值\t条件\r\n" + dependent + "\r\n"),
            ("assembly", "manual", "## M07 环座装配\n" + note + "\n"),
        ]
        source_dir = audit.path / "sources"
        manifest = {"target": scope, "version": version, "documents": []}
        for doc, kind, raw in docs:
            filename = f"{doc}.txt"
            (source_dir / filename).write_bytes(raw.encode())
            manifest["documents"].append({"id": doc, "kind": kind, "file": filename})
        with patch.object(rag, "source_regions", fixture.source_regions), closing(database.get_db()) as conn:
            rag.import_release(conn, manifest, source_dir)
            rag.activate(conn, scope, version)

        def run(doc, *, attach_condition=False, expect_condition=False):
            def provider(_, stage, payload):
                ids = {source["document"]: source["id"] for source in payload["sources"]}
                quote = row if doc == "spacing" else dependent
                source = {"id": ids[doc], "quote": quote}
                if stage == "selection":
                    return {"parts": [{"clauses": [1], "status": "supported", "sources": [source]}]}
                if doc == "linked-spacing":
                    self.assertEqual(payload["requests"][0]["proposed"], [ids[doc], ids["assembly"]])
                    root = next(item for item in payload["sources"] if item["id"] == ids[doc])
                    self.assertEqual(root["requires"], [ids["assembly"]])
                if not attach_condition:
                    return {"verified": [1]}
                sources = [{**source, "requires": [{"id": ids["assembly"], "quote": note}]}]
                return {"resolved": [{"id": 1, "status": "supported", "claims": sources}]}

            audit.plan = provider
            docs = (doc, "assembly") if doc == "linked-spacing" else (doc,)
            with self.fixed_ranking(docs):
                answer, terminal, ids = audit.chat(f"{doc}-{attach_condition}", scope=SCOPE, question="探针安装间距是多少？")
            self.assertEqual(terminal["type"], "done")
            trace = audit.traces[-1]["trace"]
            evidence = next(step["evidence"] for step in trace["steps"] if step["action"] == "chat_retrieval")
            expected = [doc, "assembly"] if expect_condition else [doc] if doc == "spacing" else []
            self.assertEqual(evidence["status"], "supported" if expected else "insufficient_evidence")
            self.assertEqual(len(ids), len(expected))
            for cid, document in zip(ids, expected, strict=True):
                readback = audit.original(f"{document}-auth", cid)
                self.assertEqual(readback["status"], 200)
                self.assertEqual(readback["response"]["document_id"], document)
                self.assertIn(readback["response"]["content"], answer)
                self.assertEqual(audit.original(f"{document}-deny", cid, "other")["status"], 404)

        run("spacing")
        run("linked-spacing", expect_condition=True)
        run("linked-spacing", attach_condition=True, expect_condition=True)

    def test_conflict_history_version_and_owner(self):
        from backend.database import database, product_receipt_history
        from backend.rag import product_evidence as rag

        for change in ("version", "owner"):
            with self.subTest(change=change):
                audit = self.catalog("history-" + change)
                scenario = SCENARIOS["conflict"]
                audit.plan = self.plan(scenario)
                group = audit.group()
                with self.fixed_ranking(scenario.ranked):
                    _, _, ordinary = audit.chat("ordinary", scope=SCOPE, question=PRESSURE)
                    _, _, grouped = audit.chat("grouped", scope=SCOPE, question=PRESSURE, group=group)
                self.assertEqual(ordinary, grouped)
                self.assertEqual(len(ordinary), 2)
                with closing(database.get_db()) as conn:
                    if change == "version":
                        rag.activate(conn, self.probes.target(SCOPE), NEXT)
                    else:
                        with conn:
                            conn.execute("UPDATE listing_test_shops SET user_id=32 WHERE shop_id=? AND marketplace_id=?",
                                         SCOPE[:2])
                for cid in ordinary:
                    self.assertEqual(audit.original("stale-" + cid[:10], cid)["status"], 404)
                for key, conversation in (("ordinary", None), ("group", group)):
                    history = audit.history(key + "-refresh", group=conversation)
                    encoded = self.probes.serialized(history["response"])
                    self.assertEqual(history["status"], 200)
                    self.assertNotIn(BASE, encoded)
                    self.assertIn(product_receipt_history.UNAVAILABLE, encoded)
                    self.assertTrue(all(cid not in encoded for cid in ordinary))
                archive = self.probes.serialized(audit.read_db())
                self.assertTrue(all(cid in archive for cid in ordinary))
                if change == "version":
                    audit.plan = self.plan(Scenario(PRESSURE, ("pressure",), ((1, "pressure"),),
                                                    ("pressure",), ("pressure",)))
                    with self.fixed_ranking(scenario.ranked):
                        answer, _, citations = audit.chat("new-active", scope=SCOPE, question=PRESSURE)
                    self.assertNotIn("存在冲突", answer)
                    self.assertEqual(citations, [audit.chunk(scope=SCOPE, version=NEXT, document="pressure")["chunk_id"]])
                    self.assertEqual(audit.original("new-original", citations[0])["status"], 200)

    def test_added_source_joins_sdk_handoff_check(self):
        from backend.agent.request_budget import RequestBudget
        from backend.database import database
        from backend.rag import product_candidate_admission as admission
        from backend.rag import product_chat_search as search
        from backend.rag import product_evidence as rag

        audit = self.catalog("review-handoff")
        scenario = SCENARIOS["conflict"]
        audit.plan = self.plan(scenario)
        prepared, final_checks = RequestBudget.prepare, []
        current = search.current
        switched = False

        def switch_on_review(budget, payload, **kwargs):
            nonlocal switched
            body = prepared(budget, payload, **kwargs)
            if kwargs["step"] == admission._VERIFY_STEP:
                with closing(database.get_db()) as conn:
                    rag.activate(conn, self.probes.target(SCOPE), NEXT)
                switched = True
                audit.timeline.append({"event": "mutation_committed", "stage": "verification"})
            return body

        def observe_scope(user, target, session, result, sources):
            allowed = current(user, target, session, result, sources)
            if switched:
                event = {"event": "final_scope", "chunks": search.chunk_ids(sources), "allowed": allowed}
                final_checks.append(event)
                audit.timeline.append(event)
            return allowed

        with (self.fixed_ranking(scenario.ranked), patch.object(RequestBudget, "prepare", switch_on_review),
              patch.object(search, "current", observe_scope)):
            answer, terminal, citations = audit.chat("stale-review", scope=SCOPE, question=PRESSURE)
        expected = [audit.chunk(scope=SCOPE, version=BASE, document=doc)["chunk_id"] for doc in ("pressure", "opposed")]
        self.assertEqual(final_checks, [{"event": "final_scope", "chunks": expected, "allowed": False}])
        self.assertEqual([call["stage"] for call in audit.calls], ["selection"])
        self.assertEqual((terminal["type"], citations), ("done", []))
        receipt, = audit.read_db()["ordinary_turns"]
        self.assertEqual(receipt["answer"], answer)
        self.assertTrue(all(cid not in receipt["answer"] for cid in expected))
        self.assertNotIn("31 kPa", receipt["answer"])
        self.assertNotIn("46 kPa", receipt["answer"])
