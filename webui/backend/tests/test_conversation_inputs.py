"""The public input API and reconnect transport share one durable state."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.backends.ms_agent import conversations as module
from app.core.settings import settings


_ORIGINAL_PREPARE = module.Conversation.prepare
_ORIGINAL_KICK = module.Conversation.kick


def test_delivered_steer_retry_during_compaction_compares_full_payload(client, monkeypatch):
    sid = send(client).json()['data']['session_id']
    c = module.get(sid).controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    body = {'session_id': sid, 'input_id': 'steered', 'delivery': 'steer',
            'expected_turn_id': c.active_turn,
            'message': {'role': 'user', 'content': 'correction'}}
    assert client.post('/api/chat/inputs', json=body).status_code == 200
    c.append_message({'role': 'user', 'content': 'correction', 'input_id': 'steered'})
    before = c.log.records()
    monkeypatch.setattr('app.backends.ms_agent.context.is_busy', lambda _: True)
    retry = client.post('/api/chat/inputs', json=body)
    assert retry.status_code == 200 and retry.json()['data']['input']['state'] == 'delivered'
    conflict = client.post('/api/chat/inputs', json={**body, 'message': {
        'role': 'user', 'content': 'different'}})
    assert conflict.status_code == 409 and 'another message' in conflict.text
    assert client.post('/api/chat/inputs', json={**body, 'input_id': 'new'}).status_code == 409
    assert c.log.records() == before


@pytest.mark.parametrize('worker_finishes', [True, False])
def test_existing_legacy_sse_disconnect_owns_admission_and_worker(client, monkeypatch, worker_finishes):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest

    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    conversation.controller.withdraw('one', 1)
    monkeypatch.setattr(module.Conversation, 'kick', _ORIGINAL_KICK)

    async def scenario():
        entered, release, running, finish = (asyncio.Event() for _ in range(4))
        async def prepare(self, request):
            entered.set()
            await release.wait()
            return {'prompt': request['message']['content']}
        async def run_turn(req, prepared):
            c = prepared['_input_controller']
            c.append_message({'role': 'user', 'content': prepared['prompt']})
            running.set()
            if not worker_finishes:
                await finish.wait()
            c.append_message({'role': 'assistant', 'content': 'answer'})
            for chunk in [{'type': 'text', 'content': 'answer'}, {'type': 'done'}]:
                yield {'data': json.dumps(chunk)}
        monkeypatch.setattr(module.Conversation, 'prepare', prepare)
        monkeypatch.setattr(chat, 'run_turn', run_turn)
        body = {'session_id': sid, 'input_id': 'disconnected', 'delivery': 'queue',
                'message': {'role': 'user', 'content': 'continue'}}
        incoming = asyncio.Queue()
        await incoming.put({'type': 'http.request', 'body': json.dumps(body).encode(),
                            'more_body': False})
        frames = []
        async def receive():
            return await incoming.get()
        async def send_frame(frame):
            frames.append(frame)
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                 'method': 'POST', 'scheme': 'http', 'path': '/api/chat',
                 'raw_path': b'/api/chat', 'query_string': b'',
                 'headers': [(b'content-type', b'application/json')],
                 'server': ('testserver', 80), 'client': ('test', 1), 'root_path': ''}
        http = asyncio.create_task(client.app(scope, receive, send_frame))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            admissions = list(conversation.admissions)
            assert len(admissions) == 1
            await incoming.put({'type': 'http.disconnect'})
            await asyncio.wait_for(http, 2)
            assert frames[0]['type'] == 'http.response.start' and frames[0]['status'] == 200
            assert not admissions[0].done() and conversation.worker is None
            release.set()
            await asyncio.wait_for(running.wait(), 2)
            await asyncio.gather(*admissions)
            assert conversation.controller._preparing == {} and not conversation.admissions
            assert module.conversations[sid] is conversation
            if worker_finishes:
                await asyncio.wait_for(conversation.worker, 2)
                records = conversation.controller.log.records()
                assert (await module.submit(ChatRequest(**body)))['input']['state'] == 'delivered'
                await conversation.worker
                assert conversation.controller.log.records() == records
            else:
                assert not conversation.worker.done()
                await module.discard(sid)
                assert conversation.worker.cancelled()
            assert sum(row.get('input_id') == 'disconnected' and row.get('role') == 'user'
                       for row in conversation.controller.log.get_all_messages()) == 1
            assert not module._admissions
        finally:
            release.set()
            finish.set()
            http.cancel()
            await asyncio.gather(http, return_exceptions=True)
            await module.discard(sid)

    client.portal.call(scenario)


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('cancellations', [0, 1, 2])
@pytest.mark.parametrize('failure', [None, RuntimeError, asyncio.CancelledError])
def test_retirement_joins_all_owned_tasks_despite_cancellation_and_errors(
        client, monkeypatch, batch, cancellations, failure):
    from app.schemas.chat import ChatRequest

    owners = [module.get(send(client, f'initial-{i}').json()['data']['session_id'])
              for i in range(3 if batch else 1)]
    async def scenario():
        cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
        preparing = [asyncio.Event() for _ in owners]
        working = [asyncio.Event() for _ in owners]
        admissions = []
        original_close = owners[0].controller.close
        async def close():
            await original_close()
            cleanup_entered.set()
            await cleanup_release.wait()
            if failure is not None:
                raise failure('fixture cleanup failed')
        monkeypatch.setattr(owners[0].controller, 'close', close)
        for i, c in enumerate(owners):
            async def prepare(request, i=i):
                preparing[i].set()
                await asyncio.Event().wait()
            async def work(i=i):
                working[i].set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await cleanup_release.wait()
            monkeypatch.setattr(c, 'prepare', prepare)
            c.worker = asyncio.create_task(work())
            admissions.append(asyncio.create_task(module.submit(ChatRequest(
                session_id=c.session.id, input_id=f'preparing-{i}', delivery='queue',
                message={'role': 'user', 'content': 'waiting'}))))
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in [*preparing, *working])), 2)
        owned_admissions = [task for c in owners for task in c.admissions]
        preparations = [task for c in owners for _, task in c.controller._preparing.values()]
        closing = asyncio.create_task(module.close_all() if batch else module.discard(owners[0].session.id))
        try:
            await asyncio.wait_for(cleanup_entered.wait(), 2)
            for _ in range(cancellations):
                closing.cancel()
                await asyncio.sleep(0)
                assert not closing.done()
                assert module.conversations.get(owners[0].session.id) is owners[0]
            cleanup_release.set()
            if cancellations:
                with pytest.raises(asyncio.CancelledError):
                    await closing
            elif failure is not None:
                with pytest.raises(failure):
                    await closing
            else:
                await closing
            await asyncio.gather(*admissions, return_exceptions=True)
            assert all(task.done() for task in [*owned_admissions, *preparations])
            for c in owners:
                assert c.worker.cancelled() and c.controller._preparing == {} and not c.admissions
                assert c.session.id not in module.conversations
            assert not module._admissions and not module._closing
        finally:
            cleanup_release.set()
            await asyncio.gather(closing, *admissions, return_exceptions=True)
            await module.close_all()

    client.portal.call(scenario)


def test_real_help_command_notice_survives_history_without_llm_rows(client, monkeypatch):
    from app.backends.ms_agent import chat, runtime
    from ms_agent.command import CommandRouter, register_builtin_commands
    from ms_agent.command.interactive import InteractiveSession

    async def prepare(self, request):
        return {'prompt': request['message']['content'], 'command': True}
    monkeypatch.setattr(module.Conversation, 'prepare', prepare)
    monkeypatch.setattr(chat, '_sync_runtime_skills', Mock())
    expected = []
    reply = send(client, 'help', content='/help').json()['data']
    sid = reply['session_id']
    conversation = module.get(sid)

    def build(project, session, *, event_sink, input_source, **kwargs):
        router = CommandRouter()
        register_builtin_commands(router)
        def emit(event):
            expected.append(event.text)
            event_sink.push({'type': 'notice', 'text': 'unrelated', 'level': 'info', 'code': 'runtime'})
            event_sink.emit(event)
        async def run(*args, **kwargs):
            async def events():
                await InteractiveSession(router, source='webui', input_source=input_source,
                                         event_sink=SimpleNamespace(emit=emit)).run_turn()
                yield None
            return events()
        return SimpleNamespace(run=run, session_log=conversation.controller.log,
                               cleanup_tools=AsyncMock())
    monkeypatch.setattr(runtime, 'build_agent', build)

    async def scenario():
        snapshot = SimpleNamespace(key=('offline', 'model'), settings={}, metadata={})
        rt = runtime.SessionRuntime(conversation.project, conversation.session, model_snapshot=snapshot)
        monkeypatch.setitem(runtime.registry._runtimes, sid, rt)
        monkeypatch.setattr(runtime.registry, 'get', AsyncMock(return_value=rt))
        try:
            await asyncio.wait_for(rt.input_source.waiting.wait(), 2)
            # Use the real run_turn, native runtime queue and InteractiveSession
            # router: /help emits Notice, then re-prompts to end this turn.
            await asyncio.wait_for(conversation._run(), 2)
            assert not rt.turn_lock.locked() and rt.watchers == 0
        finally:
            await runtime.registry.close(sid)
        assert rt.run_task.done()
    client.portal.call(scenario)
    assert len(expected) == 1 and '/help' in expected[0]
    assert conversation.controller.log.get_all_messages() == []
    replies = [row['command_reply'] for row in conversation.controller.log.records()
               if row.get('command_reply')]
    assert len(replies) == 1 and replies[0]['content'] == expected[0]
    history = client.get(f'/api/sessions/{sid}/messages').json()['data']
    assert [row['content'] for row in history] == ['/help', expected[0]]
    assert conversation.snapshot()['history'] == history
    module.conversations.pop(sid)
    restored = module.get(sid)
    assert restored.snapshot()['history'] == history
    assert send(client, 'help', sid, '/help').json()['data']['input']['state'] == 'delivered'
    client.portal.call(restored._run)
    assert client.get(f'/api/sessions/{sid}/messages').json()['data'] == history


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


def test_idle_input_dispatches_without_becoming_a_queue_item(client):
    first = send(client).json()['data']
    sid = first['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    assert first['input']['dispatching']
    assert first['pending'][0]['dispatching']
    assert conversation.events[-1]['pending'][0]['dispatching']
    assert conversation.snapshot()['pending'][0]['dispatching']
    assert 'dispatching' not in c.inputs['one']

    second = send(client, 'two', sid).json()['data']
    assert [item['dispatching'] for item in second['pending']] == [True, False]
    assert not second['input']['dispatching']
    c.start_next()
    assert [item['dispatching'] for item in conversation.state()['pending']] == [True, False]
    c.append_message({'role': 'user', 'content': 'hello'})
    assert not conversation.state()['pending'][0]['dispatching']
    assert c.finish()
    assert conversation.state()['pending'][0]['dispatching']
    c.hold('stopped')
    assert not conversation.state()['pending'][0]['dispatching']
    c.stopped()
    assert not conversation.snapshot()['pending'][0]['dispatching']
    c.resume()
    assert conversation.state()['pending'][0]['dispatching']


@pytest.mark.parametrize('phase', ['manual', 'cleanup', 'resuming'])
def test_empty_queue_during_context_operation_still_waits(client, monkeypatch, phase):
    from app.backends.ms_agent.runtime import registry

    sid = send(client).json()['data']['session_id']
    module.get(sid).controller.withdraw('one', 1)
    rt = SimpleNamespace(
        context_task=Mock(done=lambda: False) if phase in ('manual', 'cleanup') else None,
        context_resuming=phase == 'resuming',
        agent=SimpleNamespace(context_operation=None))
    monkeypatch.setattr(registry, 'peek_exact', lambda _: rt)
    waiting = send(client, 'waiting', sid).json()['data']
    assert not waiting['input']['dispatching']
    assert not waiting['pending'][0]['dispatching']
    assert not module.get(sid).events[-1]['pending'][0]['dispatching']
    rt.context_task = None
    rt.context_resuming = False
    assert module.get(sid).state()['pending'][0]['dispatching']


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


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('suppress_cancel', [False, True])
def test_retirement_owns_paused_edit_before_reconstruction(client, monkeypatch, batch, suppress_cancel):
    import httpx
    from app.backends.errors import Conflict

    sid = send(client).json()['data']['session_id']
    c = module.get(sid)

    async def scenario():
        entered, cancelled, finish_edit = (asyncio.Event() for _ in range(3))

        async def prepare(request):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await finish_edit.wait()
                if not suppress_cancel:
                    raise
            return {'prompt': request['message']['content']}

        monkeypatch.setattr(c, 'prepare', prepare)
        body = {'revision': 1, 'request': {'message': {'role': 'user', 'content': 'obsolete edit'}}}
        url = f'/api/chat/sessions/{sid}/inputs/one'
        retiring = None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                    base_url=str(client.base_url)) as http:
            editing = asyncio.create_task(http.patch(url, json=body))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                owned_edit, = c.edits
                assert not owned_edit.done() and not c.controller._preparing
                module.sweep_idle(-1, 0)
                assert module.conversations[sid] is c
                retiring = asyncio.create_task(module.close_all() if batch else module.discard(sid))
                await asyncio.wait_for(cancelled.wait(), 2)
                assert not retiring.done() and not editing.done()
                assert module.conversations[sid] is c and c.retirement is not None
                assert (await http.patch(url, json=body)).status_code == 409
                assert (await http.get(f'/api/chat/sessions/{sid}/inputs')).status_code == 409
                with pytest.raises(Conflict, match='closing'):
                    await c.edit('one', 1, body['request'])
                retiring.cancel()
                await asyncio.sleep(0)
                assert not retiring.done() and module.conversations[sid] is c
                finish_edit.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(retiring, 2)
                if suppress_cancel:
                    assert (await editing).status_code == 409
                else:
                    assert owned_edit.cancelled()
                    result, = await asyncio.gather(editing, return_exceptions=True)
                    assert isinstance(result, (asyncio.CancelledError, RuntimeError))
                assert not c.edits and sid not in module.conversations
                restored = module.get(sid)
                assert restored is not c and restored.controller.log is not c.controller.log
                item = restored.controller.inputs['one']
                assert item['revision'] == 1 and item['request']['message']['content'] == 'hello'
                assert item['held'] == 'restart'
                newer = await http.patch(url, json={
                    'revision': 1, 'request': {'message': {'role': 'user', 'content': 'new edit'}}})
                assert newer.status_code == 200
                rows = list(restored.controller.log.records())
                await asyncio.sleep(0)
                assert restored.controller.log.records() == rows
                assert restored.controller.inputs['one']['revision'] == 2
                assert restored.controller.inputs['one']['request']['message']['content'] == 'new edit'
                assert not any(row.get('input', {}).get('request', {}).get('message', {}).get('content')
                               == 'obsolete edit' for row in rows)
            finally:
                finish_edit.set()
                editing.cancel()
                await asyncio.gather(editing, *([retiring] if retiring else []), return_exceptions=True)

    client.portal.call(scenario)


def test_http_cancellation_of_edit_does_not_commit_or_detach(client, monkeypatch):
    import httpx

    sid = send(client).json()['data']['session_id']
    c = module.get(sid)

    async def scenario():
        entered, closed = asyncio.Event(), asyncio.Event()
        async def prepare(request):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        monkeypatch.setattr(c, 'prepare', prepare)
        records = list(c.controller.log.records())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                    base_url=str(client.base_url)) as http:
            editing = asyncio.create_task(http.patch(f'/api/chat/sessions/{sid}/inputs/one', json={
                'revision': 1, 'request': {'message': {'role': 'user', 'content': 'cancelled edit'}}}))
            await asyncio.wait_for(entered.wait(), 2)
            owned_edit, = c.edits
            assert not owned_edit.done()
            editing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await editing
        assert closed.is_set() and not c.edits
        assert c.controller.log.records() == records
        assert c.controller.inputs['one']['revision'] == 1

    client.portal.call(scenario)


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


@pytest.mark.parametrize('started,delivered', [(False, False), (True, False), (True, True)])
def test_new_session_followups_bind_first_input_before_task_id_is_known(client, started, delivered):
    first = send(client).json()['data']
    sid = first['session_id']
    controller = module.get(sid).controller
    assert first['turn_id'] is None
    if started:
        controller.start_next()
    if delivered:
        controller.append_message({'role': 'user', 'content': 'hello'})
    response = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'two', 'delivery': 'steer',
        'expected_input_id': 'one', 'expected_turn_id': None,
        'message': {'role': 'user', 'content': 'correction'}})
    assert response.status_code == 200, response.text
    item = response.json()['data']['input']
    assert item['delivery'] == ('steer' if started else 'queue')
    assert item['target_turn_id'] == controller.active_turn
    assert 'expected_input_id' not in item['request']
    if started:
        if not delivered:
            controller.append_message({'role': 'user', 'content': 'hello'})
        controller.finish()
    retry = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'two', 'delivery': 'steer',
        'expected_input_id': 'one', 'message': {'role': 'user', 'content': 'correction'}})
    assert retry.status_code == 200, retry.text
    assert retry.json()['data']['input']['input_id'] == item['input_id']


def test_first_model_admission_retry_remains_idempotent_after_task_start(client):
    sid = send(client).json()['data']['session_id']
    controller = module.get(sid).controller
    controller.withdraw('one', 1)
    request = {'session_id': sid, 'input_id': 'model-input', 'delivery': 'steer',
               'model_id': 'chosen-model', 'reasoning_effort': 'high',
               'message': {'role': 'user', 'content': 'hello'}}
    first = client.post('/api/chat/inputs', json=request)
    assert first.status_code == 200, first.text
    controller.start_next()
    retry = client.post('/api/chat/inputs', json=request)
    assert retry.status_code == 200, retry.text
    assert retry.json()['data']['input']['input_id'] == 'model-input'
    rejected = client.post('/api/chat/inputs', json={**request, 'input_id': 'different',
                                                   'expected_turn_id': controller.active_turn})
    assert rejected.status_code == 409
    assert 'different' not in controller.inputs


@pytest.mark.parametrize('anchor', ['missing', 'cancelled', 'previous-task', 'wrong-explicit-turn'])
def test_first_input_binding_rejects_unrelated_tasks(client, anchor):
    sid = send(client).json()['data']['session_id']
    controller = module.get(sid).controller
    target_input = 'one'
    target_turn = None
    if anchor == 'missing':
        target_input = 'absent'
    elif anchor == 'cancelled':
        controller.withdraw('one', 1)
    elif anchor == 'previous-task':
        controller.start_next()
        controller.append_message({'role': 'user', 'content': 'hello'})
        controller.finish()
        send(client, 'other', sid)
        controller.start_next()
    else:
        controller.start_next()
        target_turn = 'obsolete'
    response = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'correction', 'delivery': 'steer',
        'expected_input_id': target_input, 'expected_turn_id': target_turn,
        'message': {'role': 'user', 'content': 'correction'}})
    assert response.status_code == 409, response.text
    assert 'correction' not in controller.inputs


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
    assert not item['dispatching']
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


@pytest.fixture
def timed_conversation(isolated_conversation, monkeypatch):
    from app.backends.ms_agent import chat, runtime
    from ms_agent.config import skills_manager
    from ms_agent.skill.management import io, usage

    c = isolated_conversation
    clock = SimpleNamespace(now=100.0)
    # Replace adapter-local time modules, not asyncio's monotonic clock.
    timer = SimpleNamespace(monotonic=lambda: clock.now, time=lambda: 1700000000.0)
    monkeypatch.setattr(module, 'time', timer)
    monkeypatch.setattr(chat, 'time', timer)
    monkeypatch.setattr(module, 'home', lambda: c.project.path)
    monkeypatch.setattr(chat, 'home', lambda: c.project.path)
    monkeypatch.setitem(module.conversations, c.session.id, c)
    monkeypatch.setattr(c, 'kick', Mock())
    monkeypatch.setattr(module, 'sm_for', lambda project: SimpleNamespace(
        get_session_log=lambda session: c.controller.log, get=lambda sid: c.session))
    monkeypatch.setattr(chat, '_resolve_or_create', lambda req: (c.project, c.session))
    monkeypatch.setattr(chat, 'autoname_session', Mock())
    monkeypatch.setattr(chat, '_is_default_name', lambda name: False)
    monkeypatch.setattr(chat, '_is_cheap_title', lambda *args: False)
    monkeypatch.setattr(chat, '_sync_runtime_skills', Mock())
    c.session.name = 'existing'
    c.viewers = 1  # Avoid unrelated unread sidecar writes.

    lease = SimpleNamespace(__enter__=Mock(), close=Mock())
    monkeypatch.setattr(usage, 'SkillUseLease', Mock(return_value=lease))
    monkeypatch.setattr(skills_manager, 'SkillsConfigManager', Mock())
    async def complete(fn, *args):
        return fn(*args)
    monkeypatch.setattr(io, 'complete_io', complete)

    rt = SimpleNamespace(
        sink=runtime.QueueEventSink(), turn_lock=asyncio.Lock(), watchers=0,
        run_task=Mock(done=lambda: False), agent=SimpleNamespace(session_log=c.controller.log),
        session=c.session, project=c.project, aclose=AsyncMock())
    async def get_runtime(project, session):
        clock.now += 7
        return rt
    async def enqueue(prompt, **kwargs):
        clock.now += 2
    rt.enqueue = AsyncMock(side_effect=enqueue)
    monkeypatch.setattr(runtime.registry, 'get', AsyncMock(side_effect=get_runtime))
    monkeypatch.setattr(runtime.registry, 'peek_exact', lambda sid: rt)
    monkeypatch.setattr(runtime.registry, 'mark_starting', Mock())
    monkeypatch.setattr(runtime.registry, 'clear_starting', Mock())
    return SimpleNamespace(conversation=c, clock=clock, runtime=rt, lease=lease)


@pytest.mark.asyncio
@pytest.mark.parametrize('delivered', [False, True])
async def test_timing_accept_retry(timed_conversation, monkeypatch, delivered):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest

    c, clock = timed_conversation.conversation, timed_conversation.clock
    frozen = {'prompt': 'hello'}
    def resolve(req):
        clock.now += 1  # Resolution belongs to receive/preparation time too.
        return c.project, c.session
    async def prepare(request):
        assert clock.now == 101
        clock.now += 3
        return frozen
    prepare = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(chat, '_resolve_or_create', resolve)
    monkeypatch.setattr(c, 'prepare', prepare)
    req = ChatRequest(session_id=c.session.id, input_id='one', delivery='queue',
                      message={'role': 'user', 'content': 'hello'})
    first = await module.submit(req)
    expected = {'prompt': 'hello', 'preparation_ms': 4000}
    assert c.controller.inputs['one']['prepared'] == expected
    assert frozen == {'prompt': 'hello'}
    assert 'prepared' not in first['input'] and 'prepared' not in first['pending'][0]
    if delivered:
        c.controller.start_next()
        c.controller.append_message({'role': 'user', 'content': 'hello'})
        c.controller.append_message({'role': 'assistant', 'content': 'answer'})
        assert c.controller.finish()
    rows = c.controller.log.records()
    clock.now = 500
    retry = await module.submit(req)
    assert retry['input']['input_id'] == 'one' and retry['input']['revision'] == 1
    assert retry['input']['state'] == ('delivered' if delivered else 'pending')
    assert c.controller.inputs['one']['prepared'] == expected
    assert c.controller.log.records() == rows
    prepare.assert_awaited_once()
    assert all(row['input']['prepared'] == expected for row in rows if row.get('input'))


@pytest.mark.asyncio
async def test_timing_inflight(timed_conversation, monkeypatch):
    from app.schemas.chat import ChatRequest

    c, clock = timed_conversation.conversation, timed_conversation.clock
    entered, release, retried = (asyncio.Event() for _ in range(3))
    async def prepare(request):
        entered.set()
        await release.wait()
        return {'prompt': 'hello'}
    prepare = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(c, 'prepare', prepare)
    accept = c.controller.accept
    async def tracked_accept(*args):
        if args[0] in c.controller._preparing:
            retried.set()
        return await accept(*args)
    monkeypatch.setattr(c.controller, 'accept', tracked_accept)
    req = ChatRequest(session_id=c.session.id, input_id='one', delivery='queue',
                      message={'role': 'user', 'content': 'hello'})
    tasks = [asyncio.create_task(module._accept(req, c, clock.now))]
    try:
        await asyncio.wait_for(entered.wait(), 1)
        clock.now = 105
        tasks.append(asyncio.create_task(module._accept(req, c, clock.now)))
        await asyncio.wait_for(retried.wait(), 1)
        clock.now = 108
        release.set()
        first, retry = await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert first == retry
        prepare.assert_awaited_once()
        assert c.controller.inputs['one']['prepared'] == {'prompt': 'hello', 'preparation_ms': 8000}
        assert sum(bool(row.get('input')) for row in c.controller.log.records()) == 1
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('compacting', [False, True])
async def test_model_retry_during_preparation_after_task_start(timed_conversation, monkeypatch, compacting):
    from app.backends.errors import Conflict
    from app.schemas.chat import ChatRequest

    c = timed_conversation.conversation
    await c.controller.accept('earlier', {'message': {'role': 'user', 'content': 'earlier'}},
                              AsyncMock(return_value={'prompt': 'earlier'}))
    entered, release, retried = (asyncio.Event() for _ in range(3))
    async def prepare(request):
        entered.set()
        await release.wait()
        return {'prompt': request['message']['content']}
    prepare = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(c, 'prepare', prepare)
    accept = c.controller.accept
    async def tracked_accept(*args):
        if args[0] in c.controller._preparing:
            retried.set()
        return await accept(*args)
    monkeypatch.setattr(c.controller, 'accept', tracked_accept)
    req = ChatRequest(session_id=c.session.id, input_id='preparing', delivery='steer',
                      model_id='selected-model', reasoning_effort='high',
                      message={'role': 'user', 'content': 'hello'})
    tasks = [asyncio.create_task(module._accept(req, c, 100))]
    try:
        await asyncio.wait_for(entered.wait(), 1)
        c.controller.start_next()
        c.controller.append_message({'role': 'user', 'content': 'earlier'})
        if compacting:
            monkeypatch.setattr('app.backends.ms_agent.context.is_busy', lambda _: True)
        with pytest.raises(Conflict, match='another message'):
            await module._accept(req.model_copy(update={
                'model_id': 'different-model'}), c, 100)
        with pytest.raises(Conflict, match='compaction' if compacting else 'cannot change the model'):
            await module._accept(req.model_copy(update={'input_id': 'new-input'}), c, 100)
        retried.clear()
        tasks.append(asyncio.create_task(module._accept(req, c, 100)))
        await asyncio.wait_for(retried.wait(), 1)
        release.set()
        first, retry = await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert first == retry
        assert first['input']['delivery'] == 'queue'
        prepare.assert_awaited_once()
        assert sum(row.get('input', {}).get('input_id') == 'preparing'
                   for row in c.controller.log.records()) == 1
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_timing_queue(timed_conversation, monkeypatch):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest
    from ms_agent.session.input_controller import SessionInputController

    c, clock = timed_conversation.conversation, timed_conversation.clock
    await c.controller.accept('previous', {'message': {'content': 'earlier'}},
                              AsyncMock(return_value={'prompt': 'earlier'}))
    c.controller.start_next()
    c.controller.append_message({'role': 'user', 'content': 'earlier'})
    c.controller.append_message({'role': 'assistant', 'content': 'earlier answer'})
    async def prepare(request):
        clock.now += 4 if request['message']['content'] == 'one' else 2
        return {'prompt': request['message']['content']}
    monkeypatch.setattr(c, 'prepare', AsyncMock(side_effect=prepare))
    for identity, received_at in [('one', 100), ('two', 110)]:
        clock.now = received_at
        receipt = await module.submit(ChatRequest(
            session_id=c.session.id, input_id=identity, delivery='queue',
            message={'role': 'user', 'content': identity}))
        assert not receipt['input']['dispatching']
    assert c.controller.finish()
    clock.now = 1000  # Actual queue residence is not execution time.
    def enter():
        clock.now += 2  # Execution setup after claim remains included.
    timed_conversation.lease.__enter__.side_effect = enter
    calls = []
    async def run_turn(req, prepared):
        calls.append(prepared)
        identity = req.input_id or req.message.content
        origin = 996 if identity == 'one' else 1003
        assert prepared['started_at'] == c.started_at == origin
        assert prepared is not c.controller.inputs[identity]['prepared']
        timed_conversation.runtime.turn_started_at = prepared['started_at']
        begin = [event for event in c.events if event['type'] == 'begin'][-1]
        initial = 6000 if identity == 'one' else 2000
        assert begin['elapsed_ms'] == initial
        assert c.snapshot()['frames'][-1]['meta']['elapsed_ms'] == initial
        assert json.loads(chat._turn_frame(timed_conversation.runtime)['data'])['meta']['elapsed_ms'] == initial
        c.controller.append_message({'role': 'user', 'content': identity})
        clock.now += 3
        frame = chat._turn_frame(timed_conversation.runtime)
        assert c.snapshot()['frames'][-1]['meta']['elapsed_ms'] == initial + 3000
        yield frame
        c.controller.append_message({'role': 'assistant', 'content': 'answer'})
        prepared['execution_only'] = True
    monkeypatch.setattr(chat, 'run_turn', run_turn)
    await c._run()
    assert not any(event['type'] == 'failure' for event in c.events)
    assert len(calls) == 2
    assert [event['elapsed_ms'] for event in c.events if event['type'] == 'begin'] == [6000, 2000]
    assert c.snapshot()['frames'] == [] and not c.snapshot()['running']
    for identity, duration in [('one', 4000), ('two', 2000)]:
        assert c.controller.inputs[identity]['prepared'] == {'prompt': identity, 'preparation_ms': duration}
    for row in c.controller.log.records():
        if row.get('input'):
            assert 'started_at' not in row['input']['prepared']
            assert 'execution_only' not in row['input']['prepared']
    restored = SessionInputController(c.controller.log)
    assert restored.inputs['one']['prepared']['preparation_ms'] == 4000
    assert restored.inputs['two']['prepared']['preparation_ms'] == 2000
    timed_conversation.lease.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_timing_steer(timed_conversation, monkeypatch):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest

    c, clock, rt = (timed_conversation.conversation, timed_conversation.clock,
                    timed_conversation.runtime)
    async def prepare(request):
        clock.now += 4 if request['message']['content'] == 'hello' else 10
        return {'prompt': request['message']['content']}
    prepare = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(c, 'prepare', prepare)
    await module.submit(ChatRequest(session_id=c.session.id, input_id='one', delivery='queue',
                                    message={'role': 'user', 'content': 'hello'}))
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def run_turn(req, prepared):
        calls.append(prepared)
        rt.turn_started_at = prepared['started_at']
        c.controller.append_message({'role': 'user', 'content': 'hello'})
        entered.set()
        await release.wait()
        batch = c.controller.take_steering()
        assert [item['input_id'] for item in batch] == ['steer']
        for item in batch:
            c.controller.append_message({'role': 'user', 'input_id': item['input_id'],
                                         'content': item['prepared']['prompt']})
        yield chat._turn_frame(rt)
        c.controller.append_message({'role': 'assistant', 'content': 'answer'})
    monkeypatch.setattr(chat, 'run_turn', run_turn)
    clock.now = 110
    c.worker = asyncio.create_task(c._run())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        origin, turn_id = c.started_at, c.turn_id
        assert origin == rt.turn_started_at == 106
        clock.now = 120
        receipt = await module.submit(ChatRequest(
            session_id=c.session.id, input_id='steer', delivery='steer', expected_turn_id=turn_id,
            message={'role': 'user', 'content': 'correction'}))
        assert receipt['input']['delivery'] == 'steer' and receipt['turn_id'] == turn_id
        assert c.controller.inputs['steer']['prepared']['preparation_ms'] == 10000
        assert c.started_at == rt.turn_started_at == origin
        assert c.snapshot()['frames'][-1]['meta']['elapsed_ms'] == 24000
        assert json.loads(chat._turn_frame(rt)['data'])['meta']['elapsed_ms'] == 24000
        assert len(calls) == 1 and not c.worker.done()
        release.set()
        await asyncio.wait_for(c.worker, 1)
        assert not any(event['type'] == 'failure' for event in c.events)
        assert len(calls) == 1 and len([event for event in c.events if event['type'] == 'begin']) == 1
        assert c.started_at == rt.turn_started_at == origin
        rows = c.controller.log.get_all_messages()
        assert [row['turn_id'] for row in rows] == [turn_id] * 3
        assert c.controller.inputs['steer']['state'] == 'delivered'
        assert all('started_at' not in item['prepared'] for item in c.controller.inputs.values())
    finally:
        release.set()
        c.worker.cancel()
        await asyncio.gather(c.worker, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('managed', [False, True])
@pytest.mark.parametrize('boundary', ['__turn_end__', '__driver_done__', '__driver_error__'])
async def test_timing_runtime(timed_conversation, managed, boundary):
    from app.backends.ms_agent import chat, runtime
    from app.backends.ms_agent.sessions import _reconstruct
    from app.schemas.chat import ChatRequest

    assert boundary in (runtime.TURN_END, runtime.DRIVER_DONE, runtime.DRIVER_ERROR)
    c, clock, rt = (timed_conversation.conversation, timed_conversation.clock,
                    timed_conversation.runtime)
    prepared = {'prompt': 'hello', 'preparation_ms': 4000, 'started_at': 96} if managed else None
    req = ChatRequest(session_id=c.session.id, message={'role': 'user', 'content': 'hello'})
    stream = chat.run_turn(req, prepared=prepared)
    try:
        assert json.loads((await anext(stream))['data'])['type'] == 'session'
        first = json.loads((await asyncio.wait_for(anext(stream), 1))['data'])
        assert clock.now == 109 and rt.turn_started_at == (96 if managed else 109)
        assert first['type'] == 'turn' and first['meta']['elapsed_ms'] == (13000 if managed else 0)
        assert rt.turn_lock.locked()
        rt.enqueue.assert_awaited_once_with('hello', marker=None if managed else {
            'original_text': 'hello', 'skill_ids': []}, attachments=None if managed else [])
        c.controller.log.append({'role': 'user', 'content': 'hello'})
        rt.sink.push({'type': 'content_delta', 'text': 'answer'})
        assert json.loads((await asyncio.wait_for(anext(stream), 1))['data'])['type'] == 'text'
        clock.now = 115
        synced = json.loads((await asyncio.wait_for(anext(stream), 1))['data'])
        expected = 19000 if managed else 6000
        assert synced['type'] == 'turn' and synced['meta']['elapsed_ms'] == expected
        if boundary != runtime.DRIVER_ERROR:
            c.controller.log.append({'role': 'assistant', 'content': 'answer'})
        rt.sink.push({'type': boundary, 'message': 'Fixture failure'})
        async with asyncio.timeout(1):
            tail = [json.loads(frame['data']) async for frame in stream]
        assert [frame['type'] for frame in tail] == (
            ['error', 'done'] if boundary == runtime.DRIVER_ERROR else ['done'])
        assert tail[-1]['meta']['duration_ms'] == expected
        ends = c.controller.log.get_loop_ends()
        assert len(ends) == 1 and ends[0]['duration_ms'] == expected
        assert _reconstruct(c.controller.log.records())[-1].duration_ms == expected
        assert rt.watchers == 0 and not rt.turn_lock.locked()
        if managed:
            assert prepared == {'prompt': 'hello', 'preparation_ms': 4000, 'started_at': 96}
    finally:
        await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['natural_done', 'natural_error', 'stop_done', 'stop_error'])
@pytest.mark.parametrize('viewers', [0, 1])
async def test_worker_unread_and_completion_respect_explicit_stop(
        timed_conversation, monkeypatch, outcome, viewers):
    from app.backends.ms_agent import chat, sidecar
    from app.backends.ms_agent.runtime import registry

    c = timed_conversation.conversation
    c.viewers = viewers
    entered = asyncio.Event()
    await c.controller.accept('one', {'message': {'role': 'user', 'content': 'hello'}},
                              AsyncMock(return_value={'prompt': 'hello'}))
    writes = Mock()
    monkeypatch.setattr(sidecar, 'merge', writes)
    async def run_turn(req, prepared):
        c.controller.append_message({'role': 'user', 'content': 'hello'})
        entered.set()
        if outcome.startswith('stop'):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
        if outcome.endswith('error'):
            raise RuntimeError('fixture completion error')
        c.controller.append_message({'role': 'assistant', 'content': 'answer'})
        yield {'data': json.dumps({'type': 'done'})}
    monkeypatch.setattr(chat, 'run_turn', run_turn)
    c.worker = asyncio.create_task(c._run())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if outcome.startswith('stop'):
            async def interrupt(sid):
                assert c.worker.done() and c.controller.stopping and c.turn_id
                assert not any(event['type'] == 'snapshot' for event in c.events)
                return True
            monkeypatch.setattr(registry, 'interrupt', interrupt)
            assert await module.interrupt(c.session.id, c.turn_id)
        else:
            await asyncio.wait_for(c.worker, 1)
        if not viewers and outcome.startswith('natural'):
            writes.assert_called_once_with('sessions', c.session.id, {'unread': True})
        else:
            writes.assert_not_called()
        assert not c.snapshot()['running'] and not c.snapshot()['stopping']
        assert len([event for event in c.events if event['type'] == 'snapshot']) == 1
        if outcome == 'natural_error':
            assert len(c.controller.log.get_errors()) == 1
    finally:
        c.worker.cancel()
        await asyncio.gather(c.worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_timing_stop(timed_conversation, monkeypatch):
    from app.backends.ms_agent import chat, runtime
    from app.backends.ms_agent.sessions import _reconstruct
    from app.schemas.chat import ChatRequest

    c, clock, rt = (timed_conversation.conversation, timed_conversation.clock,
                    timed_conversation.runtime)
    async def prepare(request):
        clock.now += 4
        return {'prompt': 'hello'}
    monkeypatch.setattr(c, 'prepare', prepare)
    req = ChatRequest(session_id=c.session.id, input_id='one', delivery='queue',
                      message={'role': 'user', 'content': 'hello'})
    await module.submit(req)
    clock.now = 1000
    item = c.controller.start_next()
    c.turn_id = c.controller.active_turn
    c.started_at = clock.now - item['prepared']['preparation_ms'] / 1000
    prepared = {**item['prepared'], 'started_at': c.started_at}
    started_rt, enqueued, _, _ = await chat._start_turn(
        c.project, c.session, req.message, 'hello', [], prepared)
    assert enqueued and started_rt is rt and rt.turn_started_at == c.started_at == 996
    c.controller.append_message({'role': 'user', 'content': 'hello'})
    c.controller.append_message({'role': 'assistant', 'content': 'partial', 'interrupted': True})
    c.active_frames = [{'type': 'text', 'content': 'partial'}]
    monkeypatch.setattr(c, '_history', lambda: [
        message.model_dump(mode='json') for message in _reconstruct(c.controller.log.records())])
    registry = runtime.RuntimeRegistry()
    registry._runtimes[c.session.id] = rt
    monkeypatch.setattr(registry, '_release_project_memory', AsyncMock())
    monkeypatch.setattr(runtime, 'registry', registry)
    clock.now = 1015
    assert c.snapshot()['frames'][-1]['meta']['elapsed_ms'] == 19000
    assert json.loads(chat._turn_frame(rt)['data'])['meta']['elapsed_ms'] == 19000
    assert await module.interrupt(c.session.id, c.turn_id)
    rt.aclose.assert_awaited_once_with()
    assert registry.peek_exact(c.session.id) is None
    ends = c.controller.log.get_loop_ends()
    assert len(ends) == 1 and ends[0]['duration_ms'] == 19000
    snapshot = c.snapshot()
    assert not snapshot['running'] and not snapshot['stopping'] and snapshot['frames'] == []
    assert snapshot['history'][-1]['duration_ms'] == 19000
    assert any(part['kind'] == 'interrupted' for part in snapshot['history'][-1]['parts'])
    clock.now += 90
    chat._seal_interrupted_turn(rt)
    chat._persist_loop_end_from_log(rt, c.session.id)
    assert c.controller.log.get_loop_ends() == ends
    assert c.snapshot()['history'][-1]['duration_ms'] == 19000
    assert c.controller.inputs['one']['prepared'] == {'prompt': 'hello', 'preparation_ms': 4000}
    rt.turn_lock.release()


@pytest.mark.parametrize('cancellations', [0, 1, 2])
def test_stop_owns_worker_creation_lock_driver_seal_and_memory(client, monkeypatch, cancellations):
    from app.backends.ms_agent import chat, runtime, session_models
    from ms_agent.session.input_controller import InputConflict

    sid = send(client).json()['data']['session_id']
    c = module.get(sid)
    c.controller.start_next()
    c.turn_id = c.controller.active_turn
    c.controller.append_message({'role': 'user', 'content': 'hello'})
    c.active_frames = [{'type': 'text', 'content': 'partial'}]

    async def scenario():
        worker_entered, worker_cancelled, finish_worker, tools, finish_tools, memory, finish_memory = (
            asyncio.Event() for _ in range(7))
        reg = runtime.RuntimeRegistry()
        snapshot = session_models.ModelSnapshot(('offline', 'model'), {}, {})
        monkeypatch.setattr(session_models, 'prepare', lambda p, s: (s, snapshot))
        monkeypatch.setattr(reg, '_ensure_sweeper', lambda: None)
        monkeypatch.setattr(reg, '_resolve_mcp', AsyncMock(return_value={}))
        monkeypatch.setattr(runtime, 'registry', reg)
        monkeypatch.setattr(chat, 'registry', reg)

        async def run(*args, **kwargs):
            async def events():
                await asyncio.Event().wait()
                yield None
            return events()
        monkeypatch.setattr(runtime, 'build_agent', lambda *args, **kwargs: SimpleNamespace(
            run=run, cleanup_tools=AsyncMock(), session_log=c.controller.log))
        rt = await reg.get(c.project, c.session)
        await rt.turn_lock.acquire()
        lease = Mock()
        rt.turn_lock.skill_lease = lease

        async def cleanup_tools():
            tools.set()
            await finish_tools.wait()
        async def release_memory(project):
            assert project.id == c.project.id and rt.run_task.done()
            memory.set()
            await finish_memory.wait()
        rt.agent.cleanup_tools.side_effect = cleanup_tools
        monkeypatch.setattr(reg, '_release_project_memory', AsyncMock(side_effect=release_memory))

        async def work():
            worker_entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                worker_cancelled.set()
                await finish_worker.wait()
        c.worker = asyncio.create_task(work())
        await worker_entered.wait()
        await reg._create_lock.acquire()
        stop = asyncio.create_task(module.interrupt(sid, c.turn_id))
        next_message = None

        async def cancel_and_check():
            for _ in range(cancellations):
                stop.cancel()
                await asyncio.sleep(0)
                assert not stop.done()
            assert c.controller.stopping and c.turn_id == c.controller.active_turn
            assert c.active_frames and not any(event['type'] == 'snapshot' for event in c.events)
            with pytest.raises(InputConflict, match='still stopping'):
                c.controller.resume()

        try:
            await asyncio.wait_for(worker_cancelled.wait(), 2)
            assert rt.explicit_stop_turn is rt.sink._events
            await cancel_and_check()
            assert not rt.run_task.done()
            finish_worker.set()
            for _ in range(100):
                if c.worker.done() and any(not waiter.done() for waiter in reg._create_lock._waiters or ()):
                    break
                await asyncio.sleep(0)
            else:
                pytest.fail('Stop did not reach the occupied creation lock')
            await cancel_and_check()
            assert c.worker.cancelled() and not rt.run_task.done()
            reg._create_lock.release()
            await asyncio.wait_for(tools.wait(), 2)
            await cancel_and_check()
            assert rt.run_task.done() and rt.turn_lock.retired
            lease.close.assert_not_called()
            next_message = asyncio.create_task(reg.get(c.project, c.session))
            await asyncio.sleep(0)
            assert not next_message.done()
            finish_tools.set()
            await asyncio.wait_for(memory.wait(), 2)
            await cancel_and_check()
            lease.close.assert_called_once_with()
            assert c.controller.log.get_all_messages()[-1]['interrupted']
            assert not next_message.done() and reg._create_lock.locked()
            finish_memory.set()
            if cancellations:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(stop, 2)
            else:
                assert await asyncio.wait_for(stop, 2)
            fresh = await asyncio.wait_for(next_message, 2)
            assert fresh is not rt and fresh.explicit_stop_turn is None
            assert not c.snapshot()['running'] and not c.snapshot()['stopping']
            assert c.snapshot()['frames'] == []
            assert rt.agent.cleanup_tools.await_count == 1
            assert reg._release_project_memory.await_count == 1
        finally:
            finish_worker.set()
            finish_tools.set()
            finish_memory.set()
            if reg._create_lock.locked() and not tools.is_set():
                reg._create_lock.release()
            await asyncio.gather(stop, *([next_message] if next_message else []), return_exceptions=True)
            await reg.close(sid)

    client.portal.call(scenario)


@pytest.mark.asyncio
async def test_failed_stop_does_not_publish_idle(isolated_conversation, monkeypatch):
    from app.backends.errors import Conflict
    from app.backends.ms_agent.runtime import registry

    c = isolated_conversation
    await c.controller.accept('one', {'message': {'content': 'hello'}}, AsyncMock(return_value={'prompt': 'hello'}))
    c.controller.start_next()
    c.turn_id = c.controller.active_turn
    c.active_frames = [{'type': 'text', 'content': 'partial'}]
    monkeypatch.setattr(registry, 'interrupt', AsyncMock(side_effect=RuntimeError('fixture stop failed')))
    before = list(c.controller.log.records())
    with pytest.raises(Conflict, match='target task has ended'):
        await module.interrupt('session', 'obsolete-turn')
    assert not c.controller.stopping and c.controller.log.records() == before
    registry.interrupt.assert_not_awaited()
    with pytest.raises(RuntimeError, match='fixture stop failed'):
        await module.interrupt('session', c.turn_id)
    assert c.snapshot()['running'] and c.snapshot()['stopping'] and c.active_frames
    assert not any(event['type'] == 'snapshot' for event in c.events)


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


@pytest.mark.parametrize('operation', ['promote', 'edit'])
def test_failed_preparation_rejects_pending_steer_mutations_without_harming_turn(
        client, monkeypatch, operation):
    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    turn = c.active_turn
    assert send(client, 'waiting', sid).status_code == 200

    async def failed(request):
        return {'prompt': request['message']['content'],
                'initialization_error': 'Fixture preparation failed'}

    if operation == 'promote':
        client.portal.call(c.edit, 'waiting', 1, c.inputs['waiting']['request'], failed)
    else:
        c.promote('waiting', 1, turn)
    before, records = c.pending(), c.log.records()
    monkeypatch.setattr(conversation, 'prepare', failed)
    url = f'/api/chat/sessions/{sid}/inputs/waiting'
    if operation == 'promote':
        rejected = client.post(url + '/promote', json={
            'revision': 2, 'expected_turn_id': turn})
    else:
        rejected = client.patch(url, json={'revision': 2, 'request': {
            'message': {'role': 'user', 'content': 'replacement'}}})
    assert rejected.status_code == 400
    assert rejected.json()['message'] == 'Fixture preparation failed'
    assert c.pending() == before and c.log.records() == records
    assert c.active_turn == turn and not c.stopping

    async def ready(request):
        return {'prompt': request['message']['content']}

    monkeypatch.setattr(conversation, 'prepare', ready)
    assert client.patch(url, json={'revision': 2, 'request': {
        'message': {'role': 'user', 'content': 'retry'}}}).status_code == 200
    if operation == 'promote':
        assert client.post(url + '/promote', json={
            'revision': 3, 'expected_turn_id': turn}).status_code == 200
    batch = c.take_steering()
    assert [item['input_id'] for item in batch] == ['waiting']
    c.append_message({'role': 'user', 'content': 'retry', 'input_id': 'waiting'})
    assert c.finish()
    assert [row['input_id'] for row in c.log.get_all_messages()] == ['one', 'waiting']


@pytest.fixture
def failed_turn_storage(client, monkeypatch):
    """Execute the real worker, seal, title and replay against temporary SDK storage."""
    from app.backends.ms_agent import chat, titler
    from app.backends.ms_agent.runtime import registry
    from app.schemas.chat import ChatRequest

    reason = 'RuntimeError: fixture driver initialization failed'
    preparation = Mock()

    async def prepare(self, request):
        preparation(self, request)
        msg = ChatRequest.model_validate(request).message
        prompt, attachments = chat._compose_turn(msg)
        marker = {'original_text': prompt, 'skill_ids': chat._content_parts(msg)[1]}
        if isinstance(msg.content, list):
            marker['segments'] = [segment.model_dump() for segment in msg.content]
        return {'prompt': prompt, 'attachments': attachments, 'marker': marker,
                'initialization_error': reason}

    get_runtime = AsyncMock(side_effect=AssertionError('Must not build an SDK runtime'))
    original_startup = chat._start_turn
    startup = AsyncMock(side_effect=AssertionError('Must not start an errored input'))
    title = AsyncMock(return_value=('Investigate startup failure', 'coding'))
    autoname = Mock(wraps=chat.autoname_session)
    monkeypatch.setattr(module.Conversation, 'prepare', prepare)
    monkeypatch.setattr(registry, 'get', get_runtime)
    monkeypatch.setattr(registry, 'peek_exact', lambda sid: None)
    monkeypatch.setattr(chat, '_start_turn', startup)
    monkeypatch.setattr(chat, 'autoname_session', autoname)
    monkeypatch.setattr(titler, 'generate_title_and_category', title)
    return SimpleNamespace(reason=reason, prepare=preparation, get_runtime=get_runtime,
                           startup=startup, original_startup=original_startup,
                           title=title, autoname=autoname)


@pytest.mark.parametrize('message, reason', [
    (None, 'A user message is required'),
    ({'role': 'assistant', 'content': 'hello'}, 'A user message is required'),
    ({'role': 'user', 'content': '  '}, 'The message is empty'),
    ({'role': 'user', 'content': 'read', 'files': [
        {'name': 'missing.txt', 'path': 'missing.txt'}]},
     'Attachment is no longer available: missing.txt'),
])
def test_rejected_first_input_retains_real_session(client, monkeypatch, message, reason):
    from app.backends.ms_agent.runtime import registry

    monkeypatch.setattr(module.Conversation, 'prepare', _ORIGINAL_PREPARE)
    get_runtime = AsyncMock(side_effect=AssertionError('Validation must precede runtime initialization'))
    monkeypatch.setattr(registry, 'get', get_runtime)
    body = {'input_id': 'rejected-first', 'message': message}
    rejected = client.post('/api/chat/inputs', json=body)
    assert rejected.status_code == 400
    assert rejected.json() == {'code': 400, 'message': reason, 'data': None}
    sessions = client.get('/api/sessions').json()['data']
    assert len(sessions) == 1
    sid = sessions[0]['id']
    conversation = module.get(sid)
    log = conversation.controller.log
    assert module.find_session(sid) is not None and log.directory.exists()
    assert conversation.controller.inputs == {} and conversation.controller._preparing == {}
    assert log.get_all_messages() == [] and log.get_errors() == []
    rows = list(log.records())
    assert client.post('/api/chat/inputs', json=body).status_code == 400
    assert module.get(sid) is conversation and log.records() == rows
    assert len(client.get('/api/sessions').json()['data']) == 1
    get_runtime.assert_not_awaited()

    async def prepare(self, request):
        return {'prompt': request['message']['content']}
    monkeypatch.setattr(module.Conversation, 'prepare', prepare)
    accepted = send(client, 'rejected-first')
    assert accepted.status_code == 200
    receipt = accepted.json()['data']
    assert receipt['session_id'] == sid
    assert module.get(sid) is conversation
    assert receipt['input']['revision'] == 1 and receipt['input']['dispatching']
    assert len(receipt['pending']) == 1
    assert send(client, 'rejected-first').json()['data'] == receipt
    assert sum(bool(row.get('input')) for row in log.records()) == 1


@pytest.mark.parametrize('has_history', [False, True])
def test_validation_rejection_in_existing_session_keeps_storage(
        client, monkeypatch, has_history):
    from app.backends.errors import BadRequest
    from app.backends.ms_agent import sidecar

    created = client.post('/api/sessions', json={'title': 'Keep this session'})
    assert created.status_code == 201
    sid = created.json()['data']['id']
    conversation = module.get(sid)
    log = conversation.controller.log
    if has_history:
        log.append({'role': 'user', 'content': 'earlier question'})
        log.append({'role': 'assistant', 'content': 'earlier answer'})
    rows = list(log.records())
    metadata = {'preview': 'keep metadata', 'unread': True}
    sidecar.put('sessions', sid, metadata)
    prepare = AsyncMock(side_effect=BadRequest('Fixture input hook declined this message'))
    monkeypatch.setattr(conversation, 'prepare', prepare)

    rejected = send(client, 'existing-failure', sid)
    assert rejected.status_code == 400
    assert rejected.json()['message'] == 'Fixture input hook declined this message'
    assert module.conversations[sid] is conversation
    assert module.find_session(sid) is not None and log.directory.exists()
    assert log.records() == rows
    assert conversation.controller.inputs == {} and conversation.controller._preparing == {}
    assert sidecar.get('sessions', sid) == metadata
    assert client.get(f'/api/sessions/{sid}').json()['data']['title'] == 'Keep this session'


@pytest.mark.parametrize('role', ['user', 'assistant', 'tool'])
def test_validation_rejection_keeps_canonical_log_rows(
        client, monkeypatch, role):
    from app.backends.errors import BadRequest
    from app.backends.ms_agent import sidecar

    attempts = []

    async def prepare(self, request):
        attempts.append(self)
        self.controller.log.append({'role': role, 'content': 'must survive'})
        sidecar.put('sessions', self.session.id, {'preview': 'must survive'})
        raise BadRequest('Fixture startup failed after logging')

    monkeypatch.setattr(module.Conversation, 'prepare', prepare)
    assert send(client, 'logged-failure').status_code == 400
    conversation = attempts[0]
    sid = conversation.session.id
    assert conversation.controller.inputs == {}
    assert conversation.controller.log.get_all_messages()[0]['content'] == 'must survive'
    assert conversation.controller.log.directory.exists()
    assert module.conversations[sid] is conversation and module.find_session(sid) is not None
    assert sidecar.get('sessions', sid) == {'preview': 'must survive'}


@pytest.mark.parametrize('initialization_error', [None, 'RuntimeError: fixture initialization failed'])
def test_concurrent_first_input_retries_share_one_preparation(
        client, monkeypatch, initialization_error):
    import httpx

    async def scenario():
        entered, release, retried = (asyncio.Event() for _ in range(3))
        preparations = []

        async def prepare(self, request):
            preparations.append(self)
            entered.set()
            await release.wait()
            return {'prompt': request['message']['content'],
                    **({'initialization_error': initialization_error} if initialization_error else {})}

        monkeypatch.setattr(module.Conversation, 'prepare', prepare)
        body = {'input_id': 'concurrent-first', 'delivery': 'queue',
                'message': {'role': 'user', 'content': 'hello'}}
        tasks = []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                    base_url=str(client.base_url)) as http:
            try:
                tasks.append(asyncio.create_task(http.post('/api/chat/inputs', json=body)))
                await asyncio.wait_for(entered.wait(), 1)
                conversation = preparations[0]
                sid = conversation.session.id
                accept = conversation.controller.accept

                async def tracked_accept(*args):
                    if args[0] in conversation.controller._preparing:
                        retried.set()
                    return await accept(*args)

                monkeypatch.setattr(conversation.controller, 'accept', tracked_accept)
                tasks.append(asyncio.create_task(http.post('/api/chat/inputs', json=body)))
                await asyncio.wait_for(retried.wait(), 1)
                assert preparations == [conversation] and not any(task.done() for task in tasks)
                assert conversation.controller.inputs == {}
                conflict = await http.post('/api/chat/inputs', json={
                    **body, 'message': {'role': 'user', 'content': 'different'}})
                assert conflict.status_code == 409
                release.set()
                first, retry = await asyncio.wait_for(asyncio.gather(*tasks), 2)
                assert first.status_code == retry.status_code == 200
                receipt = first.json()['data']
                assert retry.json()['data'] == receipt
                assert receipt['session_id'] == sid
                assert receipt['input']['revision'] == 1 and receipt['input']['dispatching']
                assert len(receipt['pending']) == 1 and 'prepared' not in receipt['input']
                assert preparations == [conversation]
                assert module.get(sid) is conversation and module.find_session(sid) is not None
                assert conversation.controller._preparing == {}
                assert conversation.controller.inputs['concurrent-first']['prepared'].get(
                    'initialization_error') == initialization_error
                log = conversation.controller.log
                assert sum(bool(row.get('input')) for row in log.records()) == 1
                assert log.get_all_messages() == []
                assert len((await http.get('/api/sessions')).json()['data']) == 1
            finally:
                release.set()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    client.portal.call(scenario)


@pytest.mark.parametrize('outcome', ['ready', 'initialization_error', 'validation_error'])
def test_disconnected_first_http_caller_does_not_cancel_preparation(
        client, monkeypatch, outcome):
    import httpx
    from app.backends.errors import BadRequest

    async def scenario():
        entered, release, finished = (asyncio.Event() for _ in range(3))
        admissions, preparations = [], []
        original_submit = module._submit
        kick = Mock()
        reason = 'Fixture failure after disconnect'

        async def tracked_submit(req):
            admissions.append(asyncio.current_task())
            try:
                return await original_submit(req)
            finally:
                finished.set()

        async def prepare(self, request):
            preparations.append(self)
            entered.set()
            await release.wait()
            if outcome == 'validation_error':
                raise BadRequest(reason)
            return {'prompt': request['message']['content'],
                    **({'initialization_error': reason} if outcome == 'initialization_error' else {})}

        monkeypatch.setattr(module, '_submit', tracked_submit)
        monkeypatch.setattr(module.Conversation, 'prepare', prepare)
        monkeypatch.setattr(module.Conversation, 'kick', kick)
        body = {'input_id': 'cancelled-first', 'delivery': 'queue',
                'message': {'role': 'user', 'content': 'hello'}}
        caller = None
        preparation = None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                    base_url=str(client.base_url)) as http:
            try:
                caller = asyncio.create_task(http.post('/api/chat/inputs', json=body))
                await asyncio.wait_for(entered.wait(), 1)
                conversation = preparations[0]
                sid = conversation.session.id
                preparation = conversation.controller._preparing['cancelled-first'][1]
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
                assert not admissions[0].done() and not preparation.done() and not finished.is_set()
                assert module.get(sid) is conversation and module.find_session(sid) is not None
                release.set()
                await asyncio.wait_for(finished.wait(), 1)
                result, = await asyncio.gather(admissions[0], return_exceptions=True)
                assert not admissions[0].cancelled() and not preparation.cancelled()
                assert conversation.controller._preparing == {}
                assert module.get(sid) is conversation and conversation.controller.log.directory.exists()
                assert len((await http.get('/api/sessions')).json()['data']) == 1
                if outcome == 'validation_error':
                    assert isinstance(result, BadRequest) and result.detail == reason
                    assert conversation.controller.inputs == {}
                    assert conversation.controller.log.get_all_messages() == []
                    kick.assert_not_called()
                else:
                    assert result['session_id'] == sid and result['input']['dispatching']
                    assert conversation.controller.inputs['cancelled-first']['prepared'].get(
                        'initialization_error') == (reason if outcome == 'initialization_error' else None)
                    assert sum(bool(row.get('input')) for row in conversation.controller.log.records()) == 1
                    kick.assert_called_once_with()
                    retry = await http.post('/api/chat/inputs', json=body)
                    assert retry.status_code == 200 and retry.json()['data'] == result
                    assert preparations == [conversation]
            finally:
                release.set()
                tasks = ([caller] if caller is not None else []) + admissions
                if preparation is not None:
                    tasks.append(preparation)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    client.portal.call(scenario)


@pytest.mark.asyncio
@pytest.mark.parametrize('error_type', [RuntimeError, TypeError])
async def test_preparation_reports_runtime_construction_reason(
        isolated_conversation, monkeypatch, error_type):
    from app.backends.ms_agent.runtime import registry

    get_runtime = AsyncMock(side_effect=error_type('fixture runtime construction failed'))
    monkeypatch.setattr(registry, 'get', get_runtime)
    prepared = await isolated_conversation.prepare({'message': {'role': 'user', 'content': 'hello'}})
    assert prepared == {
        'prompt': 'hello', 'attachments': [],
        'marker': {'original_text': 'hello', 'skill_ids': []},
        'initialization_error': f'{error_type.__name__}: fixture runtime construction failed',
    }
    get_runtime.assert_awaited_once_with(isolated_conversation.project, isolated_conversation.session)


@pytest.mark.asyncio
async def test_runtime_construction_failure_preserves_original_skills_and_attachments(
        isolated_conversation, monkeypatch):
    from app.backends.ms_agent import chat
    from app.backends.ms_agent.runtime import registry
    from app.schemas.chat import ChatMessage

    message = ChatMessage(role='user', content=[
        {'type': 'text', 'text': 'Inspect the fixture'},
        {'type': 'skill', 'id': 'src::fixture-reader', 'name': 'fixture-reader'},
    ], files=[{'name': 'picture.png', 'path': 'picture.png'},
              {'name': 'note.txt', 'path': 'note.txt'}], skills=['legacy-reader'])
    monkeypatch.setattr(registry, 'get', AsyncMock(side_effect=RuntimeError('Fixture runtime unavailable')))
    expand = Mock(side_effect=AssertionError('An unavailable runtime cannot expand skills'))
    monkeypatch.setattr(chat, '_expand_skill_request', expand)
    prepared = await isolated_conversation.prepare({'message': message.model_dump(mode='json')})
    prompt, attachments = chat._compose_turn(message)
    assert prepared == {
        'prompt': prompt, 'attachments': attachments,
        'marker': {'original_text': prompt,
                   'skill_ids': ['fixture-reader', 'src::fixture-reader', 'legacy-reader'],
                   'segments': [segment.model_dump() for segment in message.content]},
        'initialization_error': 'RuntimeError: Fixture runtime unavailable',
    }
    assert len(attachments) == 1 and attachments[0]['path'] == 'picture.png'
    expand.assert_not_called()


@pytest.mark.parametrize('status', [400, 404, 409])
def test_runtime_http_detail_becomes_admitted_error_reply(
        client, failed_turn_storage, monkeypatch, status):
    from fastapi import HTTPException
    from app.backends.ms_agent.runtime import registry

    reason = 'Fixture runtime unavailable'
    get_runtime = AsyncMock(side_effect=HTTPException(status, reason, headers={'Retry-After': '1'}))
    monkeypatch.setattr(module.Conversation, 'prepare', _ORIGINAL_PREPARE)
    monkeypatch.setattr(registry, 'get', get_runtime)
    response = send(client, 'http-failure')
    assert response.status_code == 200 and response.json()['code'] == 0
    receipt = response.json()['data']
    conversation = module.get(receipt['session_id'])
    assert conversation.controller.inputs['http-failure']['prepared']['initialization_error'] == reason
    get_runtime.assert_awaited_once_with(conversation.project, conversation.session)
    client.portal.call(conversation._run)
    chunks = [event['chunk'] for event in conversation.events if event['type'] == 'chunk']
    assert [chunk['type'] for chunk in chunks] == ['session', 'input', 'error', 'done']
    assert chunks[2]['meta'] == {'message': reason, 'recoverable': False}
    history = client.get(f'/api/sessions/{conversation.session.id}/messages').json()['data']
    assert history[0]['content'] == 'hello'
    assert [part['kind'] for part in history[1]['parts']] == ['error']
    assert history[1]['parts'][0]['text'] == reason
    assert history[1]['parts'][0]['recoverable'] is False
    assert conversation.controller.inputs['http-failure']['state'] == 'delivered'
    assert module.find_session(conversation.session.id) is not None
    assert get_runtime.await_count == 1
    failed_turn_storage.startup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('has_session_log', [False, True])
@pytest.mark.parametrize('error_event', ['__driver_error__', 'error', None])
async def test_preparation_reports_driver_failure_even_with_session_log(
        isolated_conversation, monkeypatch, has_session_log, error_event):
    from app.backends.ms_agent.runtime import DRIVER_DONE, QueueEventSink, registry

    sink = QueueEventSink()
    entered, closed, release = (asyncio.Event() for _ in range(3))
    reason = 'Fixture initialization failed before input became ready'

    class Waiting:
        async def wait(self):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

    async def driver():
        await release.wait()
        if error_event:
            sink.push({'type': error_event, 'message': reason})
        sink.push({'type': DRIVER_DONE})

    run_task = asyncio.create_task(driver())
    agent = SimpleNamespace(session_log=isolated_conversation.controller.log if has_session_log else None)
    rt = SimpleNamespace(agent=agent, run_task=run_task, sink=sink,
                         input_source=SimpleNamespace(waiting=Waiting()))
    monkeypatch.setattr(registry, 'get', AsyncMock(return_value=rt))
    preparation = None
    try:
        if has_session_log:
            release.set()
            await run_task  # A completed driver must not bypass the admission check.
        preparation = asyncio.create_task(isolated_conversation.prepare({
            'message': {'role': 'user', 'content': 'hello'}}))
        if not has_session_log:
            await asyncio.wait_for(entered.wait(), 1)
            release.set()
        prepared = await asyncio.wait_for(preparation, 1)
        assert prepared == {
            'prompt': 'hello', 'attachments': [],
            'marker': {'original_text': 'hello', 'skill_ids': []},
            'initialization_error': reason if error_event else
                                    'The agent stopped before it could accept input.',
        }
        assert agent._input_controller is isolated_conversation.controller
        assert run_task.done() and not run_task.cancelled()
        assert not entered.is_set() or closed.is_set()
        assert sink.size == (2 if error_event else 1)
        first, cursor = await sink.next_event(0)
        assert cursor == 1 and first['type'] == (error_event or DRIVER_DONE)
        if error_event:
            assert first['message'] == reason
            assert sink.error_message == reason
    finally:
        release.set()
        tasks = [run_task] + ([preparation] if preparation is not None else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_validation_rejection_does_not_cancel_another_inflight_preparation(
        client, monkeypatch):
    from app.backends.errors import BadRequest
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatRequest

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        body = {'input_id': 'new-rejected', 'message': {'role': 'user', 'content': 'reject'}}
        _, session = chat._resolve_or_create(ChatRequest.model_validate(body))
        conversation = module.get(session.id)

        async def prepare(request):
            if request['message']['content'] == 'reject':
                raise BadRequest('Fixture input rejected')
            entered.set()
            await release.wait()
            return {'prompt': request['message']['content']}

        monkeypatch.setattr(conversation, 'prepare', prepare)
        existing = asyncio.create_task(module.submit(ChatRequest.model_validate({
            'session_id': session.id, 'input_id': 'existing-inflight',
            'message': {'role': 'user', 'content': 'keep'}})))
        preparation = None
        try:
            await asyncio.wait_for(entered.wait(), 1)
            preparation = conversation.controller._preparing['existing-inflight'][1]
            existing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await existing
            assert not preparation.done()
            with pytest.raises(BadRequest, match='Fixture input rejected'):
                await module.submit(ChatRequest.model_validate(body))
            assert module.conversations[session.id] is conversation
            assert module.find_session(session.id) is not None
            assert conversation.controller.log.directory.exists()
            assert not preparation.done()
            release.set()
            result = await asyncio.wait_for(preparation, 1)
            assert result['input_id'] == 'existing-inflight'
            assert conversation.controller.inputs['existing-inflight']['state'] == 'pending'
        finally:
            release.set()
            await asyncio.gather(existing, *([preparation] if preparation is not None else []),
                                 return_exceptions=True)

    client.portal.call(scenario)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['deny', 'block', 'raise'])
async def test_input_hook_failure_still_rejects_preparation(
        isolated_conversation, monkeypatch, action):
    from app.backends.errors import BadRequest
    from app.backends.ms_agent.runtime import registry

    reason = 'Fixture input hook declined this message'
    hook = AsyncMock(return_value=SimpleNamespace(action=action, reason=reason))
    if action == 'raise':
        hook.side_effect = RuntimeError(reason)
    rt = SimpleNamespace(
        run_task=Mock(done=lambda: False), input_source=SimpleNamespace(waiting=asyncio.Event()),
        agent=SimpleNamespace(
            session_log=isolated_conversation.controller.log,
            _get_command_router=Mock(),
            _hook_runtime=SimpleNamespace(is_empty=False, run_user_prompt_submit=hook)))
    monkeypatch.setattr(registry, 'get', AsyncMock(return_value=rt))
    with pytest.raises(RuntimeError if action == 'raise' else BadRequest, match=reason):
        await isolated_conversation.prepare({'message': {'role': 'user', 'content': 'hello'}})
    hook.assert_awaited_once_with('hello')
    assert isolated_conversation.controller.inputs == {}
    assert isolated_conversation.controller.log.get_all_messages() == []


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('generated_title', [False, True])
def test_initialization_error_turn_is_durable_and_retry_does_not_duplicate(
        client, failed_turn_storage, existing, generated_title):
    from app.backends.ms_agent import sidecar

    storage = failed_turn_storage
    content = 'Diagnose this fixture startup failure\nwith details'
    sid = None
    earlier = []
    if existing:
        created = client.post('/api/sessions', json={'title': 'An established conversation'})
        assert created.status_code == 201
        sid = created.json()['data']['id']
        log = module.get(sid).controller.log
        log.append({'role': 'user', 'content': 'earlier question'})
        log.append({'role': 'assistant', 'content': 'earlier answer'})
        earlier = list(log.get_all_messages())
    if not generated_title:
        storage.title.return_value = None

    response = send(client, 'failed-turn', sid, content)
    assert response.status_code == 200 and response.json()['code'] == 0
    receipt = response.json()['data']
    sid = receipt['session_id']
    c = module.get(sid)
    log = c.controller.log
    if not existing:
        async def generate(text):
            assert module.find_session(sid)[1].name == content.splitlines()[0][:40]
            return storage.title.return_value
        storage.title.side_effect = generate
    assert receipt['input']['state'] == 'pending' and receipt['input']['dispatching']
    assert len(receipt['pending']) == 1
    assert 'prepared' not in receipt['input'] and 'prepared' not in receipt['pending'][0]
    frozen = dict(c.controller.inputs['failed-turn']['prepared'])
    assert frozen['initialization_error'] == storage.reason
    assert log.get_all_messages() == earlier and log.get_errors() == []
    # A retry before execution neither prepares again nor creates another input.
    assert send(client, 'failed-turn', sid, content).json()['data'] == receipt
    assert storage.prepare.call_count == 1

    client.portal.call(c._run)
    assert not any(event['type'] == 'failure' for event in c.events)
    chunks = [event['chunk'] for event in c.events if event['type'] == 'chunk']
    assert [chunk['type'] for chunk in chunks] == ['session', 'input', 'error', 'done']
    rows = log.get_all_messages()
    assert rows[:-2] == earlier
    user, assistant = rows[-2:]
    assert user['content'] == content and user['input_id'] == user['message_id'] == 'failed-turn'
    assert user['delivery'] == 'queue' and user['turn_id'] == assistant['turn_id']
    assert user['segment_id'] == assistant['segment_id'] == assistant['message_id']
    assert assistant['errored'] and assistant['content_placeholder']
    assert not assistant.get('interrupted')
    assert chunks[1]['meta']['input_id'] == 'failed-turn'
    assert chunks[1]['meta']['turn_id'] == user['turn_id']
    assert chunks[1]['meta']['segment_id'] == assistant['segment_id']
    assert chunks[1]['meta']['message']['content'] == content
    assert chunks[2]['meta'] == {'message': storage.reason, 'recoverable': False}
    errors = log.get_errors()
    assert len(errors) == 1 and errors[0]['message'] == storage.reason
    assert errors[0]['error_type'] == 'RuntimeError' and errors[0]['recoverable'] is False
    ends = log.get_loop_ends()
    assert len(ends) == 1
    assert ends[0]['duration_ms'] == chunks[-1]['meta']['duration_ms'] >= frozen['preparation_ms']
    assert ends[0]['seq'] > errors[0]['seq'] > assistant['seq']
    assert ends[0]['changed_files'] == []
    assert c.controller.inputs['failed-turn']['state'] == 'delivered'
    assert c.controller.pending() == [] and c.controller._preparing == {}
    assert c.controller.active_turn is None and not c.controller.stopping
    assert c.controller.inputs['failed-turn']['prepared'] == frozen
    for row in log.records():
        if row.get('input'):
            assert '_input_controller' not in row['input']['prepared']
            assert 'started_at' not in row['input']['prepared']
    storage.get_runtime.assert_not_awaited()
    storage.startup.assert_not_awaited()
    storage.autoname.assert_called_once()
    assert storage.autoname.call_args.args[2] == content
    if existing:
        expected_title = 'An established conversation'
        storage.title.assert_not_awaited()
        assert 'title' not in chunks[-1]['meta'] and 'category' not in chunks[-1]['meta']
    else:
        storage.title.assert_awaited_once_with(content)
        expected_title = 'Investigate startup failure' if generated_title else content.splitlines()[0][:40]
        if generated_title:
            assert chunks[-1]['meta']['title'] == expected_title
            assert chunks[-1]['meta']['category'] == 'coding'
            assert sidecar.get('sessions', sid)['category'] == 'coding'
        else:
            assert 'title' not in chunks[-1]['meta'] and 'category' not in chunks[-1]['meta']
    assert client.get(f'/api/sessions/{sid}').json()['data']['title'] == expected_title
    assert log.directory.exists() and module.find_session(sid) is not None
    assert len(client.get('/api/sessions').json()['data']) == 1
    history = client.get(f'/api/sessions/{sid}/messages').json()['data']
    assert len(history) == len(earlier) + 2
    assert history[-2]['message_id'] == 'failed-turn' and history[-2]['content'] == content
    assert history[-1]['content'] == ''
    assert [part['kind'] for part in history[-1]['parts']] == ['error']
    assert history[-1]['parts'][0]['text'] == storage.reason
    assert history[-1]['duration_ms'] == ends[0]['duration_ms']
    assert c.snapshot()['history'] == history and c.snapshot()['frames'] == []
    records = list(log.records())

    # Remove the transport only, then reconstruct from the actual SDK journal.
    module.conversations.pop(sid)
    restored = module.get(sid)
    assert restored is not c and restored.controller.log is not log
    assert restored.snapshot()['history'] == history
    assert restored.controller.inputs['failed-turn']['state'] == 'delivered'
    assert restored.controller.inputs['failed-turn']['prepared'] == frozen
    retry = send(client, 'failed-turn', sid, content)
    assert retry.status_code == 200 and retry.json()['data']['session_id'] == sid
    assert retry.json()['data']['input']['state'] == 'delivered'
    assert retry.json()['data']['pending'] == []
    # New-session retries also use the original input ID to resolve this session.
    if not existing:
        assert send(client, 'failed-turn', content=content).json()['data']['session_id'] == sid
    client.portal.call(restored._run)
    assert restored.controller.log.records() == records
    assert client.get(f'/api/sessions/{sid}/messages').json()['data'] == history
    assert storage.prepare.call_count == 1
    assert send(client, 'failed-turn', sid, 'different').status_code == 409


@pytest.mark.parametrize('skill_only', [False, True])
def test_initialization_error_persists_skills_and_attachments_on_replay(
        client, failed_turn_storage, skill_only):
    from app.backends.ms_agent import chat
    from app.schemas.chat import ChatMessage

    created = client.post('/api/sessions', json={'title': 'Session fixture'})
    assert created.status_code == 201
    sid = created.json()['data']['id']
    c = module.get(sid)
    c.controller.workspace.write_file('note.txt', 'fixture note')
    c.controller.workspace.write_file('picture.png', 'fixture image; never decoded or sent to a model')
    segments = [{'type': 'skill', 'id': 'src::fixture-reader', 'name': 'fixture-reader'}]
    files = []
    if not skill_only:
        segments.append({'type': 'text', 'text': 'Inspect the attached fixtures'})
        files = [{'name': 'note.txt', 'path': 'note.txt'},
                 {'name': 'picture.png', 'path': 'picture.png'}]
    message = ChatMessage(role='user', content=segments, files=files, skills=['legacy-reader'])
    body = {'input_id': 'skill-failure', 'session_id': sid,
            'message': message.model_dump(mode='json')}
    response = client.post('/api/chat/inputs', json=body)
    assert response.status_code == 200
    prompt, attachments = chat._compose_turn(message)
    expected_marker = {'original_text': prompt,
                       'skill_ids': ['fixture-reader', 'src::fixture-reader', 'legacy-reader'],
                       'segments': [segment.model_dump() for segment in message.content]}
    frozen = dict(c.controller.inputs['skill-failure']['prepared'])
    assert frozen['prompt'] == prompt and frozen['attachments'] == attachments
    assert frozen['marker'] == expected_marker
    client.portal.call(c._run)
    assert not any(event['type'] == 'failure' for event in c.events)
    log = c.controller.log
    user, assistant = log.get_all_messages()
    assert user['content'] == prompt and user['attachments'] == attachments
    assert user['input_id'] == 'skill-failure' and assistant['errored']
    markers = log.get_skill_invocations()
    assert len(markers) == 1
    assert {key: markers[0][key] for key in expected_marker} == expected_marker
    assert markers[0]['seq'] < user['seq']
    chunks = [event['chunk'] for event in c.events if event['type'] == 'chunk']
    assert [chunk['type'] for chunk in chunks] == ['session', 'input', 'error', 'done']
    assert chunks[1]['meta']['message'] == message.model_dump(mode='json')
    title_seed = '/fixture-reader' if skill_only else 'Inspect the attached fixtures'
    failed_turn_storage.title.assert_awaited_once_with(title_seed)
    history = client.get(f'/api/sessions/{sid}/messages').json()['data']
    assert history[0]['segments'] == expected_marker['segments']
    assert history[0]['content'] == ('' if skill_only else 'Inspect the attached fixtures')
    assert [file['path'] for file in history[0]['files']] == [file['path'] for file in files]
    assert all(file['exists'] for file in history[0]['files'])
    assert history[1]['parts'][0]['text'] == failed_turn_storage.reason
    records = list(log.records())
    module.conversations.pop(sid)
    restored = module.get(sid)
    assert restored.snapshot()['history'] == history
    assert client.post('/api/chat/inputs', json=body).status_code == 200
    client.portal.call(restored._run)
    assert restored.controller.log.records() == records
    assert restored.controller.inputs['skill-failure']['prepared'] == frozen
    assert failed_turn_storage.prepare.call_count == 1
    failed_turn_storage.get_runtime.assert_not_awaited()
    failed_turn_storage.startup.assert_not_awaited()


def test_different_input_recovers_after_replayed_initialization_error(
        client, failed_turn_storage, monkeypatch):
    from app.backends.ms_agent import chat, runtime

    first = send(client, 'failed-turn')
    assert first.status_code == 200
    sid = first.json()['data']['session_id']
    client.portal.call(module.get(sid)._run)
    failed_history = client.get(f'/api/sessions/{sid}/messages').json()['data']
    assert len(failed_history) == 2 and failed_history[1]['parts'][0]['text'] == failed_turn_storage.reason
    module.conversations.pop(sid)
    c = module.get(sid)
    assert c.snapshot()['history'] == failed_history
    original_rows = list(c.controller.log.get_all_messages())

    async def recover():
        rt = SimpleNamespace(
            sink=runtime.QueueEventSink(), turn_lock=asyncio.Lock(), watchers=0,
            run_task=Mock(done=lambda: False), agent=SimpleNamespace(session_log=c.controller.log),
            session=c.session, project=c.project)

        async def enqueue(prompt, **kwargs):
            assert prompt == 'try again with a repaired runtime'
            assert kwargs == {'marker': None, 'attachments': []}
            assert c.controller.active_input == 'recovery'
            assert c.controller.log.get_all_messages() == original_rows
            c.controller.append_message({'role': 'user', 'content': prompt})
            rt.sink.push({'type': 'input_delivered', 'input_id': 'recovery',
                          'turn_id': c.controller.active_turn, 'segment_id': c.controller.segment_id})
            c.controller.append_message({'role': 'assistant', 'content': 'Fixture recovery succeeded'})
            rt.sink.push({'type': 'content_delta', 'text': 'Fixture recovery succeeded'})
            rt.sink.push({'type': runtime.TURN_END})

        async def prepare(request):
            return {'prompt': request['message']['content'], 'attachments': [],
                    'marker': {'original_text': request['message']['content'], 'skill_ids': []}}

        rt.enqueue = AsyncMock(side_effect=enqueue)
        prepare = AsyncMock(side_effect=prepare)
        get_runtime = AsyncMock(return_value=rt)
        monkeypatch.setattr(c, 'prepare', prepare)
        monkeypatch.setattr(runtime.registry, 'get', get_runtime)
        monkeypatch.setattr(runtime.registry, 'peek_exact', lambda session_id: rt if session_id == sid else None)
        monkeypatch.setattr(chat, '_start_turn', failed_turn_storage.original_startup)
        from app.schemas.chat import ChatRequest
        receipt = await module.submit(ChatRequest(
            session_id=sid, input_id='recovery',
            message={'role': 'user', 'content': 'try again with a repaired runtime'}))
        assert receipt['session_id'] == sid and receipt['input']['dispatching']
        await asyncio.wait_for(c._run(), 2)
        assert not any(event['type'] == 'failure' for event in c.events)
        prepare.assert_awaited_once()
        get_runtime.assert_awaited_once()
        rt.enqueue.assert_awaited_once()
        assert not rt.turn_lock.locked() and rt.watchers == 0

    client.portal.call(recover)
    rows = c.controller.log.get_all_messages()
    assert rows[:2] == original_rows
    assert [row['role'] for row in rows] == ['user', 'assistant', 'user', 'assistant']
    assert rows[2]['input_id'] == 'recovery' and rows[2]['turn_id'] != rows[0]['turn_id']
    assert rows[3]['content'] == 'Fixture recovery succeeded' and not rows[3].get('errored')
    assert [error['message'] for error in c.controller.log.get_errors()] == [failed_turn_storage.reason]
    assert len(c.controller.log.get_loop_ends()) == 2
    assert c.controller.inputs['failed-turn']['state'] == c.controller.inputs['recovery']['state'] == 'delivered'
    assert 'initialization_error' not in c.controller.inputs['recovery']['prepared']
    assert c.controller.pending() == [] and c.controller.active_turn is None
    history = client.get(f'/api/sessions/{sid}/messages').json()['data']
    assert history[:2] == failed_history and history[-1]['content'] == 'Fixture recovery succeeded'
    records = list(c.controller.log.records())
    module.conversations.pop(sid)
    restored = module.get(sid)
    assert restored.snapshot()['history'] == history
    assert send(client, 'recovery', sid, 'try again with a repaired runtime').status_code == 200
    assert restored.controller.log.records() == records
    assert len(client.get('/api/sessions').json()['data']) == 1
    failed_turn_storage.title.assert_awaited_once_with('hello')


@pytest.mark.parametrize('failure', ['registry', 'driver'])
@pytest.mark.parametrize('transition', ['active', 'ended', 'replaced'])
@pytest.mark.parametrize('content', ['correction', '/help', [
    {'type': 'skill', 'id': 'fixture-reader', 'name': 'fixture-reader'},
    {'type': 'text', 'text': 'inspect the fixture'},
]])
def test_failed_steering_is_rejected_before_commit(client, monkeypatch, failure, transition, content):
    import httpx
    from app.backends.ms_agent import chat, runtime
    from ms_agent.agent.llm_agent import LLMAgent

    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    target = c.active_turn
    monkeypatch.setattr(module.Conversation, 'prepare', _ORIGINAL_PREPARE)
    kick = Mock()
    monkeypatch.setattr(conversation, 'kick', kick)
    expand = Mock(side_effect=AssertionError('Failed preparation must not expand input'))
    monkeypatch.setattr(chat, '_expand_skill_request', expand)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        reason = 'RuntimeError: fixture initialization failed'
        sink = runtime.QueueEventSink()
        driver_task = None
        if failure == 'driver':
            async def driver():
                await release.wait()
                sink.push({'type': runtime.DRIVER_ERROR, 'message': reason})
            driver_task = asyncio.create_task(driver())
        agent = LLMAgent.__new__(LLMAgent)
        agent._input_controller = c
        agent._event_sink = SimpleNamespace(emit=Mock())
        agent.session_log = None if failure == 'driver' else c.log
        hooks = AsyncMock()
        agent._hook_runtime = SimpleNamespace(is_empty=False, run_user_prompt_submit=hooks)
        rt = SimpleNamespace(agent=agent, sink=sink, run_task=driver_task,
                             input_source=SimpleNamespace(waiting=asyncio.Event()))
        async def get_runtime(project, session):
            entered.set()
            if failure == 'registry':
                await release.wait()
                raise RuntimeError('fixture initialization failed')
            return rt
        monkeypatch.setattr(runtime.registry, 'get', AsyncMock(side_effect=get_runtime))
        body = {'session_id': sid, 'input_id': 'failed-steer', 'delivery': 'steer',
                'expected_turn_id': target, 'message': {'role': 'user', 'content': content}}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                    base_url=str(client.base_url)) as http:
            task = asyncio.create_task(http.post('/api/chat/inputs', json=body))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                if transition != 'active':
                    c.append_message({'role': 'assistant', 'content': 'finished'})
                    assert c.finish()
                if transition == 'replaced':
                    await c.accept('next', {'message': {'role': 'user', 'content': 'next'}},
                                   AsyncMock(return_value={'prompt': 'next'}))
                    c.start_next()
                    c.append_message({'role': 'user', 'content': 'next'})
                records = list(c.log.records())
                release.set()
                reply = await asyncio.wait_for(task, 2)
                assert reply.status_code == 400 and reply.json()['message'] == reason
                assert 'failed-steer' not in c.inputs and c._preparing == {}
                assert c.log.records() == records and c.log.get_errors() == []
                rows = []
                assert await agent._consume_steering(rows) is False and rows == []
                agent._event_sink.emit.assert_not_called()
                hooks.assert_not_awaited()
                expand.assert_not_called()
                kick.assert_not_called()
                assert not c.has_steering()
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, *([driver_task] if driver_task else []), return_exceptions=True)

    client.portal.call(scenario)


def test_active_provider_disabled_rejects_steering_without_retiring_runtime(client, monkeypatch):
    from app.backends.ms_agent import model_link, runtime, sidecar, tool_settings
    from app.backends.ms_agent.common import sm_for

    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    conversation.session = sm_for(conversation.project).update(
        sid, model_provider='fixture', model='chat', reasoning_efforts={'fixture': {'chat': 'auto'}})
    c = conversation.controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    monkeypatch.setattr(module.Conversation, 'prepare', _ORIGINAL_PREPARE)
    monkeypatch.setattr(model_link, '_load', lambda: {'providers': {'fixture': {'models': ['chat']}}})
    monkeypatch.setattr(sidecar, '_load', lambda: {'providers': {'fixture': {'enabled': False}}})
    monkeypatch.setattr(tool_settings, 'ensure_tool_settings', lambda _: None)
    monkeypatch.setattr(runtime.registry, '_ensure_sweeper', lambda: None)

    async def scenario():
        lock = asyncio.Lock()
        await lock.acquire()
        rt = SimpleNamespace(turn_lock=lock, run_task=Mock(done=lambda: False), touch=Mock(),
                             agent=SimpleNamespace(context_operation=None), aclose=AsyncMock())
        monkeypatch.setitem(runtime.registry._runtimes, sid, rt)
        records = list(c.log.records())
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                    base_url=str(client.base_url)) as http:
            reply = await http.post('/api/chat/inputs', json={
                'session_id': sid, 'input_id': 'disabled-provider', 'delivery': 'steer',
                'expected_turn_id': c.active_turn, 'message': {'role': 'user', 'content': '/help'}})
        assert reply.status_code == 400 and 'provider is disabled' in reply.json()['message']
        assert 'disabled-provider' not in c.inputs and c.log.records() == records
        assert runtime.registry.peek_exact(sid) is rt and lock.locked()
        rt.aclose.assert_not_awaited()
        runtime.registry._runtimes.pop(sid)
        lock.release()

    client.portal.call(scenario)


@pytest.mark.parametrize('delivery, transition', [('steer', 'idle'), ('queue', 'active')])
def test_failed_preparation_keeps_frozen_queue_delivery(client, monkeypatch, delivery, transition):
    from app.backends.ms_agent.runtime import registry

    sid = send(client).json()['data']['session_id']
    c = module.get(sid).controller
    if transition == 'idle':
        c.withdraw('one', 1)
    else:
        c.start_next()
        c.append_message({'role': 'user', 'content': 'hello'})
    target = c.active_turn
    monkeypatch.setattr(module.Conversation, 'prepare', _ORIGINAL_PREPARE)
    async def fail(project, session):
        if transition == 'idle':
            await c.accept('leader', {'message': {'role': 'user', 'content': 'leader'}},
                           AsyncMock(return_value={'prompt': 'leader'}))
            c.start_next()
            c.append_message({'role': 'user', 'content': 'leader'})
        else:
            c.append_message({'role': 'assistant', 'content': 'finished'})
            c.finish()
        raise RuntimeError('fixture failure')
    monkeypatch.setattr(registry, 'get', fail)
    reply = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'queued-error', 'delivery': delivery,
        'expected_turn_id': target, 'message': {'role': 'user', 'content': 'hello'}})
    assert reply.status_code == 200
    item = c.inputs['queued-error']
    assert item['delivery'] == 'queue' and item['target_turn_id'] is None
    assert item['prepared']['initialization_error'] == 'RuntimeError: fixture failure'


@pytest.mark.parametrize('hook_action', ['allow', 'deny', 'block'])
def test_real_steering_preparation_expands_skill_and_runs_hook(client, monkeypatch, hook_action):
    from app.backends.ms_agent import chat, runtime, session_models
    from ms_agent.agent.llm_agent import LLMAgent
    from ms_agent.command import CommandRouter, register_builtin_commands
    from ms_agent.hooks.events import HookResult
    from ms_agent.llm.utils import Message

    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    monkeypatch.setattr(module.Conversation, 'prepare', _ORIGINAL_PREPARE)
    router = CommandRouter()
    register_builtin_commands(router)
    hook = AsyncMock(return_value=HookResult(action=hook_action, reason='fixture hook declined'))
    agent = LLMAgent.__new__(LLMAgent)
    agent.session_log = c.log
    agent._get_command_router = lambda: router
    agent._hook_runtime = SimpleNamespace(is_empty=False, run_user_prompt_submit=hook)
    agent._event_sink = SimpleNamespace(emit=Mock())
    agent._attach_memory_recall = AsyncMock()
    agent.runtime = SimpleNamespace(should_stop=True)
    rt = SimpleNamespace(agent=agent, run_task=Mock(done=lambda: False),
                         input_source=SimpleNamespace(waiting=asyncio.Event()))
    monkeypatch.setattr(runtime.registry, 'get', AsyncMock(return_value=rt))
    expand = Mock(return_value=('submit', 'expanded fixture prompt',
                               {'original_text': '/fixture-reader inspect', 'skill_ids': ['fixture-reader']}))
    monkeypatch.setattr(chat, '_expand_skill_request', expand)
    monkeypatch.setattr(session_models, 'prepare', lambda *args: (
        SimpleNamespace(reasoning_efforts={'fixture': {'chat': 'auto'}}),
        SimpleNamespace(key=('fixture', 'chat'))))
    before = list(c.log.records())
    body = {'session_id': sid, 'input_id': 'prepared-steer', 'delivery': 'steer',
            'expected_turn_id': c.active_turn,
            'message': {'role': 'user', 'content': '/fixture-reader inspect', 'skills': ['fixture-reader']}}
    reply = client.post('/api/chat/inputs', json=body)
    hook.assert_awaited_once_with('expanded fixture prompt')
    expand.assert_called_once_with(rt, '/fixture-reader inspect', ['fixture-reader'])
    if hook_action != 'allow':
        assert reply.status_code == 400 and reply.json()['message'] == 'fixture hook declined'
        assert c.log.records() == before and 'prepared-steer' not in c.inputs
        agent._event_sink.emit.assert_not_called()
        return
    assert reply.status_code == 200
    rows = [Message(role='assistant', content='previous response')]
    assert client.portal.call(agent._consume_steering, rows)
    assert rows[-1].content == 'expanded fixture prompt' and not agent.runtime.should_stop
    assert c.inputs['prepared-steer']['state'] == 'delivered'
    assert c.log.get_all_messages()[-1]['content'] == 'expanded fixture prompt'
    assert agent._event_sink.emit.call_args.args[0].input_id == 'prepared-steer'
    records = list(c.log.records())
    assert client.post('/api/chat/inputs', json=body).status_code == 200
    assert c.log.records() == records and hook.await_count == 1
    rejected = client.post('/api/chat/inputs', json={**body, 'input_id': 'admin',
                                                   'message': {'role': 'user', 'content': '/help'}})
    assert rejected.status_code == 409 and c.log.records() == records
    assert hook.await_count == 1


@pytest.mark.parametrize('failure', ['registry', 'driver'])
def test_multiple_initialization_errors_keep_command_identity_on_reload(client, monkeypatch, failure):
    from app.backends.ms_agent import chat, runtime

    monkeypatch.setattr(module.Conversation, 'prepare', _ORIGINAL_PREPARE)
    reason = 'RuntimeError: fixture initialization failed'
    async def fail(project, session):
        if failure == 'registry':
            raise RuntimeError('fixture initialization failed')
        sink = runtime.QueueEventSink()
        sink.push({'type': runtime.DRIVER_ERROR, 'message': reason})
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        return SimpleNamespace(agent=SimpleNamespace(session_log=None), run_task=task, sink=sink,
                               input_source=SimpleNamespace(waiting=asyncio.Event()))
    monkeypatch.setattr(runtime.registry, 'get', fail)
    monkeypatch.setattr(chat, '_start_turn', AsyncMock(side_effect=AssertionError('Failed input cannot start')))
    monkeypatch.setattr(chat, '_apply_title', AsyncMock(return_value=None))
    sid = None
    turns = []
    for identity, content in [('ordinary', 'hello'), ('help-one', '/help'), ('help-two', '/help')]:
        reply = send(client, identity, sid, content)
        assert reply.status_code == 200
        sid = reply.json()['data']['session_id']
        conversation = module.get(sid)
        c = conversation.controller
        client.portal.call(conversation._run)
        errors = c.log.get_errors()
        assert [e['input_id'] for e in errors] == ['ordinary', 'help-one', 'help-two'][:len(errors)]
        assert len(errors) == len(turns) + 1 and all(e['message'] == reason for e in errors)
        turns.append(errors[-1]['turn_id'])
        assert len(set(turns)) == len(turns)
        assert [m['content'] for m in c.log.get_all_messages() if m['role'] == 'user'] == ['hello']
        assert c.inputs[identity]['state'] == 'delivered'
        chunks = [e['chunk'] for e in conversation.events if e['type'] == 'chunk']
        assert sum(chunk['type'] == 'input' and chunk['meta']['input_id'] == identity for chunk in chunks) == 1
        history = client.get(f'/api/sessions/{sid}/messages').json()['data']
        assert [m['content'] for m in history if m['role'] == 'user'] == ['hello'] + ['/help'] * (len(turns) - 1)
        assert sum(part['kind'] == 'error' for m in history for part in m.get('parts') or []) == len(turns)
        records = list(c.log.records())
        module.conversations.pop(sid)
        restored = module.get(sid)
        assert restored.snapshot()['history'] == history
        assert send(client, identity, sid, content).json()['data']['input']['state'] == 'delivered'
        client.portal.call(restored._run)
        assert restored.controller.log.records() == records


@pytest.mark.parametrize('startup_error', ['runtime', 'http'])
def test_start_turn_exception_seals_admitted_input_like_initialization_error(
        client, failed_turn_storage, monkeypatch, startup_error):
    from fastapi import HTTPException

    async def prepare(self, request):
        return {'prompt': request['message']['content'], 'attachments': [],
                'marker': {'original_text': request['message']['content'], 'skill_ids': []}}

    monkeypatch.setattr(module.Conversation, 'prepare', prepare)
    reason = 'Fixture startup became unavailable'
    failed_turn_storage.startup.side_effect = (
        HTTPException(409, reason) if startup_error == 'http' else RuntimeError(reason))
    expected = reason if startup_error == 'http' else f'RuntimeError: {reason}'
    response = send(client, 'start-failure')
    assert response.status_code == 200
    c = module.get(response.json()['data']['session_id'])
    client.portal.call(c._run)
    assert not any(event['type'] == 'failure' for event in c.events)
    assert [row['role'] for row in c.controller.log.get_all_messages()] == ['user', 'assistant']
    assert c.controller.inputs['start-failure']['state'] == 'delivered'
    assert c.controller.log.get_errors()[0]['message'] == expected
    chunks = [event['chunk'] for event in c.events if event['type'] == 'chunk']
    assert [chunk['type'] for chunk in chunks] == ['session', 'input', 'error', 'done']
    assert chunks[2]['meta']['message'] == expected
    assert chunks[-1]['meta']['title'] == 'Investigate startup failure'
    assert chunks[-1]['meta']['category'] == 'coding'
    assert c.controller.log.get_loop_ends()[0]['duration_ms'] == chunks[-1]['meta']['duration_ms']
    failed_turn_storage.startup.assert_awaited_once()
    failed_turn_storage.get_runtime.assert_not_awaited()


@pytest.mark.parametrize('viewers', [0, 1])
def test_initialization_error_read_acknowledgement_only_clears_viewed_session(
        client, failed_turn_storage, viewers):
    from app.backends.ms_agent import sidecar

    response = send(client, 'read-error')
    assert response.status_code == 200
    sid = response.json()['data']['session_id']
    conversation = module.get(sid)
    conversation.viewers = viewers
    client.portal.call(conversation._run)
    assert client.get(f'/api/sessions/{sid}').json()['data']['unread'] is (viewers == 0)
    assert conversation.snapshot()['history'][1]['parts'][0]['text'] == failed_turn_storage.reason
    records = list(conversation.controller.log.records())
    other = client.post('/api/sessions', json={'title': 'Other unread session'})
    assert other.status_code == 201
    other_id = other.json()['data']['id']
    sidecar.merge('sessions', other_id, {'unread': True})

    for _ in range(2):
        read = client.post(f'/api/sessions/{sid}/read')
        assert read.status_code == 200 and read.json() == {'code': 0, 'message': 'success', 'data': None}
        assert client.get(f'/api/sessions/{sid}').json()['data']['unread'] is False
        assert client.get(f'/api/sessions/{other_id}').json()['data']['unread'] is True
        assert conversation.controller.log.records() == records


def test_initialization_error_cancellation_closes_pending_title_task(
        client, failed_turn_storage):
    response = send(client, 'cancel-title')
    assert response.status_code == 200
    conversation = module.get(response.json()['data']['session_id'])

    async def scenario():
        entered, closed = asyncio.Event(), asyncio.Event()

        async def generate(text):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        failed_turn_storage.title.side_effect = generate
        worker = asyncio.create_task(conversation._run())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            assert closed.is_set()
            assert [row['role'] for row in conversation.controller.log.get_all_messages()] == ['user', 'assistant']
            assert conversation.controller.log.get_errors()[0]['message'] == failed_turn_storage.reason
            assert not any(event.get('chunk', {}).get('type') == 'done' for event in conversation.events)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    client.portal.call(scenario)


@pytest.mark.parametrize('partial', [False, True])
def test_unexpected_worker_error_is_persisted_without_duplicate_failure(
        client, failed_turn_storage, monkeypatch, partial):
    from app.backends.ms_agent import chat

    response = send(client, 'worker-error')
    sid = response.json()['data']['session_id']
    conversation = module.get(sid)
    reason = 'RuntimeError: fixture stream mapper failed'

    async def fail(req, prepared):
        if partial:
            conversation.controller.append_message({'role': 'user', 'content': prepared['prompt']})
            conversation.controller.append_message({'role': 'assistant', 'content': 'Partial fixture reply'})
            yield {'data': json.dumps({'type': 'text', 'content': 'Partial fixture reply'})}
        raise RuntimeError('fixture stream mapper failed')

    monkeypatch.setattr(chat, 'run_turn', fail)
    client.portal.call(conversation._run)
    snapshot = conversation.snapshot()
    assert not snapshot['running'] and not snapshot['frames']
    assert len(snapshot['history']) == 2
    assert snapshot['history'][0]['content'] == 'hello'
    assert any(part.get('kind') == 'error' and part.get('text') == reason
               for part in snapshot['history'][1]['parts'])
    if partial:
        assert 'Partial fixture reply' in snapshot['history'][1]['content']
    assert conversation.controller.inputs['worker-error']['state'] == 'delivered'
    assert len(conversation.controller.log.get_errors()) == 1
    assert not any(event['type'] == 'failure' for event in conversation.events)
    client.portal.call(conversation._run)
    assert conversation.snapshot()['history'] == snapshot['history']
    restored = module.Conversation(conversation.project, conversation.session)
    assert restored.snapshot()['history'] == snapshot['history']


def test_queued_model_revalidation_uses_normal_error_and_title_flow(
        client, failed_turn_storage, monkeypatch):
    from app.backends.ms_agent import session_models
    from app.backends.ms_agent.mapping import encode_model_id
    from fastapi import HTTPException

    response = send(client, 'revalidation-error')
    sid = response.json()['data']['session_id']
    conversation = module.get(sid)
    prepared = conversation.controller.inputs['revalidation-error']['prepared']
    prepared['model_id'] = encode_model_id('fixture', 'model')
    prepared['reasoning_effort'] = 'none'
    frozen = dict(prepared)
    reason = 'Fixture queued provider was disabled'
    monkeypatch.setattr(session_models, 'validate_selection', Mock(side_effect=HTTPException(400, reason)))
    client.portal.call(conversation._run)
    snapshot = conversation.snapshot()
    assert not snapshot['running'] and len(snapshot['history']) == 2
    assert snapshot['history'][1]['parts'][0]['text'] == reason
    assert prepared == frozen
    failed_turn_storage.title.assert_awaited_once()
    assert client.get(f'/api/sessions/{sid}').json()['data']['title'] == 'Investigate startup failure'
    assert not any(event['type'] == 'failure' for event in conversation.events)


@pytest.mark.asyncio
async def test_initialization_error_lookup_preserves_broadcast_replay():
    from app.backends.ms_agent.runtime import DRIVER_DONE, DRIVER_ERROR, QueueEventSink

    sink = QueueEventSink()
    assert sink.error_message is None
    events = [
        {'type': 'error', 'message': 'Earlier fixture failure'},
        {'type': DRIVER_ERROR, 'message': 'Latest fixture failure'},
        {'type': 'error', 'message': ''},
        {'type': 'notice', 'message': 'Not an initialization error'},
        {'type': DRIVER_DONE},
    ]
    for event in events:
        sink.push(event)
    first, cursor = await sink.next_event(0)  # An existing viewer has already advanced.
    assert first['message'] == 'Earlier fixture failure' and cursor == 1
    for _ in range(2):
        assert sink.error_message == 'Latest fixture failure'
        assert sink.size == len(events)
        replayed, position = [], 0
        while position < sink.size:
            event, position = await sink.next_event(position)
            replayed.append({key: value for key, value in event.items() if key != '_ts'})
        assert replayed == events
    sink.new_turn()
    assert sink.size == 0 and sink.error_message is None


@pytest.mark.parametrize('pause', ['stopped', 'restart', 'stopped-restart'])
def test_paused_queue_new_send_stays_held_until_resume_across_api_and_sse(client, pause):
    first = send(client, 'old', content='old')
    assert first.status_code == 200
    sid = first.json()['data']['session_id']
    assert send(client, 'waiting', sid, 'waiting').status_code == 200
    conversation = module.get(sid)
    if pause != 'restart':
        conversation.controller.hold()
        conversation.controller.stopped()
    if pause != 'stopped':
        # Rebuild only the in-memory adapter, using its durable session journal.
        module.conversations.pop(sid)
        restored = client.get(f'/api/chat/sessions/{sid}/inputs')
        assert restored.status_code == 200
        conversation = module.get(sid)
    c = conversation.controller
    reason = 'restart' if pause == 'restart' else 'stopped'
    assert not c.stopping and c.start_next() is None

    response = send(client, 'new', sid, 'new')
    assert response.status_code == 200
    receipt = response.json()['data']
    assert receipt['input']['input_id'] == 'new'
    assert receipt['input']['state'] == 'pending'
    assert receipt['input']['held'] == reason
    assert receipt['input']['dispatching'] is False
    assert receipt['input']['delivery'] == 'queue'
    assert receipt['input']['target_turn_id'] is None

    async def read_event(cursor=None):
        stream = conversation.subscribe(cursor)
        try:
            return json.loads((await anext(stream))['data'])
        finally:
            await stream.aclose()

    snapshot = client.portal.call(read_event)
    state_event = client.portal.call(
        read_event, f'{conversation.epoch}:{conversation.sequence - 1}')
    assert snapshot['type'] == 'snapshot' and snapshot['history'] == []
    assert state_event['type'] == 'state'
    assert state_event == conversation.events[-1]
    http_state = client.get(f'/api/chat/sessions/{sid}/inputs')
    assert http_state.status_code == 200
    for state in [receipt, http_state.json()['data'], conversation.state(),
                  conversation.snapshot(), snapshot, state_event]:
        assert [item['input_id'] for item in state['pending']] == ['old', 'waiting', 'new']
        assert all(item['state'] == 'pending' and item['held'] == reason
                   and item['dispatching'] is False for item in state['pending'])
        assert state['turn_id'] is None and not state['running'] and not state['stopping']
    assert conversation.viewers == 0
    assert c.start_next() is None and c.log.get_all_messages() == []
    assert client.get(f'/api/sessions/{sid}/messages').json()['data'] == []

    resumed = client.post(f'/api/chat/sessions/{sid}/inputs/resume')
    assert resumed.status_code == 200
    pending = resumed.json()['data']['pending']
    assert [item['input_id'] for item in pending] == ['old', 'waiting', 'new']
    assert all(item['held'] is None and item['delivery'] == 'queue'
               and item['target_turn_id'] is None for item in pending)
    assert [item['dispatching'] for item in pending] == [True, False, False]
    assert c.log.get_all_messages() == []
    turns = []
    for identity in ['old', 'waiting', 'new']:
        item = c.start_next()
        assert item['input_id'] == identity and item['held'] is None
        assert c.active_turn not in turns
        turns.append(c.active_turn)
        c.append_message({'role': 'user', 'content': item['prepared']['prompt'],
                          'input_id': identity})
        assert c.take_steering() == [] and c.finish()
    assert c.pending() == [] and c.start_next() is None
    rows = c.log.get_all_messages()
    assert [row['input_id'] for row in rows] == ['old', 'waiting', 'new']
    assert [row['turn_id'] for row in rows] == turns
    module.conversations.pop(sid)
    assert client.get(f'/api/chat/sessions/{sid}/inputs').json()['data']['pending'] == []
    assert module.get(sid).controller.start_next() is None


def _assert_session_pending_status(client, sid, expected, *, in_memory=True):
    listed = client.get('/api/sessions')
    detailed = client.get(f'/api/sessions/{sid}')
    presence = client.post('/api/presence')
    for response in (listed, detailed, presence):
        assert response.status_code == 200 and response.json()['code'] == 0
    session = next(item for item in listed.json()['data'] if item['id'] == sid)
    assert session['pending_status'] == expected
    assert detailed.json()['data']['pending_status'] == expected
    data = presence.json()['data']
    assert isinstance(data['running'], list)
    if in_memory:
        assert data['pending'][sid] == expected
    else:
        # Presence deliberately reports only already-loaded conversations.
        assert sid not in data['pending']


def test_session_pending_status_follows_dispatch_stop_resume_and_consumption(client):
    first = send(client, 'first', content='first')
    assert first.status_code == 200
    sid = first.json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    assert first.json()['data']['input']['dispatching'] is True
    _assert_session_pending_status(client, sid, None)

    assert send(client, 'second', sid, 'second').status_code == 200
    _assert_session_pending_status(client, sid, 'queued')
    assert send(client, 'third', sid, 'third').status_code == 200
    assert [item['dispatching'] for item in conversation.state()['pending']] == [True, False, False]
    assert c.start_next()['input_id'] == 'first'
    _assert_session_pending_status(client, sid, 'queued')
    c.append_message({'role': 'user', 'input_id': 'first', 'content': 'first'})
    _assert_session_pending_status(client, sid, 'queued')

    c.hold('stopped')
    _assert_session_pending_status(client, sid, 'paused')
    c.stopped()
    assert all(item['held'] == 'stopped' for item in c.pending())
    _assert_session_pending_status(client, sid, 'paused')
    resumed = client.post(f'/api/chat/sessions/{sid}/inputs/resume')
    assert resumed.status_code == 200
    pending = resumed.json()['data']['pending']
    assert [item['input_id'] for item in pending] == ['second', 'third']
    assert [item['dispatching'] for item in pending] == [True, False]
    assert all(item['held'] is None for item in pending)
    _assert_session_pending_status(client, sid, 'queued')

    for identity, before, after in [('second', 'queued', 'queued'), ('third', None, None)]:
        assert c.start_next()['input_id'] == identity
        _assert_session_pending_status(client, sid, before)
        c.append_message({'role': 'user', 'input_id': identity, 'content': identity})
        _assert_session_pending_status(client, sid, after)
        assert c.finish()
        # The remaining idle head is dispatching, not a visible queue item.
        _assert_session_pending_status(client, sid, None)
    assert c.pending() == [] and c.start_next() is None
    assert [row['input_id'] for row in c.log.get_all_messages()] == ['first', 'second', 'third']


@pytest.mark.parametrize('paused', [False, True])
def test_session_pending_status_clears_when_last_visible_input_is_withdrawn(client, paused):
    sid = send(client).json()['data']['session_id']
    c = module.get(sid).controller
    c.start_next()
    c.append_message({'role': 'user', 'content': 'hello'})
    assert send(client, 'last', sid).status_code == 200
    if paused:
        c.hold('stopped')
        c.stopped()
    _assert_session_pending_status(client, sid, 'paused' if paused else 'queued')

    withdrawn = client.delete(f'/api/chat/sessions/{sid}/inputs/last', params={'revision': 1})
    assert withdrawn.status_code == 200
    assert c.inputs['last']['state'] == 'cancelled' and c.pending() == []
    _assert_session_pending_status(client, sid, None)


@pytest.mark.parametrize('active', [False, True])
def test_session_pending_status_excludes_promoted_submitted_input_unless_held(client, active):
    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    if active:
        c.start_next()
        c.append_message({'role': 'user', 'content': 'hello'})
    assert send(client, 'promoted', sid).status_code == 200
    _assert_session_pending_status(client, sid, 'queued')
    promoted = client.post(f'/api/chat/sessions/{sid}/inputs/promoted/promote', json={
        'revision': 1, 'expected_turn_id': c.active_turn})
    assert promoted.status_code == 200
    item = next(item for item in promoted.json()['data']['pending'] if item['input_id'] == 'promoted')
    assert item['submitted_at'] > 0 and item['held'] is None
    assert item['dispatching'] is not active
    if not active:
        assert client.delete(f'/api/chat/sessions/{sid}/inputs/one', params={'revision': 1}).status_code == 200
    _assert_session_pending_status(client, sid, None)

    assert send(client, 'tail', sid).status_code == 200
    _assert_session_pending_status(client, sid, 'queued')
    assert client.delete(f'/api/chat/sessions/{sid}/inputs/tail', params={'revision': 1}).status_code == 200
    _assert_session_pending_status(client, sid, None)
    c.hold('stopped')
    c.stopped()
    assert c.pending()[0]['submitted_at'] > 0 and c.pending()[0]['held'] == 'stopped'
    _assert_session_pending_status(client, sid, 'paused')
    c.resume()
    _assert_session_pending_status(client, sid, None)
    assert c.start_next()['input_id'] == 'promoted'
    c.append_message({'role': 'user', 'input_id': 'promoted', 'content': 'hello'})
    assert c.finish() and c.pending() == []
    _assert_session_pending_status(client, sid, None)


def test_session_pending_status_prefers_held_over_visible_unheld_input(client):
    sid = send(client, 'head').json()['data']['session_id']
    assert send(client, 'held', sid).status_code == 200
    conversation = module.get(sid)
    c = conversation.controller
    c.hold('stopped')
    c.stopped()
    promoted = client.post(f'/api/chat/sessions/{sid}/inputs/head/promote', json={
        'revision': 1, 'expected_turn_id': None})
    assert promoted.status_code == 200
    assert c.start_next()['input_id'] == 'head'
    c.append_message({'role': 'user', 'input_id': 'head', 'content': 'hello'})
    steered = client.post('/api/chat/inputs', json={
        'session_id': sid, 'input_id': 'unheld', 'delivery': 'steer',
        'expected_turn_id': c.active_turn,
        'message': {'role': 'user', 'content': 'correction'}})
    assert steered.status_code == 200
    pending = conversation.state()['pending']
    assert [(item['input_id'], item['held'], item['dispatching']) for item in pending] == [
        ('held', 'stopped', False), ('unheld', None, False)]
    assert 'submitted_at' not in pending[1]
    _assert_session_pending_status(client, sid, 'paused')
    assert client.delete(f'/api/chat/sessions/{sid}/inputs/held', params={'revision': 1}).status_code == 200
    _assert_session_pending_status(client, sid, 'queued')


@pytest.mark.parametrize('outcome', ['queued', 'paused', 'canonical', 'withdrawn', 'promoted'])
def test_session_pending_status_disk_fallback_is_read_only_without_rebuilding(client, monkeypatch, outcome):
    from ms_agent.session.input_controller import SessionInputController
    from ms_agent.session.session_log import SessionLog

    sid = send(client).json()['data']['session_id']
    conversation = module.get(sid)
    c = conversation.controller
    if outcome == 'paused':
        c.hold('stopped')
        c.stopped()
    elif outcome == 'canonical':
        c.start_next()
        c.append_message({'role': 'user', 'content': 'hello'})
        assert c.finish()
        # Delivery has no replacing input_event: the canonical row is decisive.
        events = [row for row in c.log.records() if row.get('_type') == 'input_event' and row.get('input')]
        assert events[-1]['input']['state'] == 'pending'
        assert c.log.get_all_messages()[0]['input_id'] == 'one'
        _assert_session_pending_status(client, sid, None)
    elif outcome == 'withdrawn':
        assert client.delete(f'/api/chat/sessions/{sid}/inputs/one', params={'revision': 1}).status_code == 200
        assert c.inputs['one']['state'] == 'cancelled'
    elif outcome == 'promoted':
        promoted = client.post(f'/api/chat/sessions/{sid}/inputs/one/promote', json={
            'revision': 1, 'expected_turn_id': None})
        assert promoted.status_code == 200 and c.pending()[0]['submitted_at'] > 0
        _assert_session_pending_status(client, sid, None)

    expected = None if outcome in ('canonical', 'withdrawn') else 'paused'
    assert module.conversations.pop(sid) is conversation
    directory = c.log.directory
    original = {path.name: path.read_bytes() for path in directory.glob('*.json*')}
    assert any(name.endswith('.jsonl') for name in original)
    with monkeypatch.context() as guard:
        guard.setattr(module.Conversation, '__init__', Mock(side_effect=AssertionError('GET must not construct Conversation')))
        guard.setattr(SessionInputController, '__init__', Mock(side_effect=AssertionError('GET must not restore a writing controller')))
        guard.setattr(SessionLog, '_append_line', Mock(side_effect=AssertionError('GET must not append journal records')))
        for _ in range(2):
            _assert_session_pending_status(client, sid, expected, in_memory=False)
            assert sid not in module.conversations
            assert {path.name: path.read_bytes() for path in directory.glob('*.json*')} == original

    if expected == 'paused':
        # Only an explicit input read reconstructs the held queue; GET above did not.
        restored = client.get(f'/api/chat/sessions/{sid}/inputs')
        assert restored.status_code == 200
        pending = restored.json()['data']['pending']
        assert pending and all(item['held'] and not item['dispatching'] for item in pending)
        _assert_session_pending_status(client, sid, 'paused')
        c = module.get(sid).controller
        assert c.start_next() is None
        assert client.post(f'/api/chat/sessions/{sid}/inputs/resume').status_code == 200
        _assert_session_pending_status(client, sid, None)


def test_presence_pending_uses_only_existing_conversations_without_disk_scan(client, monkeypatch):
    from app.backends.ms_agent.runtime import registry
    from ms_agent.project import ProjectManager, SessionManager
    from ms_agent.session.session_log import SessionLog

    idle = send(client, 'idle').json()['data']['session_id']
    queued = send(client, 'queue-head').json()['data']['session_id']
    assert send(client, 'queue-tail', queued).status_code == 200
    paused = send(client, 'paused').json()['data']['session_id']
    module.get(paused).controller.hold('stopped')
    module.get(paused).controller.stopped()
    cold = send(client, 'cold').json()['data']['session_id']
    module.conversations.pop(cold)
    _assert_session_pending_status(client, idle, None)
    _assert_session_pending_status(client, queued, 'queued')
    _assert_session_pending_status(client, paused, 'paused')
    _assert_session_pending_status(client, cold, 'paused', in_memory=False)
    expected = {idle: None, queued: 'queued', paused: 'paused'}
    existing = dict(module.conversations)
    running = registry.running_sessions()

    with monkeypatch.context() as guard:
        guard.setattr(module, 'get', Mock(side_effect=AssertionError('Presence must not load conversations')))
        guard.setattr(module.Conversation, '__init__', Mock(side_effect=AssertionError('Presence must not create conversations')))
        guard.setattr(ProjectManager, 'list', Mock(side_effect=AssertionError('Presence must not enumerate projects')))
        guard.setattr(SessionManager, 'list', Mock(side_effect=AssertionError('Presence must not enumerate sessions')))
        guard.setattr(SessionManager, 'get_session_log', Mock(side_effect=AssertionError('Presence must not open session logs')))
        guard.setattr(SessionLog, 'records', Mock(side_effect=AssertionError('Presence must not scan session logs')))
        for _ in range(2):
            response = client.post('/api/presence')
            assert response.status_code == 200 and response.json()['code'] == 0
            data = response.json()['data']
            assert data['running'] == running
            assert data['pending'] == expected
            assert module.conversations == existing
        for sid in list(existing):
            module.conversations.pop(sid)
        empty = client.post('/api/presence')
        assert empty.status_code == 200 and empty.json()['data']['pending'] == {}
        assert module.conversations == {}
