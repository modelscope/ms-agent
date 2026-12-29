"""async_retry's ``retry_if`` gate: don't burn attempts on unrecoverable 4xx.

A hard 400 (bad payload, missing field, content filter) is a verdict on the
request — resending the identical body five times only adds ~15s of backoff
before the same failure surfaces. Transient faults must keep retrying.
"""
import asyncio

import pytest
from ms_agent.llm.retry import smart_retry
from ms_agent.utils import async_retry, is_retryable_error, retry
from ms_agent.utils.llm_utils import exception_summary, http_status_of


class _ApiError(Exception):
    """Stand-in for a provider SDK error, with or without ``status_code``."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


@pytest.mark.parametrize(
    'exc, expected',
    [
        # Real strings observed in production, where the status is only in text.
        (_ApiError('APIError: <400> InternalError.Algo.DataInspectionFailed: '
                   'Output data may contain inappropriate content.'), 400),
        (_ApiError("Error code: 400 - {'error': {'message': 'missing field "
                   "`tool_call_id`'}}"), 400),
        # Structured SDK errors.
        (_ApiError('boom', 429), 429),
        (_ApiError('boom', 503), 503),
        # Nothing status-like.
        (ConnectionError('Connection reset by peer'), None),
    ],
)
def test_http_status_extraction(exc, expected):
    assert http_status_of(exc) == expected


def test_wrapped_provider_error_omits_response_body():
    error = RuntimeError('Upstream failed: private response')
    error.__cause__ = _ApiError('private response', 401)
    assert exception_summary(error) == '_ApiError: HTTP 401'


@pytest.mark.parametrize('status', [400, 401, 403, 404, 422])
def test_client_errors_are_not_retryable(status):
    assert is_retryable_error(_ApiError('boom', status)) is False


@pytest.mark.parametrize('status', [408, 409, 425, 429, 500, 502, 503])
def test_transient_and_server_errors_stay_retryable(status):
    assert is_retryable_error(_ApiError('boom', status)) is True


@pytest.mark.parametrize(
    'exc',
    [ConnectionError('reset'),
     TimeoutError('timed out'),
     Exception('something odd')])
def test_unknown_errors_keep_retrying(exc):
    # Conservative default: an unidentifiable failure behaves as before.
    assert is_retryable_error(exc) is True


def _run(fn):
    async def drive():
        async for _ in fn():
            pass

    with pytest.raises(Exception):
        asyncio.run(drive())


def test_unrecoverable_error_uses_exactly_one_attempt():
    calls = []

    @async_retry(max_attempts=5, delay=10.0, retry_if=is_retryable_error)
    async def boom():
        calls.append(1)
        raise _ApiError('APIError: <400> DataInspectionFailed')
        yield  # pragma: no cover - makes this an async generator

    _run(boom)
    # delay=10.0 would make a retrying implementation take >=10s; one attempt
    # also proves no backoff was slept.
    assert len(calls) == 1


@pytest.mark.parametrize('provider_retry', [
    retry(max_attempts=2, delay=0),
    smart_retry(max_attempts=2, base_delay=0),
])
@pytest.mark.parametrize('code, expected', [('insufficient_quota', 1),
                                            ('rate_limit_exceeded', 4)])
def test_provider_and_agent_retries_for_429(provider_retry, code, expected):
    error = _ApiError('Too many requests', 429)
    error.code = code
    calls = 0

    @provider_retry
    def generate():
        nonlocal calls
        calls += 1
        raise error

    @async_retry(max_attempts=2, delay=0, retry_if=is_retryable_error)
    async def step():
        yield generate()

    _run(step)
    assert calls == expected


def test_transient_error_still_exhausts_attempts():
    calls = []

    @async_retry(max_attempts=3, delay=0.01, retry_if=is_retryable_error)
    async def flaky():
        calls.append(1)
        raise ConnectionError('reset')
        yield  # pragma: no cover

    _run(flaky)
    assert len(calls) == 3


def test_without_retry_if_behaviour_is_unchanged():
    calls = []

    @async_retry(max_attempts=3, delay=0.01)
    async def boom():
        calls.append(1)
        raise _ApiError('APIError: <400> DataInspectionFailed')
        yield  # pragma: no cover

    _run(boom)
    assert len(calls) == 3
