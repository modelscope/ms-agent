"""ClaudeMemBackend — adapter for the Claude-Mem local worker HTTP API.

Provides persistent, project-isolated memory via Claude-Mem's 3-step
progressive disclosure workflow (``search`` -> ``timeline`` ->
``get_observations``) and opt-in durable saving against a local Claude-Mem
worker (``http://127.0.0.1:37777``).

Homepage / Documentation: https://github.com/thedotmack/claude-mem

Configuration::

    memory:
      unified_memory:
        storage:
          backend: 'claude-mem'
        claude-mem:
          worker_url: 'http://127.0.0.1:37777'
          project: 'my-project'
          token: ''                 # or CLAUDE_MEM_TOKEN env var
          auto_inject: true
          auto_save: false          # opt-in only
          max_recall_results: 8
          timeout: 5.0
"""
from __future__ import annotations

import httpx
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from ..config import MemoryConfig
from ..protocols import BaseMemoryBackend, MemoryEntry
from ..registry import backend_registry

logger = logging.getLogger(__name__)

_DEFAULT_WORKER_URL = 'http://127.0.0.1:37777'
_DEFAULT_TIMEOUT = 5.0
_DEFAULT_MAX_RECALL = 8
_DEFAULT_DEPTH_BEFORE = 2
_DEFAULT_DEPTH_AFTER = 2

_PRIVATE_BLOCK_RE = re.compile(
    r'<private\b[^>]*>(?:(?!</?private\b).)*?</private>',
    re.IGNORECASE | re.DOTALL,
)

_FRAMEWORK_TAG_RE = re.compile(
    r'<(?:long-term-memory|memory-context|system-reminder)\b[^>]*>'
    r'[\s\S]*?'
    r'</(?:long-term-memory|memory-context|system-reminder)>\s*',
    re.IGNORECASE,
)

_STRAY_MEMORY_TAG_RE = re.compile(
    r'</?memory-context[^>]*>',
    re.IGNORECASE,
)

_HASH_ID_RE = re.compile(r'#(\d+)\b')

_SECRET_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'
               r'[\s\S]*?'
               r'-----END [A-Z0-9 ]*PRIVATE KEY-----'),
    re.compile(r'\bsk-(?:proj-|ant-[A-Za-z0-9_-]+-)?[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9_]{16,}\b'),
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{20,}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bxox[bpas]-[0-9A-Za-z-]{10,}\b'),
    re.compile(r'\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b', re.IGNORECASE),
)


def _validate_worker_url(raw: str) -> str:
    """Validate and normalize the Claude-Mem worker base URL."""
    url = (raw or '').strip().rstrip('/')
    if not url:
        raise ValueError('claude-mem worker_url must not be empty')
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError(f'Invalid claude-mem worker_url: {raw!r}. '
                         'Expected http(s)://host[:port].')
    _ = parts.port
    return url


def _redact_text(text: str) -> str:
    """Redact framework tags, nested <private> blocks, and secrets."""
    cleaned = _FRAMEWORK_TAG_RE.sub('', text or '')
    while True:
        updated = _PRIVATE_BLOCK_RE.sub('[REDACTED]', cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub('[REDACTED]', cleaned)
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()


def _sanitize_for_save(text: str) -> str:
    """Redact <private> blocks and secrets; return '' if nothing safe left."""
    cleaned = _redact_text(text)
    if not cleaned or cleaned == '[REDACTED]':
        return ''
    return cleaned


def _sanitize_metadata_value(value: Any) -> Any:
    """Recursively redact strings inside metadata dicts and lists."""
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, dict):
        return {
            (_redact_text(k) if isinstance(k, str) else k):
            _sanitize_metadata_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_metadata_value(item) for item in value]
    return value


def _parse_semantic_ids(context_text: str) -> List[int]:
    """Parse unique integer observation IDs from ``#<id>`` tokens."""
    seen = set()
    ids: List[int] = []
    for match in _HASH_ID_RE.findall(context_text or ''):
        obs_id = int(match)
        if obs_id > 0 and obs_id not in seen:
            seen.add(obs_id)
            ids.append(obs_id)
    return ids


