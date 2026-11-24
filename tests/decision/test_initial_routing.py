import asyncio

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


def fixture(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    config = OmegaConf.create({'llm': {'service': 'test-provider', 'model': 'default',
        'base_url': 'https://example.invalid/v1', 'api_key': 'fixture-only'},
        'generation_config': {'stream': False, 'max_tokens': 1000, 'reasoning_effort': 'high'}})
    log = SessionLog(session_dir=str(tmp_path / 'session'), session_key='test')
    options = {**ROUTING_DEFAULTS, 'enabled': True, 'economy_provider': 'test-provider',
               'economy_model': 'economy', 'supports_tools': True, 'context_limit': 10000}
    return config, log, options


def test_once_then_restore_without_reclassification(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        judge = Judge()
        router = InitialModelRouter(judge, options, log)
        selected = await router.choose(config, [Message(role='user', content='Find the config')])
        assert selected.llm.model == 'economy'
        assert 'reasoning_effort' not in selected.generation_config
        log.append({'role': 'assistant', 'content': 'Done'})
        restored = await router.choose(config, [Message(role='user', content='Continue')])
        assert restored.llm.model == 'economy' and judge.calls == 1
        assert 'fixture-only' not in str(log.get_metadata())
    asyncio.run(run())


def test_uncertain_or_unavailable_retains_default(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        judge = Judge(probability=.6)
        router = InitialModelRouter(judge, options, log)
        assert await router.choose(config, [Message(role='user', content='Investigate')]) is config
        assert log.get_metadata()['initial_model_route']['selected']['model'] == 'default'
    asyncio.run(run())


def test_failed_judgment_is_not_retried_on_followup(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        judge = Judge(error=True)
        router = InitialModelRouter(judge, options, log)
        for _ in range(2):
            assert await router.choose(config, [Message(role='user', content='Find X')]) is config
        assert judge.calls == 1
    asyncio.run(run())


def test_unknown_capabilities_and_existing_conversations_do_not_route(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        options['supports_tools'] = False
        judge = Judge()
        router = InitialModelRouter(judge, options, log)
        assert await router.choose(config, [Message(role='user', content='Find X')]) is config
        assert judge.calls == 0
    asyncio.run(run())


def test_manual_selection_wins_while_judgment_is_pending(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        judge = Judge(callback=lambda: log.set_metadata_field('initial_model_route', {'manual': True}))
        router = InitialModelRouter(judge, options, log)
        assert await router.choose(config, [Message(role='user', content='Find X')]) is config
        assert log.get_metadata()['initial_model_route']['manual']
    asyncio.run(run())


def test_cancelled_or_stale_selection_is_never_applied(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        router = InitialModelRouter(Judge(), options, log)
        assert await router.choose(config, [Message(role='user', content='Find X')],
                                   is_current=lambda: False) is config
        assert log.get_metadata()['initial_model_route']['selected']['model'] == 'default'
    asyncio.run(run())


def test_too_small_candidate_does_not_trigger_extra_compaction(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        options['context_limit'] = 1200
        judge = Judge()
        router = InitialModelRouter(judge, options, log)
        assert await router.choose(config, [Message(role='user', content='x' * 1000)]) is config
        assert judge.calls == 0
    asyncio.run(run())


def test_pinned_candidate_stays_selected_when_followup_grows(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        judge = Judge()
        router = InitialModelRouter(judge, options, log)
        await router.choose(config, [Message(role='user', content='Find X')])
        restored = await router.choose(config, [Message(role='user', content='x' * 100000)])
        assert restored.llm.model == 'economy'
        assert judge.calls == 1
    asyncio.run(run())


def test_external_manual_selection_survives_cached_metadata_updates(tmp_path, monkeypatch):
    config, log, options = fixture(tmp_path, monkeypatch)
    other = SessionLog(session_dir=str(tmp_path / 'session'), session_key='test')
    other.commit_initial_model_route({'manual': True})
    log.set_metadata_field('last_consolidated', 3)
    assert log.initial_model_route == {'manual': True}
    assert not log.commit_initial_model_route({'selected': {'model': 'economy'}})


def test_rich_text_is_not_mistaken_for_an_image(tmp_path, monkeypatch):
    async def run():
        config, log, options = fixture(tmp_path, monkeypatch)
        judge = Judge()
        selected = await InitialModelRouter(judge, options, log).choose(config, [
            Message(role='user', content=[{'type': 'text', 'text': 'Find X'}])])
        assert selected.llm.model == 'economy' and judge.calls == 1
        assert selected.llm.supports_vision is False
    asyncio.run(run())
