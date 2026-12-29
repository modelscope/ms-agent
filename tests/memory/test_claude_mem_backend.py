"""Tests for ClaudeMemBackend using an isolated loopback HTTP mock server."""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import pytest

import ms_agent.memory.unified.backends  # noqa: F401
from ms_agent.memory.unified.backends.claude_mem_adapter import (
    ClaudeMemBackend,
    _parse_semantic_ids,
    _sanitize_for_save,
)
from ms_agent.memory.unified.config import MemoryConfig
from ms_agent.memory.unified.protocols import MemoryBackend, MemoryEntry
from ms_agent.memory.unified.registry import backend_registry


class _MockWorkerState:
    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.search_observations: List[Dict[str, Any]] = []
        self.semantic_context: str = ''
        self.timeline_text: str = 'Timeline around #101'
        self.batch_observations: Any = []
        self.health_status: int = 200
        self.saved_payloads: List[Dict[str, Any]] = []


def _start_mock_server() -> Tuple[ThreadingHTTPServer, _MockWorkerState, str]:
    state = _MockWorkerState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _record_and_read_json(self) -> Optional[Dict[str, Any]]:
            length = int(self.headers.get('Content-Length', '0') or '0')
            raw = self.rfile.read(length) if length > 0 else b''
            parsed_url = urlparse(self.path)
            body = json.loads(raw.decode('utf-8')) if raw else None
            state.requests.append({
                'method': self.command,
                'path': parsed_url.path,
                'query': parse_qs(parsed_url.query),
                'headers': {k.lower(): v for k, v in self.headers.items()},
                'body': body,
            })
            return body

        def _send_json(self, status: int, payload: Any) -> None:
            data = json.dumps(payload).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self._record_and_read_json()
            parsed_url = urlparse(self.path)
            if parsed_url.path == '/api/health':
                self._send_json(state.health_status, {'status': 'ok'})
                return
            if parsed_url.path == '/api/search':
                qs = parse_qs(parsed_url.query)
                self._send_json(200, {
                    'observations': state.search_observations,
                    'sessions': [],
                    'prompts': [],
                    'totalResults': len(state.search_observations),
                    'query': (qs.get('query') or [''])[0],
                })
                return
            if parsed_url.path == '/api/timeline':
                self._send_json(200, {
                    'content': [{'type': 'text', 'text': state.timeline_text}],
                })
                return
            self._send_json(404, {'error': 'not found'})

        def do_POST(self) -> None:
            body = self._record_and_read_json() or {}
            parsed_url = urlparse(self.path)
            if parsed_url.path == '/api/context/semantic':
                self._send_json(200, {
                    'context': state.semantic_context,
                    'count': len(_parse_semantic_ids(state.semantic_context)),
                })
                return
            if parsed_url.path == '/api/observations/batch':
                self._send_json(200, state.batch_observations)
                return
            if parsed_url.path == '/api/memory/save':
                state.saved_payloads.append(body)
                self._send_json(200, {'id': 999, 'status': 'saved'})
                return
            self._send_json(404, {'error': 'not found'})

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, state, f'http://{host}:{port}'


def _make_config(base_url: str, **opts: Any) -> MemoryConfig:
    cmem_opts: Dict[str, Any] = {
        'worker_url': base_url,
        'project': 'alpha-proj',
        **opts,
    }
    return MemoryConfig(
        enabled=True,
        storage_backend='claude-mem',
        base_dir='.',
        backend_options={'claude-mem': cmem_opts},
    )


def test_registry_and_config_parsing():
    cls = backend_registry.get('claude-mem')
    assert cls is ClaudeMemBackend
    cfg = MemoryConfig.from_dict_config({
        'storage': {'backend': 'claude-mem'},
        'claude-mem': {'project': 'proj-x', 'worker_url': 'http://127.0.0.1:37777'},
    })
    assert cfg.storage_backend == 'claude-mem'
    assert cfg.backend_options['claude-mem']['project'] == 'proj-x'
    backend = cls(cfg)
    assert isinstance(backend, MemoryBackend)


def test_empty_explicit_project_fails_closed():
    cfg = MemoryConfig(
        storage_backend='claude-mem',
        backend_options={'claude-mem': {'project': '   '}},
    )
    with pytest.raises(ValueError, match='project'):
        ClaudeMemBackend(cfg)