def _filter_by_project(rows: List[Dict[str, Any]],
                       project: str) -> List[Dict[str, Any]]:
    """Defensively drop any row explicitly belonging to another project."""
    kept: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_project = row.get('project')
        if row_project is not None and str(row_project).strip() not in (
                '', project):
            continue
        kept.append(row)
    return kept


def _extract_observation_text(obs: Dict[str, Any]) -> str:
    """Format a compact one-line summary from an observation dict."""
    obs_id = obs.get('id')
    title = str(obs.get('title') or '').strip()
    text = str(
        obs.get('narrative') or obs.get('text') or obs.get('subtitle')
        or obs.get('content') or '').strip()
    prefix = f'[#{obs_id}] ' if obs_id is not None else ''
    if title and text and title not in text:
        body = f'{title}: {text}'
    else:
        body = title or text
    return _STRAY_MEMORY_TAG_RE.sub('', f'{prefix}{body}').strip()


# -- Tool schemas ----------------------------------------------------------

_SEARCH_SCHEMA = {
    'tool_name':
    'claude_mem_search',
    'description':
    ('Step 1 of Claude-Mem progressive disclosure: search memory index by '
     'keyword (with automatic semantic fallback for queries >= 3 chars).'),
    'parameters': {
        'type': 'object',
        'properties': {
            'query': {
                'type': 'string',
                'description': 'Search query string.',
            },
            'limit': {
                'type': 'integer',
                'description': 'Maximum results to return (1-20).',
            },
            'type': {
                'type': 'string',
                'description': 'Optional observation type filter.',
            },
        },
        'required': ['query'],
    },
}

_TIMELINE_SCHEMA = {
    'tool_name':
    'claude_mem_timeline',
    'description':
    ('Step 2 of Claude-Mem progressive disclosure: retrieve chronological '
     'context around an anchor observation ID OR a query (mutually '
     'exclusive).'),
    'parameters': {
        'type': 'object',
        'properties': {
            'anchor': {
                'type':
                'integer',
                'description':
                'Anchor observation ID (mutually exclusive with query).',
            },
            'query': {
                'type': 'string',
                'description': 'Topic query (mutually exclusive with anchor).',
            },
            'depth_before': {
                'type': 'integer',
                'description': 'Observations before anchor (default 2).',
            },
            'depth_after': {
                'type': 'integer',
                'description': 'Observations after anchor (default 2).',
            },
        },
    },
}

_GET_OBSERVATIONS_SCHEMA = {
    'tool_name':
    'claude_mem_get_observations',
    'description':
    ('Step 3 of Claude-Mem progressive disclosure: fetch full observation '
     'details for specific numeric IDs returned by search or timeline.'),
    'parameters': {
        'type': 'object',
        'properties': {
            'ids': {
                'type': 'array',
                'items': {
                    'type': 'integer'
                },
                'description': 'List of observation IDs to fetch.',
            },
        },
        'required': ['ids'],
    },
}

_SAVE_SCHEMA = {
    'tool_name':
    'claude_mem_save',
    'description':
    ('Opt-in save of a durable fact, decision, or pattern to Claude-Mem '
     'after redacting <private> blocks and secrets.'),
    'parameters': {
        'type': 'object',
        'properties': {
            'text': {
                'type': 'string',
                'description': 'Memory content to save.',
            },
            'title': {
                'type': 'string',
                'description': 'Optional concise title.',
            },
            'metadata': {
                'type': 'object',
                'description': 'Optional structured metadata.',
            },
        },
        'required': ['text'],
    },
}


