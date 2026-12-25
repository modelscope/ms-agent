"""Running-state poll for the app shell.

The frontend polls here while its tab is visible: every ~10s while a turn is
running, every ~30s otherwise, plus one poll on mount even if the tab is
hidden. The response carries the ids of sessions with a turn in flight, which
drives the sidebar "running" spinners, triggers the live re-attach when the
user opens a running session, and lets the client reload lists/history the
moment a background turn finishes.

This is NOT a liveness contract: by product decision (aligned with the
frontend team), a running turn is never stopped because clients went away —
navigation, refresh and even a fully closed browser all leave it running to
completion in the background. Only the explicit Stop button
(POST /api/chat/interrupt) cancels a turn.
"""
from fastapi import APIRouter

from app.core.envelope import EnvelopeRoute

router = APIRouter(prefix="/api", tags=["presence"], route_class=EnvelopeRoute)


@router.post("/presence")
async def presence() -> dict:
    from app.backends.ms_agent import conversations
    from app.backends.ms_agent.runtime import registry

    running = registry.running_sessions()
    return {"running": running,
            "waiting": {sid: registry.waiting_status(sid) for sid in running},
            "pending": {sid: conversations.pending_status(conversation.state())
                        for sid, conversation in conversations.conversations.items()}}
