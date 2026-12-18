"""Offline regressions for final answer selection and the actual SSE save path."""

import json
import unittest
from contextlib import closing
from types import SimpleNamespace as Obj
from unittest.mock import patch

import httpx

from backend import observability
from backend.agent.reply_completion import FinalReply, IncompleteReply, ReplyAttempt, ReplyContract
from backend.agent.request_budget import RequestBudget
from backend.agent.tests.test_home_sse_tracing import FixedModel, HomeSSEFixture, tool_call
from backend.database import chat_groups


def response(text, reason):
    item = FixedModel.response(text, [])
    item.choices[0].finish_reason = reason
    return item


def chunk(text, reason, index=0):
    return Obj(choices=[Obj(delta=Obj(content=text), finish_reason=reason, index=index)])


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.gate = FinalReply(RequestBudget("local"))
        self.provider = Obj(reply_contract=ReplyContract.REQUIRE_STOP)

    def attempt(self):
        attempt = ReplyAttempt()
        attempt.bind(self.provider, "selected")
        return attempt

    def test_contract_bound_before_response(self):
        draft = FixedModel.response("x", [])
        for contract, ok in ((ReplyContract.LEGACY, True), (ReplyContract.REQUIRE_STOP, False),
                             (None, False), ("LEGACY", False)):
            with self.subTest(contract=contract):
                self.provider.reply_contract = contract
                attempt = self.attempt()
                self.provider.reply_contract = ReplyContract.LEGACY if not ok else ReplyContract.REQUIRE_STOP
                msg = self.gate.message(draft, attempt)
                if ok:
                    self.gate.model(attempt, msg.content)
                else:
                    with self.assertRaises(IncompleteReply):
                        self.gate.model(attempt, msg.content)

    def test_unknown_source_cannot_supply_a_stop(self):
        self.provider = Obj()
        attempt = self.attempt()
        self.gate.message(response("x", "stop"), attempt)
        with self.assertRaises(IncompleteReply):
            self.gate.model(attempt, "x")

    def test_stop_belongs_to_only_one_attempt(self):
        a, b = self.attempt(), self.attempt()
        self.gate.message(response("x", "stop"), a)
        self.gate.message(response("x", "length"), b)
        self.assertTrue(a.complete())
        with self.assertRaises(IncompleteReply):
            self.gate.model(b, "x")
        with self.assertRaises(IncompleteReply):
            self.gate.verify("x")

    def test_bad_tails_on_both_contracts(self):
        for policy in ReplyContract:
            self.provider.reply_contract = policy
            for parts in ([], [chunk("\u200b \t", "stop")], [chunk("x", "length")],
                          [chunk("x", "content_filter")], [chunk("x", "other")],
                          [chunk("x", "stop"), chunk("y", None)],
                          [chunk("x", "stop"), chunk(None, "length")],
                          [chunk("x", "length"), chunk(None, "stop")],
                          [chunk("x", None), chunk(None, "stop", 1)]):
                with self.subTest(policy=policy, parts=parts), self.assertRaises(IncompleteReply):
                    list(self.gate.stream(self.attempt(), parts, None))

    def test_interleaved_streams_do_not_share_finish_reason(self):
        a = self.gate.stream(self.attempt(), [chunk("x", None), chunk(None, "stop")], None)
        other = FinalReply(RequestBudget("other"))
        b = other.stream(self.attempt(), [chunk("x", None)], None)
        self.assertEqual(next(a), next(b))
        self.assertEqual(list(a), [])
        self.gate.verify("x")
        with self.assertRaises(IncompleteReply):
            list(b)
        with self.assertRaises(IncompleteReply):
            other.verify("x")

    def test_optional_call_must_not_replace_or_borrow_main_completion(self):
        main = self.attempt()
        answer = self.gate.message(response("answer", "stop"), main)
        self.gate.model(main, answer.content)
        score = ReplyAttempt()
        score.bind(self.provider, "separate")
        extra = self.gate.message(response('{"total": 37}', "length"), score)
        with self.assertRaises(IncompleteReply):
            self.gate.validate_model(score, extra.content)
        self.gate.verify("answer")
        # A successful optional call alone cannot supply a selection either.
        other = FinalReply(RequestBudget("other"))
        other.validate_model(main, answer.content)
        with self.assertRaises(IncompleteReply):
            other.verify("unverified")

    def test_iterator_exception_after_stop_is_not_success(self):
        def interrupted():
            yield chunk("x", "stop")
            raise OSError("interrupted")

        with self.assertRaises(OSError):
            list(self.gate.stream(self.attempt(), interrupted(), None))
        with self.assertRaises(IncompleteReply):
            self.gate.verify("x")

    def test_usage_tail_does_not_replace_finish(self):
        tail = Obj(choices=[], usage=Obj(total_tokens=1))
        self.assertEqual(list(self.gate.stream(self.attempt(), [chunk("好", "stop"), tail], None)), ["好"])
        self.gate.verify("好")
        with self.assertRaises(IncompleteReply):
            self.gate.verify("   ")


