import asyncio

import pytest


@pytest.fixture(autouse=True)
def _legacy_current_event_loop():
    # pytest-asyncio closes and unsets the main-thread loop after async tests;
    # legacy sync tests still call asyncio.get_event_loop(), which then raises.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    yield