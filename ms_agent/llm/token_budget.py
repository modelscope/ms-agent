# Copyright (c) ModelScope Contributors. All rights reserved.
"""Shared local budget estimates for legacy and session-based compaction.

These are heuristics, not billing counts. A valid API usage anchor covers the
preceding request; otherwise count readable text and media, never base64 bytes.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from ms_agent.llm import multimodal
from ms_agent.llm.message_text import flatten_message_text


def field(message: Any, name: str, default=None):
    if isinstance(message, Mapping):
        return message.get(name, default)
    return getattr(message, name, default)


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    non_ascii = sum(ord(c) > 127 for c in text)
    return (len(text) - non_ascii + 3) // 4 + non_ascii


# Tables and JSON often contain many short fields. Four characters per
# token alone undercounts these tool results before the next model call.
_TOOL_PIECES = re.compile(r'[A-Za-z]+|[0-9]{1,3}|[^\sA-Za-z0-9]+')


def _estimate_tool_tokens(text: str) -> int:
    return max(
        estimate_text_tokens(text),
        sum(1 for _ in _TOOL_PIECES.finditer(text)))


def estimate_message_tokens(message: Any, *, single_digits=False) -> int:
    estimate = (
        _estimate_tool_tokens
        if field(message, 'role') == 'tool' else estimate_text_tokens)
    content = field(message, 'content', '')
    refs = multimodal.image_refs(field(message, 'attachments', []))
    if refs:
        # The transport rebuilds image blocks from references. An old inline
        # representation alongside them must not charge the same pixels twice.
        total = estimate(flatten_message_text(content))
        total += len(refs) * multimodal.IMAGE_TOKEN_ESTIMATE
    else:
        total = multimodal.estimate_content_tokens(content, estimate)
    if single_digits and isinstance(content, str):
        # Qwen splits decimal digits individually. In pasted CSV columns
        # separators between numbers also need at least one token each.
        digits = sum(content.count(d) for d in '0123456789')
        if digits > total // 2:
            separators = sum(1 for _ in re.finditer(
                r'(?<=[0-9])[^0-9]+(?=[0-9])', content))
            total = max(total, digits + separators)
    calls = field(message, 'tool_calls')
    if calls:
        total += estimate_text_tokens(json.dumps(calls, ensure_ascii=False))
    # Hooks expand into separate user messages just before the model call.
    # Expansion clears the attachments, so this also works after expansion.
    hooks = field(message, 'hook_attachments')
    if hooks:
        from ms_agent.hooks.context import hook_attachment_text
        total += sum(4 + estimate_text_tokens(hook_attachment_text(att))
                     for att in hooks)
    total += estimate_text_tokens(
        field(message, 'reasoning_content', '') or '')
    return 4 + total


def request_key(identity, tools):
    return hashlib.sha256(json.dumps(
        [identity, tools or []], sort_keys=True, default=str).encode()).hexdigest()


def prefix_digest(messages, key):
    """Bind the receipt to the actual prefix, including edits and tool schemas."""
    fields = ('role', 'content', 'tool_calls', 'tool_call_id', 'name',
              'reasoning_content', 'reasoning_signature', 'attachments',
              'hook_attachments', '_responses_output_items')
    digest = hashlib.sha256(key.encode())
    for message in messages:
        row = [field(message, k) or None for k in fields]
        digest.update(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                 default=str).encode())
    return digest.hexdigest()


def estimate_total_tokens(messages: list, tool_tokens: int = 0, *,
                          request_key=None, injected_tokens=0,
                          single_digits=False) -> int:
    """Use the final complete receipt only while its measured prefix matches."""

    def estimate(rows):
        return sum(estimate_message_tokens(m, single_digits=single_digits)
                   for m in rows)

    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if field(msg, 'role') != 'assistant':
            continue
        if field(msg, '_usage_invalidated'):
            break
        records = field(msg, 'usage_records') or []
        record = records[-1] if records else {}
        if request_key:
            if (not isinstance(record, Mapping)
                    or not record.get('usage_available')
                    or record.get('usage_status') != 'complete'
                    or not record.get('context_digest')
                    or record['context_digest'] != prefix_digest(
                        messages[:i + 1], request_key)):
                break
        usage = record.get('usage') or msg
        prompt = field(usage, 'prompt_tokens', 0)
        completion = field(usage, 'completion_tokens', 0)
        if (type(prompt) is not int or type(completion) is not int
                or prompt <= 0 or completion < 0):
            break
        anchored = prompt + completion + estimate(messages[i + 1:])
        if request_key:
            return anchored + injected_tokens
        # Standalone legacy callers have no deployment or tool identity.
        return max(anchored, tool_tokens + estimate(messages)) + injected_tokens
    return tool_tokens + injected_tokens + estimate(messages)


def estimate_request(messages, config):
    return estimate_total_tokens(
        messages, config.get('tool_tokens', 0),
        request_key=config.get('request_key'),
        single_digits=config.get('single_digits', False),
        injected_tokens=config.get('injected_tokens', 0))


def summary_attempt_key(messages: list, budget: Any) -> str:
    """Identify an unchanged window without retaining its large payloads."""
    keys = ('role', 'content', 'attachments', 'tool_calls',
            'reasoning_content')
    payload = [{k: field(m, k) for k in keys} for m in messages]
    return hashlib.sha256(
        json.dumps([budget, payload], sort_keys=True,
                   ensure_ascii=False).encode()).hexdigest()


def summary_text(message: Any) -> str:
    """Readable summary input with an explicit reminder that pixels are absent."""
    content = field(message, 'content', '')
    text = flatten_message_text(content)
    if (multimodal.has_image_blocks(content)
            or multimodal.image_refs(field(message, 'attachments', []))):
        text += '\n[Image attachments omitted from this text summary; do not infer their contents.]'
    return text
