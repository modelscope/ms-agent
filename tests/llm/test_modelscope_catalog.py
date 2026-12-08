# Copyright (c) ModelScope Contributors. All rights reserved.
"""Reviewed ModelScope metadata must not change routing, pricing or raw data."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from omegaconf import OmegaConf

from ms_agent.llm import model_catalog, router, spec
from ms_agent.llm.context_budget import resolve_context_budget
from ms_agent.llm.cost import estimate_cost
from ms_agent.llm.thinking import THINKING_PARAM_KEYS, plan
from ms_agent.llm.vision import resolve_supports_vision

ENDPOINT = 'https://api-inference.modelscope.cn/v1'
FLASH_NEXT = 'Qwen/Qwen3.8-Flash-Next'
DEEPSEEK = 'deepseek-ai/DeepSeek-V4.1-Flash-1017'
EFFORTS = json.loads((Path(__file__).parents[1] / 'fixtures' /
                     'modelscope_reasoning.json').read_text())
MAPPINGS = [
    ('MiniMax/MiniMax-M3', 'MiniMax/MiniMax-M3'),
    ('Qwen/Qwen3.5-122B-A10B', 'qwen3.5-122b-a10b'),
    ('Qwen/Qwen3.5-27B', 'qwen3.5-27b'),
    ('Qwen/Qwen3.5-35B-A3B', 'qwen3.5-35b-a3b'),
    ('Qwen/Qwen3.5-397B-A17B', 'qwen3.5-397b-a17b'),
    (FLASH_NEXT, 'qwen3.8-flash'),
    ('Qwen/Qwen4-35B-A3B', 'qwen4-35b-a3b'),
    ('ZhipuAI/GLM-5.2', 'glm-5.2'),
    ('deepseek-ai/DeepSeek-V4-Flash-0731', 'deepseek-v4-flash-0731'),
    ('deepseek-ai/DeepSeek-V4-Pro', 'deepseek-v4-pro'),
    ('deepseek-ai/DeepSeek-V4-Pro-0813', 'vanchin/deepseek-v4-pro-0813'),
    ('deepseek-ai/DeepSeek-V4.1-Flash', 'deepseek-v4.1-flash'),
    ('moonshotai/Kimi-K3.1-Pro', 'kimi-k3.1-pro'),
    ('stepfun-ai/Step-3.7-Flash', 'stepfun/step-3.7-flash'),
]


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path))
    bundle = model_catalog.validate_bundle()
    monkeypatch.setattr(model_catalog, '_cache', bundle)
    monkeypatch.setattr(spec, '_registry', None)
    return bundle[0]


@pytest.mark.parametrize('model,source', MAPPINGS)
def test_alibaba_china_metadata_preserves_modelscope_identity(catalog, model, source):
    raw = deepcopy(catalog['alibaba-cn']['models'][source])
    found = model_catalog.get_model('modelscope', model, base_url=ENDPOINT)
    assert found['id'] == model
    assert found['name'] == model.split('/', 1)[1]
    assert found['catalog_provider'] == 'modelscope'
    assert found['catalog_source'] == 'models.dev/alibaba-cn'
    assert found['catalog_mapping']['model_id'] == source
    assert found['catalog_mapping']['approximate'] == (model == FLASH_NEXT)
    for field in ('limit', 'modalities', 'reasoning', 'tool_call'):
        assert found[field] == raw[field]
    assert not {'cost', 'provider', 'status',
                'canonical_model_id', 'interleaved'} & found.keys()
    assert estimate_cost(found, {'prompt_tokens': 100, 'completion_tokens': 10})['total'] is None
    found['limit']['context'] = 1
    assert catalog['alibaba-cn']['models'][source] == raw
    assert model in model_catalog.list_model_ids('modelscope')
    assert model not in model_catalog.get_provider('modelscope')['models']


def test_documented_snapshot_is_independent_of_alibaba_catalog(catalog):
    del catalog['alibaba-cn']
    found = model_catalog.get_model('modelscope', DEEPSEEK)
    assert found['id'] == DEEPSEEK
    assert found['catalog_source'] == 'Alibaba Model Studio'
    assert found['catalog_mapping']['model_id'] == 'deepseek-v4.1-flash-1017'
    assert found['limit'] == {'context': 1000000, 'output': 393216}
    assert found['modalities'] == {'input': ['text', 'image'], 'output': ['text']}
    assert found['reasoning'] is True and found['tool_call'] is True
    found['limit']['output'] = 1
    assert model_catalog.get_model('modelscope', DEEPSEEK)['limit']['output'] == 393216


def test_native_modelscope_record_wins_after_catalog_update(catalog):
    native = deepcopy(catalog['alibaba-cn']['models']['qwen3.8-flash'])
    native.update(id=FLASH_NEXT, reasoning=False, cost={'input': 0, 'output': 0},
                  limit={'context': 32000, 'output': 4096})
    catalog['modelscope']['models'][FLASH_NEXT] = native
    found = model_catalog.get_model('modelscope', FLASH_NEXT.lower())
    assert found['reasoning'] is False
    assert found['limit']['context'] == 32000
    assert found['cost']['input'] == 0
    assert 'catalog_mapping' not in found
    assert found['catalog_revision'] == model_catalog.catalog_info()['revision']
    assert model_catalog.list_model_ids('modelscope').count(FLASH_NEXT) == 1


def test_new_alibaba_snapshot_entry_supersedes_documented_fallback(catalog):
    source = deepcopy(catalog['alibaba-cn']['models']['deepseek-v4.1-flash'])
    source.update(id='deepseek-v4.1-flash-1017',
                  limit={'context': 1048576, 'output': 393216})
    catalog['alibaba-cn']['models'][source['id']] = source
    found = model_catalog.get_model('modelscope', DEEPSEEK)
    assert found['catalog_source'] == 'models.dev/alibaba-cn'
    assert found['limit'] == source['limit']
    assert 'cost' not in found


def test_fallback_tracks_donor_updates_without_using_international_records(catalog):
    donor = catalog['alibaba-cn']['models']['qwen3.8-flash']
    donor['limit']['context'] = 200000
    assert model_catalog.get_model('modelscope', FLASH_NEXT)['limit']['context'] == 200000
    del catalog['alibaba-cn']['models']['qwen3.8-flash']
    assert 'qwen3.8-flash' in catalog['alibaba']['models']
    assert model_catalog.get_model('modelscope', FLASH_NEXT) is None
    assert FLASH_NEXT not in model_catalog.list_model_ids('modelscope')


@pytest.mark.parametrize('model', [
    'Qwen/Qwen3.8-27B', 'stepfun-ai/Step-5-Preview',
    'Qwen3.8-Flash-Next', 'other/Qwen3.8-Flash-Next',
    'Qwen/Qwen3.8-Flash-Next-unknown',
])
def test_unreviewed_models_stay_unknown(catalog, model):
    assert model_catalog.get_model('modelscope', model) is None
    assert model not in model_catalog.list_model_ids('modelscope')


@pytest.mark.parametrize('endpoint', [
    'https://private.invalid/v1', 'http://api-inference.modelscope.cn/v1',
    'https://api-inference.modelscope.cn.evil.invalid/v1',
    'https://api-inference.modelscope.cn/v1/other',
])
def test_fallback_does_not_apply_to_custom_endpoints(catalog, endpoint):
    assert model_catalog.get_model('modelscope', FLASH_NEXT, base_url=endpoint) is None
    assert FLASH_NEXT not in model_catalog.list_model_ids('modelscope', base_url=endpoint)


def test_exact_official_endpoint_and_case_insensitive_lookup(catalog):
    found = model_catalog.get_model('custom', FLASH_NEXT.lower(),
                                    base_url='https://API-INFERENCE.MODELSCOPE.CN:443/v1/')
    assert found['id'] == FLASH_NEXT
    assert model_catalog.get_model('alibaba-cn', FLASH_NEXT) is None
    assert model_catalog.get_model('deepseek', FLASH_NEXT, base_url=ENDPOINT) is None


@pytest.mark.parametrize('model', [FLASH_NEXT, DEEPSEEK])
def test_sdk_consumers_keep_modelscope_transport_and_explicit_overrides(catalog, monkeypatch, model):
    cfg = OmegaConf.create({'llm': {'service': 'modelscope', 'model': model,
                                   'base_url': ENDPOINT, 'api_key': 'test-placeholder'}})
    assert resolve_supports_vision(config=cfg, base_url=ENDPOINT)
    assert resolve_context_budget(cfg)['context_limit'] == 1000000
    auto = plan('auto', provider_id='modelscope', base_url=ENDPOINT, model=model)
    assert auto['family'] == 'modelscope' and auto['reasoning'] is True
    assert auto['params'] == {}
    assert auto['effort_options'] == EFFORTS[model]
    assert plan('off', provider_id='modelscope', base_url=ENDPOINT, model=model)['params'] == {
        'reasoning_effort': 'none'}
    cfg.llm.supports_vision = False
    cfg.llm.context_limit = 32000
    assert not resolve_supports_vision(config=cfg, base_url=ENDPOINT)
    assert resolve_context_budget(cfg)['context_limit'] == 32000
    transport = Mock()
    monkeypatch.setattr(router, '_build_transport', transport)
    router.ProviderRouter().create(cfg)
    registered, routed_model, key, endpoint, _ = transport.call_args.args
    assert registered.name == 'modelscope'
    assert (routed_model, endpoint, key) == (model, ENDPOINT, 'test-placeholder')


@pytest.mark.parametrize('model,options', EFFORTS.items())
@pytest.mark.parametrize('routed', [False, True])
def test_every_model_effort_reaches_serialized_sdk_request(catalog, model, options, routed):
    import httpx
    import openai
    from ms_agent.llm.llm import LLM
    from ms_agent.llm.utils import Message

    cfg = OmegaConf.create({'llm': {
        'service': 'modelscope', 'model': model, 'use_provider_router': routed,
        'modelscope_base_url': ENDPOINT, 'modelscope_api_key': 'test-placeholder',
    }})
    llm = LLM.from_config(cfg)
    transport = llm.transport if routed else llm
    transport.client.close()
    calls = []

    def send(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            'id': 'chat-test', 'object': 'chat.completion', 'created': 1,
            'model': model, 'choices': [{'index': 0, 'finish_reason': 'stop',
                'message': {'role': 'assistant', 'content': 'ok'}}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},
        })

    transport.client = openai.OpenAI(
        api_key='test-placeholder', base_url=ENDPOINT,
        http_client=httpx.Client(transport=httpx.MockTransport(send)))
    try:
        for effort in options:
            resolved = plan(effort, provider_id='modelscope', model=model)
            assert resolved['effort_options'] == options
            assert resolved['effective'] == effort
            assert resolved['reasoning_control'] == ('toggle' if 'on' in options else 'effort')
            llm.generate([Message(role='user', content='hello')], reasoning_effort=effort)
            body = calls[-1]
            assert body['model'] == model
            controls = {k: v for k, v in body.items() if k in THINKING_PARAM_KEYS}
            if effort == 'auto':
                assert controls == {}
            elif 'on' in options:
                assert controls == {'enable_thinking': effort != 'off'}
            else:
                assert controls == {'reasoning_effort': 'none' if effort == 'off' else effort}

        llm.generate([Message(role='user', content='override')], reasoning_effort=options[-1],
                     extra_body={'reasoning_effort': 'low'})
        assert calls[-1]['reasoning_effort'] == 'low'
        assert 'enable_thinking' not in calls[-1]
        llm.generate([Message(role='user', content='budget')], reasoning_effort=options[-1],
                     extra_body={'thinking_budget': 1024})
        assert calls[-1]['thinking_budget'] == 1024
        assert 'reasoning_effort' not in calls[-1]
    finally:
        transport.client.close()


@pytest.mark.parametrize('model,requested,effective', [
    (FLASH_NEXT, 'on', 'xhigh'),
    ('Qwen/Qwen3.5-27B', 'on', 'high'),
    (FLASH_NEXT, 'high', 'xhigh'), (FLASH_NEXT, 'max', 'xhigh'),
    ('Qwen/Qwen4-35B-A3B', 'medium', 'high'),
    ('ZhipuAI/GLM-5.2', 'low', 'high'),
    ('ZhipuAI/GLM-5.2', 'xhigh', 'max'),
    (DEEPSEEK, 'medium', 'high'), (DEEPSEEK, 'xhigh', 'high'),
])
def test_modelscope_compatibility_aliases_preserve_meaning(catalog, model, requested, effective):
    resolved = plan(requested, provider_id='modelscope', model=model)
    assert resolved['effective'] == effective
    assert resolved['params'] == {'reasoning_effort': effective}


def test_step_without_off_descriptor_does_not_invent_a_switch(catalog):
    resolved = plan('off', provider_id='modelscope', model='stepfun-ai/Step-3.7-Flash')
    assert 'off' not in resolved['effort_options']
    assert resolved['effective'] == 'auto'
    assert resolved['params'] == {}
