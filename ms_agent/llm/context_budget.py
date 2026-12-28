# Copyright (c) ModelScope Contributors. All rights reserved.
"""Shared, offline context budgets for SDK agents and interface previews."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from types import SimpleNamespace


def _get(obj, key, default=None):
    if isinstance(obj, Mapping) or hasattr(obj, 'get'):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _positive(value):
    try:
        return int(
            value) if not isinstance(value, bool) and int(value) > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def effective_generation_config(config):
    """Include native budget overrides when budgeting the eventual request.

    The HTTP SDK merges extra_body over the generated JSON body. Keep the
    original configuration intact; other native fields belong to transports.
    """
    generation = dict(_get(config, 'generation_config', {}) or {})
    extra = _get(generation, 'extra_body', {}) or {}
    for key in ('max_tokens', 'max_completion_tokens', 'max_output_tokens',
                'enable_thinking', 'reasoning_effort'):
        if key in extra:
            generation[key] = extra[key]
    return generation


def _route(config):
    from .credentials import CredentialResolver
    from .spec import TRANSPORT_OPENAI_COMPAT, ProviderSpec, get_registry

    llm = _get(config, 'llm', {}) or {}
    service = _get(llm, 'service')
    model = _get(llm, 'model', '')
    registry = get_registry()
    spec = registry.get(service)
    if spec is None and not service:
        spec = registry.resolve_by_model(model)
    if spec is None:
        spec = ProviderSpec(
            name=service or 'custom',
            display_name=service or 'Custom',
            transport=TRANSPORT_OPENAI_COMPAT,
            api_key_env=['OPENAI_API_KEY'],
            base_url_env=['OPENAI_BASE_URL'])
    base_url = CredentialResolver.resolve_base_url(spec,
                                                   SimpleNamespace(llm=llm))
    return spec.name, model, base_url


def resolve_model_metadata(config):
    """Resolve offline metadata using the router's identity and credential rules."""
    service, model, base_url = _route(config)
    try:
        from .model_catalog import get_model
        return get_model(service, model, base_url=base_url)
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        return None


def context_identity(config):
    """Scope runtime limits and receipts to the deployment and request mode."""
    generation = effective_generation_config(config)
    mode = [_get(_get(config, 'llm'), 'protocol'),
            generation.get('use_responses_api'),
            generation.get('enable_thinking'),
            generation.get('reasoning_effort')]
    return hashlib.sha256(json.dumps([_route(config), mode], default=str).encode()).hexdigest()


def _output_token_parameter(config):
    """Parameter used when the agent supplies its bounded output default."""
    generation = effective_generation_config(config)
    if _get(generation, 'use_responses_api'):
        return 'max_output_tokens'
    if _get(generation, 'max_completion_tokens'):
        return 'max_completion_tokens'
    if _get(generation, 'max_tokens'):
        return 'max_tokens'
    llm = _get(config, 'llm', {}) or {}
    if str(_get(llm, 'protocol', '')).lower() != 'anthropic':
        metadata = resolve_model_metadata(config)
        if _get(metadata, 'catalog_provider') == 'openai':
            # OpenAI reasoning models reject deprecated max_tokens. Other
            # compatible providers still generally use the legacy parameter.
            return 'max_completion_tokens'
    return 'max_tokens'


def _model_input_limit(limits, generation, context):
    cap = _positive(_get(limits, 'input')) or context
    thinking_cap = _positive(_get(limits, 'input_thinking'))
    if not thinking_cap:
        return cap

    from .thinking import THINKING_PARAM_KEYS, normalize_effort
    # Native options suppress the UI tier. Auto uses the service default
    # (thinking enabled). Only an explicit off request gets the larger cap.
    extra = generation.get('extra_body') or {}
    disabled = generation.get('enable_thinking') is False
    if 'enable_thinking' not in generation:
        override = any(k in generation or k in extra
                       for k in THINKING_PARAM_KEYS if k != 'reasoning_effort')
        if 'reasoning_effort' in extra or not override:
            disabled = normalize_effort(generation.get('reasoning_effort')) == 'off'
    return cap if disabled else min(cap, thinking_cap)


def _requested_output(generation):
    if _get(generation, 'use_responses_api'):
        output = _positive(_get(generation, 'max_output_tokens'))
    else:
        # Compatible endpoints differ when both aliases are present. Reserve
        # the larger value rather than claiming room the wire request may use.
        output = max((_positive(_get(generation, key)) or 0
                      for key in ('max_completion_tokens', 'max_tokens')),
                     default=0) or None
    return output


