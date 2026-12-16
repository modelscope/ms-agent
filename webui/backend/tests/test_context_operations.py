"""The adapter owns one operation and delegates all compaction to the SDK."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from app.backends.errors import Conflict
from app.backends.ms_agent import context


def test_context_uses_final_reported_request_until_settings_change(tmp_path, monkeypatch):
    from app.backends.ms_agent import models, session_models
    from app.schemas.model import ContextBudget
    from ms_agent.llm.cost import response_usage
    from ms_agent.session.context_status import context_snapshot
    from ms_agent.session.session_log import SessionLog

    session = NS(id='sid', session_key='log')
    log = SessionLog(tmp_path / session.id, session.session_key)

    def record(tokens):
        return response_usage({'prompt_tokens': tokens, 'completion_tokens': 10})['usage_records'][0]

    log.append_messages([{'role': 'user', 'content': 'old ' * 1000},
                         {'role': 'assistant', 'content': 'done'},
                         {'role': 'user', 'content': 'latest'},
                         {'role': 'assistant', 'content': 'ok',
                          'usage_records': [record(3000), record(500)]}])
    rows = log.get_visible_messages()
    previous = context_snapshot(rows, {'context_limit': 4000, 'tool_tokens': 50},
                                signature='original', tail_seq=rows[-1]['seq'])
    log.set_metadata_field('context_snapshot', previous)
    manager = NS(sessions_dir=tmp_path, get_session_log=lambda _: log)
    monkeypatch.setattr(context, 'find_session', lambda _: (None, session, manager))
    monkeypatch.setattr(context, '_settings_fingerprint', lambda *_: 'original')
    monkeypatch.setattr(session_models, 'prepare', lambda *_: (None, NS(key=('test', 'test'))))
    budget = ContextBudget(context_limit=4000, output_reserve=500, input_limit=3500,
                           compression_threshold=3400)
    monkeypatch.setattr(models, 'generation_defaults', lambda *_: NS(catalog=None, context_budget=budget))
    status = context.status(session.id)
    assert status['snapshot']['reported_usage'] == {'input': 500, 'output': 10}
    assert status['compact_reason'] == 'below_threshold'
    monkeypatch.setattr(context, '_settings_fingerprint', lambda *_: 'changed')
    status = context.status(session.id)
    assert status['snapshot'] is None and not status['can_compact']
    assert log.get_metadata()['context_snapshot'] == previous


@pytest.mark.asyncio
async def test_manual_compaction_ownership_cancel_and_completion(monkeypatch):
    monkeypatch.setattr(context, '_check_input_owner', lambda _: None)
    monkeypatch.setattr(context, 'status', lambda _: {'can_compact': True})
    ready = asyncio.Event()
    ready.set()
    entered = asyncio.Event()
    release = asyncio.Event()
    async def compact(**kwargs):
        assert kwargs == {'force': True, 'trigger': 'manual'}
        entered.set()
        await release.wait()
        return {'status': 'completed', 'messages': []}
    driver = asyncio.create_task(asyncio.Event().wait())
    rt = NS(turn_lock=asyncio.Lock(), run_task=driver,
            input_source=NS(waiting=ready), agent=NS(
                context_operation={'status': 'completed', 'trigger': 'auto'},
                compact_context=compact, condense_memory=AsyncMock(return_value=[]),
                update_context_snapshot=AsyncMock()), needs_rebuild=False)
    monkeypatch.setattr(context, 'find_session', lambda sid: (None, None, None))
    monkeypatch.setattr(context.registry, 'is_running', lambda sid: False)
    monkeypatch.setattr(context.registry, 'get', AsyncMock(return_value=rt))
    try:
        assert (await context.start('sid'))['status'] == 'running'
        assert rt.agent.context_operation is None
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(Conflict):
            await context.start('sid')
        rt.context_task.cancel()
        await asyncio.gather(rt.context_task, return_exceptions=True)
        assert rt.context_state['status'] == 'cancelled'
        assert rt.needs_rebuild and not rt.turn_lock.locked()
        rt.agent.update_context_snapshot.assert_not_called()
        release.set()
        await context.start('sid')
        await rt.context_task
        assert rt.context_state['status'] == 'completed'
        rt.agent.update_context_snapshot.assert_awaited_once_with([])
        assert not rt.turn_lock.locked()
    finally:
        driver.cancel()
        await asyncio.gather(driver, return_exceptions=True)


@pytest.mark.asyncio
async def test_manual_compaction_failure_omits_provider_body(monkeypatch):
    monkeypatch.setattr(context, '_check_input_owner', lambda _: None)
    monkeypatch.setattr(context, 'status', lambda _: {'can_compact': True})
    ready = asyncio.Event()
    ready.set()
    driver = asyncio.create_task(asyncio.Event().wait())
    rt = NS(turn_lock=asyncio.Lock(), run_task=driver,
            input_source=NS(waiting=ready), agent=NS(
                context_operation=None,
                compact_context=AsyncMock(side_effect=RuntimeError('Fixture compaction provider unavailable'))),
            needs_rebuild=False)
    monkeypatch.setattr(context, 'find_session', lambda sid: (None, None, None))
    monkeypatch.setattr(context.registry, 'is_running', lambda sid: False)
    monkeypatch.setattr(context.registry, 'get', AsyncMock(return_value=rt))
    try:
        await context.start('sid')
        await rt.context_task
        assert rt.context_state == {'status': 'failed', 'trigger': 'manual',
                                    'error_type': 'RuntimeError'}
        assert rt.needs_rebuild and not rt.turn_lock.locked()
    finally:
        driver.cancel()
        await asyncio.gather(driver, return_exceptions=True)


@pytest.mark.parametrize('operation_status', [
    'running', 'completed', 'failed', 'cancelled', 'blocked', 'not_needed'])
def test_status_reports_live_automatic_compaction(tmp_path, monkeypatch, operation_status):
    from app.backends.ms_agent import models, session_models

    session = NS(id='sid', session_key='log')
    directory = tmp_path / session.id
    directory.mkdir()
    (directory / 'log.jsonl').touch()
    log = NS(get_metadata=lambda: {}, get_visible_messages=lambda: [{'seq': 0}],
             get_context_operations=lambda: [])
    manager = NS(sessions_dir=tmp_path, get_session_log=lambda _: log)
    operation = {'status': operation_status, 'trigger': 'auto'}
    rt = NS(context_state={'status': 'completed', 'trigger': 'manual'},
            context_task=None, agent=NS(context_operation=operation))
    monkeypatch.setattr(context, 'find_session', lambda _: (None, session, manager))
    monkeypatch.setattr(context.registry, 'peek_exact', lambda _: rt)
    monkeypatch.setattr(context.registry, 'is_running', lambda _: operation_status == 'running')
    monkeypatch.setattr(session_models, 'prepare', lambda *_: (None, NS(key=('test', 'test'))))
    monkeypatch.setattr(models, 'generation_defaults', lambda *_: NS(catalog=None))

    result = context.status(session.id)
    assert result['busy'] is (operation_status == 'running')
    assert result['operation'] == operation
    if operation_status == 'running':
        assert not result['can_compact']


@pytest.mark.parametrize('resuming', [False, True])
@pytest.mark.parametrize('manual_status', ['running', 'completed', 'failed'])
def test_status_keeps_manual_cleanup_and_resume_busy(tmp_path, monkeypatch, resuming, manual_status):
    from app.backends.ms_agent import models, session_models

    session = NS(id='sid', session_key='log')
    directory = tmp_path / session.id
    directory.mkdir()
    (directory / 'log.jsonl').touch()
    log = NS(get_metadata=lambda: {}, get_visible_messages=lambda: [{'seq': 0}],
             get_context_operations=lambda: [])
    manager = NS(sessions_dir=tmp_path, get_session_log=lambda _: log)
    rt = NS(context_state={'status': manual_status, 'trigger': 'manual'},
            context_task=None if resuming else Mock(done=lambda: False),
            context_resuming=resuming,
            agent=NS(context_operation={'status': 'completed', 'trigger': 'manual'}))
    monkeypatch.setattr(context, 'find_session', lambda _: (None, session, manager))
    monkeypatch.setattr(context.registry, 'peek_exact', lambda _: rt)
    monkeypatch.setattr(context.registry, 'is_running', lambda _: resuming)
    monkeypatch.setattr(session_models, 'prepare', lambda *_: (None, NS(key=('test', 'test'))))
    monkeypatch.setattr(models, 'generation_defaults', lambda *_: NS(catalog=None))

    result = context.status(session.id)
    assert result['busy']
    assert result['resuming'] is resuming
    assert result['operation'] == rt.context_state
    assert not result['can_compact']
