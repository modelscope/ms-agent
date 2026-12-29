"""Decision mode invariants across shared budgets, memory and steering."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from omegaconf import OmegaConf

from ms_agent.decision.evidence import evidence
from ms_agent.llm.utils import Message
from ms_agent.session.context_assembler import ContextAssembler
from ms_agent.session.strategies.decision_compactor import (
    DecisionContextCompactor, count_tokens)
from test_decision import Judge, Summarizer, append_tool, compactor, log_fixture


def test_steering_extends_objective_without_resetting_review_budget(tmp_path):
    log = log_fixture(tmp_path, size=10)
    before = evidence(log.records())
    log.append({'role': 'user', 'content': 'Also check the return code.', 'delivery': 'steer'})
    after = evidence(log.records())
    assert after.task_id == before.task_id
    assert before.objective in after.objective
    assert 'Also check' in after.objective
    assert len(after.tools) == len(before.tools)


@pytest.mark.asyncio
async def test_selection_invalidates_usage_and_preserves_inline_images(tmp_path):
    log = log_fixture(tmp_path)
    image = [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AA=='}}]
    append_tool(log, 'image', image, name='view')
    rows = log.get_all_messages()
    # Only the most recent assistant turn can anchor current usage.
    rows[-2]['usage_records'] = [{'usage': {'prompt_tokens': 100000}}]
    strategy = DecisionContextCompactor(Summarizer(), client=Judge(), options={'protect_recent_groups': 1})
    result, meta = await strategy.aapply(rows, rows, {'input_limit': 4500, 'context_limit': 100000, 'tool_tokens': 20})
    assert meta and meta['strategy'] == 'decision_selection'
    assert any(r.get('content') == image for r in result)
    assert count_tokens(result, 20) < 4500
    assert rows[-2]['usage_records'][0]['usage']['prompt_tokens'] == 100000


@pytest.mark.asyncio
async def test_memory_retry_uses_original_rows_and_excludes_review_feedback(tmp_path):
    log = log_fixture(tmp_path)
    feedback = log.append({'role': 'user', 'content': 'Internal review', 'decision_feedback': True})
    flush = AsyncMock(side_effect=[RuntimeError('unavailable'), 'unchanged'])
    assembler = compactor(log, Judge(), flush=flush)
    await assembler.assemble_async()
    assert log.get_memory_flushes()[-1]['status'] == 'failed'
    assert log.get_compaction_events()[-1]['status'] == 'completed'
    assert all(r['seq'] != feedback for r in flush.call_args.args[0])
    first_sources = deepcopy(flush.call_args.args[0])
    # Enough new output to trigger the next automatic compaction.
    for key in ('next', 'last'):
        append_tool(log, key, 'x' * 3000)
    await assembler.assemble_async()
    retried = {row['seq']: row for row in flush.call_args.args[0]}
    assert all(retried[row['seq']] == row for row in first_sources)
    assert feedback not in retried
    assert log.get_memory_flushes()[-1]['status'] == 'unchanged'


@pytest.mark.parametrize('protected_groups,expected', [(2, 'completed'),
                                                      (3, 'failed')])
@pytest.mark.asyncio
async def test_manual_decision_compaction_works_at_stopped_input_boundary(
        tmp_path, protected_groups, expected):
    from ms_agent.agent.llm_agent import LLMAgent
    from types import SimpleNamespace
    agent = LLMAgent.__new__(LLMAgent)
    agent.session_log = log_fixture(tmp_path)
    agent.config = OmegaConf.create({
        'execution': {'mode': 'decision'},
        'decision': {'context': {'protect_recent_groups': protected_groups}}
    })
    agent.llm = Summarizer()
    agent.runtime = SimpleNamespace(should_stop=True)
    agent._event_sink = None
    agent.memory_tools = []
    agent.tool_manager = SimpleNamespace(get_tools=AsyncMock(return_value=[]))
    cfg = {'context_limit': 6000, 'input_limit': 5500, 'output_reserve': 500}
    agent._build_assembler_config = lambda *_: cfg.copy()
    agent.context_assembler = ContextAssembler(agent.session_log)
    result = await agent.compact_context(force=True, trigger='manual')
    assert result['status'] == expected
    if expected == 'completed':
        event = agent.session_log.get_compaction_events()[-1]
        assert event['strategy'] == 'llm_summary'
    else:
        assert not agent.session_log.get_compaction_events()
        assert not agent.llm.calls
    assert agent.runtime.should_stop


def test_memory_injection_preserves_review_markers_and_source_references():
    from ms_agent.memory.unified.orchestrator import _messages_to_dicts
    from ms_agent.session.context_assembler import _dicts_to_messages

    feedback = Message(role='user', content='Check the failed test.')
    feedback._decision_feedback = True
    feedback._origin_seq = 7
    summary = Message(role='user', content='Earlier work')
    summary._context_summary = True
    restored = _dicts_to_messages(_messages_to_dicts([feedback, summary]))
    assert restored[0]._decision_feedback
    assert restored[0]._origin_seq == 7
    assert restored[1]._context_summary and restored[1].context_summary


@pytest.mark.asyncio
async def test_summary_does_not_treat_old_usage_as_protected_input_size(tmp_path):
    log = log_fixture(tmp_path)
    rows = log.get_all_messages()
    rows[-2]['prompt_tokens'] = 100000
    rows[-2]['usage_records'] = [{'usage': {'prompt_tokens': 100000}}]
    strategy = DecisionContextCompactor(Summarizer(), log=log)
    result, meta = await strategy.aapply(rows, rows, {
        'context_limit': 6000,
        'input_limit': 5500,
        'force_compaction': True,
    })
    assert meta and meta['strategy'] == 'llm_summary'
    assert count_tokens(result) < 5500
    assert rows[-2]['prompt_tokens'] == 100000


@pytest.mark.asyncio
async def test_agent_registers_only_enabled_tools_and_matching_guidance(tmp_path, monkeypatch):
    from ms_agent.agent.llm_agent import LLMAgent
    from ms_agent.config.decision import profile

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    config = OmegaConf.create({
        'llm': {'service': 'openai', 'model': 'fixture', 'api_key': 'fixture',
                'base_url': 'https://example.invalid/v1', 'use_provider_router': True},
        'output_dir': str(tmp_path / 'workspace'),
        'tools': {'file_system': {'mcp': False},
                  'semantic': {'mcp': False, 'include': ['select_materials']}},
        'execution': {'mode': 'decision'},
        'decision': profile({'provider': 'fixture', 'model': 'judge',
                             'base_url': 'https://example.invalid/v1',
                             'policy_version': 'v2'}),
    })
    agent = LLMAgent(config)
    agent.prepare_llm()
    agent.prepare_runtime()
    try:
        await agent.prepare_tools()
        agent._init_session_log()
        await agent._prepare_decision()
        names = [t['tool_name'] for t in await agent.tool_manager.get_tools()]
        prompt = (await agent.create_messages('Check the reports'))[0].content
        assert 'semantic---select_materials' in names
        assert 'semantic---semantic_find' not in names
        assert 'semantic---select_materials' in prompt
        assert 'semantic---semantic_find' not in prompt
    finally:
        await agent.cleanup_tools()
