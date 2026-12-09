"""Fork API keeps history boundaries, models and origin links consistent."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.backends.ms_agent import chat, common, sidecar
from app.backends.ms_agent.runtime import DRIVER_DONE, DRIVER_ERROR, TURN_END, QueueEventSink
from app.core.settings import settings
from app.schemas.chat import ChatMessage, ChatRequest
from ms_agent.session.replay import fork_points


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path))
    monkeypatch.setattr(settings, 'ms_agent_llm_model', '')
    from app.main import create_app
    with TestClient(create_app()) as client:
        yield client


def test_fork_api_history_origin_and_source_deletion(client):
    source = client.post('/api/sessions', json={'title': 'Source'}).json()['data']
    project, session, manager = common.find_session(source['id'])
    log = manager.get_session_log(session)
    log.append({'role': 'user', 'content': 'First question'})
    answer = log.append({'role': 'assistant', 'content': 'First answer'})
    log.record_turn_checkpoint(1)
    log.record_loop_end({'duration_ms': 10})
    endpoint = f"/api/sessions/{session.id}"
    history = client.get(endpoint + '/messages').json()['data']
    point = history[-1]['fork_after_seq']
    assert history[-1]['log_seq'] == answer
    # Source advances; the old UI selection is still a valid prefix.
    log.append({'role': 'user', 'content': 'Later question'})
    fork = client.post(endpoint + '/fork', json={'after_seq': point, 'request_id': 'retry'})
    assert fork.status_code == 201, fork.text
    child = fork.json()['data']
    assert child['title'] == 'Source (2)' and child['model_id'] == source['model_id']
    retry = client.post(endpoint + '/fork', json={'after_seq': point, 'request_id': 'retry'})
    assert retry.json()['data']['id'] == child['id']
    child_endpoint = f"/api/sessions/{child['id']}"
    copied = client.get(child_endpoint + '/messages').json()['data']
    assert [m['content'] for m in copied] == ['First question', 'First answer']
    assert copied[-1]['fork_origin']['assistant_seq'] == answer
    assert copied[-1]['fork_origin']['available']
    client.delete(endpoint)
    copied = client.get(child_endpoint + '/messages').json()['data']
    assert not copied[-1]['fork_origin']['available']
    assert client.get(child_endpoint).status_code == 200


def test_incomplete_fork_rejected_and_missing_source_not_created(client):
    source = client.post('/api/sessions', json={'title': 'Incomplete'}).json()['data']
    _, session, manager = common.find_session(source['id'])
    log = manager.get_session_log(session)
    seq = log.append({'role': 'user', 'content': 'still waiting'})
    url = f"/api/sessions/{session.id}/fork"
    assert client.post(url, json={'after_seq': seq, 'request_id': 'one'}).status_code == 409
    assert client.post(url, json={'after_seq': True, 'request_id': 'one'}).status_code == 422
    assert client.post('/api/sessions/missing/fork', json={'after_seq': 1, 'request_id': 'one'}).status_code == 404
    assert len(client.get('/api/sessions').json()['data']) == 1


def test_compacted_tool_history_keeps_original_results_and_no_future_plan(client):
    source = client.post('/api/sessions', json={'title': 'Tool history'}).json()['data']
    project, session, manager = common.find_session(source['id'])
    log = manager.get_session_log(session)
    log.append({'role': 'user', 'content': 'Inspect file'})
    log.append({'role': 'assistant', 'tool_calls': [{
        'id': 'read', 'tool_name': 'file_system---read_file', 'arguments': '{"path":"a.txt"}'}]})
    log.append({'role': 'tool', 'tool_call_id': 'read', 'content': 'COMPLETE ORIGINAL RESULT'})
    log.append({'role': 'assistant', 'content': 'Done'})
    log.record_turn_checkpoint(1)
    saved = [dict(row) for row in log.get_visible_messages()]
    saved[2]['content'] = '[compacted]'
    log.commit_compaction(saved, {})
    endpoint = f'/api/sessions/{session.id}'
    history = client.get(endpoint + '/messages').json()['data']
    assert 'COMPLETE ORIGINAL RESULT' in str(history)
    assert '[compacted]' not in str(history)
    # A branch with no historical plan must not pick up a later shared plan.
    from pathlib import Path
    import json
    (Path(project.path) / 'plan.json').write_text(json.dumps({
        'todos': [{'id': 'later', 'content': 'Future task', 'status': 'pending'}]}))
    child = client.post(endpoint + '/fork', json={
        'after_seq': history[-1]['fork_after_seq'], 'request_id': 'tool'}).json()['data']
    assert not client.get(f"/api/sessions/{child['id']}/plan").json()['data']['tasks']
    copied = client.get(f"/api/sessions/{child['id']}/messages").json()['data']
    assert 'COMPLETE ORIGINAL RESULT' in str(copied)


@pytest.fixture
def fork_state(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path))
    common.pm().initialize()
    project = common.pm().get_default_project()
    manager = common.sm_for(project)
    source = manager.create(name='Source')
    log = manager.get_session_log(source)
    log.append({'role': 'user', 'content': 'Inherited question'})
    log.append({'role': 'assistant', 'content': 'Inherited answer'})
    log.record_turn_checkpoint(1)
    log.record_loop_end({'duration_ms': 10})
    child = manager.fork(source.id, after_seq=fork_points(log.records())[-1].after_seq)
    title = AsyncMock(return_value=('New reply topic', 'coding'))
    monkeypatch.setattr(chat.titler, 'generate_title_and_category', title)
    return project, manager, source, child, title


async def _fork_turn(monkeypatch, state, *, text='New question', reply='New answer',
                     outcome='completed', terminal=TURN_END, on_start=None):
    project, manager, _, child, _ = state
    log = manager.get_session_log(child)
    rt = SimpleNamespace(agent=SimpleNamespace(session_log=log), sink=QueueEventSink(),
                         turn_lock=asyncio.Lock(), watchers=0)

    async def start(_project, _session, _message, prompt, _attachments, _prepared):
        await rt.turn_lock.acquire()
        if on_start is not None:
            on_start()
        if outcome != 'inherited':
            log.append({'role': 'user', 'content': prompt})
        if outcome == 'driver_error':
            rt.sink.push({'type': DRIVER_ERROR, 'message': 'Fixture execution failed'})
        else:
            if outcome != 'inherited':
                log.append({'role': 'assistant', 'content': reply,
                            **({outcome: True} if outcome in ('errored', 'interrupted') else {})})
                if outcome != 'uncheckpointed':
                    log.record_turn_checkpoint(2)
                if isinstance(reply, str):
                    rt.sink.push({'type': 'content_delta', 'text': reply})
            if outcome == 'error_event':
                rt.sink.push({'type': 'error', 'message': 'Fixture execution failed'})
            rt.sink.push({'type': terminal})
        return rt, True, '', prompt

    monkeypatch.setattr(chat, '_start_turn', start)
    prepared = {'initialization_error': 'Fixture initialization failed'} if outcome == 'initialization_error' else {}
    req = ChatRequest(session_id=child.id, message=ChatMessage(role='user', content=text))

    async def consume():
        return [json.loads(frame['data']) async for frame in chat.run_turn(req, prepared=prepared)]

    frames = await asyncio.wait_for(consume(), timeout=5)
    assert rt.watchers == 0 and not rt.turn_lock.locked()
    return frames


@pytest.mark.parametrize('terminal', [TURN_END, DRIVER_DONE])
async def test_fork_titles_only_after_its_new_successful_reply(fork_state, monkeypatch, terminal):
    _, manager, source, child, title = fork_state
    source_records = list(manager.get_session_log(source).records())
    frames = await _fork_turn(monkeypatch, fork_state, terminal=terminal,
                              on_start=title.assert_not_awaited)
    title.assert_awaited_once_with('New question', reply='New answer')
    assert frames[-1]['meta']['title'] == 'New reply topic'
    assert frames[-1]['meta']['category'] == 'coding'
    assert manager.get(child.id).name == 'New reply topic'
    assert sidecar.get('sessions', child.id)['category'] == 'coding'
    assert manager.get(source.id) == source
    assert manager.get_session_log(source).records() == source_records


@pytest.mark.parametrize('outcome', ['initialization_error', 'driver_error', 'errored',
                                     'interrupted', 'uncheckpointed', 'error_event', 'inherited'])
async def test_unsuccessful_fork_turn_keeps_inherited_title(fork_state, monkeypatch, outcome):
    _, manager, _, child, title = fork_state
    frames = await _fork_turn(monkeypatch, fork_state, outcome=outcome)
    title.assert_not_awaited()
    assert manager.get(child.id).name == child.name
    assert 'title' not in frames[-1]['meta']


@pytest.mark.parametrize('outcome', ['initialization_error', 'driver_error', 'interrupted'])
async def test_fork_first_success_can_title_after_failed_turn(fork_state, monkeypatch, outcome):
    await _fork_turn(monkeypatch, fork_state, outcome=outcome)
    frames = await _fork_turn(monkeypatch, fork_state, text='Successful retry', reply='Retry answer')
    fork_state[-1].assert_awaited_once_with('Successful retry', reply='Retry answer')
    assert frames[-1]['meta']['title'] == 'New reply topic'


@pytest.mark.parametrize('result', [('New reply topic', 'coding'), None, RuntimeError('Fixture titler failed')])
async def test_fork_does_not_title_later_successes_even_when_titler_failed(fork_state, monkeypatch, result):
    _, manager, _, child, title = fork_state
    if isinstance(result, Exception):
        title.side_effect = result
    else:
        title.return_value = result
    await _fork_turn(monkeypatch, fork_state)
    expected = result[0] if isinstance(result, tuple) else child.name
    assert manager.get(child.id).name == expected
    manager.update(child.id, name=child.name)
    frames = await _fork_turn(monkeypatch, fork_state, text='Later question', reply='Later answer')
    assert title.await_count == 1
    assert manager.get(child.id).name == child.name
    assert 'title' not in frames[-1]['meta']


@pytest.mark.parametrize('when', ['before', 'during_reply', 'during_title'])
async def test_fork_auto_title_preserves_manual_rename(fork_state, monkeypatch, when):
    _, manager, _, child, title = fork_state
    rename = lambda: manager.update(child.id, name='User title')
    on_start = None
    if when == 'before':
        rename()
    elif when == 'during_reply':
        on_start = rename
    else:
        async def generate(text, *, reply):
            rename()
            return 'Generated title', 'coding'
        title.side_effect = generate
    frames = await _fork_turn(monkeypatch, fork_state, on_start=on_start)
    assert manager.get(child.id).name == 'User title'
    assert 'title' not in frames[-1]['meta']
    assert not (sidecar.get('sessions', child.id) or {}).get('category')
    assert title.await_count == (1 if when == 'during_title' else 0)


async def test_fork_auto_title_does_not_recreate_deleted_session(fork_state, monkeypatch):
    _, manager, _, child, title = fork_state

    async def generate(text, *, reply):
        manager.delete(child.id)
        return 'Generated title', 'coding'

    title.side_effect = generate
    frames = await _fork_turn(monkeypatch, fork_state)
    assert manager.get(child.id) is None
    assert sidecar.get('sessions', child.id) is None
    assert 'title' not in frames[-1]['meta']


async def test_custom_fork_title_is_not_automatically_replaced(fork_state, monkeypatch):
    project, manager, source, child, title = fork_state
    custom = manager.fork(source.id, after_seq=child.forked_from['after_seq'], name='Custom fork')
    await _fork_turn(monkeypatch, (project, manager, source, custom, title))
    title.assert_not_awaited()
    assert manager.get(custom.id).name == 'Custom fork'


async def test_fork_with_default_source_name_keeps_title_on_failure(fork_state, monkeypatch):
    project, manager, source, child, title = fork_state
    manager.update(source.id, name='Session original')
    branch = manager.fork(source.id, after_seq=child.forked_from['after_seq'])
    await _fork_turn(monkeypatch, (project, manager, source, branch, title), outcome='driver_error')
    assert manager.get(branch.id).name == branch.name == 'Session original (3)'
    title.assert_not_awaited()


async def test_nested_fork_gets_its_own_first_success_title(fork_state, monkeypatch):
    project, manager, source, child, title = fork_state
    await _fork_turn(monkeypatch, fork_state)
    log = manager.get_session_log(child)
    nested = manager.fork(child.id, after_seq=fork_points(log.records())[-1].after_seq)
    title.reset_mock()
    frames = await _fork_turn(monkeypatch, (project, manager, source, nested, title),
                              text='Nested question', reply='Nested answer')
    title.assert_awaited_once_with('Nested question', reply='Nested answer')
    assert frames[-1]['meta']['title'] == 'New reply topic'


async def test_fork_title_uses_readable_multimodal_reply(fork_state, monkeypatch):
    reply = [{'type': 'text', 'text': 'Readable answer'},
             {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}}]
    await _fork_turn(monkeypatch, fork_state, reply=reply)
    fork_state[-1].assert_awaited_once_with('New question', reply='Readable answer')


async def test_fork_empty_reply_keeps_inherited_title(fork_state, monkeypatch):
    await _fork_turn(monkeypatch, fork_state, reply='')
    _, manager, _, child, title = fork_state
    title.assert_not_awaited()
    assert manager.get(child.id).name == child.name


async def test_cancelled_fork_titler_releases_completed_turn(fork_state, monkeypatch):
    _, manager, _, child, title = fork_state
    entered = asyncio.Event()
    runtimes = []
    turn_frame = chat._turn_frame
    drain = AsyncMock()

    def capture_runtime(rt):
        runtimes.append(rt)
        return turn_frame(rt)

    async def generate(text, *, reply):
        entered.set()
        await asyncio.Future()

    title.side_effect = generate
    monkeypatch.setattr(chat, '_turn_frame', capture_runtime)
    monkeypatch.setattr(chat, '_drain_abandoned_turn', drain)
    task = asyncio.create_task(_fork_turn(monkeypatch, fork_state))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    drain.assert_not_called()
    assert runtimes[0].watchers == 0 and not runtimes[0].turn_lock.locked()
    assert manager.get(child.id).name == child.name
    assert sidecar.get('sessions', child.id) is None
