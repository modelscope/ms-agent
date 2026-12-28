# Copyright (c) ModelScope Contributors. All rights reserved.
"""Offline checks against the installed OpenAI SDK, not mocked clients."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from omegaconf import OmegaConf

from ms_agent.llm import LLM, Message

_CHAT_REPLY = {
    'id':
    'chatcmpl-local',
    'object':
    'chat.completion',
    'created':
    1,
    'model':
    'gpt-4o-mini',
    'choices': [{
        'index': 0,
        'message': {
            'role': 'assistant',
            'content': 'local reply'
        },
        'finish_reason': 'stop'
    }],
    'usage': {
        'prompt_tokens': 4,
        'completion_tokens': 2,
        'total_tokens': 6
    },
}
_RESPONSES_REPLY = {
    'id':
    'resp_local',
    'object':
    'response',
    'created_at':
    1,
    'status':
    'completed',
    'model':
    'gpt-4o-mini',
    'output': [{
        'type':
        'message',
        'id':
        'msg_local',
        'status':
        'completed',
        'role':
        'assistant',
        'content': [{
            'type': 'output_text',
            'text': 'local reply',
            'annotations': []
        }]
    }],
    'usage': {
        'input_tokens': 4,
        'output_tokens': 2,
        'total_tokens': 6,
        'input_tokens_details': {
            'cached_tokens': 0
        },
        'output_tokens_details': {
            'reasoning_tokens': 0
        }
    },
}


@pytest.fixture
def local_endpoint(monkeypatch):
    """A synthetic service: no credential, provider account, or live API."""
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setenv('no_proxy', '127.0.0.1,localhost')
    received = []

    class Handler(BaseHTTPRequestHandler):

        def do_POST(self):
            request = json.loads(
                self.rfile.read(int(self.headers['Content-Length'])))
            received.append((self.path, request))
            if request.get('stream'):
                first = {
                    'id':
                    'chatcmpl-local',
                    'object':
                    'chat.completion.chunk',
                    'created':
                    1,
                    'model':
                    'gpt-4o-mini',
                    'choices': [{
                        'index': 0,
                        'delta': {
                            'role': 'assistant',
                            'content': 'local reply'
                        },
                        'finish_reason': None
                    }]
                }
                stop = dict(
                    first,
                    choices=[{
                        'index': 0,
                        'delta': {},
                        'finish_reason': 'stop'
                    }])
                body = ('data: ' + json.dumps(first) + '\n\ndata: '
                        + json.dumps(stop) + '\n\ndata: [DONE]\n\n').encode()
                content_type = 'text/event-stream'
            else:
                body = json.dumps(_RESPONSES_REPLY if 'input' in
                                  request else _CHAT_REPLY).encode()
                content_type = 'application/json'
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(
            target=server.serve_forever,
            kwargs={'poll_interval': 0.05},
            daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', received
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _make_llm(base_url,
              service,
              *,
              stream=False,
              responses=False,
              custom_timeout=True):
    llm_config = {
        'service': service,
        'model': 'gpt-4o-mini',
        f'{service}_base_url': base_url,
        f'{service}_api_key': 'synthetic-local-key',
    }
    if custom_timeout:
        llm_config.update(timeout=42.25, connect_timeout=7.5)
    conf = OmegaConf.create({
        'llm': llm_config,
        'generation_config': {
            'stream': stream,
            'use_responses_api': responses
        },
    })
    return LLM.from_config(conf)


def _close(llm):
    if llm._responses_client is not None and llm._responses_client is not llm.client:
        llm._responses_client.close()
    llm.client.close()


@pytest.mark.parametrize('service', ['openai', 'modelscope', 'dashscope'])
@pytest.mark.parametrize('stream', [False, True])
def test_openai_compatible_sdk_timeout_and_generate(local_endpoint, service,
                                                    stream):
    host, received = local_endpoint
    llm = _make_llm(host + '/v1', service, stream=stream)
    try:
        assert llm.client.timeout.connect == 7.5
        assert llm.client.timeout.read == llm.client.timeout.write == llm.client.timeout.pool == 42.25
        result = llm.generate([Message(role='user', content='hello')])
        if stream:
            result = list(result)[-1]
        assert result.content == 'local reply'
        assert len(received) == 1
        path, body = received[0]
        assert path == '/v1/chat/completions'
        assert body['messages'] == [{'role': 'user', 'content': 'hello'}]
        assert body['stream'] == stream
    finally:
        _close(llm)


def test_openai_sdk_default_timeouts(local_endpoint):
    host, _ = local_endpoint
    llm = _make_llm(host + '/v1', 'openai', custom_timeout=False)
    try:
        assert llm.client.timeout.connect == 20
        assert llm.client.timeout.read == llm.client.timeout.write == llm.client.timeout.pool == 300
    finally:
        _close(llm)


@pytest.mark.parametrize('service', ['openai', 'dashscope'])
def test_openai_sdk_responses_routing(local_endpoint, service):
    host, received = local_endpoint
    base_url = host + ('/dashscope/v1' if service == 'dashscope' else '/v1')
    llm = _make_llm(base_url, service, responses=True)
    try:
        if service == 'dashscope':
            assert llm._responses_client.timeout.connect == 60
            assert llm._responses_client.timeout.read == 300
        else:
            assert llm._responses_client is llm.client
        reply = llm.generate([Message(role='user', content='hello')])
        assert reply.content == 'local reply'
        assert len(received) == 1
        path, body = received[0]
        assert path == ('/dashscope/v1/chat/completions'
                        if service == 'dashscope' else '/v1/responses')
        assert body['input']
    finally:
        _close(llm)


@pytest.mark.asyncio
async def test_llm_agent_run_on_installed_openai_sdk(local_endpoint, tmp_path,
                                                     monkeypatch):
    """The documented user-facing SDK run path, with the same local endpoint."""
    from ms_agent.agent import LLMAgent

    monkeypatch.chdir(tmp_path)
    host, received = local_endpoint
    config = OmegaConf.create({
        'llm': {
            'service': 'openai',
            'model': 'gpt-4o-mini',
            'openai_base_url': host + '/v1',
            'openai_api_key': 'synthetic-local-key',
        },
        'generation_config': {
            'stream': False
        },
        'tools': {},
        'callbacks': [],
        'personalization': {
            'enabled': False
        },
        'max_chat_round': 1,
    })
    agent = LLMAgent(config=config)
    try:
        messages = await agent.run('hello')
        assert any(m.role == 'assistant' and m.content == 'local reply'
                   for m in messages)
        assert len(received) == 1 and received[0][0] == '/v1/chat/completions'
    finally:
        await agent.cleanup_tools()
        if agent.llm is not None and hasattr(agent.llm, 'client'):
            _close(agent.llm)


def test_dashscope_responses_keeps_explicit_transport_proxy_behavior(
        local_endpoint, monkeypatch):
    """An explicit DashScope transport must not start using environment proxies."""
    host, received = local_endpoint
    proxied = []

    class ProxyHandler(BaseHTTPRequestHandler):

        def do_POST(self):
            proxied.append(self.path)
            self.send_response(502)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), ProxyHandler) as proxy:
        thread = Thread(
            target=proxy.serve_forever,
            kwargs={'poll_interval': 0.05},
            daemon=True)
        thread.start()
        try:
            proxy_url = f'http://127.0.0.1:{proxy.server_port}'
            for key in ('HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY',
                        'https_proxy', 'ALL_PROXY', 'all_proxy'):
                monkeypatch.setenv(key, proxy_url)
            monkeypatch.setenv('NO_PROXY', '')
            monkeypatch.setenv('no_proxy', '')
            llm = _make_llm(
                host + '/dashscope/v1', 'dashscope', responses=True)
            try:
                llm._responses_client.max_retries = 0
                reply = llm.generate([Message(role='user', content='hello')])
                assert reply.content == 'local reply'
                assert len(received) == 1
                assert received[0][0] == '/dashscope/v1/chat/completions'
                assert not proxied
            finally:
                _close(llm)
        finally:
            proxy.shutdown()
            thread.join(timeout=5)
