import json

import pytest

from ms_agent.config.secrets import resolve_secret
from ms_agent.config.search_settings import SearchSettingsManager
from ms_agent.tools.search.firecrawl import FirecrawlSearch
from ms_agent.tools.search.firecrawl import search as fc_search
from ms_agent.tools.search.firecrawl.schema import (FirecrawlSearchRequest,
                                                    FirecrawlSearchResult)
from ms_agent.tools.search.search_base import SearchEngineType
from ms_agent.tools.search.websearch_tool import (WebSearchTool,
                                                  get_search_engine,
                                                  get_search_engine_class)


class _Response:

    def __init__(self, status_code=200, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


def test_request_body_and_clamping():
    body = FirecrawlSearchRequest(
        query='agent search', num_results=7,
        categories=['research']).to_api_body()
    assert body['query'] == 'agent search'
    assert body['limit'] == 7
    assert body['scrapeOptions'] == {'formats': [{'type': 'markdown'}]}
    assert body['categories'] == ['research']
    assert FirecrawlSearchRequest(query='q', num_results=0).to_api_body()['limit'] == 1
    assert FirecrawlSearchRequest(query='q', num_results=500).to_api_body()['limit'] == 100

    cls = get_search_engine_class('firecrawl')
    assert cls is FirecrawlSearch
    req = cls.build_request_from_args(query='q', num_results='3', categories='research')
    assert isinstance(req, FirecrawlSearchRequest)
    assert req.num_results == 3
    assert req.categories == ['research']


def test_result_mapping_from_data_web():
    result = FirecrawlSearchResult(
        query='q',
        arguments={'query': 'q'},
        response={'data': {'web': [{
            'url': 'https://example.com',
            'title': 'Example',
            'description': 'Short summary',
            'markdown': '# Full page',
        }, {
            'url': 'https://example.org',
            'title': 'No markdown',
            'description': 'Only description',
        }]}})
    rows = result.to_list()
    assert rows[0]['url'] == 'https://example.com'
    assert rows[0]['title'] == 'Example'
    assert rows[0]['summary'] == 'Short summary'
    assert rows[0]['markdown'] == '# Full page'
    assert rows[0]['content'] == '# Full page'
    assert rows[0]['fetch_success'] is True
    assert rows[1]['markdown'] is None
    assert rows[1]['content'] == 'Only description'
    assert rows[1]['fetch_success'] is False
    assert FirecrawlSearchResult(query='q', response={}).to_list() == []


def test_search_sends_bearer_key_and_body(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, json, headers, timeout))
        return _Response(200, {
            'success': True,
            'data': {'web': [{
                'url': 'https://example.com',
                'title': 'Example',
                'description': 'Summary',
                'markdown': 'Body',
            }]},
        })

    monkeypatch.setattr(fc_search.requests, 'post', fake_post)
    engine = FirecrawlSearch(api_key='fc-test', request_timeout=15)
    assert engine.engine_type is SearchEngineType.FIRECRAWL
    result = engine.search(FirecrawlSearchRequest(query='hello', num_results=4))
    assert len(calls) == 1
    url, body, headers, timeout = calls[0]
    assert url == 'https://api.firecrawl.dev/v2/search'
    assert body['query'] == 'hello' and body['limit'] == 4
    assert headers['Authorization'] == 'Bearer fc-test'
    assert timeout == 15
    assert result.to_list()[0]['summary'] == 'Summary'
    assert 'fc-test' not in json.dumps(result.arguments)


def test_search_errors_and_missing_key(monkeypatch):
    monkeypatch.delenv('FIRECRAWL_API_KEY', raising=False)
    with pytest.raises(ValueError):
        FirecrawlSearch()
    engine = FirecrawlSearch(api_key='fc-test')
    monkeypatch.setattr(fc_search.requests, 'post',
                        lambda *a, **kw: _Response(429, text='rate limited'))
    with pytest.raises(RuntimeError, match='429'):
        engine.search(FirecrawlSearchRequest(query='q'))
    monkeypatch.setattr(fc_search.requests, 'post',
                        lambda *a, **kw: _Response(200, payload={'unexpected': True}))
    assert engine.search(FirecrawlSearchRequest(query='q')).to_list() == []


def test_settings_and_engine_registry_support_firecrawl(tmp_path):
    assert 'firecrawl' in WebSearchTool.SUPPORTED_ENGINES
    assert get_search_engine_class('firecrawl') is FirecrawlSearch

    manager = SearchSettingsManager(tmp_path)
    assert 'firecrawl' in [row['id'] for row in manager.list_engines()]
    manager.set_engine('firecrawl')
    manager.set_api_key('fc-secret')
    data = json.loads((tmp_path / 'settings.json').read_text())
    assert data['tools']['web_search']['engine'] == 'firecrawl'
    assert resolve_secret(
        data['tools']['web_search']['firecrawl_api_key'], home=tmp_path
    ) == 'fc-secret'
    assert manager.get().has_key is True

    engine = get_search_engine('firecrawl', api_key='fc-test')
    assert isinstance(engine, FirecrawlSearch)
