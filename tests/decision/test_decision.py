import asyncio
import json

import httpx
import pytest
from omegaconf import OmegaConf

from ms_agent.config.decision import DEFAULTS, DecisionSettings, profile
from ms_agent.config.model_settings import ModelSettingsManager
from ms_agent.decision.client import SystemOneClient
from ms_agent.decision.evidence import evidence
from ms_agent.decision.types import DecisionCapabilities, DecisionError, DecisionRequest, DecisionResponse
from ms_agent.decision.supervisor import DecisionSupervisor
from ms_agent.project.session import ExecutionModeLocked, SessionManager
from ms_agent.project.types import Project
from ms_agent.session.context_assembler import ContextAssembler
from ms_agent.session.session_log import SessionLog
from ms_agent.session.strategies.decision_compactor import DecisionContextCompactor, ContextBudgetExceeded
from ms_agent.tools.context_read import ContextReadTool


class Judge:
    capabilities = DecisionCapabilities()

    def __init__(self, p=0, fail=False, gate=None):
        self.p, self.fail, self.gate = p, fail, gate
        self.calls = []

    async def decide(self, request, **kwargs):
        self.calls.append(request)
        if self.gate:
            await self.gate.wait()
        if self.fail:
            raise DecisionError('unavailable')
        return DecisionResponse({
            key: {'type': 'noul', 'noul': self.p} for key in request.questions
        })


class Summarizer:

    def __init__(self, response='Task and verification retained.'):
        self.response, self.calls = response, []

    def generate(self, messages, **kwargs):
        from ms_agent.llm.utils import Message
        self.calls.append(messages)
        return Message(role='assistant', content=self.response)


def append_tool(log, call_id, content, *, name='read', args=None):
    log.append({'role': 'assistant', 'content': '', 'tool_calls': [{
        'id': call_id, 'tool_name': name, 'arguments': json.dumps(args or {})
    }]})
    return log.append({'role': 'tool', 'name': name, 'tool_call_id': call_id,
                       'content': content})


def log_fixture(tmp_path, size=3000, *, count=3, extra_line=None):
    log = SessionLog(str(tmp_path), session_key='test')
    log.append({'role': 'system', 'content': 'Follow the user requirements.'})
    log.append({'role': 'user', 'content': 'Fix the bug and verify the regression test.'})
    for i in range(count):
        content = f'UNIQUE_SOURCE_{i} ' + 'x' * size
        if extra_line and i == 4:
            content += '\n' + extra_line
        append_tool(log, f'c{i}', content)
    return log


def compactor(log, judge, summary=None, *, flush=None):
    strategy = DecisionContextCompactor(
        summary or Summarizer(), client=judge, options={'protect_recent_groups': 1}, log=log)
    return ContextAssembler(log, [strategy], {
        'context_limit': 3000, 'reserved_buffer': 500
    }, memory_flush_callback=flush)


@pytest.mark.asyncio
async def test_selection_skips_summary_and_recovers_original(tmp_path):
    log = log_fixture(tmp_path)
    judge, summary = Judge(), Summarizer()
    assembler = compactor(log, judge, summary)
    await assembler.aassemble()
    assert len(judge.calls) == 1
    assert not summary.calls
    assert len(log.get_compaction_events()) == 1
    visible = log.get_visible_messages()
    previews = [r for r in visible if r.get('decision_preview')]
    assert len(previews) == 2
    row = previews[0]
    tool = ContextReadTool(OmegaConf.create({}), log)
    result = json.loads(await tool.call_tool(
        'context',
        tool_name='context_read',
        tool_args={
            'ref': f"ctx:{row['origin_seq']}:{row['tool_call_id']}",
            'limit': 8000
        }))
    assert result['content'].startswith('UNIQUE_SOURCE_0')
    assert len(result['content']) > 3000
    restored = SessionLog(str(tmp_path), session_key='test')
    assert any(
        r.get('decision_preview') for r in restored.get_visible_messages())


@pytest.mark.asyncio
async def test_failed_summary_is_bounded(tmp_path):
    log = log_fixture(tmp_path, size=4000)
    summary = Summarizer('')
    assembler = compactor(log, Judge(fail=True), summary)
    for _ in range(2):
        with pytest.raises(ContextBudgetExceeded):
            await assembler.aassemble()
    assert len(summary.calls) <= 2
    assert not log.get_compaction_events()


