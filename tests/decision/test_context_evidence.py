"""Exercise the same summary, decision batch and journal as a real session."""
import asyncio
import json

from ms_agent.agent.llm_agent import LLMAgent
from ms_agent.decision.evidence import evidence
from ms_agent.session.context_assembler import ContextAssembler
from ms_agent.session.strategies.decision_compactor import (
    DecisionContextCompactor, count_tokens)
from test_decision import Judge, Summarizer, log_fixture


def many_results(tmp_path):
    log = log_fixture(tmp_path, size=1600)
    for i in range(3, 10):
        log.append({
            'role': 'assistant', 'content': '',
            'tool_calls': [
                {'id': f'c{i}', 'tool_name': 'read', 'arguments': '{}'}
            ]
        })
        log.append({
            'role': 'tool', 'content': f'SOURCE_{i}' + 'x' * 1600,
            'tool_call_id': f'c{i}'
        })
    return log


def assemble(log, judge, **options):
    summary = Summarizer()
    strategy = DecisionContextCompactor(
        summary, client=judge, options=options, log=log)
    size = count_tokens(log.get_visible_messages())
    return summary, ContextAssembler(
        log, [strategy], {'input_limit': size + 100,
                          'compression_threshold': size - 1})


def test_large_inputs_split_and_explicit_budget_is_respected(tmp_path):
    async def run():
        for n in (2, 12):
            log = many_results(tmp_path / str(n))
            judge = Judge()
            summary, assembler = assemble(log, judge, max_decision_requests=n)
            await assembler.aassemble()
            assert not summary.calls
            assert len(judge.calls) == min(n, 8)
            assert sum(len(r.questions) for r in judge.calls) == 8
            assert all(set(r.questions) == set(r.state['outputs'])
                       for r in judge.calls)
            assert log.get_compaction_events()[-1]['strategy'] == 'decision_selection'
            assert sum(bool(m.get('decision_preview'))
                       for m in log.get_visible_messages()) == 8
    asyncio.run(run())


def test_summary_sees_goal_as_data_and_no_second_decision_cycle(tmp_path):
    async def run():
        log = many_results(tmp_path)
        goal = evidence(log.records()).objective
        judge = Judge(p=1)
        summary, assembler = assemble(log, judge)
        await assembler.aassemble()
        assert summary.calls
        for system, query in summary.calls:
            assert goal not in system.content
            assert json.loads(query.content)['current_objective'] == goal
        calls = len(judge.calls), len(summary.calls)
        await assembler.aassemble()
        assert (len(judge.calls), len(summary.calls)) == calls
    asyncio.run(run())


def test_cancel_fanout_waits_for_every_active_request(tmp_path):
    async def run():
        started = asyncio.Event()
        active = set()

        class Slow(Judge):
            async def decide(self, request, **kwargs):
                key = next(iter(request.questions))
                active.add(key)
                if len(active) == 5:
                    started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    active.remove(key)

        log = many_results(tmp_path)
        summary, assembler = assemble(log, Slow())
        task = asyncio.create_task(assembler.aassemble())
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert not active
        assert not summary.calls
        assert not log.get_compaction_events()
    asyncio.run(run())


def test_journal_charges_context_and_finish_once(tmp_path):
    agent = LLMAgent.__new__(LLMAgent)
    agent._event_sink = None
    agent._decision_profile = {'model': 'reviewer', 'protocol': 'gemini_decisions'}
    agent.session_log = log_fixture(tmp_path)
    for phase in ('context', 'finish', 'process', 'routing'):
        agent._emit_decision({'phase': phase, 'action': 'checked',
                              'usage': {'input_tokens': 52}})
    rows = agent.session_log.get_usage_records()
    assert len(rows) == 3
    assert {x['operation'] for x in rows} == {'context', 'finish', 'process'}
    assert all(r['protocol'] == 'gemini_decisions' and r['model'] == 'reviewer'
               and r['usage']['prompt_tokens'] == 52 for r in rows)
