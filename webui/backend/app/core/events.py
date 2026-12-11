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
from contextlib import contextmanager
from threading import Lock
from typing import Any, AsyncIterator, Iterator

# Overflow must retain a full resync signal for unrelated resource scopes.
_QUEUE_MAXSIZE = 128


class EventBus:
    """Fan out change notices to every live subscriber, in-process."""

    def __init__(self, max_queue: int = _QUEUE_MAXSIZE) -> None:
        self._subscribers: dict[asyncio.Queue, asyncio.AbstractEventLoop] = {}
        self._lock = Lock()  # Protect the registry, never operate on queues here.
        self._max = max_queue

    def publish(self, event: dict[str, Any]) -> None:
        """Deliver on each queue's owning loop, including thread-pool mutations."""
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        with self._lock:
            subscribers = list(self._subscribers.items())
        for q, loop in subscribers:
            if loop is current_loop:
                self._deliver(q, event)
            else:
                try:
                    loop.call_soon_threadsafe(self._deliver, q, event)
                except RuntimeError:
                    if not loop.is_closed():
                        raise
                    # A loop closed after the snapshot cannot consume notices.
                    self._unregister(q)

    def _deliver(self, q: asyncio.Queue, event: dict[str, Any]) -> None:
        """No awaits: enqueue/overflow/refill is atomic on the owning loop."""
        with self._lock:
            if q not in self._subscribers:
                return  # A scheduled notice may outlive a disconnected client.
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

    def _unregister(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.pop(q, None)

    @contextmanager
    def subscription(self) -> Iterator[asyncio.Queue[dict[str, Any]]]:
        """Register immediately on entry; release even without consuming a notice."""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max)
        with self._lock:
            self._subscribers[q] = loop
        try:
            yield q
        finally:
            self._unregister(q)

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Yield notices until closed or cancelled; preserve lazy registration."""
        with self.subscription() as q:
            while True:
                yield await q.get()

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


event_bus = EventBus()
