# Copyright (c) ModelScope Contributors. All rights reserved.
"""LLMAgent.set_permission_mode: live mode switch used by the TUI /permission."""
import asyncio
from types import SimpleNamespace

import pytest

from ms_agent.agent.llm_agent import LLMAgent
from ms_agent.permission.config import PermissionConfig
from ms_agent.permission.enforcer import PermissionEnforcer


def _agent_with_enforcer():
    agent = LLMAgent.__new__(LLMAgent)
    cfg = PermissionConfig()  # default mode='auto'

    class _TM:
        pass

    enf = PermissionEnforcer(cfg)
    tm = _TM()
    tm._permission_mode = 'auto'
    tm._permission_config = cfg
    tm._permission_enforcer = enf
    agent.tool_manager = tm
    return agent, tm, enf


def test_switch_updates_toolmanager_and_enforcer():
    agent, tm, enf = _agent_with_enforcer()
    assert agent.set_permission_mode('strict') == 'full-access'
    assert tm._permission_mode == 'full-access'
    assert tm._permission_config.mode == 'full-access'
    assert enf._config.mode == 'full-access'


def test_restricted_normalizes_to_ask():
    agent, tm, enf = _agent_with_enforcer()
    assert agent.set_permission_mode('restricted') == 'ask'
    assert agent.set_permission_mode('interactive') == 'ask'
    assert enf._config.mode == 'ask'


def test_invalid_mode_raises():
    agent, _, _ = _agent_with_enforcer()
    with pytest.raises(ValueError):
        agent.set_permission_mode('bogus')


def test_no_toolmanager_is_safe():
    agent = LLMAgent.__new__(LLMAgent)
    agent.tool_manager = None
    assert agent.set_permission_mode('auto') == 'auto'  # no crash


class _Emitter:
    def __init__(self):
        self.events = []
        self.queue = asyncio.Queue()

    def emit(self, event):
        self.events.append(event)
        self.queue.put_nowait(event)

    async def next(self):
        return await asyncio.wait_for(self.queue.get(), 1)


def _live_agent(tmp_path, *, provider=None, **kwargs):
    from ms_agent.permission.handler import WebPermissionHandler
    from ms_agent.permission.memory import PermissionMemory

    emitter = _Emitter()
    handler = WebPermissionHandler(emitter)
    config = PermissionConfig(mode='ask', **kwargs)
    enforcer = PermissionEnforcer(
        config, handler, PermissionMemory(project_path=str(tmp_path)), provider)
    agent = LLMAgent.__new__(LLMAgent)
    agent.tool_manager = SimpleNamespace(
        _permission_mode='ask', _permission_config=config,
        _permission_enforcer=enforcer)
    agent._default_permission_provider = lambda config: provider
    return agent, enforcer, handler, emitter


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['auto', 'full-access'])
async def test_switch_releases_all_existing_normal_asks(tmp_path, mode):
    agent, enforcer, handler, emitter = _live_agent(tmp_path)
    tasks = [asyncio.create_task(enforcer.check('mcp---echo', {'i': i},
                                               call_id=f'c{i}')) for i in range(3)]
    requests = [await emitter.next() for _ in tasks]
    assert len(handler.awaiting_request_ids()) == 3
    agent.set_permission_mode(mode)
    assert [d.action for d in await asyncio.wait_for(asyncio.gather(*tasks), 1)] == ['allow'] * 3
    resolved = [await emitter.next() for _ in tasks]
    assert {e['request_id'] for e in requests} == {e['request_id'] for e in resolved}
    assert {e['call_id'] for e in resolved} == {'c0', 'c1', 'c2'}
    assert all(e['state'] == 'approved' for e in resolved)
    assert handler.awaiting_request_ids() == set()
    assert len(emitter.events) == 6


@pytest.mark.asyncio
async def test_auto_rechecks_parallel_protected_asks_with_provider(tmp_path):
    from ms_agent.permission.enforcer import PermissionDecision
    from ms_agent.permission.provider import ProviderDecision

    class Provider:
        def __init__(self):
            self.calls = []

        async def decide(self, tool_name, tool_args, context, suggestions):
            self.calls.append((tool_name, tool_args, context))
            return ProviderDecision('allow_once' if tool_args['i'] == 0 else 'deny')

    provider = Provider()
    agent, enforcer, handler, emitter = _live_agent(tmp_path, provider=provider)
    force = PermissionDecision(action='ask', reason='review this operation')
    tasks = [asyncio.create_task(enforcer.check('shell', {'i': i},
                 force_decision=force, call_id=f'c{i}')) for i in range(2)]
    requests = [await emitter.next() for _ in tasks]
    agent.set_permission_mode('auto')
    results = await asyncio.wait_for(asyncio.gather(*tasks), 1)
    assert [r.action for r in results] == ['allow', 'deny']
    assert len(provider.calls) == 2
    assert all(context == force.reason for _, _, context in provider.calls)
    assert {e['request_id'] for e in emitter.events[2:]} == {e['request_id'] for e in requests}
    assert handler.awaiting_request_ids() == set()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['uncertain', 'error', 'missing', 'timeout'])
