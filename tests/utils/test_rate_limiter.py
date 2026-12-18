"""Rate limiter: sync accessors and the async wait path share state safely."""
import pytest
from ms_agent.utils.rate_limiter import AdaptiveRateLimiter, RateLimiter


def test_adaptive_sync_accessors_update_state():
    limiter = AdaptiveRateLimiter(
        initial_requests_per_second=5,
        max_requests_per_second=10,
        min_request_interval=0,
        success_threshold=2,
        error_threshold=2,
    )

    limiter.record_success()
    assert limiter.get_stats()['total_requests'] == 1
    limiter.record_success()
    assert limiter.max_requests_per_second == 6

    limiter.record_error(is_rate_limit_error=True)
    stats = limiter.get_stats()
    assert stats['total_errors'] == 1
    assert limiter.max_requests_per_second == 3


def test_rate_limiter_stats_and_reset():
    limiter = RateLimiter(max_requests_per_second=2, min_request_interval=0)
    assert limiter.get_stats()['last_request_ago'] is None
    limiter.reset()
    assert limiter.get_stats()['recent_requests_count'] == 0


@pytest.mark.asyncio
async def test_async_wait_path_coexists_with_sync_accessors():
    limiter = RateLimiter(max_requests_per_second=10, min_request_interval=0)
    async with limiter:
        pass
    async with limiter:
        pass
    assert limiter.get_stats()['recent_requests_count'] == 2

    adaptive = AdaptiveRateLimiter(
        initial_requests_per_second=5, min_request_interval=0)
    async with adaptive:
        pass
    adaptive.record_success()
    assert adaptive.get_stats()['total_requests'] == 1
