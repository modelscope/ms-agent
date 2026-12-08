"""The public input API and reconnect transport share one durable state."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.backends.ms_agent import conversations as module
from app.core.settings import settings


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path))
    monkeypatch.setattr(settings, 'ms_agent_llm_model', '')
    async def prepare(self, request):
        return {'prompt': request['message']['content']}
    monkeypatch.setattr(module.Conversation, 'prepare', prepare)
    monkeypatch.setattr(module.Conversation, 'kick', lambda self: None)
    from app.main import create_app
    with TestClient(create_app()) as client:
        yield client


def send(client, identity='one', session_id=None, content='hello'):
    return client.post('/api/chat/inputs', json={
        'input_id': identity, 'session_id': session_id,
        'message': {'role': 'user', 'content': content}})


def test_retry_of_first_input_reuses_session_and_acceptance(client):
    first = send(client).json()['data']
    retry = send(client).json()['data']
    assert retry['session_id'] == first['session_id']
    assert len(retry['pending']) == 1
    assert len(client.get('/api/sessions').json()['data']) == 1
    assert send(client, content='different').status_code == 409
    assert 'prepared' not in first['input']
    assert 'prepared' not in first['pending'][0]


def test_edit_withdraw_and_restart_agree_with_history(client):
    first = send(client).json()['data']
    sid = first['session_id']
    url = f'/api/chat/sessions/{sid}/inputs/one'
    body = {'revision': 1, 'request': {'message': {'role': 'user', 'content': 'edited'}}}
    assert client.patch(url, json=body).status_code == 200
    assert client.delete(url, params={'revision': 1}).status_code == 409
    assert client.get(f'/api/sessions/{sid}/messages').json()['data'] == []
    module.conversations.pop(sid)
    pending = client.get(f'/api/chat/sessions/{sid}/inputs').json()['data']['pending']
    assert pending[0]['request']['message']['content'] == 'edited'
    assert pending[0]['held'] == 'restart'
    assert client.delete(url, params={'revision': 2}).status_code == 200
    module.conversations.pop(sid)
    assert client.get(f'/api/chat/sessions/{sid}/inputs').json()['data']['pending'] == []


def test_mode_changes_only_affect_new_inputs_and_stale_target_conflicts(client):
    assert client.get('/api/agent-settings').json()['data']['follow_up_behavior'] == 'queue'
    first = send(client).json()['data']
    sid = first['session_id']
    c = module.get(sid).controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    assert send(client, 'queued', sid).status_code == 200
    before = client.get('/api/agent-settings').json()['data']
    changed = client.patch('/api/agent-settings', json={'follow_up_behavior': 'steer'}).json()['data']
    assert changed['default_memory_enabled'] == before['default_memory_enabled']
    assert send(client, 'stale', sid).status_code == 409
    steered = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'steered', 'expected_turn_id': c.active_turn,
        'message': {'role': 'user', 'content': 'correction'}}).json()['data']
    assert [item['delivery'] for item in steered['pending']] == ['queue', 'steer']
    assert client.patch('/api/agent-settings', json={'follow_up_behavior': 'unknown'}).status_code == 422


@pytest.mark.parametrize('phase', ['manual', 'auto', 'cleanup', 'resuming'])
def test_compaction_accepts_queue_but_blocks_steering(client, monkeypatch, phase):
    from app.backends.ms_agent.runtime import registry

    sid = send(client).json()['data']['session_id']
    c = module.get(sid).controller
    if phase == 'auto':
        c.start_next()
        c.append_message({'role': 'user', 'content': 'hello'})
    send(client, 'waiting', sid)
    client.patch('/api/agent-settings', json={'follow_up_behavior': 'steer'})
    rt = SimpleNamespace(
        context_task=Mock(done=lambda: False) if phase in ('manual', 'cleanup') else None,
        context_resuming=phase == 'resuming',
        agent=SimpleNamespace(context_operation={
            'status': 'running' if phase == 'auto' else 'cancelled' if phase == 'cleanup' else 'completed',
            'trigger': 'auto' if phase == 'auto' else 'manual'}))
    monkeypatch.setattr(registry, 'peek_exact', lambda _: rt)

    accepted = send(client, 'queued', sid)
    assert accepted.status_code == 200
    item = accepted.json()['data']['input']
    assert item['delivery'] == 'queue' and item['target_turn_id'] is None
    assert c.pending()[-1]['input_id'] == 'queued'
    assert client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'explicit-queue', 'delivery': 'queue',
        'message': {'role': 'user', 'content': 'queue'}}).status_code == 200
    before = c.pending()
    assert client.post(f'/api/chat/sessions/{sid}/inputs/waiting/promote', json={
        'revision': 1, 'expected_turn_id': c.active_turn}).status_code == 409
    assert client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'steer', 'delivery': 'steer',
        'expected_turn_id': c.active_turn,
        'message': {'role': 'user', 'content': 'insert'}}).status_code == 409
    assert c.pending() == before
    assert client.get('/api/agent-settings').json()['data']['follow_up_behavior'] == 'steer'
    assert client.delete(f'/api/chat/sessions/{sid}/inputs/queued', params={'revision': 1}).status_code == 200

    rt.context_task = None
    rt.context_resuming = False
    rt.agent.context_operation['status'] = 'completed'
    assert client.post(f'/api/chat/sessions/{sid}/inputs/waiting/promote', json={
        'revision': 1, 'expected_turn_id': c.active_turn}).status_code == 200


@pytest.mark.asyncio
async def test_cursor_replay_snapshot_fallback_and_viewer_cleanup(tmp_path, monkeypatch):
    from ms_agent.session.session_log import SessionLog
    log = SessionLog(tmp_path, session_key='transport')
    monkeypatch.setattr(module, 'sm_for', lambda project: SimpleNamespace(get_session_log=lambda session: log))
    monkeypatch.setattr(module.Conversation, '_history', lambda self: [])
    c = module.Conversation(SimpleNamespace(id='project', path=tmp_path), SimpleNamespace(id='session'))
    for i in range(2050):
        c.publish({'type': 'state', 'pending': [], 'running': False, 'turn_id': None})
    assert len(c.events) == 2048
    stale = c.subscribe(f'{c.epoch}:0')
    snapshot = json.loads((await anext(stale))['data'])
    assert snapshot['type'] == 'snapshot' and c.viewers == 1
    await stale.aclose()
    assert c.viewers == 0
    live = c.subscribe(snapshot['cursor'])
    c.publish({'type': 'begin', 'turn_id': 'next'})
    assert json.loads((await anext(live))['data'])['type'] == 'begin'
    await live.aclose()
    for _ in range(100):
        c._append_frame({'type': 'text', 'content': 'x', 'meta': {}})
    assert len(c.active_frames) == 1 and len(c.active_frames[0]['content']) == 100
    for i in range(100):
        c._append_frame({'type': 'thought', 'content': 'y', 'meta': {'block': 1, 'elapsed_ms': i}})
        c._append_frame({'type': 'turn', 'content': '', 'meta': {'elapsed_ms': i}})
    assert len(c.active_frames) == 2 and len(c.active_frames[-1]['content']) == 100
    assert c.active_frames[-1]['meta']['elapsed_ms'] == 99


def test_legacy_retry_of_completed_input_ends_without_reexecution(client):
    first = send(client).json()['data']
    c = module.get(first['session_id']).controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    c.append_message({'role': 'assistant', 'content': 'done'})
    c.finish()
    reply = client.post('/api/chat', json={
        'input_id': 'one', 'message': {'role': 'user', 'content': 'hello'}})
    assert reply.status_code == 200 and 'already_delivered' in reply.text
    assert len(c.log.get_all_messages()) == 2


@pytest.mark.asyncio
async def test_context_operation_releases_runtime_before_next_input_is_claimed(tmp_path, monkeypatch):
    from app.backends.ms_agent import context
    from ms_agent.session.session_log import SessionLog
    log = SessionLog(tmp_path, session_key='context-boundary')
    monkeypatch.setattr(module, 'sm_for', lambda project: SimpleNamespace(get_session_log=lambda session: log))
    monkeypatch.setattr(module.Conversation, '_history', lambda self: [])
    c = module.Conversation(SimpleNamespace(id='project', path=tmp_path), SimpleNamespace(id='context-boundary'))
    async def prepare(request):
        return {'prompt': 'next'}
    lock = asyncio.Lock()
    await lock.acquire()
    monkeypatch.setattr(context.registry, 'peek_exact', lambda sid: SimpleNamespace(turn_lock=lock))
    await c.controller.accept('next', {'message': {'role': 'user', 'content': 'next'}}, prepare)
    entered = asyncio.Event()
    start_next = c.controller.start_next
    def claim():
        assert not lock.locked()
        entered.set()
        start_next()
        return None
    monkeypatch.setattr(c.controller, 'start_next', claim)
    worker = asyncio.create_task(c._run())
    await asyncio.sleep(0)
    assert c.controller.active_turn is None and not entered.is_set()
    lock.release()
    await asyncio.wait_for(worker, 1)
    assert entered.is_set() and c.controller.active_turn is not None
    # The admission/claim window must also block a new manual operation,
    # before the SDK runtime has acquired its execution lock.
    monkeypatch.setitem(module.conversations, 'context-boundary', c)
    from app.backends.errors import Conflict
    with pytest.raises(Conflict):
        context._check_input_owner('context-boundary')


@pytest.fixture
def isolated_conversation(tmp_path, monkeypatch):
    from ms_agent.session.session_log import SessionLog
    log = SessionLog(tmp_path, session_key='lifecycle')
    monkeypatch.setattr(module, 'sm_for', lambda project: SimpleNamespace(get_session_log=lambda session: log))
    monkeypatch.setattr(module.Conversation, '_history', lambda self: [])
    conversation = module.Conversation(SimpleNamespace(id='project', path=tmp_path), SimpleNamespace(id='session'))
    monkeypatch.setattr(module, 'get', lambda sid: conversation)
    return conversation


@pytest.mark.asyncio
async def test_stop_cancels_startup_before_closing_runtime(isolated_conversation, monkeypatch):
    from app.backends.ms_agent.runtime import registry
    c = isolated_conversation
    await c.controller.accept('one', {'message': {'content': 'hello'}}, AsyncMock(return_value={'prompt': 'hello'}))
    c.controller.start_next()
    c.turn_id = c.controller.active_turn
    entered = asyncio.Event()
    async def startup():
        entered.set()
        await asyncio.Event().wait()
        pytest.fail('Stopped input was dispatched')
    c.worker = asyncio.create_task(startup())
    await entered.wait()
    async def interrupt(sid):
        assert c.worker.cancelled()
        return True
    monkeypatch.setattr(registry, 'interrupt', interrupt)
    assert await module.interrupt('session', c.turn_id)
    assert c.controller.pending()[0]['held'] == 'stopped'
    assert not c.snapshot()['running']


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['before_start', 'running', 'draining'])
async def test_stop_manual_compaction_releases_owner_after_cleanup(
        isolated_conversation, monkeypatch, phase):
    from app.backends.ms_agent import context, runtime
    registry = runtime.RuntimeRegistry()
    monkeypatch.setattr(runtime, 'registry', registry)
    monkeypatch.setattr(context, 'registry', registry)
    ready, entered, interrupted, release = (asyncio.Event() for _ in range(4))
    ready.set()

    async def compact(**kwargs):
        assert kwargs == {'force': True, 'trigger': 'manual'}
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.set()
            if phase == 'draining':
                await release.wait()
            raise

    driver = asyncio.create_task(asyncio.Event().wait())
    rt = SimpleNamespace(turn_lock=asyncio.Lock(), run_task=driver,
                         input_source=SimpleNamespace(waiting=ready),
                         agent=SimpleNamespace(compact_context=compact,
                                               condense_memory=AsyncMock(),
                                               update_context_snapshot=AsyncMock()),
                         needs_rebuild=False)
    registry._runtimes['session'] = rt
    monkeypatch.setattr(context, 'find_session', lambda sid: (None, None, None))
    monkeypatch.setattr(registry, 'is_running', lambda sid: False)
    monkeypatch.setattr(registry, 'get', AsyncMock(return_value=rt))
    stopping = None
    try:
        await context.start('session')
        if phase != 'before_start':
            await asyncio.wait_for(entered.wait(), 1)
        if phase == 'draining':
            stopping = asyncio.create_task(module.interrupt('session'))
            await asyncio.wait_for(interrupted.wait(), 1)
            assert not stopping.done() and not rt.context_task.done()
            assert rt.turn_lock.locked()
            assert isolated_conversation.controller.stopping
            release.set()
            assert await asyncio.wait_for(stopping, 1)
        else:
            assert await module.interrupt('session')
        assert rt.context_task.cancelled()
        assert rt.context_state['status'] == 'cancelled'
        assert rt.needs_rebuild and not rt.turn_lock.locked()
        assert registry.peek_exact('session') is rt and not driver.done()
        assert not isolated_conversation.controller.stopping
        rt.agent.condense_memory.assert_not_called()
        rt.agent.update_context_snapshot.assert_not_called()
        await context.start('session')
        assert await module.interrupt('session')
        assert not rt.turn_lock.locked()
    finally:
        release.set()
        tasks = [driver, rt.context_task]
        if stopping is not None:
            tasks.append(stopping)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_managed_startup_is_cancelled_with_its_worker(monkeypatch):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest
    monkeypatch.setattr(chat, '_resolve_or_create', lambda req: (
        SimpleNamespace(id='project'), SimpleNamespace(id='session', name='existing')))
    monkeypatch.setattr(chat, 'autoname_session', lambda *args: None)
    monkeypatch.setattr(chat, '_is_default_name', lambda name: False)
    monkeypatch.setattr(chat, '_is_cheap_title', lambda *args: False)
    entered, closed = asyncio.Event(), asyncio.Event()
    async def startup(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
    monkeypatch.setattr(chat, '_start_turn', startup)
    stream = chat.run_turn(ChatRequest(message={'role': 'user', 'content': 'hello'}), prepared={'prompt': 'hello'})
    await anext(stream)  # session frame before runtime startup
    worker = asyncio.create_task(anext(stream))
    await entered.wait()
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('withdraw', [True, False])
async def test_legacy_stream_ends_when_delivery_frames_are_unavailable(isolated_conversation, monkeypatch, withdraw):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest
    c = isolated_conversation
    item = await c.controller.accept('one', {'message': {'content': 'hello'}}, AsyncMock(return_value={'prompt': 'hello'}))
    monkeypatch.setattr(module, 'submit', AsyncMock(return_value={
        'session_id': 'session', 'project_id': 'project', 'input': item,
        'cursor': f'{c.epoch}:0'}))
    stream = chat.stream(ChatRequest(message={'role': 'user', 'content': 'hello'}))
    await anext(stream)
    if withdraw:
        c.controller.withdraw('one', 1)
    else:
        c.controller.start_next()
        c.controller.append_message({'role': 'user', 'content': 'hello'})
        c.controller.append_message({'role': 'assistant', 'content': 'done'})
        c.controller.finish()
        # Force a snapshot after the complete task has left the event buffer.
        for _ in range(2050):
            c.publish({'type': 'state', **c.state()})
    result = json.loads((await asyncio.wait_for(anext(stream), 1))['data'])
    assert result['type'] == 'done'
    await stream.aclose()


@pytest.mark.asyncio
async def test_legacy_stream_replays_completed_turn_before_ending(isolated_conversation, monkeypatch):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest
    c = isolated_conversation
    item = await c.controller.accept('one', {'message': {'content': 'hello'}}, AsyncMock(return_value={'prompt': 'hello'}))
    monkeypatch.setattr(module, 'submit', AsyncMock(return_value={
        'session_id': 'session', 'project_id': 'project', 'input': item,
        'cursor': f'{c.epoch}:{c.sequence}'}))
    stream = chat.stream(ChatRequest(message={'role': 'user', 'content': 'hello'}))
    await anext(stream)
    c.controller.start_next()
    c.controller.append_message({'role': 'user', 'content': 'hello'})
    for chunk in [
        {'type': 'input', 'meta': {'input_id': 'one', 'turn_id': c.controller.active_turn}},
        {'type': 'text', 'content': 'complete answer'},
        {'type': 'done'},
    ]:
        c.publish({'type': 'chunk', 'chunk': chunk})
    c.controller.finish()
    received = []
    async with asyncio.timeout(1):
        async for event in stream:
            received.append(json.loads(event['data']))
    assert [chunk['type'] for chunk in received] == ['input', 'text', 'done']
    assert received[1]['content'] == 'complete answer'
    assert c.viewers == 0


@pytest.mark.asyncio
async def test_cancel_preparation_closes_initialization_waiter(isolated_conversation, monkeypatch):
    from app.backends.ms_agent.runtime import registry
    entered, closed = asyncio.Event(), asyncio.Event()
    class Waiting:
        async def wait(self):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
    driver = asyncio.create_task(asyncio.Event().wait())
    rt = SimpleNamespace(agent=SimpleNamespace(), run_task=driver,
                         input_source=SimpleNamespace(waiting=Waiting()))
    monkeypatch.setattr(registry, 'get', AsyncMock(return_value=rt))
    task = asyncio.create_task(isolated_conversation.prepare({'message': {'role': 'user', 'content': 'hello'}}))
    try:
        await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert closed.is_set()
        assert not driver.done()
    finally:
        driver.cancel()
        await asyncio.gather(driver, return_exceptions=True)


def test_reorder_api_shape_conflicts_and_restore_resume(client, monkeypatch):
    first = send(client).json()['data']
    sid = first['session_id']
    send(client, 'two', sid)
    conversation = module.get(sid)
    kick = Mock()
    monkeypatch.setattr(conversation, 'kick', kick)
    sequence = conversation.sequence
    url = f'/api/chat/sessions/{sid}/inputs/reorder'
    body = {'inputs': [{'input_id': 'two', 'revision': 1},
                       {'input_id': 'one', 'revision': 1}]}
    reply = client.post(url, json=body)
    assert reply.status_code == 200 and reply.json()['code'] == 0
    state = reply.json()['data']
    assert set(state) == {'pending', 'turn_id', 'running', 'stopping'}
    assert [item['input_id'] for item in state['pending']] == ['two', 'one']
    assert [item['revision'] for item in state['pending']] == [2, 2]
    assert all('prepared' not in item and 'claimed' not in item for item in state['pending'])
    assert conversation.sequence == sequence + 1
    kick.assert_not_called()
    assert client.post(url, json=body).status_code == 409
    for refs in [[], [{'input_id': 'one', 'revision': 2}] * 2,
                 [{'input_id': 'one', 'revision': 2}, {'input_id': 'unknown', 'revision': 2}]]:
        rejected = client.post(url, json={'inputs': refs})
        assert rejected.status_code == 409 and rejected.json()['code'] == 409
    module.conversations.pop(sid)
    pending = client.get(f'/api/chat/sessions/{sid}/inputs').json()['data']['pending']
    assert [(item['input_id'], item['revision'], item['held']) for item in pending] == [
        ('two', 2, 'restart'), ('one', 2, 'restart')]
    resumed = client.post(f'/api/chat/sessions/{sid}/inputs/resume')
    assert resumed.status_code == 200
    assert all(item['held'] is None for item in resumed.json()['data']['pending'])
    assert module.get(sid).controller.start_next()['input_id'] == 'two'
    assert client.post(url, json={'inputs': [
        {'input_id': 'two', 'revision': 2}, {'input_id': 'one', 'revision': 2}]}).status_code == 409


def test_reorder_api_after_queue_start_matches_consumption_order(client):
    sid = send(client, 'first').json()['data']['session_id']
    assert send(client, 'second', sid).status_code == 200
    c = module.get(sid).controller
    first = c.start_next()
    assert first['input_id'] == 'first'
    c.append_message({'role': 'user', 'content': first['prepared']['prompt'],
                      'input_id': first['input_id']})
    first_turn = c.active_turn
    assert send(client, 'third', sid).status_code == 200
    reply = client.post(f'/api/chat/sessions/{sid}/inputs/reorder', json={
        'inputs': [{'input_id': 'third', 'revision': 1},
                   {'input_id': 'second', 'revision': 1}]})
    assert reply.status_code == 200 and reply.json()['code'] == 0
    state = reply.json()['data']
    assert [item['input_id'] for item in state['pending']] == ['third', 'second']
    assert [item['revision'] for item in state['pending']] == [2, 2]
    assert state['turn_id'] == first_turn
    assert c.take_steering() == [] and c.finish()
    turns = [first_turn]
    for pending in state['pending']:
        item = c.start_next()
        assert item['input_id'] == pending['input_id']
        assert item['revision'] == pending['revision']
        assert c.active_turn not in turns
        turns.append(c.active_turn)
        c.append_message({'role': 'user', 'content': item['prepared']['prompt'],
                          'input_id': item['input_id']})
        assert c.take_steering() == [] and c.finish()
    assert c.pending() == [] and c.start_next() is None
    rows = c.log.get_all_messages()
    assert [row['input_id'] for row in rows] == ['first', 'third', 'second']
    assert [row['turn_id'] for row in rows] == turns


def test_input_action_body_validation_and_bounds(client):
    from ms_agent.session.input_controller import SessionInputController
    sid = send(client).json()['data']['session_id']
    url = f'/api/chat/sessions/{sid}/inputs'
    for body in [{}, {'inputs': ['one']}, {'inputs': [{'input_id': 'one'}]},
                 {'inputs': [{'input_id': 'one', 'revision': 1}] * (SessionInputController.MAX_PENDING + 1)}]:
        assert client.post(f'{url}/reorder', json=body).status_code == 422
    for body in [{}, {'revision': 1}, {'revision': 1, 'expected_turn_id': 12}]:
        assert client.post(f'{url}/one/promote', json=body).status_code == 422
    assert client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'bad', 'delivery': 'unknown',
        'message': {'role': 'user', 'content': 'hello'}}).status_code == 422


def test_promote_api_active_preserves_id_and_only_changes_target(client, monkeypatch):
    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    send(client, 'queued', sid)
    send(client, 'promoted', sid)
    frozen = c.pending()[-1]
    kick = Mock()
    monkeypatch.setattr(conversation, 'kick', kick)
    sequence = conversation.sequence
    reply = client.post(f'/api/chat/sessions/{sid}/inputs/promoted/promote', json={
        'revision': 1, 'expected_turn_id': c.active_turn})
    assert reply.status_code == 200
    state = reply.json()['data']
    assert state['turn_id'] == c.active_turn and not state['stopping']
    assert [(item['input_id'], item['revision'], item['delivery']) for item in state['pending']] == [
        ('queued', 1, 'queue'), ('promoted', 2, 'steer')]
    assert state['pending'][1]['request'] == frozen['request']
    assert state['pending'][1]['submitted_at'] > 0
    assert conversation.events[-1]['pending'][1]['submitted_at'] == state['pending'][1]['submitted_at']
    assert 'prepared' not in state['pending'][1] and 'claimed' not in state['pending'][1]
    assert c.inputs['promoted']['prepared'] == frozen['prepared']
    assert conversation.sequence == sequence + 1
    kick.assert_called_once_with()
    batch = c.take_steering()
    assert [item['input_id'] for item in batch] == ['promoted']
    assert c.take_steering() == []
    for _ in range(2):
        c.append_message({'role': 'user', 'content': 'hello', 'input_id': 'promoted'})
    assert [item['input_id'] for item in c.pending()] == ['queued']
    assert sum(row.get('input_id') == 'promoted' for row in c.log.get_all_messages()) == 1
    assert client.get('/api/agent-settings').json()['data']['follow_up_behavior'] == 'queue'


def test_promote_api_idle_moves_first_and_kicks(client, monkeypatch):
    sid = send(client).json()['data']['session_id']
    send(client, 'two', sid)
    conversation = module.get(sid)
    kick = Mock()
    monkeypatch.setattr(conversation, 'kick', kick)
    reply = client.post(f'/api/chat/sessions/{sid}/inputs/two/promote', json={
        'revision': 1, 'expected_turn_id': None})
    assert reply.status_code == 200
    assert [(item['input_id'], item['revision']) for item in reply.json()['data']['pending']] == [
        ('two', 2), ('one', 1)]
    kick.assert_called_once_with()
    submitted_at = reply.json()['data']['pending'][0]['submitted_at']
    assert submitted_at > 0
    module.conversations.pop(sid)
    restored = client.get(f'/api/chat/sessions/{sid}/inputs').json()['data']['pending']
    assert restored[0]['submitted_at'] == submitted_at and restored[0]['held'] == 'restart'
    client.post(f'/api/chat/sessions/{sid}/inputs/resume')
    assert module.get(sid).controller.start_next()['input_id'] == 'two'


@pytest.mark.parametrize('case', ['target', 'null_target', 'revision', 'stopping', 'command', 'claimed'])
def test_promote_api_conflicts_do_not_kick(client, monkeypatch, case):
    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    send(client, 'queued', sid)
    body = {'revision': 1, 'expected_turn_id': c.active_turn}
    if case == 'target':
        body['expected_turn_id'] = 'stale'
    elif case == 'null_target':
        body['expected_turn_id'] = None
    elif case == 'revision':
        body['revision'] = 2
    elif case == 'stopping':
        c.hold()
    elif case == 'command':
        c.inputs['queued']['prepared']['command'] = True
    else:
        c.finish()
        c.start_next()
        body['expected_turn_id'] = c.active_turn
    before = c.pending()
    kick = Mock()
    monkeypatch.setattr(conversation, 'kick', kick)
    reply = client.post(f'/api/chat/sessions/{sid}/inputs/queued/promote', json=body)
    assert reply.status_code == 409 and reply.json()['code'] == 409
    assert c.pending() == before
    kick.assert_not_called()


def test_promote_api_missing_attachment_is_bad_request(client, monkeypatch):
    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    workspace = conversation.controller.workspace
    workspace.write_file('note.txt', 'fixture')
    assert client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'file', 'message': {
            'role': 'user', 'content': 'read', 'files': [{'name': 'note.txt', 'path': 'note.txt'}]}}).status_code == 200
    workspace.delete('note.txt')
    before = conversation.controller.pending()
    kick = Mock()
    monkeypatch.setattr(conversation, 'kick', kick)
    reply = client.post(f'/api/chat/sessions/{sid}/inputs/file/promote', json={
        'revision': 1, 'expected_turn_id': None})
    assert reply.status_code == 400 and reply.json()['code'] == 400
    assert 'no longer available' in reply.json()['message']
    assert conversation.controller.pending() == before
    kick.assert_not_called()


def test_reedited_withdrawn_draft_explicitly_queues_at_tail_without_settings_change(client):
    sid = send(client).json()['data']['session_id']
    c = module.get(sid).controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    send(client, 'draft', sid)
    send(client, 'waiting', sid)
    assert client.patch('/api/agent-settings', json={'follow_up_behavior': 'steer'}).status_code == 200
    before = client.get('/api/agent-settings').json()['data']
    assert client.delete(f'/api/chat/sessions/{sid}/inputs/draft', params={'revision': 1}).status_code == 200
    reply = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'edited', 'delivery': 'queue',
        'message': {'role': 'user', 'content': 'edited draft'}})
    assert reply.status_code == 200
    accepted = reply.json()['data']
    assert [(item['input_id'], item['delivery']) for item in accepted['pending']] == [
        ('waiting', 'queue'), ('edited', 'queue')]
    assert accepted['input']['target_turn_id'] is None
    assert 'delivery' not in accepted['input']['request']
    assert 'delivery' not in c.inputs['edited']['request']
    assert c.inputs['draft']['state'] == 'cancelled'
    assert client.patch(f'/api/chat/sessions/{sid}/inputs/edited', json={
        'revision': 1, 'request': {'delivery': 'queue', 'input_id': 'transport',
                                 'expected_turn_id': 'transport',
                                 'message': {'role': 'user', 'content': 'edited again'}}}).status_code == 200
    assert not {'delivery', 'input_id', 'expected_turn_id'} & c.inputs['edited']['request'].keys()
    normal = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'normal', 'expected_turn_id': c.active_turn,
        'message': {'role': 'user', 'content': 'steer normally'}})
    assert normal.status_code == 200 and normal.json()['data']['input']['delivery'] == 'steer'
    assert client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'override', 'delivery': 'steer',
        'expected_turn_id': c.active_turn, 'model_id': 'other',
        'message': {'role': 'user', 'content': 'change model'}}).status_code == 409
    assert client.get('/api/agent-settings').json()['data'] == before
    assert c.finish() is False
    for item in c.take_steering():
        c.append_message({'role': 'user', 'input_id': item['input_id'], 'content': item['prepared']['prompt']})
    assert c.finish()
    assert c.start_next()['input_id'] == 'waiting'


def test_explicit_steer_delivery_uses_target_without_changing_queue_setting(client):
    sid = send(client).json()['data']['session_id']
    c = module.get(sid).controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    before = client.get('/api/agent-settings').json()['data']
    reply = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'steer', 'delivery': 'steer',
        'expected_turn_id': c.active_turn, 'message': {'role': 'user', 'content': 'correction'}})
    assert reply.status_code == 200 and reply.json()['data']['input']['delivery'] == 'steer'
    assert 'delivery' not in reply.json()['data']['input']['request']
    assert send(client, 'normal', sid).json()['data']['input']['delivery'] == 'queue'
    assert client.get('/api/agent-settings').json()['data'] == before