class ClaudeMemBackend(BaseMemoryBackend):
    """MemoryBackend adapter for the Claude-Mem local worker HTTP API.

    Maps ``MemoryBackend`` methods to Claude-Mem's verified worker routes:

    - ``start()``       -> ``GET /api/health``
    - ``inject()``      -> 3-step progressive disclosure into user message
    - ``search()``      -> 3-step progressive disclosure -> ``MemoryEntry``
    - ``on_messages()`` -> opt-in ``POST /api/memory/save`` (off by default)
    - tools             -> ``claude_mem_search``, ``claude_mem_timeline``,
                           ``claude_mem_get_observations``, ``claude_mem_save``
    """

    def __init__(self, config: MemoryConfig) -> None:
        self._config = config
        opts = (
            config.backend_options.get('claude-mem')
            or config.backend_options.get('claude_mem') or {})
        if not isinstance(opts, dict):
            opts = {}

        raw_url = opts.get('worker_url') or os.environ.get(
            'CLAUDE_MEM_WORKER_URL', _DEFAULT_WORKER_URL)
        self._worker_url = _validate_worker_url(str(raw_url))

        if 'project' in opts:
            explicit_project = str(opts.get('project') or '').strip()
            if not explicit_project:
                raise ValueError(
                    'claude-mem project must be a non-empty string')
            self._project = explicit_project
        else:
            env_project = os.environ.get('CLAUDE_MEM_PROJECT', '').strip()
            if env_project:
                self._project = env_project
            else:
                base_name = Path(str(config.base_dir
                                     or '.')).resolve().name.strip()
                self._project = base_name if base_name and base_name != '/' else ''

        self._token = str(
            opts.get('token') or os.environ.get('CLAUDE_MEM_TOKEN', '')
            or '').strip()
        self._timeout = max(
            0.5,
            float(opts.get('timeout', _DEFAULT_TIMEOUT) or _DEFAULT_TIMEOUT))
        self._max_recall = max(
            1,
            int(
                opts.get('max_recall_results', config.recall_top_k
                         or _DEFAULT_MAX_RECALL) or _DEFAULT_MAX_RECALL))
        self._auto_inject = bool(opts.get('auto_inject', True))
        self._auto_save = bool(opts.get('auto_save', False))
        self._include_timeline = bool(opts.get('include_timeline', True))
        self._depth_before = max(
            0, int(opts.get('depth_before', _DEFAULT_DEPTH_BEFORE)))
        self._depth_after = max(
            0, int(opts.get('depth_after', _DEFAULT_DEPTH_AFTER)))

        self._client: Optional[httpx.AsyncClient] = None
        self._active = False

    # -- Lifecycle ---------------------------------------------------------

    async def start(self, **kwargs: Any) -> None:
        if not self._project:
            kw_project = str(kwargs.get('project') or '').strip()
            if kw_project:
                self._project = kw_project
            else:
                base_dir = kwargs.get('base_dir', self._config.base_dir)
                base_name = Path(str(base_dir or '.')).resolve().name.strip()
                self._project = base_name if base_name and base_name != '/' else ''

        if not self._project:
            logger.warning(
                '[claude_mem_backend] No project configured; staying offline.')
            self._active = False
            return

        headers: Dict[str, str] = {'Accept': 'application/json'}
        if self._token:
            headers['X-Claude-Mem-Token'] = self._token
            headers['Authorization'] = f'Bearer {self._token}'

        self._client = httpx.AsyncClient(
            base_url=self._worker_url,
            headers=headers,
            timeout=self._timeout,
            trust_env=False,
        )

        try:
            resp = await self._client.get('/api/health')
            if resp.status_code == 200:
                self._active = True
                logger.info(
                    '[claude_mem_backend] Connected to %s (project=%s)',
                    self._worker_url, self._project)
            else:
                self._active = False
                logger.warning(
                    '[claude_mem_backend] Health check returned HTTP %s',
                    resp.status_code)
        except Exception as exc:
            self._active = False
            logger.warning('[claude_mem_backend] Worker unreachable at %s: %s',
                           self._worker_url, exc)

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception as exc:
                logger.debug('[claude_mem_backend] Client close failed: %s',
                             exc)
            finally:
                self._client = None
        self._active = False

    # -- Agent loop --------------------------------------------------------

    async def inject(
        self,
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        if not self._active or not self._auto_inject or not self._project:
            return list(messages)

        query = self._extract_query(messages)
        if not query:
            return list(messages)

        entries = await self.search(query, limit=self._max_recall)
        if not entries:
            return list(messages)

        lines = [
            f'- {entry.content[:300]}' for entry in entries[:self._max_recall]
            if entry.content
        ]
        if not lines:
            return list(messages)

        block = ('\n\n<memory-context>\n'
                 f'[Claude-Mem recall for project={self._project}]\n'
                 + '\n'.join(lines) + '\n</memory-context>')

        copied = list(messages)
        for idx in range(len(copied) - 1, -1, -1):
            if copied[idx].get('role') == 'user':
                user_msg = {**copied[idx]}
                existing = str(user_msg.get('content') or '')
                if '<memory-context>' not in existing:
                    user_msg['content'] = existing + block
                    copied[idx] = user_msg
                break
        return copied

    async def on_messages(
        self,
        messages: List[Dict[str, Any]],
        **kwargs: Any,
    ) -> None:
        if (not self._active or not self._auto_save or not self._client
                or not self._project):
            return

        user_text = ''
        assistant_text = ''
        for msg in messages:
            role = msg.get('role')
            content = msg.get('content')
            if not isinstance(content, str):
                continue
            if role == 'user':
                user_text = content
            elif role == 'assistant':
                assistant_text = content

        raw = '\n'.join(
            part for part in (
                f'User: {user_text[:2000]}' if user_text else '',
                f'Assistant: {assistant_text[:2000]}'
                if assistant_text else '',
            ) if part)
        cleaned = _sanitize_for_save(raw)
        if not cleaned:
            return

        await self._post_save(
            text=cleaned,
            title=None,
            metadata={'source': 'ms-agent-turn'},
        )

    # -- Tools -------------------------------------------------------------

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        if not self._active:
            return []
        return [
            _SEARCH_SCHEMA,
            _TIMELINE_SCHEMA,
            _GET_OBSERVATIONS_SCHEMA,
            _SAVE_SCHEMA,
        ]

    async def handle_tool_call(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> str:
        if tool_name not in (
                'claude_mem_search',
                'claude_mem_timeline',
                'claude_mem_get_observations',
                'claude_mem_save',
        ):
            return json.dumps({'error': f'unknown tool: {tool_name}'})

        if not self._project:
            return json.dumps(
                {'error': 'claude-mem project must be non-empty'})
        if not self._active or not self._client:
            return json.dumps({'error': 'claude-mem worker unavailable'})

        if tool_name == 'claude_mem_search':
            return await self._tool_search(arguments)
        if tool_name == 'claude_mem_timeline':
            return await self._tool_timeline(arguments)
        if tool_name == 'claude_mem_get_observations':
            return await self._tool_get_observations(arguments)
        return await self._tool_save(arguments)

    # -- Search (3-step progressive disclosure) ----------------------------

    async def search(
        self,
        query: str,
        limit: int = 10,
    ) -> List[MemoryEntry]:
        if not self._active or not self._client or not self._project:
            return []
        cleaned_query = (query or '').strip()
        if not cleaned_query:
            return []

        capped_limit = max(1, min(50, int(limit or 10)))
        ids, index_rows = await self._step1_search(cleaned_query, capped_limit)
        if not ids:
            return []

        if self._include_timeline:
            await self._step2_timeline(anchor=ids[0])

        observations = await self._step3_get_observations(
            ids[:capped_limit], capped_limit)
        if observations:
            entries: List[MemoryEntry] = []
            for obs in observations[:capped_limit]:
                summary = _extract_observation_text(obs)
                if not summary:
                    continue
                entries.append(
                    MemoryEntry(
                        id=str(obs.get('id', '')),
                        content=summary,
                        category=str(obs.get('type') or 'knowledge'),
                        source='claude-mem',
                        metadata={
                            k: v
                            for k, v in obs.items()
                            if k not in ('text', 'narrative')
                        },
                    ))
            return entries

        return [
            MemoryEntry(
                id=str(row.get('id', '')),
                content=_extract_observation_text(row),
                category=str(row.get('type') or 'knowledge'),
                source='claude-mem',
                metadata=row,
            ) for row in index_rows[:capped_limit]
            if _extract_observation_text(row)
        ]

    def invalidate(self) -> None:
        pass

    # -- Internal HTTP helpers ---------------------------------------------

    @staticmethod
    def _extract_query(messages: List[Dict[str, Any]]) -> str:
        for msg in reversed(messages):
            if msg.get('role') == 'user':
                content = msg.get('content', '')
                return str(content).strip()[:300] if content else ''
        return ''

    async def _step1_search(
        self,
        query: str,
        limit: int,
        obs_type: Optional[str] = None,
    ) -> Tuple[List[int], List[Dict[str, Any]]]:
        """Step 1a GET /api/search?format=json with Step 1b semantic fallback."""
        if not self._client or not self._project:
            return [], []

        params: Dict[str, Any] = {
            'query': query,
            'project': self._project,
            'limit': limit,
            'format': 'json',
        }
        if obs_type:
            params['type'] = obs_type

        rows: List[Dict[str, Any]] = []
        ids: List[int] = []
        try:
            resp = await self._client.get('/api/search', params=params)
            if resp.status_code == 200:
                payload = resp.json()
                raw_obs = (
                    payload.get('observations', []) if isinstance(
                        payload, dict) else [])
                rows = _filter_by_project(raw_obs, self._project)
                for row in rows:
                    try:
                        obs_id = int(row.get('id'))
                    except (TypeError, ValueError):
                        continue
                    if obs_id > 0 and obs_id not in ids:
                        ids.append(obs_id)
        except Exception as exc:
            logger.debug('[claude_mem_backend] /api/search failed: %s', exc)

        if not ids and len(query.strip()) >= 3:
            try:
                sem_resp = await self._client.post(
                    '/api/context/semantic',
                    json={
                        'q': query.strip(),
                        'project': self._project,
                        'limit': limit,
                        'format': 'index',
                    },
                )
                if sem_resp.status_code == 200:
                    sem_data = sem_resp.json()
                    context_text = (
                        sem_data.get('context', '') if isinstance(
                            sem_data, dict) else '')
                    ids = _parse_semantic_ids(str(context_text))[:limit]
            except Exception as exc:
                logger.debug(
                    '[claude_mem_backend] /api/context/semantic failed: %s',
                    exc)

        return ids[:limit], rows[:limit]

    async def _step2_timeline(
        self,
        *,
        anchor: Optional[int] = None,
        query: Optional[str] = None,
        depth_before: Optional[int] = None,
        depth_after: Optional[int] = None,
    ) -> str:
        """Step 2 GET /api/timeline with strict anchor/query exclusivity."""
        if not self._client or not self._project:
            return ''
        if anchor is not None and query:
            raise ValueError('anchor and query are mutually exclusive')
        if anchor is None and not query:
            raise ValueError('provide either anchor or query')

        params: Dict[str, Any] = {
            'project':
            self._project,
            'depth_before':
            (self._depth_before if depth_before is None else max(
                0, depth_before)),
            'depth_after': (self._depth_after if depth_after is None else max(
                0, depth_after)),
        }
        if anchor is not None:
            params['anchor'] = int(anchor)
        else:
            params['query'] = str(query).strip()

        try:
            resp = await self._client.get('/api/timeline', params=params)
            if resp.status_code != 200:
                return ''
            data = resp.json()
            if isinstance(data, dict):
                content = data.get('content')
                if isinstance(content, list) and content:
                    first = content[0]
                    if isinstance(first, dict):
                        return str(first.get('text') or '')
                if 'text' in data:
                    return str(data.get('text') or '')
        except Exception as exc:
            logger.debug('[claude_mem_backend] /api/timeline failed: %s', exc)
        return ''

    async def _step3_get_observations(
        self,
        ids: List[int],
        limit: int,
    ) -> List[Dict[str, Any]]:
        """Step 3 POST /api/observations/batch with countAccess=False."""
        if not self._client or not self._project or not ids:
            return []

        clean_ids: List[int] = []
        for raw_id in ids:
            try:
                obs_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if obs_id > 0 and obs_id not in clean_ids:
                clean_ids.append(obs_id)
        if not clean_ids:
            return []

        try:
            resp = await self._client.post(
                '/api/observations/batch',
                json={
                    'ids': clean_ids,
                    'project': self._project,
                    'countAccess': False,
                    'limit': limit,
                },
            )
            if resp.status_code != 200:
                return []
            payload = resp.json()
            if isinstance(payload, list):
                rows = payload
            elif isinstance(payload, dict):
                rows = payload.get('observations', []) or []
            else:
                rows = []
            return _filter_by_project(rows, self._project)
        except Exception as exc:
            logger.debug(
                '[claude_mem_backend] /api/observations/batch failed: %s', exc)
            return []

    async def _post_save(
        self,
        *,
        text: str,
        title: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """POST /api/memory/save after redaction."""
        if not self._client or not self._project:
            return {'saved': False, 'error': 'claude-mem not active'}
        body: Dict[str, Any] = {
            'text': text,
            'project': self._project,
        }
        if title:
            safe_title = _sanitize_for_save(title)
            if safe_title:
                body['title'] = safe_title
        if metadata:
            safe_metadata = _sanitize_metadata_value(metadata)
            if safe_metadata:
                body['metadata'] = safe_metadata
        try:
            resp = await self._client.post('/api/memory/save', json=body)
            if resp.status_code in (200, 201):
                data = resp.json() if resp.content else {}
                return {
                    'saved': True,
                    'project': self._project,
                    'response': data,
                }
            return {
                'saved': False,
                'error': f'HTTP {resp.status_code}',
            }
        except Exception as exc:
            return {'saved': False, 'error': str(exc)}

    # -- Tool handlers -----------------------------------------------------

    async def _tool_search(self, args: Dict[str, Any]) -> str:
        query = str(args.get('query') or '').strip()
        if not query:
            return json.dumps({'error': 'query is required'})
        limit = max(1, min(20, int(args.get('limit', 10) or 10)))
        obs_type = str(args.get('type') or '').strip() or None
        ids, rows = await self._step1_search(query, limit, obs_type=obs_type)
        return json.dumps({
            'project': self._project,
            'ids': ids,
            'results': rows,
            'count': len(ids),
        })

    async def _tool_timeline(self, args: Dict[str, Any]) -> str:
        anchor_raw = args.get('anchor')
        query = str(args.get('query') or '').strip() or None
        if anchor_raw is not None and query is not None:
            return json.dumps(
                {'error': 'anchor and query are mutually exclusive'})
        if anchor_raw is None and query is None:
            return json.dumps({'error': 'provide either anchor or query'})

        anchor: Optional[int] = None
        if anchor_raw is not None:
            try:
                anchor = int(anchor_raw)
            except (TypeError, ValueError):
                return json.dumps({'error': 'anchor must be an integer'})

        depth_before = args.get('depth_before')
        depth_after = args.get('depth_after')
        text = await self._step2_timeline(
            anchor=anchor,
            query=query,
            depth_before=(int(depth_before)
                          if depth_before is not None else None),
            depth_after=(int(depth_after)
                         if depth_after is not None else None),
        )
        return json.dumps({'project': self._project, 'timeline': text})

    async def _tool_get_observations(self, args: Dict[str, Any]) -> str:
        raw_ids = args.get('ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            return json.dumps({'error': 'ids must be a non-empty list'})
        observations = await self._step3_get_observations(
            raw_ids, len(raw_ids))
        return json.dumps({
            'project': self._project,
            'observations': observations,
            'count': len(observations),
        })

    async def _tool_save(self, args: Dict[str, Any]) -> str:
        raw_text = str(args.get('text') or '')
        cleaned = _sanitize_for_save(raw_text)
        if not cleaned:
            return json.dumps({
                'saved': False,
                'error': 'text is empty after redaction',
            })
        title = str(args.get('title') or '').strip() or None
        metadata = args.get('metadata')
        if not isinstance(metadata, dict):
            metadata = {}
        metadata = {**metadata, 'source': 'ms-agent-tool'}
        result = await self._post_save(
            text=cleaned, title=title, metadata=metadata)
        return json.dumps(result)


# -- Self-register ---------------------------------------------------------

backend_registry.register('claude-mem', ClaudeMemBackend)
