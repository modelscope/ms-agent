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
async def test_successful_fork_turn_keeps_inherited_title(fork_state, monkeypatch, terminal):
    _, manager, source, child, title = fork_state
    source_records = list(manager.get_session_log(source).records())
    frames = await _fork_turn(monkeypatch, fork_state, terminal=terminal,
                              on_start=title.assert_not_awaited)
    title.assert_not_awaited()
    saved = manager.get(child.id)
    assert saved.name == child.name == 'Source (2)'
    assert saved.forked_from == child.forked_from
    assert 'title' not in frames[-1]['meta']
    assert 'category' not in frames[-1]['meta']
    assert sidecar.get('sessions', child.id) is None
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
async def test_successful_fork_retry_keeps_inherited_title(fork_state, monkeypatch, outcome):
    await _fork_turn(monkeypatch, fork_state, outcome=outcome)
    frames = await _fork_turn(monkeypatch, fork_state, text='Successful retry', reply='Retry answer')
    _, manager, _, child, title = fork_state
    title.assert_not_awaited()
    assert manager.get(child.id).name == child.name
    assert 'title' not in frames[-1]['meta']


async def test_later_fork_turns_do_not_regenerate_title(fork_state, monkeypatch):
    _, manager, _, child, title = fork_state
    await _fork_turn(monkeypatch, fork_state)
    frames = await _fork_turn(monkeypatch, fork_state, text='Later question', reply='Later answer')
    title.assert_not_awaited()
    assert manager.get(child.id).name == child.name
    assert 'title' not in frames[-1]['meta']


@pytest.mark.parametrize('generated', [False, True])
async def test_fork_title_marker_does_not_trigger_regeneration(fork_state, monkeypatch, generated):
    _, manager, _, child, title = fork_state
    origin = {**child.forked_from, 'title_generated': generated}
    manager.update(child.id, forked_from=origin)
    await _fork_turn(monkeypatch, fork_state)
    title.assert_not_awaited()
    assert manager.get(child.id).name == child.name
    assert manager.get(child.id).forked_from == origin


@pytest.mark.parametrize('when', ['before', 'during_reply'])
async def test_fork_turn_preserves_manual_rename(fork_state, monkeypatch, when):
    _, manager, _, child, title = fork_state
    rename = lambda: manager.update(child.id, name='User title')
    if when == 'before':
        rename()
    frames = await _fork_turn(monkeypatch, fork_state,
                              on_start=rename if when == 'during_reply' else None)
    title.assert_not_awaited()
    assert manager.get(child.id).name == 'User title'
    assert 'title' not in frames[-1]['meta']


async def test_custom_fork_title_is_not_automatically_replaced(fork_state, monkeypatch):
    project, manager, source, child, title = fork_state
    custom = manager.fork(source.id, after_seq=child.forked_from['after_seq'], name='Custom fork')
    await _fork_turn(monkeypatch, (project, manager, source, custom, title))
    title.assert_not_awaited()
    assert manager.get(custom.id).name == 'Custom fork'


@pytest.mark.parametrize('outcome', ['completed', 'driver_error', 'initialization_error'])
async def test_default_named_fork_uses_original_first_message_titler(fork_state, monkeypatch, outcome):
    _, manager, _, child, title = fork_state
    manager.update(child.id, name='Session original (2)')
    frames = await _fork_turn(monkeypatch, fork_state, outcome=outcome)
    title.assert_awaited_once_with('New question')
    assert manager.get(child.id).name == 'New reply topic'
    assert frames[-1]['meta']['title'] == 'New reply topic'
    assert not manager.get(child.id).forked_from.get('title_generated')


async def test_nested_fork_keeps_inherited_title(fork_state, monkeypatch):
    project, manager, source, child, title = fork_state
    await _fork_turn(monkeypatch, fork_state)
    log = manager.get_session_log(child)
    nested = manager.fork(child.id, after_seq=fork_points(log.records())[-1].after_seq)
    assert nested.name == 'Source (3)'
    assert nested.forked_from['base_name'] == 'Source'
    assert nested.forked_from['group_id'] == source.id
    frames = await _fork_turn(monkeypatch, (project, manager, source, nested, title),
                              text='Nested question', reply='Nested answer')
    title.assert_not_awaited()
    assert manager.get(nested.id).name == nested.name
    assert 'title' not in frames[-1]['meta']
