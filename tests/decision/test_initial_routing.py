import pytest
from omegaconf import OmegaConf

from ms_agent.decision.policy import ROUTING_DEFAULTS
from ms_agent.decision.routing import InitialModelRouter
from ms_agent.decision.types import DecisionError, DecisionResponse
from ms_agent.llm.utils import Message
from ms_agent.session.session_log import SessionLog


class Judge:
    def __init__(self, probability=.99, error=False, callback=None):
        self.calls = 0
        self.probability, self.error, self.callback = probability, error, callback

    async def decide(self, request, **kwargs):
        self.calls += 1
        if self.callback:
            self.callback()
        if self.error:
            raise DecisionError('Unavailable')
        return DecisionResponse({'economy': {'type': 'noul', 'noul': self.probability}},
                                'judge', {'input_tokens': 10})


@pytest.fixture
def route(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    config = OmegaConf.create({'llm': {'service': 'test-provider', 'model': 'default',
        'base_url': 'https://example.invalid/v1', 'api_key': 'fixture-only'},
        'generation_config': {'stream': False, 'max_tokens': 1000, 'reasoning_effort': 'high'}})
    log = SessionLog(session_dir=str(tmp_path / 'session'), session_key='test')
    options = {**ROUTING_DEFAULTS, 'enabled': True, 'economy_provider': 'test-provider',
               'economy_model': 'economy', 'supports_tools': True, 'context_limit': 10000}
    return config, log, options


@pytest.mark.asyncio
async def test_rich_text_choice_survives_a_long_followup(route):
    config, log, options = route
    judge = Judge()
    router = InitialModelRouter(judge, options, log)
    request = Message(role='user', content=[{'type': 'text', 'text': 'Find X'}])
    selected = await router.choose(config, [request])
    assert selected.llm.model == 'economy'
    assert selected.llm.supports_vision is False
    assert 'reasoning_effort' not in selected.generation_config
    log.append({'role': 'assistant', 'content': 'Done'})
    restored = await router.choose(config, [Message(role='user', content='x' * 100000)])
    assert restored.llm.model == 'economy' and judge.calls == 1
    assert 'fixture-only' not in str(log.get_metadata())


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['uncertain', 'unavailable', 'cancelled'])
async def test_default_is_pinned_after_inconclusive_selection(route, reason):
    config, log, options = route
    judge = Judge(probability=.6 if reason == 'uncertain' else .99, error=reason == 'unavailable')
    router = InitialModelRouter(judge, options, log)
    for task in ('Find X', 'Continue'):
        request = Message(role='user', content=task)
        assert await router.choose(config, [request], is_current=lambda: reason != 'cancelled') is config
    assert log.initial_model_route['selected']['model'] == 'default'
    assert judge.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('options_patch', [{'supports_tools': False}, {'context_limit': 1200}])
async def test_incompatible_candidate_skips_decision_call(route, options_patch):
    config, log, options = route
    judge = Judge()
    router = InitialModelRouter(judge, {**options, **options_patch}, log)
    assert await router.choose(config, [Message(role='user', content='x' * 1000)]) is config
    assert not judge.calls


@pytest.mark.asyncio
async def test_external_manual_choice_wins_while_decision_is_pending(route, tmp_path):
    config, log, options = route
    other = SessionLog(session_dir=str(tmp_path / 'session'), session_key='test')

    def select():
        other.commit_initial_model_route({'manual': True})
        log.set_metadata_field('last_consolidated', 3)

    router = InitialModelRouter(Judge(callback=select), options, log)
    assert await router.choose(config, [Message(role='user', content='Find X')]) is config
    assert log.initial_model_route == {'manual': True}
    assert not log.commit_initial_model_route({'selected': {'model': 'economy'}})