async def test_uncertain_auto_keeps_the_original_card(tmp_path, outcome):
    from ms_agent.permission.enforcer import PermissionDecision
    from ms_agent.permission.handler import PermissionAction, PermissionResponse
    from ms_agent.permission.provider import ProviderDecision

    class Provider:
        async def decide(self, *args):
            if outcome == 'error':
                raise RuntimeError('offline')
            if outcome == 'timeout':
                await asyncio.Event().wait()
            return ProviderDecision('uncertain')

    provider = None if outcome == 'missing' else Provider()
    agent, enforcer, handler, emitter = _live_agent(
        tmp_path, provider=provider, provider_timeout=0.01)
    task = asyncio.create_task(enforcer.check('shell', {},
        force_decision=PermissionDecision('ask', 'review'), call_id='c1'))
    request = await emitter.next()
    pending = handler._pending[request['request_id']]
    agent.set_permission_mode('auto')
    await asyncio.wait_for(pending.recheck_task, 1)
    assert handler.is_awaiting(request['request_id'])
    assert not task.done()
    assert len(emitter.events) == 1
    handler.resolve(request['request_id'], PermissionResponse(PermissionAction.DENY))
    assert (await task).action == 'deny'


@pytest.mark.asyncio
async def test_full_access_keeps_explicit_and_forced_asks_and_blacklist(tmp_path):
    from ms_agent.permission.enforcer import PermissionDecision

    agent, enforcer, handler, emitter = _live_agent(
        tmp_path, ask_rules=('review',), blacklist=('blocked',))
    tasks = [asyncio.create_task(enforcer.check('review', {}, call_id='rule')),
             asyncio.create_task(enforcer.check('shell', {}, call_id='force',
                 force_decision=PermissionDecision('ask', 'protected')))]
    requests = [await emitter.next() for _ in tasks]
    assert (await enforcer.check('blocked', {})).action == 'deny'
    agent.set_permission_mode('full-access')
    await asyncio.gather(*(handler._pending[r['request_id']].recheck_task for r in requests))
    assert len(handler.awaiting_request_ids()) == 2
    assert (await enforcer.check('blocked', {})).action == 'deny'
    handler.cancel_pending()
    assert [d.action for d in await asyncio.gather(*tasks)] == ['deny', 'deny']


@pytest.mark.asyncio
@pytest.mark.parametrize('finish', ['manual', 'close', 'cancel', 'ask', 'full-access'])
async def test_mode_recheck_is_cancelled_without_late_approval(tmp_path, finish):
    from ms_agent.permission.enforcer import PermissionDecision
    from ms_agent.permission.handler import PermissionAction, PermissionResponse
    from ms_agent.permission.provider import ProviderDecision

    started, cancelled = asyncio.Event(), asyncio.Event()

    class Provider:
        async def decide(self, *args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return ProviderDecision('allow_once')

    agent, enforcer, handler, emitter = _live_agent(tmp_path, provider=Provider())
    task = asyncio.create_task(enforcer.check('shell', {}, call_id='c1',
        force_decision=PermissionDecision('ask', 'review')))
    request = await emitter.next()
    agent.set_permission_mode('auto')
    await asyncio.wait_for(started.wait(), 1)
    if finish == 'manual':
        handler.resolve(request['request_id'], PermissionResponse(PermissionAction.DENY))
    elif finish == 'close':
        handler.cancel_pending()
    elif finish == 'cancel':
        task.cancel()
    else:
        agent.set_permission_mode(finish)
    await asyncio.wait_for(cancelled.wait(), 1)
    if finish in ('ask', 'full-access'):
        assert handler.is_awaiting(request['request_id'])
        assert len(emitter.events) == 1
        handler.cancel_pending()
    results = await asyncio.gather(task, return_exceptions=True)
    if finish == 'cancel':
        assert isinstance(results[0], asyncio.CancelledError)
        assert len(emitter.events) == 1
    else:
        assert results[0].action == 'deny'
        assert [e['state'] for e in emitter.events if e['type'] == 'permission_resolved'] == ['rejected']
    assert handler._pending == {}


@pytest.mark.asyncio
async def test_repeated_switch_never_applies_an_obsolete_provider_result(tmp_path):
    from ms_agent.permission.enforcer import PermissionDecision
    from ms_agent.permission.provider import ProviderDecision

    started = asyncio.Queue()
    release = asyncio.Event()

    class Provider:
        def __init__(self):
            self.calls = 0

        async def decide(self, *args):
            self.calls += 1
            call = self.calls
            started.put_nowait(call)
            try:
                await release.wait()
            except asyncio.CancelledError:
                return ProviderDecision('allow_once')
            return ProviderDecision('deny')

    agent, enforcer, handler, emitter = _live_agent(tmp_path, provider=Provider())
    task = asyncio.create_task(enforcer.check('shell', {}, call_id='c1',
        force_decision=PermissionDecision('ask', 'review')))
    request = await emitter.next()
    agent.set_permission_mode('auto')
    assert await asyncio.wait_for(started.get(), 1) == 1
    agent.set_permission_mode('ask')
    agent.set_permission_mode('auto')
    assert await asyncio.wait_for(started.get(), 1) == 2
    assert handler.is_awaiting(request['request_id'])
    release.set()
    assert (await asyncio.wait_for(task, 1)).action == 'deny'
    assert [e['state'] for e in emitter.events if e['type'] == 'permission_resolved'] == ['rejected']
    assert handler.awaiting_request_ids() == set()
