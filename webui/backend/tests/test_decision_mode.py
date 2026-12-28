"""Decision modes share the SDK session transaction and never leak credentials."""
from dataclasses import replace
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
        'decision_provider_id': 'fixture', 'decision_model': 'decision-model-preview'})
    assert response.status_code == 200 and response.json()['data']['decision_available']
    standard = client.post('/api/sessions', json={'title': 'Standard'}).json()['data']
    selected = client.patch(f"/api/sessions/{standard['id']}/execution-mode", json={'execution_mode': 'decision'})
    assert selected.status_code == 200 and selected.json()['data']['execution_mode'] == 'decision'
    assert client.get('/api/agent-settings').json()['data']['default_execution_mode'] == 'decision'
    project, session, manager = common.find_session(standard['id'])
    locked, snapshot = session_models.prepare(project, session)
    assert locked.execution_profile['model'] == 'decision-model-preview'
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


def test_routing_history_and_actual_model_survive_reload(client):
    from app.backends.ms_agent.mapping import encode_model_id

    client.patch('/api/agent-settings', json={
        'decision_provider_id': 'fixture', 'decision_model': 'decision-model-preview',
        'decision_routing_enabled': True,
        'decision_economy_model_id': encode_model_id('fixture', 'chat'),
        'decision_economy_context_limit': 64000,
        'decision_economy_supports_tools': True,
    })
    source = client.post('/api/sessions', json={
        'title': 'Routing', 'execution_mode': 'decision'}).json()['data']
    project, session, manager = common.find_session(source['id'])
    session, snapshot = session_models.prepare(project, session)
    assert not session.execution_profile['routing']['enabled']
    assert not snapshot.settings['decision']['routing']['enabled']
    # Simulate a session already locked by an older version with a fixed route.
    historical = DecisionSettings(common.home()).snapshot()
    assert historical['routing']['enabled']
    session = replace(session, execution_profile=historical)
    manager._save_meta(session)
    log = manager.get_session_log(session)
    selected = {'provider': session.model_provider, 'model': session.model}
    log.commit_initial_model_route({'requested': selected, 'selected': selected})
    log.append({'role': 'user', 'content': 'Find it'})
    for reason in ('selection_pending', 'initial_selection'):
        log.record_decision({'phase': 'routing', 'action': 'selected',
                             'reason': reason, 'selected': selected})
    log.append({'role': 'assistant', 'content': 'Found it'})
    endpoint = f'/api/sessions/{session.id}'
    restored = client.get(endpoint).json()['data']
    assert restored['routed_model_id'] == encode_model_id(**{
        'provider_id': selected['provider'], 'name': selected['model']})
    history = client.get(endpoint + '/messages').json()['data']
    decisions = [p['step'] for m in history for p in m.get('parts', [])
                 if p['kind'] == 'step' and p['step']['kind'] == 'decision']
    assert len(decisions) == 1
    assert decisions[0]['meta']['selected_model'] == selected['model']
    manager.mark_model_manual(session)
    assert client.get(endpoint).json()['data']['routed_model_id'] is None


def test_v2_tools_and_explicit_candidate_capabilities_round_trip(client):
    from app.backends.ms_agent.mapping import encode_model_id
    response = client.patch('/api/agent-settings', json={
        'decision_provider_id': 'fixture', 'decision_model': 'decision-model-preview',
        'decision_tools_enabled': True, 'decision_routing_enabled': True,
        'decision_economy_model_id': encode_model_id('fixture', 'chat'),
        'decision_economy_context_limit': 64000,
        'decision_economy_supports_tools': True,
        'decision_economy_description': 'Bounded lookups with original citations',
    })
    assert response.status_code == 200
    data = response.json()['data']
    assert data['decision_tools_enabled'] and data['decision_routing_enabled']
    assert data['decision_economy_context_limit'] == 64000
    assert 'secret-fixture-key' not in response.text
    source = client.post('/api/sessions', json={'title': 'V2', 'execution_mode': 'decision'}).json()['data']
    _, session, manager = common.find_session(source['id'])
    manager.prepare_execution(session.id)
    assert manager.get(session.id).execution_profile['policy_version'] == 'v2'
    assert client.patch('/api/agent-settings', json={
        'decision_economy_context_limit': -1}).status_code == 422
    client.patch('/api/agent-settings', json={'decision_economy_model_id': None})
    assert not client.get('/api/agent-settings').json()['data']['decision_routing_enabled']


def test_explicit_new_chat_model_choice_disables_initial_route(client):
    from app.backends.ms_agent.chat import _resolve_or_create
    from app.schemas.chat import ChatRequest
    from app.backends.ms_agent.mapping import encode_model_id
    project, session = _resolve_or_create(ChatRequest(
        model_id=encode_model_id('fixture', 'chat'), model_selection_manual=True))
    assert common.sm_for(project).get_session_log(session).initial_model_route['manual']


def test_first_start_races_selection_without_partial_profile(client):
    DecisionSettings(common.home()).update(decision={'provider': 'fixture', 'model': 'decision-model-preview'})
    source = client.post('/api/sessions', json={'title': 'New'}).json()['data']
    _, session, manager = common.find_session(source['id'])
    gate = Barrier(2)
    def select():
        gate.wait()
        try:
            return manager.set_execution_mode(session.id, 'decision')
        except ValueError:
            return None
    def start():
        gate.wait()
        return manager.prepare_execution(session.id)
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(select), pool.submit(start)
        a.result(); b.result()
    final = manager.get(session.id)
    assert final.execution_mode_locked_at
    assert (final.execution_profile is not None) == (final.execution_mode == 'decision')


def test_explicit_probe_closes_client_without_saving(client, monkeypatch):
    from ms_agent.decision.types import DecisionResponse
    calls = []
    class Probe:
        async def decide(self, request, **kwargs):
            calls.append('decide')
            return DecisionResponse({'valid': {'type': 'noul', 'noul': 1}}, elapsed_ms=4)
        async def aclose(self):
            calls.append('closed')
    monkeypatch.setattr(DecisionSettings, 'client', lambda *_: Probe())
    before = (Path(common.home()) / 'settings.json').read_bytes()
    result = client.post('/api/agent-settings/decision/test', json={'provider': 'fixture', 'model': 'decision-model-preview'})
    assert result.status_code == 200 and result.json()['data']['ok']
    assert calls == ['decide', 'closed']
    assert (Path(common.home()) / 'settings.json').read_bytes() == before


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
    assert client.post('/api/agent-settings/decision/test', json={
        'provider': 'fixture', 'model': 'bad', 'protocol': 'chat'}).status_code == 422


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
    from app.backends.ms_agent.chat import _tool_source
    assert _tool_source(name) == source
