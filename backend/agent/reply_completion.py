"""Completion evidence for a single reply. No state is shared by pooled agents."""

from enum import Enum, auto
from unicodedata import category

from backend.agent.request_budget import ExecutionStopped


class ReplyContract(Enum):
    REQUIRE_STOP = auto()
    LEGACY = auto()  # Local mocks only: no terminal reason, normal return/exhaustion.


class IncompleteReply(RuntimeError):
    """A returned draft is unusable. Never turn this into another model call."""


_ABSENT = object()


class ReplyAttempt:
    """One potential answer, bound before handing the request to the adapter."""

    def __init__(self):
        self.contract = None
        self.call_id = None
        self.stop = False
        self.has_field = False
        self.invalid = False

    def bind(self, provider, call_id, *, stream=False):
        if self.call_id is not None:
            raise RuntimeError("reply attempt reused")
        self.contract = getattr(provider, "reply_contract", None)
        if stream:
            self.contract = getattr(provider, "stream_reply_contract", self.contract)
        self.call_id = call_id

    def observe(self, choice, content):
        # Requests here ask for one choice. Never join another candidate's tail.
        if getattr(choice, "index", 0) != 0:
            self.invalid = True
        reason = getattr(choice, "finish_reason", _ABSENT)
        if reason is not _ABSENT:
            self.has_field = True
        if content is not None and (not isinstance(content, str) or (self.stop and content)):
            self.invalid = True
        if reason is not _ABSENT and reason is not None:
            if reason == "stop":
                self.stop = True
            else:
                self.invalid = True

    def complete(self, *, exhausted=False):
        if self.invalid or not self.call_id:
            return False
        if self.contract is ReplyContract.LEGACY:
            # A legacy iterator may report null during generation and finish by
            # exhaustion. A non-streaming reply with an explicit null is invalid.
            return self.stop or not self.has_field or exhausted
        return self.contract is ReplyContract.REQUIRE_STOP and self.stop


class FinalReply:
    """Request-local selection. Only the selected call or a server reply may commit."""

    def __init__(self, budget):
        self._budget = budget
        self._selected = None

    def reject(self):
        execution = self._budget.execution
        if execution is not None:
            if code := execution.stop_code():
                raise ExecutionStopped(code)
            execution.require_session(self._budget.trace_id, "reply_validation")
        raise IncompleteReply("incomplete final reply")

    def template(self, text):
        self._selected = None
        self._visible(text)
        self._selected = "server"
        return text

    @staticmethod
    def visible(text):
        return isinstance(text, str) and any(not ch.isspace() and category(ch) not in ("Cc", "Cf") for ch in text)

    def _visible(self, text):
        if not self.visible(text):
            self.reject()

    def message(self, response, attempt):
        choices = getattr(response, "choices", None)
        if not isinstance(choices, (list, tuple)) or len(choices) != 1:
            self.reject()
        msg = getattr(choices[0], "message", None)
        if msg is None or not hasattr(msg, "content") or not hasattr(msg, "tool_calls"):
            self.reject()
        attempt.observe(choices[0], msg.content)
        # An intermediate tool request is legal, but is never a finished answer.
        if msg.tool_calls:
            attempt.invalid = True
        return msg

    def validate_model(self, attempt, text):
        if not attempt.complete():
            self.reject()
        self._visible(text)
        return text

    def model(self, attempt, text):
        self.validate_model(attempt, text)
        self._selected = (attempt, False)
        return text

    def stream(self, attempt, chunks, execution):
        """Only normal exhaustion qualifies. A stop block may be followed by usage."""
        visible = False
        for chunk in chunks:
            if execution is not None and (code := execution.stop_code()):
                raise ExecutionStopped(code)
            choices = getattr(chunk, "choices", None)
            if choices == [] and getattr(chunk, "usage", None) is not None:
                continue
            if not isinstance(choices, (list, tuple)) or len(choices) != 1:
                attempt.invalid = True
                continue
            choice = choices[0]
            delta = getattr(choice, "delta", None)
            text = getattr(delta, "content", None)
            attempt.observe(choice, text)
            if getattr(delta, "tool_calls", None):
                attempt.invalid = True
            # Do not preview an invalid suffix. Still consume through normal
            # exhaustion so contradictory tails cannot overwrite one another.
            if not attempt.invalid and text:
                visible |= self.visible(text)
                yield text
        if not visible or not attempt.complete(exhausted=True):
            self.reject()
        self._selected = (attempt, True)

    def verify(self, rendered):
        self._visible(rendered)
        if self._selected == "server":
            return
        if self._selected is None:
            self.reject()
        attempt, exhausted = self._selected
        if not attempt.complete(exhausted=exhausted):
            self.reject()
