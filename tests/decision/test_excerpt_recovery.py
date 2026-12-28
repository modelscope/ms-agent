"""Context pressure may remove a view of evidence, never its journal source."""
import asyncio
import json

import pytest
from omegaconf import OmegaConf

from ms_agent.decision.excerpts import original_page, repetitive_excerpt, source_lines
from ms_agent.session.context_assembler import ContextAssembler
from ms_agent.session.session_log import SessionLog
from ms_agent.session.strategies.decision_compactor import (
    DecisionContextCompactor, count_tokens, protect_reads, valid_protocol)
from ms_agent.tools.context_read import ContextReadTool
from test_decision import Judge, Summarizer, log_fixture


def telemetry():
    rows = [f'worker-{i} reading={100 + i} active={i + 1} elapsed_ms={10 * i}\r\n'
            for i in range(80)]
    rows.insert(46, '作业审批已经撤回。Owner changed to Bea.\r\n')
    return ''.join(rows)


def test_identifier_list_finds_each_original_row_and_skips_ambiguous_numbers():
    body = ('渠道一 id=358 units=7\r\n渠道二 id=462 units=9\n'
            '渠道三 id=790 units=6\n渠道四 id=4620 units=8')
    rows = source_lines(body, 'Give units for id=358, 462, 790.')
    assert [line for _, line in rows] == body.splitlines()[:3]
    assert all(body.startswith(line, offset) for offset, line in rows)
    assert not source_lines(body + '\n渠道五 id=462', 'Look up 462.')
    assert not source_lines(body, 'Read ctx:462:tool_1.')


def test_repetitive_preview_keeps_exceptions_and_character_offsets():
    body = telemetry()
    view = repetitive_excerpt(body, 'ctx:1:log')
    assert 'ctx:1:log' in view and '78 records matching' in view
    assert 'one other line is shown verbatim' in view
    assert view.index('Owner changed') < view.index('worker-0 ')
    assert 'worker-0 ' in view and 'worker-79 ' in view
    assert 'worker-39 ' not in view
    assert f"L47 @{body.index('作业')}: 作业审批已经撤回。Owner changed to Bea." in view
    assert len(view) < len(body) * .45
    assert repetitive_excerpt('abc\n' * 600, 'x') is None
    assert repetitive_excerpt('abc', 'x') is None
    assert repetitive_excerpt('first 123 456 789\n' * 120 + 'x' * 1700, 'x') is None
    assert repetitive_excerpt(('alpha 1 2 3\nbeta 4 5 6\n') * 120, 'x') is None


def test_readback_must_match_call_address_and_unchanged_original_exactly():
    source = {'role': 'tool', 'content': 'abcdefghij', 'name': 'read',
              'tool_call_id': 'source'}
    data = {'ref': 'ctx:0:source', 'offset': 3, 'total_chars': 10,
            'next_offset': 7, 'content': 'defg'}
    args = {'ref': data['ref'], 'offset': 3, 'limit': 4}
    row = {'content': json.dumps(data)}
    page = original_page(row, args, {0: source})
    assert page.text == 'defg' and page.location == 'ctx:0:source, offset=3, limit=4'
    for patch in ({'offset': True}, {'offset': 4}, {'limit': 1}, {'limit': 10000},
                  {'ref': []}, {'ref': 'ctx:1:source'}, {'ref': 'ctx:0:other'}):
        assert original_page(row, {**args, **patch}, {0: source}) is None
    for patch in ({'is_error': True}, {'content': 'change'}, {'name': 'context---context_read'}):
        assert original_page(row, args, {0: {**source, **patch}}) is None
    for patch in ({'content': 'unavailable'}, {'next_offset': 8}, {'more': True}):
        assert original_page({'content': json.dumps({**data, **patch})}, args, {0: source}) is None
    assert original_page(row, args, {}) is None


def pair(log, name, call_id, args, result):
    log.append({'role': 'assistant', 'content': '', 'tool_calls': [{
        'id': call_id, 'tool_name': name, 'arguments': json.dumps(args)
    }]})
    log.append({'role': 'tool', 'tool_call_id': call_id,
                'content': result, 'name': name})


