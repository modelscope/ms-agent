"""Process-local pub/sub for pushing "something changed" notices to the UI.

A single-process broadcast hub: management endpoints publish a change notice
after a successful write, and every connected browser (subscribed via
GET /api/events) receives it and refreshes the affected lists. This is what
lets a change made by an EXTERNAL caller (a script hitting the REST API) reach
an already-open page, which the in-tab event bus on the frontend cannot do.

Single-process only: subscribers live in one event loop's memory. A multi-worker
deployment would need a cross-process channel (e.g. Redis pub/sub) behind the
same `publish`/`subscribe` surface.
"""
from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

# Overflow must retain a full resync signal for unrelated resource scopes.
_QUEUE_MAXSIZE = 128


class EventBus:
    """Fan out change notices to every live subscriber, in-process."""

    def __init__(self, max_queue: int = _QUEUE_MAXSIZE) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._max = max_queue

    def publish(self, event: dict[str, Any]) -> None:
        """Deliver notices without blocking; overflow requests a full resync."""
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # Regenerate the marker on every overflow so it cannot be evicted.
                while True:
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                q.put_nowait({'path': '/api/events/resync', 'method': 'RESYNC'})
                if not q.full():  # max_queue=1 can only retain the resync marker.
                    q.put_nowait(event)

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Yield notices until the consumer stops iterating (client disconnect
        cancels the generator, and the `finally` unregisters the queue)."""
        q: asyncio.Queue = asyncio.Queue(maxsize=self._max)
        self._subscribers.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subscribers.discard(q)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)


event_bus = EventBus()
