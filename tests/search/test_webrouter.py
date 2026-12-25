# Copyright (c) ModelScope Contributors. All rights reserved.
import asyncio
import builtins
import json

import httpx
import pytest
import requests
from omegaconf import OmegaConf

from ms_agent.config.search_settings import default_engine
from ms_agent.config.secrets import SecretStore
from ms_agent.tools.search.websearch_tool import WebSearchTool, get_search_engine

QUERY = 'public documentation'
KEY = 'tvly-synthetic-config'
HIT = {
    'url': 'https://example.org/docs',
    'title': 'Documentation',
    'snippet': 'Read the documentation.',
    'published_at': '2025-01-02',
}


def call_web_search(engine='webrouter', **config):
    async def run():
        tool = WebSearchTool(
            OmegaConf.create({'tools': {'web_search': {
                'engine': engine,
                'fetch_content': False,
                **config,
            }}}))
        await tool.connect()
        try:
            return json.loads(await tool.call_tool(
                'web_search', tool_name=f'{engine}_search',
                tool_args={'query': QUERY, 'num_results': 1}))
        finally:
            await tool.cleanup()

    return asyncio.run(run())


def test_missing_extra_only_affects_webrouter(monkeypatch):
    original_import = builtins.__import__

    def deny_webrouter(name, *args, **kwargs):
        if name == 'web_router':
            raise ModuleNotFoundError(name=name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', deny_webrouter)
    monkeypatch.delenv('TAVILY_API_KEY', raising=False)
    assert default_engine() == 'tavily'
    assert get_search_engine('tavily').keyless
    with pytest.raises(RuntimeError, match=r'ms-agent\[webrouter\]'):
        get_search_engine('webrouter')
    with pytest.raises(RuntimeError, match=r'ms-agent\[webrouter\]'):
        call_web_search()


@pytest.fixture
def router_wire(monkeypatch):
    web_router = pytest.importorskip('web_router')
    real_router = web_router.WebRouter
    seen = []
    tavily = {'status': 429, 'body': {'error': {
        'code': 'hourly_cap_reached', 'retry_after_seconds': 62,
    }}}
    keenable = {'status': 200, 'body': {'results': [HIT]}}

    def tavily_send(session, request, **kwargs):
        assert request.url == 'https://tavily.invalid/search'
        seen.append((request.url, request.headers, json.loads(request.body)))
        response = requests.Response()
        response.status_code = tavily['status']
        response._content = json.dumps(tavily['body']).encode()
        return response

    def keenable_send(request):
        assert str(request.url) == 'https://keenable.invalid/v1/search/public'
        seen.append((str(request.url), request.headers,
                     json.loads(request.content)))
        return httpx.Response(keenable['status'], json=keenable['body'])

    def router(*, use_environment, provider_config):
        return real_router(
            use_environment=use_environment,
            provider_config={
                'auto': {'chain': ['tavily', 'keenable']},
                'tavily': {**provider_config.get('tavily', {}),
                           'api_base_url': 'https://tavily.invalid',
                           'allow_keyless': True},
                'keenable': {'base_url': 'https://keenable.invalid',
                             'transport': httpx.MockTransport(keenable_send),
                             'allow_keyless': True},
            },
        )

    monkeypatch.setattr(requests.Session, 'send', tavily_send)
    monkeypatch.setattr(web_router, 'WebRouter', router)
    monkeypatch.setenv('TAVILY_API_KEY', 'tvly-synthetic-environment')
    monkeypatch.setenv('KEENABLE_API_KEY', 'synthetic-environment')
    return tavily, keenable, seen


@pytest.mark.parametrize('first_status', [429, 200])
def test_host_search_falls_back_from_quota_or_empty(router_wire, first_status):
    tavily, _, seen = router_wire
    if first_status == 200:
        tavily.update(status=200, body={'results': []})

    assert call_web_search(tavily_api_key='tvly-synthetic-native-only') == {
        'status': 'ok', 'query': QUERY, 'engine': 'webrouter', 'count': 1,
        'results': [{'title': HIT['title'], 'url': HIT['url'],
                     'summary': HIT['snippet'],
                     'published_at': HIT['published_at']}],
    }
    first, second = seen
    assert first[1]['X-Tavily-Access-Mode'] == 'keyless'
    assert 'authorization' not in first[1] and 'api_key' not in first[2]
    assert 'x-api-key' not in second[1]
    assert first[2]['max_results'] == second[2]['max_results'] == 1


def test_host_forwards_only_the_selected_credential(router_wire, monkeypatch,
                                                    tmp_path):
    _, _, seen = router_wire
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path))
    selected = SecretStore(tmp_path).encrypt(KEY)
    assert call_web_search(webrouter_tavily_api_key=selected)['status'] == 'ok'
    first, second = seen
    assert first[1]['Authorization'] == f'Bearer {KEY}'
    assert 'x-api-key' not in second[1]


@pytest.mark.parametrize('first_status, expected_status', [(429, 'error'),
                                                           (200, 'ok')])
def test_exhaustion_keeps_error_distinct_from_an_empty_search(
        router_wire, first_status, expected_status):
    tavily, keenable, _ = router_wire
    if first_status == 200:
        tavily.update(status=200, body={'results': []})
    keenable.update(status=503, body={'message': 'Synthetic outage'})
    result = call_web_search()
    assert result['status'] == expected_status
    assert result['count'] == 0
    assert result['results'] == []
