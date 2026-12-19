"""Server-sent stream of change notices for the app shell.

The frontend opens one long-lived GET /api/events (EventSource) per tab. Every
notice published on the in-process `event_bus` — one per successful management
write — is forwarded here as an SSE `change` event, so a mutation made by ANY
caller (including an external script) refreshes every open page immediately.

Not enveloped: this is a stream, so the router deliberately omits EnvelopeRoute
(which buffers and re-wraps JSON bodies).
"""
import json
from contextlib import aclosing

from fastapi import APIRouter
from sse_starlette.sse import EventSourceResponse
from starlette.types import Receive, Scope, Send

from app.core.events import event_bus

router = APIRouter(prefix="/api", tags=["events"])


class _ClosingEventSourceResponse(EventSourceResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Closing the transport must also close a generator paused at a yield.
        async with aclosing(self.body_iterator):
            await super().__call__(scope, receive, send)


@router.get("/events")
async def events() -> EventSourceResponse:
    # `@ant-design/x-sdk` is not involved here (native EventSource consumes this),
    # but keep LF frame separation consistent with the chat stream. sse-starlette
    # sends periodic pings on its own, which both keep the connection alive and
    # detect a dropped client so the subscriber generator is cancelled.
    async def stream():
        # Enter only when streaming starts, but register before advertising ready.
        with event_bus.subscription() as queue:
            yield {"event": "ready", "data": "{}"}
            while True:
                event = await queue.get()
                yield {"event": "change", "data": json.dumps(event)}

    return _ClosingEventSourceResponse(stream(), sep="\n")
