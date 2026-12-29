"""Decision modes share the SDK session transaction and never leak credentials."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.backends.errors import Conflict
from app.backends.ms_agent import common, model_link, session_models
from app.core.settings import settings
from ms_agent.config.decision import DecisionSettings
from ms_agent.config.model_settings import ModelSettingsManager
from ms_agent.project.session import ExecutionModeLocked


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path))
    monkeypatch.setattr(settings, 'ms_agent_llm_model', '')
    from app.main import create_app
    with TestClient(create_app()) as client:
        ModelSettingsManager(tmp_path).add_provider(
            'fixture', api_key='secret-fixture-key', base_url='https://example.invalid/v1', models=['chat'])
        model_link.set_active_model('fixture', 'chat')
        yield client


def test_config_select_lock_restore_and_fork(client):
    assert client.patch('/api/agent-settings', json={'default_execution_mode': 'decision'}).status_code == 400
    response = client.patch('/api/agent-settings', json={
        'decision_provider_id': 'fixture', 'decision_model': 'decision-model'})
    assert response.status_code == 200 and response.json()['data']['decision_available']
    standard = client.post('/api/sessions', json={'title': 'Standard'}).json()['data']
    selected = client.patch(f"/api/sessions/{standard['id']}/execution-mode", json={'execution_mode': 'decision'})
    assert selected.status_code == 200 and selected.json()['data']['execution_mode'] == 'decision'
    assert client.get('/api/agent-settings').json()['data']['default_execution_mode'] == 'decision'
    project, session, manager = common.find_session(standard['id'])
    locked, snapshot = session_models.prepare(project, session)
    assert locked.execution_profile['model'] == 'decision-model'
    assert 'secret-fixture-key' not in str(locked.execution_profile)
    assert snapshot.settings['execution']['mode'] == 'decision'
    endpoint = f'/api/sessions/{session.id}'
    assert client.patch(endpoint + '/execution-mode', json={'execution_mode': 'standard'}).status_code == 409
    assert client.get(endpoint).json()['data']['execution_mode_locked']
    client.patch('/api/agent-settings', json={'default_execution_mode': 'standard'})
    session_models.prepare(project, session)
    assert client.get('/api/agent-settings').json()['data']['default_execution_mode'] == 'standard'
    log = manager.get_session_log(locked)
    log.append({'role': 'user', 'content': 'Check'})
    log.append({'role': 'assistant', 'content': 'Verified'})
    log.record_turn_checkpoint(1)
    history = client.get(endpoint + '/messages').json()['data']
    child = client.post(endpoint + '/fork', json={'after_seq': history[-1]['fork_after_seq'], 'request_id': 'decision-fork'}).json()['data']
    assert child['execution_mode'] == 'decision' and child['execution_mode_locked']
    assert client.post('/api/sessions', json={'title': 'New'}).json()['data']['execution_mode'] == 'standard'


def test_fork_of_terminal_only_history_never_binds_a_new_decision_provider(client):
    client.put('/api/agent-settings', json={'decision_provider_id': 'fixture'}).raise_for_status()
    source = client.post('/api/sessions', json={
        'title': 'Terminal', 'execution_mode': 'decision'}).json()['data']
    project, session, manager = common.find_session(source['id'])
    # The TUI can write the first turn before WebUI freezes any profile.
    log = manager.get_session_log(session)
    log.append({'role': 'user', 'content': 'Check'})
    log.append({'role': 'assistant', 'content': 'Verified'})
    log.record_turn_checkpoint(1)
    client.put('/api/agent-settings', json={'decision_provider_id': None}).raise_for_status()
    url = '/api/sessions/' + session.id
    seq = client.get(url + '/messages').json()['data'][-1]['fork_after_seq']
    child = client.post(url + '/fork', json={
        'after_seq': seq, 'request_id': 'terminal-only'}).json()['data']
    assert child['execution_mode_locked'] and child['execution_mode'] == 'standard'
    for sid in (session.id, child['id']):
        _, model = session_models.prepare(project, manager.get(sid))
        assert model.settings['execution']['mode'] == 'standard'


def test_legacy_history_is_locked_and_chat_cannot_override(client):
    from app.backends.ms_agent.chat import _resolve_or_create
    from app.schemas.chat import ChatRequest
    source = client.post('/api/sessions', json={'title': 'New'}).json()['data']
    _, session, manager = common.find_session(source['id'])
    manager.get_session_log(session).append({'role': 'user', 'content': 'Old task'})
    endpoint = f'/api/sessions/{session.id}'
    assert client.get(endpoint).json()['data']['execution_mode_locked']
    assert client.patch(endpoint + '/execution-mode', json={'execution_mode': 'decision'}).status_code == 409
    with pytest.raises(Conflict):
        _resolve_or_create(ChatRequest(session_id=session.id, execution_mode='decision'))


def test_partial_decision_settings_and_clear_provider(client):
    url = '/api/agent-settings'
    assert client.get(url).json()['data']['decision_tools_enabled']
    saved = client.put(url, json={'decision_provider_id': 'fixture'})
    assert saved.json()['data']['decision_model'] == 'decision-model'
    assert 'secret-fixture-key' not in saved.text
    cfg = DecisionSettings(common.home()).snapshot()
    assert cfg['policy_version'] == 'v2' and cfg['retrieval']['enabled']
    client.put(url, json={'default_execution_mode': 'decision'})
    client.put(url, json={'decision_tools_enabled': False})
    cleared = client.put(url, json={'decision_provider_id': None}).json()['data']
    assert not cleared['decision_available']
    assert cleared['default_execution_mode'] == 'standard'
    client.put(url, json={'decision_model': 'custom'})
    restored = client.put(url, json={'decision_provider_id': 'fixture'}).json()['data']
    assert restored['decision_model'] == 'custom'
    assert restored['decision_available'] and not restored['decision_tools_enabled']


def test_editing_an_existing_v1_profile_does_not_enable_uploads(client):
    settings = DecisionSettings(common.home())
    settings.update(decision={'provider': 'fixture', 'model': 'original'})
    url = '/api/agent-settings'
    assert not client.get(url).json()['data']['decision_tools_enabled']
    client.put(url, json={'decision_model': 'revised'}).raise_for_status()
    assert settings.snapshot()['policy_version'] == 'v1'
    client.put(url, json={'decision_tools_enabled': True}).raise_for_status()
    assert settings.snapshot()['retrieval']['enabled']


def test_review_live_and_replay_show_only_public_fields(client):
    from app.backends.ms_agent.chat import _TurnMapper
    session = client.post('/api/sessions', json={'title': 'Review'}).json()['data']
    _, current, manager = common.find_session(session['id'])
    log = manager.get_session_log(current)
    event = dict(phase='finish', action='intervene', reason='outcome',
                 evidence_id='item-1', private_note='do not display')
    log.append({'role': 'user', 'content': 'Check'})
    log.record_decision(event)
    log.append({'role': 'assistant', 'content': 'Checked'})
    messages = client.get(f"/api/sessions/{current.id}/messages").json()['data']
    history = [p['step']['meta'] for m in messages for p in m.get('parts', [])
               if p['kind'] == 'step' and p['step']['kind'] == 'decision']
    live = _TurnMapper().map({'type': 'decision_activity', **event})[0].meta
    assert history == [{k: event[k] for k in ('phase', 'action', 'reason', 'evidence_id')}]
    assert live == {'kind': 'decision', **history[0]}


def test_first_start_races_selection_without_partial_profile(client):
    DecisionSettings(common.home()).update(decision={'provider': 'fixture', 'model': 'decision-model'})
    source = client.post('/api/sessions', json={'title': 'New'}).json()['data']
    _, session, manager = common.find_session(source['id'])
    gate = Barrier(2, timeout=5)

    def select():
        gate.wait()
        try:
            return manager.set_execution_mode(session.id, 'decision')
        except ExecutionModeLocked:
            return None

    def start():
        gate.wait()
        return manager.prepare_execution(session.id)

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(select), pool.submit(start)
        a.result()
        b.result()
    final = manager.get(session.id)
    assert final.execution_mode_locked_at
    assert (final.execution_profile is not None) == (final.execution_mode == 'decision')


def test_explicit_probe_closes_client_without_saving(client, monkeypatch):
    from ms_agent.decision.types import DecisionResponse
    from unittest.mock import AsyncMock
    probe = AsyncMock()
    probe.decide.return_value = DecisionResponse({'valid': {'type': 'noul', 'noul': 1}})
    monkeypatch.setattr(DecisionSettings, 'client', lambda *_: probe)
    before = (Path(common.home()) / 'settings.json').read_bytes()
    result = client.post('/api/agent-settings/decision/test', json={'provider': 'fixture', 'model': 'decision-model'})
    assert result.status_code == 200 and result.json()['data']['ok']
    probe.decide.assert_awaited_once()
    probe.aclose.assert_awaited_once()
    assert (Path(common.home()) / 'settings.json').read_bytes() == before
    assert client.post('/api/agent-settings/decision/test', json={
        'provider': 'fixture', 'model': 'bad', 'protocol': 'chat'}).status_code == 422


@pytest.mark.parametrize('protocol', ['openai_decisions', 'gemini_decisions'])
def test_protocol_is_explicit_and_frozen(client, protocol):
    cfg = {'decision_provider_id': 'fixture', 'decision_model': 'fixture-model',
           'decision_protocol': protocol}
    r = client.patch('/api/agent-settings', json=cfg)
    assert r.status_code == 200 and r.json()['data']['decision_protocol'] == protocol
    sid = client.post('/api/sessions', json={'title': 'Test', 'execution_mode': 'decision'}).json()['data']['id']
    project, session, manager = common.find_session(sid)
    session_models.prepare(project, session)
    assert client.patch('/api/agent-settings', json={'decision_protocol': 'systemone'}).status_code == 200
    assert manager.get(sid).execution_profile['protocol'] == protocol


@pytest.mark.parametrize("strategy", ["decision_selection", "llm_summary", "summary_compactor", "other"])
def test_live_and_replayed_compaction_explain_only_recognized_decision_paths(strategy):
    from app.backends.ms_agent.chat import _TurnMapper, _context_compaction_meta
    live = _TurnMapper().map({
        "type": "context_compacted", "before_tokens": 14000,
        "after_tokens": 6000, "strategy": strategy, "source_lines": 3,
    })[0].meta
    logged = _context_compaction_meta({
        "_type": "compaction_event", "tokens_before": 14000,
        "tokens_after": 6000, "strategy": strategy, "source_lines": 3,
    })
    assert logged == live
    assert live.get("source_lines") == (3 if strategy == "llm_summary" else None)
    assert live.get("strategy") == (strategy if strategy in ("decision_selection", "llm_summary") else None)


@pytest.mark.parametrize("name, source", [
    ("semantic---select_materials", "tool"), ("semantic---semantic_find", "tool"),
    ("context---context_read", "tool"), ("vendor---select_materials", "mcp"),
])
def test_semantic_tool_authorization_identifies_the_right_source(name, source):
    from app.backends.ms_agent.chat import _TurnMapper
    step, = _TurnMapper().map({'type': 'permission_request', 'tool_name': name, 'call_id': '1'})
    assert step.meta['source'] == source and step.meta['state'] == 'pending'
