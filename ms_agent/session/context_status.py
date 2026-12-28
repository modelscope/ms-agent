# Copyright (c) ModelScope Contributors. All rights reserved.
"""Read-only context accounting shared by SDK interfaces."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from ms_agent.llm.token_budget import estimate_request
from .strategies.summary_compactor import SUMMARY_OVERHEAD
from .strategies.tool_pruner import (_estimate_message_tokens,
                                     _estimate_tokens, protected_indices)


def reported_usage(rows):
    """Only the last completed request measures this window.

    Earlier calls in a continuation are already part of the final input.
    Normalized input includes cache tokens, and output includes reasoning.
    """
    if not rows or rows[-1].get('role') != 'assistant':
        return None
    last = rows[-1]
    if (last.get('_usage_invalidated') or last.get('content_placeholder')
            or last.get('interrupted') or last.get('errored')):
        return None
    records = last.get('usage_records')
    if not isinstance(records, list) or not records:
        return None
    record = records[-1]
    if (not isinstance(record, dict) or not record.get('usage_available')
            or record.get('usage_status') != 'complete'):
        return None
    usage = record.get('usage')
    if not isinstance(usage, dict):
        return None
    prompt, output = usage.get('prompt_tokens'), usage.get('completion_tokens')
    if type(prompt) is not int or prompt <= 0 or type(
            output) is not int or output < 0:
        return None
    return {'input': prompt, 'output': output}


def manual_compaction_policy(rows, snapshot):
    """Return the WebUI admission threshold and any reason to disable it."""
    if not snapshot or not rows:
        return None, 'unavailable'
    window = snapshot['context_limit']
    limit = snapshot.get('input_limit')
    limit = window if limit is None else limit
    threshold = min((window + 4) // 5, limit)
    if snapshot.get('auto_compaction', True):
        threshold = min(threshold,
                        snapshot.get('compression_threshold') or window)
    protected = protected_indices(rows)
    fixed = snapshot['buckets']['tools'] + snapshot['buckets']['system']
    protected_tokens = snapshot.get('protected_tokens')
    if protected_tokens is None:
        protected_tokens = sum(
            _estimate_message_tokens(rows[i]) for i in protected
            if rows[i].get('role') != 'system')
    fixed += protected_tokens
    if fixed + SUMMARY_OVERHEAD >= limit:
        return threshold, 'protected'
    usage = snapshot.get('reported_usage')
    used = usage['input'] + usage['output'] if usage else snapshot[
        'input_tokens']
    if used < threshold:
        return threshold, 'below_threshold'
    # A previous summary by itself, an error seal, or a few words cannot
    # justify replacing the window with a new summary and its wrapper.
    old = (m for i, m in enumerate(rows)
           if i not in protected and not m.get('context_summary')
           and not m.get('content_placeholder'))
    if sum(map(_estimate_message_tokens, old)) < 128:
        return threshold, 'no_history'
    return threshold, None


def _estimated_breakdown(rows, buckets, system_sections, weight):
    """Apportion the reported input by local weights, never change the budget.

    A continued answer spans multiple requests. The merged message no longer
    identifies the last request's input, so only the total is reliable.
    """
    usage = reported_usage(rows)
    if not usage or len(rows[-1]['usage_records']) != 1:
        return None
    weights = buckets.copy()
    weights['messages'] -= weight(rows[-1])
    # Some adapters trim the prompt before returning the response.
    head = rows[0].get('content')
    if (system_sections and rows[0].get('role') == 'system'
            and isinstance(head, str)
            and head.strip() == system_sections[0].strip()):
        for key, text in system_sections[1].items():
            weights[key] = _estimate_tokens(text.strip())
            weights['system'] -= weights[key]
    total = sum(weights.values())
    if not total or min(weights.values()) < 0:
        return None
    # Round cumulative boundaries so the displayed parts sum to the receipt.
    parts = {}
    cumulative = allocated = 0
    for key, weight in weights.items():
        cumulative += weight
        end = round(usage['input'] * cumulative / total)
        parts[key] = end - allocated
        allocated = end
    parts['messages'] += usage['output']
    return {key: value for key, value in parts.items() if value}


def context_snapshot(messages,
                     budget,
                     *,
                     tools=None,
                     system_sections=None,
                     model='',
                     provider='',
                     catalog_revision=None,
                     signature='',
                     window_start=0,
                     tail_seq=-1):
    """Estimates are additive; provider-reported residuals stay unattributed.

    Output reservation is a limit, not consumed input. No provider tokenizer
    or unsupported skill/memory attribution is claimed by this API.
    """
    rows = [m.to_dict() if hasattr(m, 'to_dict') else m for m in messages]
    # An explicitly empty tool list supersedes a prior schema budget.
    tool_tokens = budget.get('tool_tokens', 0)
    if tools is not None:
        tool_tokens = _estimate_tokens(json.dumps(
            tools, ensure_ascii=False)) if tools else 0

    def weight(row):
        return _estimate_message_tokens(
            row, single_digits=budget.get('single_digits', False))

    buckets = {
        'system':
        sum(weight(m) for m in rows if m.get('role') == 'system'),
        'tools':
        tool_tokens,
        'messages':
        sum(weight(m) for m in rows if m.get('role') != 'system'),
    }
    # Runtime flags aren't dataclass fields and must not disappear in to_dict.
    for source, row in zip(messages, rows):
        if getattr(source, '_usage_invalidated', False):
            row['_usage_invalidated'] = True
    breakdown = _estimated_breakdown(rows, buckets, system_sections, weight)
    total = estimate_request(
        rows, dict(budget, tool_tokens=tool_tokens, injected_tokens=0))
    residual = total - sum(buckets.values())
    if residual > 0:
        buckets['unattributed'] = residual
    context = budget.get('context_limit', 0)
    return dict(
        estimated=True,
        estimated_limit=budget.get('estimated_limit', False),
        input_tokens=total,
        protected_tokens=sum(weight(rows[i]) for i in protected_indices(rows)
                             if rows[i].get('role') != 'system'),
        buckets=buckets,
        estimated_breakdown=breakdown,
        context_limit=context,
        input_limit=budget.get('input_limit'),
        output_reserve=budget.get('output_reserve', 0),
        compression_threshold=budget.get('compression_threshold'),
        ratio=total / context if context else None,
        model=model,
        provider=provider,
        catalog_revision=catalog_revision,
        signature=signature,
        window_start=window_start,
        tail_seq=tail_seq,
        measured_at=datetime.now(timezone.utc).isoformat())
