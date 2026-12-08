# Copyright (c) ModelScope Contributors. All rights reserved.
"""Catalog refreshes must preserve StepFun's key-only SDK configuration."""
from copy import deepcopy

import pytest

from ms_agent.config.model_settings import resolve_model_settings
from ms_agent.llm import model_catalog, spec
from ms_agent.llm.credentials import CredentialResolver

PROVIDERS = [
    ('stepfun', 'https://api.stepfun.com/v1'),
    ('stepfun-ai', 'https://api.stepfun.ai/v1'),
]
MODEL = 'step-3.5-flash'


@pytest.fixture
def catalog(monkeypatch):
    bundle = deepcopy(model_catalog.validate_bundle())
    monkeypatch.setattr(model_catalog, '_cache', bundle)
    monkeypatch.setattr(spec, '_registry', None)
    return bundle[0]


@pytest.mark.parametrize('provider,endpoint', PROVIDERS)
def test_stepfun_remains_registered_with_audio_adapter_metadata(
        catalog, provider, endpoint):
    before = deepcopy(catalog[provider])
    assert before['models']['stepaudio-2.5-tts']['provider']
    registered = spec.get_registry().get(provider)
    assert registered is not None
    assert registered.default_base_url == endpoint
    assert registered.api_key_env == ['STEPFUN_API_KEY']
    assert registered.transport == 'openai_compat'
    # Registration must not rewrite the upstream audio metadata.
    assert catalog[provider] == before


@pytest.mark.parametrize('modalities', [
    {'input': ['text'], 'output': ['text']},
    {'input': ['text', 'audio'], 'output': ['text']},
    None,
    {},
])
def test_chat_or_unknown_model_adapter_still_blocks_registration(
        catalog, modalities):
    model = catalog['stepfun']['models'][MODEL]
    if modalities is None:
        model.pop('modalities')
    else:
        model['modalities'] = modalities
    model['provider'] = {'npm': '@ai-sdk/openai'}
    assert 'stepfun' not in {
        provider['id'] for provider in model_catalog.compatible_providers()
    }


def test_audio_only_provider_is_not_registered_as_chat(catalog):
    provider = catalog['stepfun']
    provider['models'] = {
        name: provider['models'][name]
        for name in ('stepaudio-2.5-tts', 'stepaudio-2.5-asr')
    }
    assert 'stepfun' not in {
        row['id'] for row in model_catalog.compatible_providers()
    }


@pytest.mark.parametrize('provider,endpoint', PROVIDERS)
@pytest.mark.parametrize('key_source', ['providers', 'llm', 'environment'])
def test_stepfun_key_only_settings_keep_credentials_and_endpoint(
        catalog, monkeypatch, provider, endpoint, key_source):
    key = 'stepfun-regression-placeholder'
    monkeypatch.setenv('OPENAI_API_KEY', 'unrelated-provider-placeholder')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://unrelated.invalid/v1')
    data = {}
    if key_source == 'environment':
        monkeypatch.setenv('STEPFUN_API_KEY', key)
    elif key_source == 'providers':
        data = {'providers': {provider: {'api_key': key}}}
    else:
        data = {'llm': {'provider': provider, 'model': MODEL, 'api_key': key}}
    fields = resolve_model_settings(data, provider, MODEL)
    assert fields['base_url'] == endpoint
    assert fields['protocol'] == 'openai'
    assert CredentialResolver.resolve_fields(provider, fields) == (key, endpoint)