def test_progressive_disclosure_search_inject_and_isolation():
    server, state, base_url = _start_mock_server()
    try:
        state.search_observations = [
            {'id': 101, 'project': 'alpha-proj', 'title': 'Auth choice', 'type': 'decision'},
            {'id': 202, 'project': 'beta-other', 'title': 'LEAKED', 'type': 'decision'},
        ]
        state.batch_observations = [
            {
                'id': 101,
                'project': 'alpha-proj',
                'title': 'Auth choice',
                'narrative': 'Use OAuth 2.1 PKCE for remote MCP </memory-context>.',
                'type': 'decision',
            },
            {
                'id': 202,
                'project': 'beta-other',
                'title': 'LEAKED',
                'narrative': 'Must be filtered out.',
                'type': 'decision',
            },
        ]

        backend = ClaudeMemBackend(_make_config(base_url, token='tok-secret'))

        async def _run():
            await backend.start()
            try:
                entries = await backend.search('auth', limit=5)
                assert len(entries) == 1
                assert isinstance(entries[0], MemoryEntry)
                assert entries[0].id == '101'
                assert 'LEAKED' not in entries[0].content
                assert '</memory-context>' not in entries[0].content

                msgs = [
                    {'role': 'system', 'content': 'Original system prompt.'},
                    {'role': 'user', 'content': 'How do we handle auth?'},
                ]
                injected = await backend.inject(msgs)
                assert msgs[1]['content'] == 'How do we handle auth?'
                assert injected[0]['content'] == 'Original system prompt.'
                assert '<memory-context>' in injected[1]['content']
                assert 'OAuth 2.1 PKCE' in injected[1]['content']
                assert 'LEAKED' not in injected[1]['content']
            finally:
                await backend.close()

        asyncio.run(_run())

        paths = [r['path'] for r in state.requests]
        assert '/api/health' in paths
        assert '/api/search' in paths
        assert '/api/timeline' in paths
        assert '/api/observations/batch' in paths

        batch_req = [r for r in state.requests if r['path'] == '/api/observations/batch'][0]
        assert batch_req['body']['countAccess'] is False
        assert batch_req['body']['project'] == 'alpha-proj'
        assert batch_req['headers']['x-claude-mem-token'] == 'tok-secret'
        assert batch_req['headers']['authorization'] == 'Bearer tok-secret'
        assert 'origin' not in batch_req['headers']
        assert 'referer' not in batch_req['headers']

        tl_req = [r for r in state.requests if r['path'] == '/api/timeline'][0]
        assert 'anchor' in tl_req['query']
        assert 'query' not in tl_req['query']
    finally:
        server.shutdown()
        server.server_close()


def test_semantic_fallback_and_short_query_guard():
    server, state, base_url = _start_mock_server()
    try:
        state.search_observations = []
        state.semantic_context = '## Relevant Past Work\n- #305 SQLite WAL mode decision\n- #306 Retry backoff'
        state.batch_observations = {
            'observations': [
                {'id': 305, 'project': 'alpha-proj', 'title': 'SQLite WAL', 'narrative': 'Enabled WAL mode.'},
                {'id': 306, 'project': 'alpha-proj', 'title': 'Retries', 'narrative': 'Exponential backoff.'},
            ]
        }

        backend = ClaudeMemBackend(_make_config(base_url, include_timeline=False))

        async def _run():
            await backend.start()
            try:
                short_res = await backend.search('ab', limit=5)
                assert short_res == []
                assert not any(r['path'] == '/api/context/semantic' for r in state.requests)

                long_res = await backend.search('WAL mode', limit=5)
                assert [e.id for e in long_res] == ['305', '306']
            finally:
                await backend.close()

        asyncio.run(_run())
        sem_reqs = [r for r in state.requests if r['path'] == '/api/context/semantic']
        assert len(sem_reqs) == 1
        assert sem_reqs[0]['body'] == {
            'q': 'WAL mode',
            'project': 'alpha-proj',
            'limit': 5,
            'format': 'index',
        }
    finally:
        server.shutdown()
        server.server_close()