@pytest.mark.parametrize('corrupt', [True, False])
def test_readback_pages_keep_latest_and_never_create_reference_chains(tmp_path, corrupt):
    async def run():
        log = log_fixture(tmp_path, size=9000)
        original = next(r for r in log.records() if r.get('tool_call_id') == 'c0')
        ref = f"ctx:{original['seq']}:c0"
        tool = ContextReadTool(OmegaConf.create({}), log)
        last = None
        for n in range(8):
            args = {'ref': ref, 'offset': n * 1000, 'limit': 3500}
            last = await tool.call_tool('context', tool_name='context_read', tool_args=args)
            if n == 0 and corrupt:
                last = last.replace('UNIQUE_SOURCE_0', 'UNVERIFIED')
            pair(log, 'context---context_read', f'page{n}', args, last)
        judge = Judge(p=0)
        strat = DecisionContextCompactor(Summarizer(), log=log, client=judge)
        pinned = [row for row in log.get_visible_messages()
                  if row.get('role') in ('system', 'user')
                  or str(row.get('tool_call_id', '')).startswith('page')]
        size = count_tokens(pinned)
        await ContextAssembler(log, [strat], {
            'input_limit': size, 'compression_threshold': size - 1
        }).aassemble()
        rows = log.get_visible_messages()
        assert valid_protocol(rows)
        out = {r['tool_call_id']: r for r in rows if r['role'] == 'tool'}
        assert out['page7']['content'] == last
        assert not out['page6'].get('decision_preview')
        assert f'{ref}, offset=1000, limit=3500' in out['page1']['content']
        assert out['page1']['decision_preview']
        if corrupt:
            assert 'UNVERIFIED' in out['page0']['content']
            assert not out['page0'].get('decision_preview')
        else:
            assert f'{ref}, offset=0, limit=3500' in out['page0']['content']
        replay = SessionLog(str(tmp_path), session_key='test')
        page = await ContextReadTool(OmegaConf.create({}), replay).call_tool(
            'context', tool_name='context_read',
            tool_args={'ref': ref, 'offset': 1000, 'limit': 3500})
        assert json.loads(page)['content'] == original['content'][1000:4500]

    asyncio.run(run())


def test_selection_keeps_verbatim_exceptions_only_for_collapsed_sources(tmp_path):
    async def run():
        log = log_fixture(tmp_path, size=8000)
        for n in range(6):
            pair(log, 'read', 'log' + str(n), {}, telemetry())
        size = count_tokens(log.get_visible_messages())
        strat = DecisionContextCompactor(Summarizer(), log=log, client=Judge(p=0))
        await ContextAssembler(log, [strat], {
            'input_limit': size + 100, 'compression_threshold': size - 1
        }).aassemble()
        rows = {r['tool_call_id']: r for r in log.get_visible_messages() if r['role'] == 'tool'}
        assert rows['log0']['decision_preview']
        assert 'Owner changed to Bea.' in rows['log0']['content']
        assert rows['log5']['content'] == telemetry()
        assert 'worker-39 ' in next(r['content'] for r in log.records() if r.get('tool_call_id') == 'log0')
    asyncio.run(run())


def test_soft_pressure_does_not_recursively_compress_recovered_pages():
    source = {'role': 'tool', 'tool_call_id': 'orig', 'content': 'abcde'}
    args = {'ref': 'ctx:1:orig', 'limit': 3}
    call = {'id': 'read', 'tool_name': 'context---context_read', 'arguments': args}
    data = dict(ref=args['ref'], offset=0, total_chars=5, next_offset=3, content='abc')
    chunks = [[{'role': 'assistant', 'tool_calls': [call]},
               {'role': 'tool', 'tool_call_id': 'read', 'seq': 7, 'content': json.dumps(data)}]]
    for before, usable in ((100, 200), (2001, 2000)):
        assert protect_reads(chunks, set(), {1: source}, before, usable, 0) == ({0}, {})
    assert protect_reads(chunks, {0}, {1: source}, 1000, 20, 0) == ({0}, {})
    fixed = count_tokens(chunks[0])
    pinned, pages = protect_reads(chunks, set(), {1: source}, 1000, fixed + 80, 0)
    assert not pinned and pages[7].text == 'abc'
