"""Offline SDK authorization and explicit source condition checks for product RAG."""

from contextlib import ExitStack, closing
from functools import wraps
import os
from pathlib import Path
from tempfile import mkdtemp
from time import monotonic_ns
import unittest
from unittest.mock import patch


class Timeline(list):
    def append(self, event):
        super().append({"sequence": len(self) + 1, "monotonic_ns": monotonic_ns(), **event})


class ProductDispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("AD_PRODUCT_AUDIT_GUARD") != "1":
            raise unittest.SkipTest("Use artifacts/TASK-044-T2-R1/run_offline.py focused")
        import probes

        cls.probes = probes
        cls.destination = Path(mkdtemp(prefix=os.environ["AD_PRODUCT_R1_SUITE"] + "-", dir=probes.ROOT))
        print(f"Evidence directory: {cls.destination}", flush=True)

    def audit(self, name):
        probes = self.probes
        audit = probes.Audit(self.destination, name, probes.standard)
        audit.timeline = Timeline()
        audit.setup(self.enterContext(ExitStack()))
        self.addCleanup(audit.save)
        return audit

    def timing(self, stage, phase, change):
        from backend.agent import llm_provider
        from backend.agent.request_budget import RequestBudget
        from backend.database import chat_storage
        from backend.rag import product_candidate_admission as admission, product_chat_search as search

        probes = self.probes
        audit = self.audit(f"{stage}-{phase}-{change}")
        step = {"selection": admission._STEP, "verification": admission._VERIFY_STEP}
        stage_for = {value: key for key, value in step.items()}
        prepare, invoke, current = RequestBudget.prepare, admission.create_completion, search.current
        save, trace = chat_storage.save_message, llm_provider.add_trace_step

        @wraps(prepare)
        def prepare_then_commit(budget, payload, **kwargs):
            prepared = prepare(budget, payload, **kwargs)
            selected_stage = stage_for.get(kwargs["step"])
            if selected_stage:
                audit.timeline.append({"event": "budget_ready", "stage": selected_stage})
            if selected_stage == stage and phase == "before_sdk":
                audit.mutate(phase, change)
            return prepared

        @wraps(trace)
        def trace_model_reservation(trace_id, trace_stage, action, **kwargs):
            trace(trace_id, trace_stage, action, **kwargs)
            if trace_stage == "model_call" and action in stage_for:
                audit.timeline.append({"event": "execution_reserved", "stage": stage_for[action]})

        @wraps(current)
        def trace_scope(user_id, target, check_session, result, hits):
            allowed = current(user_id, target, check_session, result, hits)
            audit.timeline.append({"event": "scope_check", "version": result["version"],
                                   "chunks": search.chunk_ids(hits), "allowed": allowed})
            return allowed

        @wraps(invoke)
        def trace_final_authorization(*args, **kwargs):
            if authorize := kwargs.get("authorize_dispatch"):
                def recorded_authorization():
                    allowed = False
                    try:
                        authorize()
                        allowed = True
                    finally:
                        audit.timeline.append({"event": "final_authorization", "allowed": allowed,
                                               "stage": stage_for[kwargs["step"]]})

                kwargs["authorize_dispatch"] = recorded_authorization
            return invoke(*args, **kwargs)

        @wraps(save)
        def commit_before_save(*args, **kwargs):
            if phase == "before_save" and kwargs.get("validate") is not None:
                audit.mutate(phase, change)
            return save(*args, **kwargs)

        def plan(instance, actual_stage, payload):
            if actual_stage == stage and phase == "after_sdk":
                audit.mutate(phase, change)
            return probes.standard(instance, actual_stage, payload)

        audit.plan = plan
        with (patch.object(RequestBudget, "prepare", prepare_then_commit),
              patch.object(search, "current", trace_scope),
              patch.object(admission, "create_completion", trace_final_authorization),
              patch.object(llm_provider, "add_trace_step", trace_model_reservation),
              patch.object(chat_storage, "save_message", commit_before_save)):
            answer, terminal, published = audit.chat("timing")
        previous = audit.chunk()["chunk_id"]
        original = audit.original("previous_original", previous)
        state = audit.read_db()
        history = audit.history("refresh")
        if change == "version":
            active_original = audit.original("new_active_original", audit.chunk(version=probes.NEXT)["chunk_id"])
            audit.check("new active original remains readable", 200, active_original["status"])
        elif change == "owner":
            active_original = audit.original("new_owner_original", previous, "other")
            audit.check("new owner can read the original", 200, active_original["status"])

        timeline = audit.timeline
        (commit,) = (event["sequence"] for event in timeline if event["event"] == "mutation_committed")
        after_commit = [event["stage"] for event in timeline[commit:] if event["event"] == "model_input"]
        expected_stages = ["selection", "verification"]
        if phase == "before_sdk":
            expected_stages = expected_stages[:expected_stages.index(stage)]
        elif stage == "selection":
            expected_stages = ["selection"]
        gate = [event for event in timeline if event["event"] == "final_authorization" and event["stage"] == stage]
        target_input = [event["sequence"] for event in timeline if event["event"] == "model_input" and event["stage"] == stage]
        audit.check("no SDK payload following revocation", [], after_commit)
        audit.check("observed the intended SDK calls", expected_stages, [call["stage"] for call in audit.calls])
        audit.check("target stage observed final authorization", 1, len(gate))
        if gate:
            authorized = phase != "before_sdk"
            audit.check("authorization decision and commit order", [authorized, authorized],
                        [gate[0]["allowed"], gate[0]["sequence"] < commit])
            budget_ready = next(event["sequence"] for event in timeline
                                if event["event"] == "budget_ready" and event["stage"] == stage)
            reserved = next(event["sequence"] for event in timeline
                            if event["event"] == "execution_reserved" and event["stage"] == stage)
            audit.check("final authorization follows both budget checks", True, budget_ready < reserved < gate[0]["sequence"])
            pending_check = timeline[gate[0]["sequence"] - 2]
            pending_chunks = ({previous} if stage == "verification" else
                              {audit.chunk(document=doc)["chunk_id"] for doc in ("pressure", "cold-manual", "cold-specs")})
            audit.check("final check uses exactly the sources for this payload", sorted(pending_chunks),
                        sorted(pending_check["chunks"]))
            if authorized:
                audit.check("SDK acceptance between final authorization and change", True,
                            gate[0]["sequence"] < target_input[0] < commit)
        if phase == "before_sdk":
            audit.check("an upstream scope check succeeded before mutation", True,
                        any(event["event"] == "scope_check" and event["allowed"] for event in timeline[:commit]))
        terminal_expected = ["done", None]
        if change == "session":
            terminal_expected = ["error", "chat_session_invalid"]
        elif phase == "before_save":
            terminal_expected = ["error", "product_evidence_scope_changed"]
        audit.check("terminal", terminal_expected, [terminal["type"], terminal.get("error_code")])
        audit.check("no stale citation in SSE and SQLite", True, not published and probes.PRESSURE not in answer and
                    all(previous not in row["content"] and probes.PRESSURE not in row["content"]
                        for row in state["ordinary_messages"]))
        audit.check("history response without stale citation", [401 if change == "session" else 200, False],
                    [history["status"], previous in probes.serialized(history["response"])])
        audit.check("original read after mutation", 401 if change == "session" else 404, original["status"])
        self.verify(audit)

    def verify(self, audit):
        self.assertEqual([check["name"] for check in audit.checks if check["result"] != "pass"], [], str(audit.path))

    def test_selection_before_sdk(self):
        for change in ("version", "owner", "session"):
            with self.subTest(change=change):
                self.timing("selection", "before_sdk", change)

    def test_verification_before_sdk(self):
        for change in ("version", "owner", "session"):
            with self.subTest(change=change):
                self.timing("verification", "before_sdk", change)

    def test_selection_after_sdk(self):
        for change in ("version", "owner", "session"):
            with self.subTest(change=change):
                self.timing("selection", "after_sdk", change)

    def test_verification_after_sdk(self):
        for change in ("version", "owner", "session"):
            with self.subTest(change=change):
                self.timing("verification", "after_sdk", change)

    def test_after_sdk_before_save(self):
        for change in ("version", "owner", "session"):
            with self.subTest(change=change):
                self.timing("verification", "before_save", change)

    def test_explicit_condition_forms(self):
        from backend.rag import product_candidate_admission as admission

        for location, restriction, question, allowed in (
            ("page:1", "仅在低速档时，扭矩为 50 N·m。", "低速档扭矩是多少", True),
            ("page:1", "仅在低速档时，扭矩为 50 N·m。", "低速档之外的扭矩是多少", False),
            ("faq:1", "**For battery power only**: Runtime is five hours.", "Runtime without battery power?", False),
            ("faq:1", "Applicable. Not valid under external power: runtime is five hours.", "Runtime under external power?", False),
            ("page:1", "不适用于湿态：扭矩为 50 N·m。", "非湿态下扭矩是多少", True),
            ("faq:1", "Only under 2.5 V, runtime is five hours.", "Runtime under 2.5 V?", True),
        ):
            with self.subTest(restriction=restriction, question=question):
                source = {"location": location, "quote": restriction}
                items = [{"id": 1, "quote": restriction}]
                self.assertEqual(bool(admission._verified_sources(items, {1: source}, question)), allowed)

    def test_handbook_and_faq_conditions(self):
        from backend.database import database
        from backend.rag import product_evidence as rag

        probes = self.probes
        manual = "标定工作压力为 88.8 kPa。"
        faq = "The runtime is 16 hours."
        for label in ("matching", "conflicting", "partial", "same_part_alternative"):
            with self.subTest(label=label):
                audit = self.audit(f"conditions-{label}")
                sources = audit.path / "sources"
                (sources / "runtime-faq.txt").write_text(
                    f"## runtime | Power and runtime\nQ: How long can the unit run?\nA: For battery power only: {faq}\n",
                    encoding="utf-8",
                )
                release = {"target": probes.target(probes.MAIN), "version": "conditions-r1", "documents": [
                    {"id": "pressure", "kind": "manual", "file": "fixture-1-pressure.txt"},
                    {"id": "cold", "kind": "manual", "file": "audit-cold-manual.txt"},
                    {"id": "runtime", "kind": "faq", "file": "runtime-faq.txt"},
                ]}
                with closing(database.get_db()) as conn:
                    rag.import_release(conn, release, sources)
                    rag.activate(conn, release["target"], release["version"])
                audit.seed = audit.read_db()
                question = {
                    "matching": "低温模式的标定工作压力是多少？ What is the runtime on battery power?",
                    "conflicting": "常温模式的标定工作压力是多少？ What is the runtime on AC power?",
                    "partial": "常温模式的标定工作压力是多少？ What is the runtime on battery power?",
                    "same_part_alternative": "常温模式的标定工作压力是多少？",
                }[label]

                def model(_, stage, payload):
                    if stage == "verification":
                        return {"verified": [request["id"] for request in payload["requests"]]}
                    cold = probes.supported(1, probes.source_id(payload, manual), manual)
                    if label == "same_part_alternative":
                        cold["sources"].append({"id": probes.source_id(payload, probes.PRESSURE), "quote": probes.PRESSURE})
                        return {"parts": [cold]}
                    return {"parts": [cold, probes.supported(2, probes.source_id(payload, faq), faq)]}

                audit.plan = model
                answer, terminal, published = audit.chat("conditions", question=question)
                audit.history("refresh")
                version = release["version"]
                ids = {name: audit.chunk(version=version, document=name)["chunk_id"]
                       for name in ("cold", "runtime", "pressure")}
                originals = {name: audit.original(name + "_original", cid) for name, cid in ids.items()}
                expected = {"matching": ["cold", "runtime"], "conflicting": [], "partial": ["runtime"],
                            "same_part_alternative": ["pressure"]}[label]
                expected_ids = [ids[name] for name in expected]
                expected_text = {"cold": manual, "runtime": faq, "pressure": probes.PRESSURE}
                checked = []
                for call in audit.calls:
                    if call["stage"] != "verification":
                        continue
                    payload = call["payload"]
                    originals_by_id = {item["id"]: item["text"] for item in payload["sources"]}
                    for request in payload["requests"]:
                        checked.extend(originals_by_id[sid] for sid in request["proposed"])
                        if "常温" in request["text"]:
                            audit.check("cold source outside the eligible IDs", False, any(
                                manual in originals_by_id[sid] for sid in request["candidates"]))
                        if "AC power" in request["text"]:
                            audit.check("battery source outside the eligible IDs", False, any(
                                faq in originals_by_id[sid] for sid in request["candidates"]))
                stored = audit.read_db()["ordinary_turns"]
                audit.check("published citations", expected_ids, published)
                audit.check("fixed verifier saw only applicable sources", expected,
                            [name for quote in checked for name, excerpt in expected_text.items() if excerpt in quote])
                audit.check("SQLite citation matches publication", expected_ids,
                            [cid for row in stored for cid in probes.IDS.findall(row["answer"])])
                audit.check("published original GET resolves to the original excerpt", True, all(
                    originals[name]["status"] == 200 and originals[name]["cache_control"] == "no-store"
                    and expected_text[name] in originals[name]["response"].get("original", "") for name in expected
                ))
                audit.check("SSE completed", "done", terminal["type"])
                if label == "partial":
                    audit.check("SSE names the missing subquestion", True, "常温模式的标定工作压力是多少" in answer)
                self.verify(audit)