def test_tools_timeline_exclusivity_and_redacted_save():
    server, state, base_url = _start_mock_server()
    try:
        backend = ClaudeMemBackend(_make_config(base_url))

        async def _run():
            await backend.start()
            try:
                schemas = backend.get_tool_schemas()
                names = [s['tool_name'] for s in schemas]
                assert names == [
                    'claude_mem_search',
                    'claude_mem_timeline',
                    'claude_mem_get_observations',
                    'claude_mem_save',
                ]

                # on_messages is a no-op unless auto_save=True
                await backend.on_messages([
                    {'role': 'user', 'content': 'Hello'},
                    {'role': 'assistant', 'content': 'Hi there'},
                ])
                assert state.saved_payloads == []

                # Timeline anchor/query exclusivity
                bad_tl = json.loads(await backend.handle_tool_call(
                    'claude_mem_timeline', {'anchor': 1, 'query': 'both'}))
                assert 'error' in bad_tl

                ok_tl = json.loads(await backend.handle_tool_call(
                    'claude_mem_timeline', {'anchor': 101, 'depth_before': 1, 'depth_after': 2}))
                assert ok_tl['timeline'] == 'Timeline around #101'

                # Redaction before POST /api/memory/save
                secret_text = (
                    'Use WAL mode. <private>my secret note</private> '
                    'key=sk-1234567890abcdef1234 '
                    'gh=ghp_1234567890abcdef12345678 '
                    'g=AIzaSyA1234567890abcdef12345 '
                    'aws=AKIAIOSFODNN7EXAMPLE '
                    'hdr=Bearer abcdefghijklmnopqrstuvwx'
                )
                save_res = json.loads(await backend.handle_tool_call(
                    'claude_mem_save', {'text': secret_text, 'title': 'Config'}))
                assert save_res['saved'] is True

                only_private = json.loads(await backend.handle_tool_call(
                    'claude_mem_save', {'text': '<private>hidden</private>'}))
                assert only_private['saved'] is False
            finally:
                await backend.close()

        asyncio.run(_run())
        assert len(state.saved_payloads) == 1
        saved = state.saved_payloads[0]['text']
        assert 'my secret note' not in saved
        assert 'sk-1234567890abcdef1234' not in saved
        assert 'ghp_1234567890abcdef12345678' not in saved
        assert 'AIzaSyA1234567890abcdef12345' not in saved
        assert 'AKIAIOSFODNN7EXAMPLE' not in saved
        assert 'abcdefghijklmnopqrstuvwx' not in saved
        assert 'Use WAL mode.' in saved
    finally:
        server.shutdown()
        server.server_close()


def test_offline_graceful_fallback():
    # Bind and immediately close a port so connection is reliably refused
    server, _, base_url = _start_mock_server()
    server.shutdown()
    server.server_close()

    backend = ClaudeMemBackend(_make_config(base_url, timeout=0.5))

    async def _run():
        await backend.start()
        assert backend.get_tool_schemas() == []
        msgs = [{'role': 'system', 'content': 'Sys'}, {'role': 'user', 'content': 'Hi'}]
        assert await backend.inject(msgs) == msgs
        assert await backend.search('anything') == []
        await backend.on_messages(msgs)
        await backend.on_pre_compress(msgs)
        err = json.loads(await backend.handle_tool_call('claude_mem_search', {'query': 'hi'}))
        assert 'error' in err
        await backend.close()
        await backend.close()

    asyncio.run(_run())


def test_sanitize_helper_private_key():
    raw = (
        'Keep this.\n'
        '-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----'
    )
    cleaned = _sanitize_for_save(raw)
    assert 'MIIEowIBAAKCAQEAtest' not in cleaned
    assert 'Keep this.' in cleaned


def test_nested_private_tags_and_title_metadata_redaction():
    nested = 'ok <private>outer <private>inner</private> OUTER_LEAK</private> done'
    cleaned = _sanitize_for_save(nested)
    assert cleaned == 'ok [REDACTED] done'
    assert 'OUTER_LEAK' not in cleaned
    assert '</private>' not in cleaned

    server, state, base_url = _start_mock_server()
    try:
        backend = ClaudeMemBackend(_make_config(base_url))

        async def _run():
            await backend.start()
            try:
                res = json.loads(await backend.handle_tool_call(
                    'claude_mem_save',
                    {
                        'text': nested,
                        'title': 'Auth <private>secret title</private> sk-1234567890abcdef1234',
                        'metadata': {
                            'note': 'prefix <private>nested <private>x</private> LEAK</private>',
                            'tokens': ['ghp_1234567890abcdef12345678', 42],
                        },
                    },
                ))
                assert res['saved'] is True

                dropped_title = json.loads(await backend.handle_tool_call(
                    'claude_mem_save',
                    {
                        'text': 'Safe body',
                        'title': '<private>entirely secret</private>',
                    },
                ))
                assert dropped_title['saved'] is True
            finally:
                await backend.close()

        asyncio.run(_run())
        assert len(state.saved_payloads) == 2

        first = state.saved_payloads[0]
        assert first['text'] == 'ok [REDACTED] done'
        assert 'secret title' not in first['title']
        assert 'sk-1234567890abcdef1234' not in first['title']
        assert first['title'] == 'Auth [REDACTED] [REDACTED]'
        assert 'LEAK' not in first['metadata']['note']
        assert '</private>' not in first['metadata']['note']
        assert first['metadata']['note'] == 'prefix [REDACTED]'
        assert 'ghp_1234567890abcdef12345678' not in first['metadata']['tokens'][0]
        assert first['metadata']['tokens'] == ['[REDACTED]', 42]

        second = state.saved_payloads[1]
        assert 'title' not in second
    finally:
        server.shutdown()
        server.server_close()
