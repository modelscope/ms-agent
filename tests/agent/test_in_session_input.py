"""Exercise the SDK boundaries, including arrivals during asynchronous hooks/tools."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from omegaconf import OmegaConf

from ms_agent.agent.llm_agent import LLMAgent
from ms_agent.hooks.events import HookResult
from ms_agent.llm.utils import Message
from ms_agent.session.input_controller import SessionInputController
from ms_agent.session.session_log import SessionLog


async def agent_for(tmp_path):
    c = SessionInputController(SessionLog(tmp_path, session_key='boundaries'))
    async def prepare(request):
        return {'prompt': request['message']['content'], 'attachments': []}
    async def send(text, mode='steer'):
        return await c.accept(text, {'message': {'role': 'user', 'content': text}},
                              prepare, mode, c.active_turn)
    await send('initial', 'queue')
    c.start_next()
    c.append_message({'role': 'user', 'content': 'initial'})
    agent = LLMAgent.__new__(LLMAgent)
    agent._input_controller = c
    agent.session_log = c.log
    agent.runtime = SimpleNamespace(should_stop=False, round=1)
    agent.config = OmegaConf.create({'generation_config': {'stream': False, 'stream_output': False}})
    agent._event_sink = SimpleNamespace(emit=Mock())
    agent._hook_runtime = None
    agent._attach_memory_recall = AsyncMock()
    agent.loop_callback = AsyncMock()
    agent.add_memory = AsyncMock()
    agent._checkpoint_state = Mock(return_value={})
    agent.task_manager = None
    agent.load_cache = False
    agent.tool_manager = SimpleNamespace(get_tools=AsyncMock(return_value=[]))
    agent.on_generate_response = AsyncMock()
    agent.on_tool_call = AsyncMock()
    agent.save_history = Mock()
    agent.log_output = Mock()
    agent._record_image_deliveries = Mock()
    agent.handle_new_response = lambda messages, response: messages.append(response)
    return agent, c, send


@pytest.mark.asyncio
async def test_steer_during_stop_hook_keeps_same_task_open(tmp_path):
    agent, c, send = await agent_for(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    async def stop(**kwargs):
        entered.set()
        await release.wait()
        return HookResult(action='allow')
    agent._hook_runtime = SimpleNamespace(is_empty=False, run_stop=stop)
    rows = [Message(role='assistant', content='old final')]
    turn = c.active_turn
    task = asyncio.create_task(agent.after_tool_call(rows))
    await entered.wait()
    await send('correction')
    release.set()
    await task
    assert rows[-1].content == 'correction'
    assert c.active_turn == turn and not agent.runtime.should_stop
    agent.loop_callback.assert_awaited_once_with('after_tool_call', rows)
    agent.add_memory.assert_not_called()
    rows.append(Message(role='assistant', content='revised final'))
    await agent.after_tool_call(rows)
    assert c.active_turn is None and agent.runtime.should_stop
    agent.add_memory.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('promote', [False, True])
async def test_steer_skips_declared_but_unstarted_calls_with_balanced_results(tmp_path, promote):
    agent, c, send = await agent_for(tmp_path)
    response = Message(role='assistant', tool_calls=[
        {'id': f'write-{i}', 'tool_name': 'write_file', 'arguments': '{}'} for i in range(2)])
    async def generate(*args):
        await send('do not write', 'queue' if promote else 'steer')
        if promote:
            c.promote('do not write', 1, c.active_turn)
        return response
    agent._generate_response = generate
    agent.parallel_tool_call = AsyncMock()
    rows = [Message(role='user', content='initial')]
    outputs = [part async for part in LLMAgent.step.__wrapped__(agent, rows)]
    rows = outputs[-1]
    agent.parallel_tool_call.assert_not_called()
    results = [row for row in rows if row.role == 'tool']
    assert [row.tool_call_id for row in results] == ['write-0', 'write-1']
    assert all(row.is_error and row.execution_status == 'skipped' for row in results)
    await agent.after_tool_call(rows)
    assert rows[-1].content == 'do not write'
    assert c.active_turn is not None


@pytest.mark.asyncio
async def test_started_tool_batch_finishes_before_multiple_steers(tmp_path):
    agent, c, send = await agent_for(tmp_path)
    agent._generate_response = AsyncMock(return_value=Message(role='assistant', tool_calls=[
        {'id': 'started', 'tool_name': 'shell', 'arguments': '{}'}]))
    entered, release = asyncio.Event(), asyncio.Event()
    async def tools(rows):
        entered.set()
        await release.wait()
        rows.append(Message(role='tool', tool_call_id='started', content='real output'))
        return rows
    agent.parallel_tool_call = tools
    async def step():
        return [part async for part in LLMAgent.step.__wrapped__(
            agent, [Message(role='user', content='initial')])][-1]
    task = asyncio.create_task(step())
    await entered.wait()
    await send('first update')
    await send('second update')
    assert not task.done()
    release.set()
    rows = await task
    await agent.after_tool_call(rows)
    assert [row.content for row in rows[-3:]] == ['real output', 'first update', 'second update']
    assert [row['content'] for row in c.log.get_all_messages() if row['role'] == 'user'] == [
        'initial', 'first update', 'second update']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['steer', 'promote'])
async def test_ready_inputs_share_one_model_request_with_original_attachments(tmp_path, mode):
    agent, c, send = await agent_for(tmp_path)
    originals = []
    for identity in ['first', 'second', 'third']:
        request = {'message': {'role': 'user', 'content': identity,
                              'files': [{'name': identity, 'path': f'{identity}.png'}]}}
        prepared = {'prompt': f'expanded {identity}',
                    'attachments': [{'path': f'{identity}.png'}],
                    'hook_attachments': [{'type': 'hook_additional_context',
                                          'hook_event': 'UserPromptSubmit',
                                          'tool_call_id': None, 'content': f'hook {identity}'}],
                    'marker': {'original_text': identity, 'skill_ids': [identity]}}
        item = await c.accept(identity, request, AsyncMock(return_value=prepared),
                              'steer' if mode == 'steer' else 'queue', c.active_turn)
        if mode == 'promote':
            c.promote(identity, item['revision'], c.active_turn)
        originals.append((request, prepared))
    rows = [Message(role='assistant', content='previous answer')]
    snapshots = []
    async def generate(messages, tools):
        snapshots.append(list(messages))
        return Message(role='assistant', content='combined answer')
    agent._generate_response = generate
    outputs = [part async for part in LLMAgent.step.__wrapped__(agent, rows)]
    assert len(snapshots) == 1
    delivered = [row for row in snapshots[0] if getattr(row, 'input_id', None)]
    assert [row.input_id for row in delivered] == ['first', 'second', 'third']
    assert [row.content for row in delivered] == [f'expanded {i}' for i in ['first', 'second', 'third']]
    assert [row.attachments for row in delivered] == [prepared['attachments'] for _, prepared in originals]
    assert all(any(f'hook {i}' in str(row.content) for row in snapshots[0])
               for i in ['first', 'second', 'third'])
    assert [row['input_id'] for row in c.log.get_all_messages()
            if row.get('input_id') in ['first', 'second', 'third']] == ['first', 'second', 'third']
    for identity, (request, prepared) in zip(['first', 'second', 'third'], originals):
        assert c.inputs[identity]['request'] == request
        assert c.inputs[identity]['prepared'] == prepared
    assert c.pending() == []
    assert [call.args[0].input_id for call in agent._event_sink.emit.call_args_list
            if hasattr(call.args[0], 'input_id')] == ['first', 'second', 'third']
    assert await agent._consume_steering(outputs[-1]) is False


@pytest.mark.asyncio
async def test_ready_queued_inputs_use_separate_model_requests(tmp_path):
    agent, c, send = await agent_for(tmp_path)
    assert c.finish()
    identities = ['first', 'second', 'third']
    for identity in identities:
        await send(identity, 'queue')
    snapshots = []
    async def generate(messages, tools):
        snapshots.append([row.content for row in messages if row.role == 'user'])
        return Message(role='assistant', content='individual answer')
    agent._generate_response = generate
    rows = [Message(role='user', content='initial')]
    turns = []
    for identity in identities:
        item = c.start_next()
        assert item['input_id'] == identity
        turns.append(c.active_turn)
        message = Message(role='user', content=item['prepared']['prompt'])
        agent._prepare_controlled_input([message])
        agent._append_session_message(message)
        rows.append(message)
        outputs = [part async for part in LLMAgent.step.__wrapped__(agent, rows)]
        rows = outputs[-1]
        agent._append_session_message(rows[-1])
        assert c.take_steering() == [] and c.finish()
    assert snapshots == [
        ['initial', 'first'],
        ['initial', 'first', 'second'],
        ['initial', 'first', 'second', 'third'],
    ]
    assert len(set(turns)) == 3
    assert c.start_next() is None and c.pending() == []
    assert [row['input_id'] for row in c.log.get_all_messages()
            if row['role'] == 'user'] == ['initial', *identities]


@pytest.mark.asyncio
async def test_inputs_arriving_during_recall_join_the_same_model_request(tmp_path):
    agent, c, send = await agent_for(tmp_path)
    await send('first')
    entered, release = asyncio.Event(), asyncio.Event()
    async def recall(messages):
        if messages[-1].content == 'first':
            entered.set()
            await release.wait()
    agent._attach_memory_recall = recall
    agent._generate_response = AsyncMock(return_value=Message(role='assistant', content='combined'))
    async def step():
        return [part async for part in LLMAgent.step.__wrapped__(
            agent, [Message(role='user', content='initial')])][-1]
    task = asyncio.create_task(step())
    await asyncio.wait_for(entered.wait(), 1)
    await send('second')
    await send('third')
    agent._generate_response.assert_not_called()
    release.set()
    rows = await asyncio.wait_for(task, 1)
    agent._generate_response.assert_awaited_once()
    assert [row.content for row in rows if row.role == 'user'] == ['initial', 'first', 'second', 'third']
    assert c.pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['callback', 'tools'])
async def test_inputs_arriving_during_step_preparation_join_the_next_request(tmp_path, boundary):
    agent, c, send = await agent_for(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    async def wait(*args):
        entered.set()
        await release.wait()
        return []
    if boundary == 'callback':
        agent.on_generate_response = wait
    else:
        agent.tool_manager.get_tools = wait
    agent._generate_response = AsyncMock(return_value=Message(role='assistant', content='combined'))
    async def step():
        return [part async for part in LLMAgent.step.__wrapped__(
            agent, [Message(role='user', content='initial')])][-1]
    task = asyncio.create_task(step())
    await asyncio.wait_for(entered.wait(), 1)
    await send('first')
    await send('second')
    release.set()
    rows = await asyncio.wait_for(task, 1)
    agent._generate_response.assert_awaited_once()
    assert [row.content for row in rows if row.role == 'user'] == ['initial', 'first', 'second']
    assert c.pending() == []


@pytest.mark.asyncio
async def test_steering_does_not_break_unresolved_tool_pairs(tmp_path):
    agent, c, send = await agent_for(tmp_path)
    await send('correction')
    rows = [Message(role='assistant', tool_calls=[
        {'id': 'unstarted', 'tool_name': 'write_file', 'arguments': '{}'}])]
    assert await agent._consume_steering(rows) is False
    assert len(rows) == 1 and c.inputs['correction']['state'] == 'pending'


@pytest.mark.asyncio
async def test_retry_keeps_inputs_consumed_during_request_preparation(tmp_path):
    agent, c, send = await agent_for(tmp_path)
    async def prepare(messages):
        await send('first')
        await send('second')
    agent.on_generate_response = prepare
    snapshots = []
    async def generate(messages, tools):
        snapshots.append([row.content for row in messages if row.role == 'user'])
        if len(snapshots) == 1:
            raise RuntimeError('temporary model failure')
        return Message(role='assistant', content='combined answer')
    agent._generate_response = generate
    rows = [Message(role='user', content='initial')]
    with pytest.raises(RuntimeError, match='temporary model failure'):
        async for _ in LLMAgent.step.__wrapped__(agent, rows):
            pass
    assert [row.content for row in rows] == ['initial', 'first', 'second']
    outputs = [part async for part in LLMAgent.step.__wrapped__(agent, rows)]
    assert snapshots == [['initial', 'first', 'second']] * 2
    assert outputs[-1][-1].content == 'combined answer'
    assert [row['input_id'] for row in c.log.get_all_messages()] == ['initial', 'first', 'second']
    assert c.pending() == []


def configure_run_loop(agent):
    agent._resolve_interactive = Mock(return_value=False)
    for name in ['register_callback_from_config', 'prepare_llm', 'prepare_runtime',
                 '_release_skill_usage', '_init_session_log', '_schedule_add_memory_after_task']:
        setattr(agent, name, Mock())
    for name in ['_acquire_skill_usage', 'prepare_tools', 'prepare_skills', 'load_memory',
                 'prepare_rag', 'prepare_knowledge_search', 'update_context_snapshot',
                 '_hold_turn_until_llm_ready', 'on_task_end', 'cleanup_tools']:
        setattr(agent, name, AsyncMock())
    async def unchanged(messages):
        return messages
    agent._ensure_llm_ready = unchanged
    agent.condense_memory = unchanged
    agent.read_history = lambda messages: (agent.config, agent.runtime, messages)
    agent._apply_pending_rollback = lambda messages: messages
    agent.llm = SimpleNamespace(_setup_stub=False)
    agent.tool_manager.extra_tools = []
    agent._skill_runtime = None
    agent.context_assembler = None
    agent._on_user_turn = None
    agent.memory_tools = []
    agent.tag = 'batch-test'
    agent.step = lambda messages: LLMAgent.step.__wrapped__(agent, messages)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'error', 'cancel'])
async def test_complete_loop_persists_batch_once_and_seals_failures(tmp_path, outcome):
    from ms_agent.hooks.context import condense_hook_attachments_for_llm
    from ms_agent.session.context_assembler import _dicts_to_messages
    agent, c, send = await agent_for(tmp_path)
    configure_run_loop(agent)
    originals = []
    async def submit(messages):
        for identity in ['first', 'second', 'third']:
            prepared = {'prompt': identity, 'attachments': [{'path': f'{identity}.png'}],
                        'hook_attachments': [{'type': 'hook_additional_context',
                                              'hook_event': 'UserPromptSubmit',
                                              'tool_call_id': None, 'content': f'hook {identity}'}]}
            request = {'message': {'role': 'user', 'content': identity}}
            await c.accept(identity, request, AsyncMock(return_value=prepared), 'steer', c.active_turn)
            originals.append(prepared)
    agent.on_generate_response = submit
    entered = asyncio.Event()
    snapshots = []
    async def generate(messages, tools):
        snapshots.append(list(messages))
        entered.set()
        if outcome == 'error':
            raise RuntimeError('model failed')
        if outcome == 'cancel':
            await asyncio.Event().wait()
        return Message(role='assistant', content='combined answer')
    agent._generate_response = generate
    async def run():
        return [part async for part in agent.run_loop([Message(role='user', content='initial')])]
    task = asyncio.create_task(run())
    if outcome == 'cancel':
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome == 'error':
        with pytest.raises(RuntimeError, match='model failed'):
            await task
    else:
        await task
    assert len(snapshots) == 1
    rows = c.log.get_all_messages()
    users = [row for row in rows if row['role'] == 'user']
    assert [row['input_id'] for row in users] == ['initial', 'first', 'second', 'third']
    assert [row['content'] for row in users] == ['initial', 'first', 'second', 'third']
    assert [row['attachments'] for row in users[1:]] == [prepared['attachments'] for prepared in originals]
    assert [row['hook_attachments'] for row in users[1:]] == [prepared['hook_attachments'] for prepared in originals]
    replay = condense_hook_attachments_for_llm(_dicts_to_messages(rows))
    for identity in ['first', 'second', 'third']:
        assert sum(f'hook {identity}' in str(row.content) for row in replay) == 1
    assert rows[-1]['role'] == 'assistant'
    if outcome == 'success':
        assert rows[-1]['content'] == 'combined answer' and c.active_turn is None
    else:
        assert rows[-1]['interrupted' if outcome == 'cancel' else 'errored']
    assert c.pending() == []
    restored = SessionInputController(c.log)
    assert restored.pending() == []
    assert sum(row['role'] == 'user' for row in restored.log.get_all_messages()) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['legacy', 'promoted'])
@pytest.mark.parametrize('reason', ['', 'RuntimeError: failed initialization'])
async def test_failed_prepared_steering_never_delivers_raw_prompt(tmp_path, source, reason):
    agent, c, send = await agent_for(tmp_path)
    request = {'message': {'role': 'user', 'content': '/writer inspect'}}
    prepared = {'prompt': '/writer inspect', 'initialization_error': reason,
                'marker': {'original_text': '/writer inspect', 'skill_ids': ['writer']}}
    await c.accept('failed', request, AsyncMock(return_value=prepared), 'queue')
    if source == 'legacy':
        # Model a journal admitted before preparation validation existed, not
        # a new steering admission (which now rejects the failed preparation).
        item = c.inputs['failed']
        item.update(delivery='steer', target_turn_id=c.active_turn)
        c._record(item)
    records = list(c.log.records())
    rows = [Message(role='assistant', content='previous answer')]
    with pytest.raises(ValueError) as exc:
        if source == 'promoted':
            c.promote('failed', 1, c.active_turn)
        else:
            await agent._consume_steering(rows)
    assert str(exc.value) == reason
    assert [m.content for m in rows] == ['previous answer']
    assert c.inputs['failed']['state'] == 'pending'
    assert c.log.records() == records
    agent._attach_memory_recall.assert_not_awaited()
    agent._event_sink.emit.assert_not_called()
    restored = SessionInputController(SessionLog(tmp_path, session_key='boundaries'))
    assert restored.inputs['failed']['prepared'] == prepared
    assert restored.inputs['failed']['state'] == 'pending'
    assert restored.inputs['failed']['held'] == 'restart'
    assert [m['content'] for m in restored.log.get_all_messages()
            if m['role'] == 'user'] == ['initial']


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['global', 'project', 'structured', 'path'])
@pytest.mark.parametrize('outcome', ['success', 'error', 'cancel'])
async def test_sdk_turn_leases_referenced_managed_sources_until_exit(
        tmp_path, monkeypatch, source, outcome):
    import subprocess
    import sys
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management.models import SkillManagementError
    from ms_agent.skill.management.usage import skill_mutation

    home = tmp_path / 'home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home))
    project = tmp_path / 'project'
    tree = tmp_path / 'other-project' / '.ms_agent' / 'skills'
    external = tmp_path / 'external' / 'skills'
    manager = SkillsConfigManager(str(home))
    agent, c, send = await agent_for(tmp_path)
    configure_run_loop(agent)
    agent.config.output_dir = str(project)
    if source in ('global', 'project'):
        manager.add_source(str(tree), scope=source,
                           project_path=str(project) if source == 'project' else None)
        agent.config.skills = {'sources': [{'type': 'local', 'path': str(external)}]}
    elif source == 'structured':
        agent.config.skills = {'sources': [{'type': 'local', 'path': str(tree)},
                                          {'type': 'local', 'path': str(external)}]}
    else:
        agent.config.skills = {'path': [str(tree), str(external)]}
    agent._acquire_skill_usage = LLMAgent._acquire_skill_usage.__get__(agent)
    agent._release_skill_usage = LLMAgent._release_skill_usage.__get__(agent)
    entered, release = asyncio.Event(), asyncio.Event()
    async def generate(messages, tools):
        entered.set()
        await release.wait()
        if outcome == 'error':
            raise RuntimeError('fixture model failed')
        return Message(role='assistant', content='answer')
    agent._generate_response = generate
    async def run():
        return [part async for part in agent.run_loop([Message(role='user', content='initial')])]
    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        lease = agent._skill_usage
        assert tree.resolve() in lease.trees and lease.files
        assert not (external.parent / 'skill-state').exists()
        with pytest.raises(SkillManagementError) as error:
            with skill_mutation(tree):
                pass
        assert error.value.code == 'SKILL_BUSY'
        # A separate process must also see the OS lease while the SDK awaits.
        check = subprocess.run([sys.executable, '-c',
            'import sys; from pathlib import Path; '
            'from ms_agent.skill.management.usage import skill_mutation; '
            'from ms_agent.skill.management.models import SkillManagementError; '
            '\ntry:\n with skill_mutation(Path(sys.argv[1])): pass'
            '\nexcept SkillManagementError as exc:\n sys.exit(0 if exc.code == "SKILL_BUSY" else 2)'
            '\nelse: sys.exit(3)', str(tree)], capture_output=True, text=True, timeout=10)
        assert check.returncode == 0, check.stderr
        if outcome == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            if outcome == 'error':
                with pytest.raises(RuntimeError, match='fixture model failed'):
                    await task
            else:
                await task
        assert agent._skill_usage is None and not lease.files
        assert not list(tree.parent.glob('skill-state/readers/*.lease'))
        with skill_mutation(tree):
            pass
        assert not (external.parent / 'skill-state').exists()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancellations', [1, 2])
async def test_sdk_cancelled_skill_admission_releases_explicit_tree_lease(
        tmp_path, monkeypatch, cancellations):
    import threading
    from ms_agent.skill.management import usage
    from ms_agent.skill.management.models import SkillManagementError

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    tree = tmp_path / 'other-project' / '.ms_agent' / 'skills'
    agent = LLMAgent.__new__(LLMAgent)
    agent.config = OmegaConf.create({'output_dir': str(tmp_path / 'project'),
                                    'skills': {'sources': [{'type': 'local', 'path': str(tree)}]}})
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    original_enter = usage.SkillUseLease._enter_trees
    leases = []
    def enter(lease):
        original_enter(lease)
        leases.append(lease)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return lease
    monkeypatch.setattr(usage.SkillUseLease, '_enter_trees', enter)
    task = asyncio.create_task(agent._acquire_skill_usage())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for _ in range(cancellations):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        with pytest.raises(SkillManagementError) as error:
            with usage.skill_mutation(tree):
                pass
        assert error.value.code == 'SKILL_BUSY'
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not getattr(agent, '_skill_usage', None) and not leases[0].files
        with usage.skill_mutation(tree):
            pass
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


def test_manager_aware_lease_keeps_explicit_trees_inside_scope_gates(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management import usage
    from ms_agent.skill.management.models import SkillManagementError

    manager = SkillsConfigManager(str(tmp_path / 'home'))
    explicit = tmp_path / 'explicit' / '.ms_agent' / 'skills'
    configured = tmp_path / 'configured' / '.ms_agent' / 'skills'
    external = tmp_path / 'external' / 'skills'
    manager.add_source(str(configured))
    gated = []
    original_read = usage.skill_read
    @contextmanager
    def read(trees):
        gated.append(set(trees))
        with original_read(trees):
            yield
    monkeypatch.setattr(usage, 'skill_read', read)
    with usage.SkillUseLease(trees=[explicit], manager=manager,
                             input_paths=[configured / 'writer', external]) as lease:
        assert {explicit, configured} <= set(lease.trees)
        assert gated and all({explicit, configured} <= trees for trees in gated)
        for tree in (explicit, configured):
            with pytest.raises(SkillManagementError) as error:
                with usage.skill_mutation(tree):
                    pass
            assert error.value.code == 'SKILL_BUSY'
        assert not (external.parent / 'skill-state').exists()
    for tree in (explicit, configured):
        with usage.skill_mutation(tree):
            pass