@pytest.mark.asyncio
async def test_changed_snapshot_does_not_commit(tmp_path):
    log = log_fixture(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    class Pending(Judge):
        async def decide(self, request, **kwargs):
            started.set()
            return await super().decide(request, **kwargs)

    task = asyncio.create_task(compactor(log, Pending(gate=release)).aassemble())
    await asyncio.wait_for(started.wait(), timeout=2)
    log.append({'role': 'user', 'content': 'Changed task'})
    release.set()
    await task
    assert not log.get_compaction_events()


@pytest.mark.parametrize('known_call', [True, False])
def test_only_a_matching_retry_resolves_failure(tmp_path, known_call):
    log = SessionLog(tmp_path, 'failures')
    log.append({'role': 'user', 'content': 'Repair'})
    for key, code in [('failure', 1), ('retry', 0)]:
        content = json.dumps({'exit_code': code})
        if known_call:
            append_tool(log, key, content, name='check')
        else:
            log.append({'role': 'tool', 'name': 'check', 'tool_call_id': key, 'content': content})
        assert bool(evidence(log.records()).unresolved) == (code == 1 or not known_call)


@pytest.fixture
def settings(tmp_path):
    ModelSettingsManager(tmp_path).add_provider(
        'fixture', api_key='private-test-key', base_url='https://example.test/v1', models=['chat'])
    settings = DecisionSettings(tmp_path)
    settings.update(decision={'provider': 'fixture', 'model': 'decision-model'})
    return settings


def test_credentials_stay_out_of_snapshots_and_bound_to_the_endpoint(settings, tmp_path, monkeypatch):
    from ms_agent.config.secrets import contains_ciphertext

    assert contains_ciphertext(json.loads(settings.path.read_text()))
    frozen = settings.snapshot()
    assert 'api_key' not in frozen
    providers = ModelSettingsManager(tmp_path)
    opened = []
    monkeypatch.setattr('ms_agent.decision.client.SystemOneClient',
                        lambda **kw: opened.append((kw['base_url'], kw['api_key'])))
    settings.client(frozen)
    providers.patch_provider('fixture', api_key='rotated-test-key')
    settings.client(frozen)
    providers.patch_provider('fixture', base_url='https://new.example.test/v1',
                             api_key='replacement-test-key')
    with pytest.raises(ValueError, match='endpoint'):
        settings.client(frozen)
    settings.client(settings.snapshot())
    assert opened == [('https://example.test/v1', 'private-test-key'),
                      ('https://example.test/v1', 'rotated-test-key'),
                      ('https://new.example.test/v1', 'replacement-test-key')]


def test_mode_lock_and_default_isolation(tmp_path, settings):
    manager = SessionManager(
        Project('p', 'p', str(tmp_path / 'work')), base_dir=tmp_path)
    first = manager.create()
    manager.set_execution_mode(first.id, 'decision')
    second = manager.create()
    manager.set_execution_mode(second.id, 'standard')
    frozen = manager.prepare_execution(first.id)
    assert frozen.execution_mode == 'decision'
    assert 'private-test-key' not in json.dumps(frozen.execution_profile)
    assert settings.get()['default_execution_mode'] == 'standard'
    with pytest.raises(ExecutionModeLocked):
        manager.set_execution_mode(first.id, 'standard')
    manager.set_execution_mode(first.id, 'decision')
    assert settings.get()['default_execution_mode'] == 'standard'
    with pytest.raises(ValueError):
        manager.update(first.id, execution_mode='standard')


@pytest.mark.parametrize('patch', [
    {'context': {'target_ratio': .99}}, {'supervision': {'max_reflections': -1}},
    {'protocol': 'chat'}, {'policy_version': 'v3'}, {'retrieval': {'enabled': True}},
    {'model': 'sk-' + '5zuyM2Qi' * 4},
    {'policy_version': 'v2', 'retrieval': {'concurrency': True}},
    {'policy_version': 'v2', 'retrieval': {'task_hint': 'no'}},
])
def test_invalid_configuration(patch):
    with pytest.raises(ValueError):
        profile(patch)


def test_all_unresolved_errors_protected_when_decision_coverage_is_bounded(tmp_path):
    log = SessionLog(tmp_path, 'failures')
    log.append({'role': 'user', 'content': 'Repair all checks'})
    seqs = {append_tool(log, str(i), '{"return_code": 1}', name='check', args={'index': i})
            for i in range(14)}
    snapshot = evidence(log.records())
    assert not snapshot.covered
    assert snapshot.protected_seqs == seqs
    assert len(snapshot.state()['evidence']) <= 20


def test_internal_feedback_is_one_task_and_only_accepted_reply_is_forkable(
        tmp_path):
    from ms_agent.session.replay import fork_points
    log = SessionLog(tmp_path, 'feedback')
    user = log.append({'role': 'user', 'content': 'Fix and test'})
    log.append({'role': 'assistant', 'content': 'Done too early'})
    log.append({
        'role': 'user',
        'content': 'Verify first',
        'decision_feedback': True
    })
    assert not fork_points(log.records(), require_checkpoint=False)
    assert evidence(log.records()).task_id == str(user)
    final = log.append({'role': 'assistant', 'content': 'Verified now'})
    log.record_turn_checkpoint(2)
    assert [p.assistant_seq for p in fork_points(log.records())] == [final]


@pytest.mark.asyncio
async def test_cancel_during_memory_flush_leaves_no_committed_view(tmp_path):
    log = log_fixture(tmp_path)
    started = asyncio.Event()

    async def flush(_):
        started.set()
        await asyncio.Event().wait()

    assembler = compactor(log, Judge(), flush=flush)
    task = asyncio.create_task(assembler.aassemble())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(
        r.get('_type') == 'compaction_commit' for r in log.records())


def test_capacity_errors_are_not_retried():
    from ms_agent.utils.llm_utils import is_retryable_error
    assert not is_retryable_error(
        ContextBudgetExceeded('Protected input cannot fit'))


@pytest.mark.asyncio
async def test_client_deadline_cancels_transport():
    cancelled = asyncio.Event()

    async def handler(_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client = SystemOneClient(
        base_url='https://example.test/v1',
        api_key='test',
        model='test',
        transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(DecisionError, match='timed out'):
            request = DecisionRequest({}, {'q': {'type': 'noul', 'instructions': 'Done?'}})
            await client.decide(request, timeout=.02)
        assert cancelled.is_set()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_cancel_summary_interrupts_stream_and_closes_late_result():
    import threading
    opening, release, closed = (threading.Event() for _ in range(3))

    class Stream:

        def __iter__(self):
            try:
                yield from ()
            finally:
                self.close()

        def close(self):
            closed.set()

    class SlowModel:

        def generate(self, *args, **kwargs):
            opening.set()
            release.wait(2)
            return Stream()

        def interrupt(self):
            release.set()

    rows = [{'role': 'assistant', 'content': 'old ' * 2000}]
    task = asyncio.create_task(DecisionContextCompactor(SlowModel()).aapply(
        rows, rows, {'input_limit': 4000, 'output_reserve': 500, 'force_summary': True}))
    assert await asyncio.to_thread(opening.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(closed.wait, 2)


@pytest.mark.asyncio
async def test_review_precedes_memory_checkpoint_and_waiting(tmp_path):
    from unittest.mock import AsyncMock
    from ms_agent.agent.llm_agent import LLMAgent
    from ms_agent.agent.runtime import Runtime
    from ms_agent.llm.utils import Message
    from ms_agent.session.replay import fork_points
    log = log_fixture(tmp_path, size=20)
    log.append({'role': 'assistant', 'content': 'Everything is finished.'})
    agent = LLMAgent.__new__(LLMAgent)
    agent.session_log, agent.runtime = log, Runtime(round=2)
    agent.callbacks, agent.max_chat_round = [], 10
    agent._hook_runtime = None
    agent._decision_supervisor = DecisionSupervisor(
        Judge(p=1), DEFAULTS['supervision'], log)
    agent.add_memory, agent.loop_callback = AsyncMock(), AsyncMock()
    messages = ContextAssembler(log).assemble()
    await agent.after_tool_call(messages)
    assert messages[-1]._decision_feedback
    agent.add_memory.assert_not_called()
    assert not fork_points(log.records())
    log.append(agent._msg_to_dict(messages[-1]))
    messages.append(
        Message(
            role='assistant',
            content='Rechecked; cannot proceed without access.'))
    log.append(agent._msg_to_dict(messages[-1]))
    await agent.after_tool_call(messages)
    assert agent.runtime.should_stop
    agent.add_memory.assert_awaited_once()
    assert len(fork_points(log.records())) == 1


@pytest.mark.asyncio
async def test_pending_rollback_discards_completed_context_candidate(tmp_path):
    log = log_fixture(tmp_path)
    assembler = compactor(log, Judge())
    before = log.records()
    await assembler.aassemble(is_current=lambda: False)
    assert log.records() == before


@pytest.mark.asyncio
async def test_import_without_original_ids_preserves_distinct_addresses(tmp_path):
    from ms_agent.agent.llm_agent import LLMAgent
    from ms_agent.session.context_assembler import _dicts_to_messages
    from ms_agent.session.session_log import source_seq
    source = log_fixture(tmp_path)
    imported = SessionLog(str(tmp_path), 'imported')
    for row in source.get_all_messages():
        raw = {k: v for k, v in row.items() if k != 'seq'}
        msg = _dicts_to_messages([raw])[0]
        fresh = LLMAgent._msg_to_dict(msg)
        assert 'origin_seq' not in fresh
        # Historical logs could contain a null property from conversion.
        imported.append({**fresh, 'origin_seq': None})

    snapshot = evidence(imported.records())
    assert snapshot.tool_round_count == 3
    assert len({e['id'] for e in snapshot.tools}) == 3
    assert source_seq({'_origin_seq': 0, 'seq': 7}) == 0
    assert source_seq({'_origin_seq': None, 'origin_seq': 0, 'seq': 7}) == 0
    assert source_seq({'_origin_seq': None, 'origin_seq': None, 'seq': 7}) == 7
    assembler = compactor(imported, Judge())
    await assembler.aassemble()
    assert imported.get_compaction_events()[-1]['strategy'] == 'decision_selection'
    previews = [m for m in imported.get_visible_messages() if m.get('decision_preview')]
    assert previews and all('ctx:None' not in p['content'] for p in previews)
    assert len({source_seq(p) for p in previews}) == len(previews)
