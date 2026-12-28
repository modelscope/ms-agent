import asyncio
from types import SimpleNamespace

import pytest

from ms_agent.agent.llm_agent import LLMAgent
from ms_agent.config.decision import profile
from ms_agent.decision.hints import hint_candidate, suggest_tool
from ms_agent.decision.types import DecisionError, DecisionResponse


TOOLS = {'semantic_find', 'select_materials'}


def test_user_hint_requires_explicit_v2_opt_in():
    data = {'policy_version': 'v2'}
    assert profile(data)['retrieval']['task_hint'] is False
    with pytest.raises(ValueError):
        profile({**data, 'retrieval': {'task_hint': 'no'}})
    assert hint_candidate('在 src/ 中查找保存逻辑。', TOOLS) == ('semantic_find', 'src/')
    assert hint_candidate('排查 a/bugs.ndjson', TOOLS) == (
        'select_materials', 'a/bugs.ndjson')
    assert hint_candidate('Read logs.jsonl', {'semantic_find'}) is None


@pytest.mark.parametrize('query', [
    'Read /tmp/foo.jsonl', 'Compare x.jsonl to y.jsonl', 'Use ../foo.jsonl',
    'Look at .private/x.jsonl', 'Read my/../tmp/a.jsonl',
    'Examine https://example.test/a.jsonl', 'Read ~/.ssh/',
    'Use credentials.jsonl', 'secret_token=example inspect my/items.jsonl',
    '口令和密码写在 approvals.jsonl', 'Look at .env and messages.jsonl',
    'Look at the code', 'x' * 4000 + ' items.jsonl',
    'Read C:\\test\\path.jsonl', 'Check dir/.github/items.jsonl',
])
def test_no_hint_for_sensitive_or_ambiguous_scope(query):
    assert hint_candidate(query, TOOLS) is None


class Judge:

    def __init__(self, score, callback=None):
        self.requests = []
        self.score = score
        self.callback = callback

    async def decide(self, request, *, timeout):
        self.requests.append(request)
        assert timeout == 1
        if self.callback:
            self.callback()
        if self.score is None:
            raise DecisionError('test')
        return DecisionResponse({'use': {'noul': self.score}}, 'fixture', {'input_tokens': 3})


def test_only_high_confidence_recommendations_and_minimal_usage():
    async def run():
        entries = []
        for score in (None, .89, .97):
            hint = await suggest_tool('Sort items.jsonl', TOOLS, Judge(score), entries.append)
            assert bool(hint) == (score == .97)
        assert 'semantic---select_materials' in hint
        assert len(entries) == 2
        assert all(set(d) == {'phase', 'model', 'usage', 'elapsed_ms'} for d in entries)
    asyncio.run(run())


def test_hint_is_turn_scoped_omits_reminders_and_does_not_mutate_stale_turns():
    async def run():
        entries = []
        judge = Judge(.99)
        agent = SimpleNamespace(
            runtime=SimpleNamespace(should_stop=False), _hint_tools=TOOLS,
            _decision_client=judge, _record_semantic_usage=entries.append)
        msg = SimpleNamespace(
            role='user', content='Group cases.jsonl\n<system-reminder>Other text</system-reminder>')
        apply = LLMAgent._attach_semantic_hint
        await apply(agent, [msg])
        await apply(agent, [msg])
        assert len(judge.requests) == 1
        assert judge.requests[0].state['request'] == 'Group cases.jsonl'
        assert msg.content.count('[Available tools]') == 1
        msg.content = 'Read the transcript in notes.jsonl'
        msg.delivery = 'steer'
        await apply(agent, [msg])
        assert len(judge.requests) == 1
        msg.delivery = None
        judge.callback = lambda: setattr(msg, 'content', 'Replaced')
        await apply(agent, [msg])
        assert msg.content == 'Replaced'
        msg.content = 'Read src/'
        judge.callback = lambda: setattr(agent.runtime, 'should_stop', True)
        await apply(agent, [msg])
        assert msg.content == 'Read src/'
        agent._rollback_messages = []
        agent.runtime.should_stop = False
        await apply(agent, [msg])
        assert len(judge.requests) == 3
    asyncio.run(run())
