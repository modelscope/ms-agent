"""Optional per-turn hints. Never read files, authorize or invoke a tool."""
from __future__ import annotations

import re

from .types import DecisionError, DecisionRequest

# One unambiguous relative path supplied by the user. A URL, absolute path,
# expression, multiple collections or a sensitive path should get no hint.
_PATH = re.compile(
    r'(?<![a-zA-Z0-9_./~:-])[a-zA-Z0-9_][a-zA-Z0-9./_-]{0,190}'
    r'(?:\.jsonl|\.ndjson|/)(?![a-zA-Z0-9_/-])')
_PRIVATE = re.compile(
    r'(?i)(?:bearer|password|secret|credential|api[_ -]?key|authorization|'
    r'access[_ -]?token|private[_ -]?key|token\s*[:=]|\.ssh|\.aws|'
    r'\bsk-[a-z0-9_-]{8,}|\.env\b|://|[\\~]|\.\./|(?:^|\s)/|'
    r'私钥|密钥|密码|令牌)')
_BATCH = (
    'Is the user asking to apply meaning-based filtering, grouping, '
    'classification or analysis of changing requirements to multiple records '
    'or a conversation in the named local collection? Exclude reading one '
    'line, exact matching, counting, simple arithmetic, and any request not '
    'to access it.')
_LOCATE = (
    'Does the user want to locate implementation code by behavior, with '
    'unknown exact symbols, inside the given codebase? Exclude directory '
    'listings, exact symbol searches and tasks that prohibit reading files.')


def hint_candidate(query, tools):
    if not isinstance(query, str) or not 1 <= len(query) <= 4000 or _PRIVATE.search(query):
        return None
    paths = set(_PATH.findall(query))
    if len(paths) != 1:
        return None
    source = paths.pop()
    if any(x.startswith('.') for x in source.split('/')) or '//' in source:
        return None
    batch = source.endswith(('.jsonl', '.ndjson'))
    name = 'select_materials' if batch else 'semantic_find'
    if name not in tools:
        return None
    return name, source


async def suggest_tool(query, tools, client, record):
    candidate = hint_candidate(query, tools)
    if candidate is None:
        return None
    name, source = candidate
    batch = name == 'select_materials'
    payload = DecisionRequest(
        {'request': query, 'source': source},
        {'use': {'type': 'noul', 'instructions': _BATCH if batch else _LOCATE}})
    try:
        result = await client.decide(payload, timeout=1)
    except DecisionError:
        return None
    record({
        'phase': 'tool_hint', 'model': result.model,
        'usage': result.usage, 'elapsed_ms': result.elapsed_ms,
    })
    if result.answers['use']['noul'] < .9:
        return None
    if batch:
        return (
            'A collection path is explicitly given. If it fits the request '
            f'you can call semantic---select_materials(source="{source}", '
            'instruction=<user criterion>) directly. If recovering a transcript, '
            'use format="history". No need to glob or load '
            'it in full first. Verify uncertain records.')
    return (
        f'For this behavior, you can call semantic---semantic_find(path="{source}", '
        'query=<user description>) directly. Check the returned evidence '
        'before concluding.')
