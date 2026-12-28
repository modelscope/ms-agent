"""Typed decision transport. No chat emulation, redirects, or implicit retries."""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urlsplit

from .protocols import PROTOCOLS, SystemOne, parse_response
from .types import DecisionError, DecisionRequest, DecisionResponse


class DecisionHTTPClient:
    capabilities = SystemOne.capabilities

    def __init__(self,
                 *,
                 base_url: str,
                 api_key: str,
                 model: str,
                 protocol: str,
                 transport=None):
        import httpx
        parsed = urlsplit(base_url)
        if (parsed.scheme not in ('https', 'http') or not parsed.hostname
                or parsed.username or parsed.password or parsed.query
                or parsed.fragment):
            raise DecisionError('Invalid decision endpoint')
        if not api_key or not model:
            raise DecisionError('Decision model credentials are missing')
        if protocol not in PROTOCOLS:
            raise DecisionError('Unknown decision protocol')
        self._wire = PROTOCOLS[protocol]
        self.capabilities = self._wire.capabilities
        base = base_url.rstrip('/')
        # The Gemini chat compatibility URL adds an /openai suffix.
        # Never switch hosts or infer a protocol from a model name.
        if (protocol == 'gemini_decisions'
                and parsed.hostname == 'generativelanguage.googleapis.com'
                and base.endswith('/v1beta/openai')):
            base = base[:-len('/openai')]
        path = self._wire.path
        if base.endswith(('/systemone', '/decisions')) and not base.endswith(path):
            raise DecisionError('Endpoint does not match the decision protocol')
        self._url = base if base.endswith(path) else base + path
        self._model = model
        self._http = httpx.AsyncClient(
            headers=self._wire.headers(api_key),
            follow_redirects=False,
            timeout=5,
            transport=transport)

    async def decide(self,
                     request: DecisionRequest,
                     *,
                     timeout: float = 5) -> DecisionResponse:
        import httpx
        request.validate(self.capabilities)
        started = time.monotonic()
        headers = {}
        if self._wire is SystemOne and request.image_png is not None:
            # Native System One requires explicit per-request image opt-in.
            headers['TypeSafe-Danger-Zone-Images'] = 'true'
        try:
            response = await asyncio.wait_for(
                self._http.post(
                    self._url,
                    headers=headers,
                    json=self._wire.encode(self._model, request),
                    timeout=timeout), timeout)
            response.raise_for_status()
            if len(response.content) > 1_000_000:
                raise DecisionError('Decision response is too large')
            return parse_response(
                response.text,
                self._wire,
                request,
                elapsed_ms=(time.monotonic() - started) * 1000)
        except (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException):
            raise DecisionError('Decision request timed out') from None
        except httpx.HTTPStatusError as exc:
            raise DecisionError(
                f'Decision service returned HTTP {exc.response.status_code}'
            ) from None
        except httpx.RequestError:
            raise DecisionError('Decision service is unavailable') from None

    async def aclose(self):
        await self._http.aclose()


class SystemOneClient(DecisionHTTPClient):
    """Backwards-compatible constructor for native System One providers."""

    def __init__(self, *, base_url, api_key, model, transport=None):
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            model=model,
            protocol='systemone',
            transport=transport)
