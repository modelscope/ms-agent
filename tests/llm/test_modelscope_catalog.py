# Copyright (c) ModelScope Contributors. All rights reserved.
"""Reviewed ModelScope metadata must not change routing, pricing or raw data."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from ms_agent.llm import model_catalog, spec
from ms_agent.llm.context_budget import resolve_context_budget
from ms_agent.llm.thinking import apply_effort, plan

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
    ('deepseek-ai/DeepSeek-V4.1-Flash-1214', 'deepseek-v4.1-flash-1214'),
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


@pytest.fixture
def legacy_catalog(catalog):
    # Exercise fallback paths independently of current provider coverage.
    catalog['modelscope']['models'].clear()
    return catalog


@pytest.mark.parametrize('model,source', MAPPINGS)
def test_alibaba_china_metadata_preserves_modelscope_identity(legacy_catalog, model, source):
    if source == 'glm-5.2':
        legacy_catalog['alibaba-cn']['models'][source]['limit']['output'] = 128000
    raw = deepcopy(legacy_catalog['alibaba-cn']['models'][source])
    found = model_catalog.get_model('modelscope', model, base_url=ENDPOINT)
    assert found['id'] == model
    assert found['name'] == model.split('/', 1)[1]
    assert found['catalog_provider'] == 'modelscope'
    assert found['catalog_source'] == 'models.dev/alibaba-cn'
    assert found['catalog_mapping']['model_id'] == source
    assert found['catalog_mapping']['approximate'] == (model == FLASH_NEXT)
    for field in ('modalities', 'reasoning', 'tool_call'):
        assert found[field] == raw[field]
    assert not {'cost', 'provider', 'status',
                'canonical_model_id', 'interleaved'} & found.keys()
    if source == 'glm-5.2':
        assert found['limit'] == {'context': 1048576, 'output': 131072}
    elif model.startswith('Qwen/Qwen3.5-'):
        assert found['limit'] == raw['limit']
    found['limit']['context'] = 1
    assert legacy_catalog['alibaba-cn']['models'][source] == raw
    assert model in model_catalog.list_model_ids('modelscope')
    assert model not in model_catalog.get_provider('modelscope')['models']


def test_documented_snapshot_is_independent_of_alibaba_catalog(legacy_catalog):
    del legacy_catalog['alibaba-cn']
    found = model_catalog.get_model('modelscope', DEEPSEEK)
    assert found['id'] == DEEPSEEK
    assert found['catalog_source'] == 'Alibaba Model Studio'
    assert found['catalog_mapping']['model_id'] == 'deepseek-v4.1-flash-1017'
    assert found['limit'] == {'context': 1048576, 'output': 393216}
    assert found['modalities'] == {'input': ['text', 'image'], 'output': ['text']}
    assert found['reasoning'] is True and found['tool_call'] is True
    found['limit']['output'] = 1
    assert model_catalog.get_model('modelscope', DEEPSEEK)['limit']['output'] == 393216


@pytest.mark.parametrize('name', [FLASH_NEXT, 'Qwen/Qwen3.8-27B', 'Qwen/Qwen4-35B-A3B'])
def test_modelscope_input_budget_tracks_thinking_without_mutating_catalog(catalog, name):
    original = deepcopy(catalog['modelscope']['models'][name])
    model = model_catalog.get_model('modelscope', name)
    assert model['limit']['context'] == 1000000
    for params, expected in [
        ({}, 983616), ({'reasoning_effort': 'off'}, 991808),
        ({'reasoning_effort': 'off', 'extra_body': {'enable_thinking': True}}, 983616),
        ({'extra_body': {'enable_thinking': False}}, 991808),
        ({'reasoning_effort': 'off', 'extra_body': {'thinking_budget': 512}}, 983616),
        ({'max_tokens': 50000}, 950000),
    ]:
        budget = resolve_context_budget({'generation_config': params}, metadata=model)
        assert budget['input_limit'] == expected
        assert budget['compression_threshold'] == 850000
    assert model_catalog.get_provider('modelscope')['models'][name] == original


@pytest.mark.parametrize('name,context,output', [
    ('Qwen/Qwen3.8-27B', 1000000, 131072),
    ('deepseek-ai/DeepSeek-V4.1-Flash-1214', 1048576, 393216),
    ('deepseek-ai/DeepSeek-V4-Pro-0813', 1000000, 393216),
    ('XingChen-AGI/Xing4.1-Preview', 1048576, 131072),
])
def test_documented_limits_without_either_entry(legacy_catalog, name, context, output):
    del legacy_catalog['alibaba-cn']
    model = model_catalog.get_model('modelscope', name)
    assert model['id'] == name and 'cost' not in model
    assert (model['limit']['context'], model['limit']['output']) == (context, output)


def test_only_reviewed_modelscope_capabilities_use_beijing(catalog):
    native = catalog['modelscope']['models'][FLASH_NEXT]
    native.update(reasoning=False, cost={'input': 1, 'output': 2},
                  limit={'context': 32000, 'output': 4096})
    found = model_catalog.get_model('modelscope', FLASH_NEXT.lower())
    assert found['reasoning'] and found['limit']['context'] == 1000000
    assert found['cost'] == native['cost']
    assert native['limit']['context'] == 32000
    assert model_catalog.list_model_ids('modelscope').count(FLASH_NEXT) == 1
    assert model_catalog.get_model('dashscope', 'qwen3.8-27b') is None
    del catalog['alibaba-cn']['models']['qwen3.8-flash']
    assert model_catalog.get_model('modelscope', FLASH_NEXT)['limit'] == native['limit']


def test_new_alibaba_snapshot_entry_supersedes_documented_fallback(legacy_catalog):
    source = deepcopy(legacy_catalog['alibaba-cn']['models']['deepseek-v4.1-flash'])
    source.update(id='deepseek-v4.1-flash-1017',
                  limit={'context': 1048576, 'output': 393216})
    legacy_catalog['alibaba-cn']['models'][source['id']] = source
    found = model_catalog.get_model('modelscope', DEEPSEEK)
    assert found['catalog_source'] == 'models.dev/alibaba-cn'
    assert found['limit'] == source['limit']
    assert 'cost' not in found


def test_fallback_tracks_donor_updates_without_using_international_records(legacy_catalog):
    donor = legacy_catalog['alibaba-cn']['models']['qwen3.8-flash']
    donor['limit']['context'] = 200000
    assert model_catalog.get_model('modelscope', FLASH_NEXT)['limit']['context'] == 200000
    del legacy_catalog['alibaba-cn']['models']['qwen3.8-flash']
    assert 'qwen3.8-flash' in legacy_catalog['alibaba']['models']
    assert model_catalog.get_model('modelscope', FLASH_NEXT) is None
    assert FLASH_NEXT not in model_catalog.list_model_ids('modelscope')


@pytest.mark.parametrize('model', [
    'Qwen/Qwen3.8-27B:auto', 'stepfun-ai/Step-5-Preview',
    'Qwen3.8-Flash-Next', 'other/Qwen3.8-Flash-Next',
    'Qwen/Qwen3.8-Flash-Next-unknown',
])
def test_unreviewed_models_stay_unknown(legacy_catalog, model):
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


@pytest.mark.parametrize('model,options', EFFORTS.items())
def test_each_model_exposes_its_supported_efforts(catalog, model, options):
    for effort in options:
        resolved = plan(effort, provider_id='modelscope', model=model)
        assert resolved['effort_options'] == options
        assert resolved['effective'] == effort
        assert resolved['reasoning_control'] == ('toggle' if 'on' in options else 'effort')
        if effort == 'auto':
            expected = {}
        elif 'on' in options:
            expected = {'extra_body': {'enable_thinking': effort != 'off'}}
        else:
            expected = {'reasoning_effort': 'none' if effort == 'off' else effort}
        assert resolved['params'] == expected, (model, effort)


@pytest.mark.parametrize('provider,model,effort', [
    ('modelscope', FLASH_NEXT, 'high'),
    ('modelscope', 'Qwen/Qwen3.5-27B', 'minimal'),
    ('modelscope', 'stepfun-ai/Step-3.7-Flash', 'off'),
    ('modelscope', DEEPSEEK, 'medium'),
    ('dashscope', 'qwen3.8-flash', 'high'),
    ('dashscope', 'qwen4-35b-a3b', 'medium'),
])
def test_invalid_effort_rejected_before_send(catalog, provider, model, effort):
    from ms_agent.utils.llm_utils import is_retryable_error
    with pytest.raises(ValueError, match='reasoning_effort.*auto') as exc:
        apply_effort({'model': model, 'reasoning_effort': effort}, provider_id=provider)
    assert not is_retryable_error(exc.value)