class WorkgroupSummaryTests(HomeSSEFixture):
    """Exercise three real tool receipts followed by the orchestrator's final summary."""

    def tool_overrides(self):
        return {"get_dashboard_data": self.dashboard}

    def dashboard(self, user_id=None):
        self.reads.append(user_id)
        return {"synthetic": True}

    async def check_summary(self, text, reason, success, *, fail=False):
        self.model.reply_contract = ReplyContract.REQUIRE_STOP
        self.reads = []
        calls = []
        receipts = []
        self.enterContext(patch.object(chat_groups, "INFLIGHT_LIMITS", (2, 3)))
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO users(id,username,password) VALUES(17,'local','disabled')")
        cid = chat_groups.create(17, "isolated")["conversation_id"]
        body = {"conversation_id": cid, "message": "Describe a simple synthetic case."}

        def fixed(messages, tools=None, **options):
            if options.get("max_tokens") == 500:
                calls.append("plan")
                return FixedModel.response('{"steps":[]}', [])
            if fail:
                calls.append("failed")
                raise RuntimeError("controlled main failure")
            if tools:
                calls.append("main")
                tc = tool_call("call_dashboard")
                tc.id += "_" + str(calls.count("main"))
                item = FixedModel.response(None, [tc])
                item.choices[0].finish_reason = "tool_calls"
                return item
            calls.append("main_summary")
            receipts.extend((m["tool_call_id"], json.loads(m["content"])["result"])
                            for m in messages if m["role"] == "tool")
            return response(text, reason)

        headers = {"Authorization": "Bearer " + self.token, "Idempotency-Key": "b1-local-summary"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.server.app),
                                     base_url="http://test", headers=headers) as client:
            with patch.object(self.model, "create", side_effect=fixed):
                first = await client.post("/api/chat/stream", json=body)
                history = await client.get(f"/api/chat/conversations/{cid}/history")
                repeat = await client.post("/api/chat/stream", json=body)
        self.assertEqual([v.status_code for v in (first, history, repeat)], [200] * 3)
        events = [json.loads(s[6:]) for s in first.text.splitlines() if s.startswith("data: ")]
        self.assertEqual([e["type"] for e in events], ["thinking", "text", "done"] if success else ["thinking", "error"])
        trace = observability.get_trace(events[0]["trace_id"])
        self.assertEqual(calls, ["plan", "failed"] if fail else ["plan", "main", "main", "main", "main_summary"])
        # As on the parent, all three call IDs receive a result. Only the
        # first reaches the data source. Repeating the same read is blocked.
        self.assertEqual(self.reads, [] if fail else [17])
        duplicate = {"success": False, "error_code": "duplicate_read", "arguments": {}}
        self.assertEqual(receipts, [] if fail else [
            ("call_dashboard_1", {"synthetic": True}),
            ("call_dashboard_2", duplicate),
            ("call_dashboard_3", duplicate),
        ])
        self.assertEqual([s["stage"] for s in trace["steps"] if s["stage"] in ("business_read", "duplicate_read")],
                         [] if fail else ["business_read", "duplicate_read", "duplicate_read"])
        self.assertFalse([s for s in trace["steps"] if s["stage"] == "fallback"])
        expected = [text] if success else []
        state = "completed" if success else "error"
        self.assertEqual([e["content"] for e in history.json()["data"]["entries"] if e["kind"] == "assistant"], expected)
        with closing(self.connect()) as db:
            [(run, status)] = db.execute("SELECT run_id,status FROM chat_group_runs")
            self.assertEqual([v[0] for v in db.execute("SELECT content FROM chat_group_entries WHERE kind='assistant'")], expected)
            self.assertEqual(list(map(tuple, db.execute("SELECT released_ns IS NOT NULL FROM chat_group_run_slots"))), [(1,)])
        [replay] = [json.loads(s[6:]) for s in repeat.text.splitlines() if s.startswith("data: ")]
        self.assertEqual((replay["run_id"], replay["status"], replay["replayed"]), (run, state, True))
        self.assertEqual(status, state)
        self.assertEqual(self.memory_store.call_count, int(success))
        self.assertEqual(self.pool.stats["available"], 1)

    async def test_normal(self):
        await self.check_summary("Confirmed synthetic text.", "stop", True)

    async def test_same_text_cut_off(self):
        await self.check_summary("Confirmed synthetic text.", "length", False)

    async def test_blank(self):
        await self.check_summary("\t \u3000", "stop", False)

    async def test_empty(self):
        await self.check_summary("", "stop", False)

    async def test_main_exception(self):
        await self.check_summary("Confirmed synthetic text.", "stop", False, fail=True)
