# Copyright (c) ModelScope Contributors. All rights reserved.
from dataclasses import dataclass
from typing import Optional

from ms_agent.tools.search.search_base import (BaseResult, SearchEngine,
                                               SearchEngineType, SearchRequest,
                                               SearchResponse, SearchResult)


class WebRouterRequest(SearchRequest):

    def to_dict(self) -> dict:
        return {'query': self.query, 'max_results': self.num_results}


@dataclass
class WebRouterHit(BaseResult):
    published_at: str = ''


class WebRouterResult(SearchResult):

    def __init__(self, query: str, response):
        super().__init__(query=query, response=response)
        self.response = self._process_results()

    def _process_results(self) -> SearchResponse[WebRouterHit]:
        return SearchResponse([
            WebRouterHit(
                url=hit.url,
                title=hit.title,
                summary=hit.description,
                published_at=hit.published_date or '',
            ) for hit in self.response.results if hit.url
        ])

    def to_list(self) -> list[dict]:
        return [{
            'url': hit.url,
            'title': hit.title,
            'summary': hit.summary,
            'published_at': hit.published_at,
        } for hit in self.response.results]


class WebRouterSearch(SearchEngine):
    """Search using WebRouter's provider fallback chain."""

    engine_type = SearchEngineType.WEBROUTER

    def __init__(self, tavily_api_key: Optional[str] = None):
        try:
            from web_router import WebRouter
        except ModuleNotFoundError as exc:
            if exc.name != 'web_router':
                raise
            raise RuntimeError(
                'WebRouter requires Python 3.11 or newer and the optional '
                'dependency. Install it with pip install "ms-agent[webrouter]".'
            ) from exc
        self._router = WebRouter
        self._provider_config = {}
        if tavily_api_key:
            self._provider_config['tavily'] = {'api_key': tavily_api_key}

    @classmethod
    def build_request_from_args(cls, **kwargs) -> WebRouterRequest:
        return WebRouterRequest(
            query=kwargs['query'], num_results=kwargs.get('num_results', 10))

    def search(self, search_request: WebRouterRequest) -> WebRouterResult:
        from web_router.exceptions import WebRouterError

        try:
            with self._router(
                    use_environment=False,
                    provider_config=self._provider_config) as router:
                response = router.search(
                    timeout=15, **search_request.to_dict())
        except WebRouterError as exc:
            raise RuntimeError(
                'WebRouter did not complete the search.') from exc
        return WebRouterResult(query=search_request.query, response=response)
