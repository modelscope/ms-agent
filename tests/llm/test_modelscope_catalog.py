# Copyright (c) ModelScope Contributors. All rights reserved.
"""Reviewed ModelScope metadata must not change routing, pricing or raw data."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from ms_agent.llm import model_catalog, spec
from ms_agent.llm.thinking import plan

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
