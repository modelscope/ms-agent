# Copyright (c) ModelScope Contributors. All rights reserved.
import os
from typing import TYPE_CHECKING, Any, Optional

import requests

from ms_agent.tools.search.firecrawl.schema import (FirecrawlSearchRequest,
                                                    FirecrawlSearchResult)
from ms_agent.tools.search.search_base import SearchEngine, SearchEngineType
from ms_agent.utils.logger import get_logger

if TYPE_CHECKING:
    from ms_agent.llm.utils import Tool

logger = get_logger()

FIRECRAWL_SEARCH_URL = 'https://api.firecrawl.dev/v2/search'


class FirecrawlSearch(SearchEngine):
    """Firecrawl search API engine.

    Firecrawl returns full page Markdown alongside the search results when
    ``scrapeOptions.formats`` requests it, so downstream fetching can reuse the
    returned content directly.
    """

    engine_type = SearchEngineType.FIRECRAWL

    def __init__(self,
                 api_key: Optional[str] = None,
                 request_timeout: float = 120.0):
        api_key = api_key or os.getenv('FIRECRAWL_API_KEY')
        if not api_key:
            raise ValueError(
                'FIRECRAWL_API_KEY must be set either as an argument or as '
                'an environment variable')
        self._api_key = api_key
        self._request_timeout = float(request_timeout)

    def search(self, search_request: FirecrawlSearchRequest) -> FirecrawlSearchResult:
        body = search_request.to_api_body()
        headers = {
            'Authorization': f'Bearer {self._api_key}',
            'Content-Type': 'application/json',
        }
        try:
            response = requests.post(
                FIRECRAWL_SEARCH_URL,
                json=body,
                headers=headers,
                timeout=self._request_timeout)
        except requests.RequestException as exc:
            raise RuntimeError(f'Failed to perform Firecrawl search: {exc}') from exc

        if response.status_code < 200 or response.status_code >= 300:
            detail = (response.text or '').strip()
            if len(detail) > 500:
                detail = detail[:500] + '...'
            raise RuntimeError(
                f'Firecrawl search failed with HTTP {response.status_code}: '
                f'{detail}')
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f'Firecrawl returned invalid JSON: {exc}') from exc
        if not isinstance(data, dict):
            data = {}
        return FirecrawlSearchResult(
            query=search_request.query,
            arguments=body,
            response=data,
        )

    @classmethod
    def get_tool_definition(cls, server_name: str = 'web_search') -> 'Tool':
        from ms_agent.llm.utils import Tool
        return Tool(
            tool_name=cls.get_tool_name(),
            server_name=server_name,
            description=(
                'Search the web using Firecrawl and return ranked results '
                'with full-page Markdown when available.'),
            parameters={
                'type': 'object',
                'properties': {
                    'query': {
                        'type': 'string',
                        'description': 'Search query.',
                    },
                    'num_results': {
                        'type': 'integer',
                        'minimum': 1,
                        'maximum': 100,
                        'description': 'Maximum number of results to return.',
                    },
                    'categories': {
                        'type': 'array',
                        'items': {
                            'type': 'string'
                        },
                        'description': (
                            'Optional Firecrawl result categories, e.g. '
                            '["research"] to focus on academic sources.'),
                    },
                },
                'required': ['query'],
            },
        )

    @classmethod
    def build_request_from_args(cls, **kwargs: Any) -> FirecrawlSearchRequest:
        num = kwargs.get('num_results', kwargs.get('limit', 5))
        try:
            num = int(num)
        except (TypeError, ValueError):
            num = 5
        categories = kwargs.get('categories')
        if isinstance(categories, str):
            categories = [categories]
        elif categories is not None and not isinstance(categories, list):
            categories = None
        return FirecrawlSearchRequest(
            query=str(kwargs.get('query', '')),
            num_results=num,
            categories=categories,
        )
