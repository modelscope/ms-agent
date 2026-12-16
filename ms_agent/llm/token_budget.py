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


def estimate_message_tokens(message: Any) -> int:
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


def estimate_total_tokens(messages: list, tool_tokens: int = 0) -> int:
    heuristic = tool_tokens + sum(estimate_message_tokens(m) for m in messages)
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if field(msg, 'role') != 'assistant' or field(msg,
                                                      '_usage_invalidated'):
            continue
        # Continuation totals are billing evidence; only the latest request
        # describes the current context. Tool schemas are already in its usage.
        records = field(msg, 'usage_records') or []
        usage = records[-1]['usage'] if records else msg
        prompt = int(field(usage, 'prompt_tokens', 0) or 0)
        completion = int(field(usage, 'completion_tokens', 0) or 0)
        if prompt or completion:
            anchored = prompt + completion + sum(
                estimate_message_tokens(m) for m in messages[i + 1:])
            # Prompt/media replacement before the anchor can increase the
            # request without appending a message. Preserve upstream's guard.
            return max(anchored, heuristic)
    return heuristic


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
