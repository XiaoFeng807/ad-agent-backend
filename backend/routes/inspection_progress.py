"""Ordered local delivery for the inspection event stream on the pinned HTTP servers."""

import json
import logging
from time import time_ns
from types import MethodType

import uvicorn
from fastapi import FastAPI
from starlette.responses import StreamingResponse
from uvicorn.protocols.http.h11_impl import RequestResponseCycle as H11Cycle

try:
    from uvicorn.protocols.http.httptools_impl import RequestResponseCycle as ToolsCycle
except ImportError:
    _CYCLES = (H11Cycle,)
else:
    _CYCLES = (H11Cycle, ToolsCycle)

_PEER = "storepilot.inspection_cycle"
_LOG = logging.getLogger(__name__)


def _identify(scope, receive, send):
    if not isinstance(receive, MethodType) or not isinstance(send, MethodType):
        return None
    cycle = receive.__self__
    if (uvicorn.__version__ != "0.54.0" or scope.get("http_version") != "1.1"
            or scope.get("method") != "GET" or cycle is not send.__self__):
        return None
    for cls in _CYCLES:
        if (isinstance(cycle, cls) and cycle.scope is scope and not cycle.response_started
                and not cycle.disconnected and not cycle.response_complete
                and receive.__func__ is cls.receive and send.__func__ is cls.send):
            return cycle
    return None


def register_cycle(scope, receive, send):
    """An observer wrapping both ASGI methods must register the originals before wrapping."""
    cycle = _identify(scope, receive, send)
    if _PEER in scope and scope[_PEER] is not cycle:
        cycle = None
    scope[_PEER] = cycle


class ProgressAPI(FastAPI):
    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("method") != "GET"
                or not scope["path"].endswith("/events")):
            return await super().__call__(scope, receive, send)
        try:
            if _PEER not in scope or hasattr(receive, "__self__") or hasattr(send, "__self__"):
                register_cycle(scope, receive, send)
            return await super().__call__(scope, receive, send)
        finally:
            scope.pop(_PEER, None)


def registered_cycle(scope):
    cycle = scope.get(_PEER)
    if isinstance(cycle, _CYCLES):
        return _identify(scope, cycle.receive, cycle.send)
    return None


def _encode(event):
    return (f"id: {event['seq']}\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode()


class _OneWrite:
    """Only this response cycle sees the adapter. The connection and flow control stay intact."""

    def __init__(self, cycle, body, window, cursor):
        self.cycle = cycle
        self.transport = cycle.transport
        self.body = body
        self.window = window
        self.cursor = cursor
        self.accepted = self.attempted = False

    def _connected(self):
        return (self.cycle.transport is self and not self.cycle.disconnected
                and not self.cycle.response_complete and not self.transport.is_closing())

    def _ready(self, size):
        if not self._connected() or self.cycle.flow.write_paused:
            return False
        low, high = self.transport.get_write_buffer_limits()
        used = self.transport.get_write_buffer_size()
        return 0 <= low <= high and 0 <= used and used + size <= min(high, 65536)

    def write(self, chunk):
        # Both supported cycles call here synchronously *after* any wait for drain.
        if self.attempted:
            self.accepted = False
            return
        self.attempted = True
        try:
            expected = b"%x\r\n" % len(self.body) + self.body + b"\r\n"
            if chunk != expected or not self._ready(len(chunk)):
                return
            with self.window(self.cursor) as (current, deadline):
                if (_encode(current) != self.body or not self._ready(len(chunk))
                        or time_ns() // 1000 >= deadline):
                    return
                outcome = self.transport.write(chunk)
                # asyncio can flag a synchronous reset without raising from write().
                self.accepted = outcome is None and self._connected()
        except Exception as error:
            # This stream cannot advance further. Never retry an ambiguous write.
            self.accepted = False
            _LOG.info("Inspection delivery stopped (%s)", type(error).__name__)


class InspectionStream(StreamingResponse):
    def __init__(self, events, cycle, cursor, window):
        super().__init__(events, media_type="text/event-stream", headers={"Cache-Control": "no-store"})
        self.cycle, self.cursor, self.window = cycle, cursor, window

    async def stream_response(self, send):
        await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
        async for event in self.body_iterator:
            if self.cycle.disconnected or not self.cycle.response_started:
                return
            if event is None:
                await send({"type": "http.response.body", "body": b": heartbeat\n\n", "more_body": True})
                continue
            body = _encode(event)
            receipt = _OneWrite(self.cycle, body, self.window, self.cursor)
            self.cycle.transport = receipt
            try:
                await send({"type": "http.response.body", "body": body, "more_body": True})
            finally:
                if self.cycle.transport is receipt:
                    self.cycle.transport = receipt.transport
            if not receipt.accepted or self.cycle.transport is not receipt.transport:
                break
            self.cursor = event["seq"]
        if not self.cycle.disconnected:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