def runtime_budget(config, observed=None):
    """Keep the wire output limit separate from compaction headroom."""
    identity = context_identity(config)
    limit = observed[1] if observed and observed[0] == identity else None
    metadata = resolve_model_metadata(config) or {}
    budget = resolve_context_budget(config, metadata=metadata, observed_limit=limit)
    configured = any(_positive(_get(_get(config, section), 'context_limit'))
                     for section in ('llm', 'session_log', 'compaction'))
    budget['context_identity'] = identity
    budget['estimated_limit'] = not (configured or budget['model_context_limit'])
    budget['single_digits'] = str(metadata.get('family', '')).startswith('qwen')
    budget['model_output'] = _positive(_get(metadata.get('limit'), 'output'))
    # A local estimate cannot prove an unconfigured model will reject a request.
    # A user-supplied cap, in contrast, must be enforced before any I/O.
    budget['enforce_limit'] = configured or bool(limit)
    return budget


def request_output(config, budget, used):
    generation = effective_generation_config(config)
    if _requested_output(generation):
        return {}
    cap = budget.get('model_output')
    if (not cap and budget.get('estimated_limit')
            and _get(_get(config, 'llm'), 'protocol') != 'anthropic'):
        # Unknown compatible gateways can reject an invented max_tokens.
        return {}
    window = budget['context_limit']
    reserve = budget['output_reserve']
    # Keep a margin for new text and provider-specific framing. Never reduce
    # the guaranteed headroom or exceed the catalog's output limit.
    available = max(reserve, window - used - window // 100)
    # Missing output metadata uses a request fallback independent of the reserve.
    return {_output_token_parameter(config): min(cap or 32_000, available)}


def provider_overflow(error):
    """Recognize request rejections, never infer a window from input size."""
    from ms_agent.utils.llm_utils import http_status_of
    if http_status_of(error) not in (400, 413, 422):
        return None
    body = getattr(error, 'body', None)
    if isinstance(body, dict):
        body = body.get('error') or body
    code = _get(body, 'code') or getattr(error, 'code', None)
    message = str(_get(body, 'message') or error)
    match = re.search(r'maximum context length (?:is|of) ([0-9,]+) tokens', message, re.I)
    if match:
        value = _positive(match[1].replace(',', ''))
        if value and 1024 <= value <= 100000000:
            return value
    if code == 'context_length_exceeded' or re.search(
            r'prompt is too long|input length exceeds|'
            r'input length should be (?:in )?\[1, *[0-9]+\]|'
            r'context (?:length|window) exceeded', message, re.I):
        return 0
    return None


def resolve_context_budget(config, *, metadata=None, observed_limit=None) -> dict:
    """Return the effective context, input and compression budgets in tokens.

    ``metadata`` can be a raw models.dev model entry. ``input_limit`` is the
    hard input ceiling after reserving this request's output; compression starts
    at ``compression_threshold`` (inclusive). Legacy compaction/session limits
    keep their precedence but can only tighten model and llm.context_limit caps.
    Disabling compaction does not disable budget resolution or hard limits.
    """
    metadata = resolve_model_metadata(config) if metadata is None else metadata
    limits = _get(metadata, 'limit', {}) or {}
    llm = _get(config, 'llm', {}) or {}
    session = _get(config, 'session_log', {}) or {}
    compaction = _get(config, 'compaction', {}) or {}
    generation = effective_generation_config(config)
    model_limit = _positive(_get(limits, 'context')) or observed_limit
    manual = _positive(_get(llm, 'context_limit'))
    legacy = _positive(_get(compaction, 'context_limit')) or _positive(
        _get(session, 'context_limit'))
    caps = [v for v in (model_limit, manual, legacy) if v is not None]
    context = min(caps) if caps else 200000
    model_output = _positive(_get(limits, 'output'))
    output = _requested_output(generation)
    if output is None:
        output = min(8192, model_output or 8192, max(1, context // 8))
    # A too-large explicit request leaves no input room, rather than quietly
    # claiming it fits by shrinking the reserve without changing the request.
    input_limit = max(
        0, min(_model_input_limit(limits, generation, context), context - output))
    ratio = _get(compaction, 'compression_ratio',
                 _get(session, 'compression_ratio', 0.85))
    reserved = _get(compaction, 'reserved_buffer',
                    _get(session, 'reserved_buffer'))
    threshold = min(input_limit, compression_trigger(context, ratio, reserved))
    return dict(
        context_limit=context,
        model_context_limit=model_limit,
        input_limit=input_limit,
        output_reserve=output,
        compression_threshold=threshold,
        compression_ratio=threshold / context)


def compression_trigger(context: int, ratio=0.85, reserved=None) -> int:
    """Resolve a ratio or legacy buffer before applying the hard input cap."""
    try:
        ratio = float(ratio)
        if not 0 < ratio <= 1:
            ratio = 0.85
    except (TypeError, ValueError):
        ratio = 0.85
    if reserved is not None:
        try:
            # A buffer inherited from a larger model may consume the entire
            # new window. Fall back to the ratio instead of triggering on
            # every request with zero tokens available for a summary.
            buffer = int(reserved)
            if 0 <= buffer < context:
                return context - buffer
        except (TypeError, ValueError, OverflowError):
            pass
    return int(context * ratio)
