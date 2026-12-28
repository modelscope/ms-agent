import asyncio
import json

import pytest

from ms_agent.decision.search import focused_passage
from ms_agent.decision.sources import Material, MaterialReader
from ms_agent.decision.types import DecisionResponse
from ms_agent.tools.semantic import SemanticTools
from tests.decision.test_semantic import Judge, cfg


def test_compact_classification_has_distinct_status_and_machine_readable_receipt(tmp_path):
    async def run():
        (tmp_path / 'items.jsonl').write_text('\n'.join(json.dumps(r) for r in [
            {'id': 'a', 'text': 'one'}, {'id': 'b', 'text': 'UNAVAILABLE'}]))
        answer = {'type': 'choice', 'choice': 'uncertain',
                  'probabilities': {'uncertain': .99, 'other': .01}}
        result = await SemanticTools(cfg(tmp_path), Judge(answer), options={
            'selection_delivery': 'compact'}).select_materials(
                'items.jsonl', 'Classify', labels={'uncertain': 'A user-defined label', 'other': 'Other'})
        assert result['counts']['classified'] == 1
        assert 'matched' not in result['counts']
        assert result['groups']['uncertain'] == ['items.jsonl:a']
        assert result['review_ids']['unprocessed'] == ['items.jsonl:b']
        assert not result['ready']
        artifact = json.loads((tmp_path / result['artifact_path']).read_text())
        assert artifact['assignments'] == {'items.jsonl:a': 'uncertain'}
        assert len(artifact['results']) == 2
    asyncio.run(run())


def test_compact_receipt_preserves_items_outside_output_budget(tmp_path):
    async def run():
        (tmp_path / 'items.jsonl').write_text('\n'.join(
            json.dumps({'id': str(i), 'text': 'x' * 5000}) for i in range(35)))
        answer = {'type': 'choice', 'choice': 'a', 'probabilities': {'a': .55, 'b': .45}}
        result = await SemanticTools(cfg(tmp_path), Judge(answer), options={
            'selection_delivery': 'compact'}).select_materials(
                'items.jsonl', 'Classify', labels={'a': 'A', 'b': 'B'})
        assert len(json.dumps(result, ensure_ascii=False)) <= 16000
        assert len(result['review_ids']['uncertain']) == 35
        receipt = json.loads((tmp_path / result['artifact_path']).read_text())
        assert len(receipt['results']) == 35 and not receipt['assignments']
    asyncio.run(run())


def test_json_artifact_cannot_escape_through_symlink(tmp_path):
    from ms_agent.utils.artifact_manager import ArtifactManager
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    (workspace / '.ms_agent').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        ArtifactManager(workspace).store_json({'source': 'private'})


def test_focused_passage_ranges_correspond_to_verbatim_source():
    lines = [f'line {i} ' + 'x' * 120 for i in range(150)]
    lines[100] = 'def requested_behavior(): return 1'
    item = Material('code.py:1', 'code.py', 1, 150, '\n'.join(lines), 'digest')
    focused = focused_passage(item, {'requested_behavior': 1})
    assert focused.text == '\n'.join(lines[focused.start_line - 1:focused.end_line])
    assert 'def requested_behavior' in focused.text
    assert focused.id == item.id and focused.content_hash == item.content_hash


def test_staged_search_respects_budget_and_keeps_unprocessed_evidence(tmp_path):
    async def run():
        (tmp_path / 'data.txt').write_text('\n'.join(
            f'needle UNAVAILABLE {i} ' + 'x' * 400 for i in range(100)))
        tool = SemanticTools(cfg(tmp_path), Judge(), options={
            'search_strategy': 'cascade', 'max_candidates': 2})
        result = await tool.semantic_find('needle', path='data.txt')
        assert result['coverage'] == 'partial'
        assert result['counts']['candidates'] <= 2
        assert result['results'] and all(r['status'] == 'unprocessed' for r in result['results'])
        assert result['usage']['usage_complete'] is False
    asyncio.run(run())


def test_search_verifies_full_window_instead_of_silently_dropping_tail(tmp_path):
    async def run():
        lines = ['needle ' + 'x' * 60] + ['background ' + 'x' * 60] * 90 + ['actual_definition()']
        (tmp_path / 'code.py').write_text('\n'.join(lines))
        judge = Judge()
        result = await SemanticTools(cfg(tmp_path), judge, options={
            'search_strategy': 'cascade'}).semantic_find('needle behavior', path='code.py')
        assert 'actual_definition()' in judge.calls[-1].state['material']['content']
        row = result['results'][0]
        assert row['end_line'] == len(lines)
        assert row['preview_end_line'] < row['end_line']
        assert row['snippet_truncated']
    asyncio.run(run())


class HistoryJudge:
    def __init__(self):
        self.requests = []

    async def decide(self, request, **kwargs):
        self.requests.append(request)
        if 'relation' in request.questions:
            assert request.state['earlier']['role'] == request.state['later']['role'] == 'user'
            answer = {'type': 'choice', 'choice': 'changes', 'probabilities': {
                'changes': .95, 'confirms': .02, 'unrelated': .02, 'uncertain': .01}}
            answers = {'relation': answer}
        else:
            answers = {key: {'type': 'choice', 'choice': 'relevant',
                            'probabilities': {'relevant': .9, 'unrelated': .05, 'uncertain': .05}}
                       for key in request.questions}
        return DecisionResponse(answers, 'judge', {'input_tokens': 10})


def test_history_retains_both_sides_and_never_promotes_assistant_claim_to_user_override(tmp_path):
    async def run():
        rows = [{'id': 'old', 'role': 'user', 'content': 'Deploy to production.'},
                {'id': 'claim', 'role': 'assistant', 'content': 'I already deployed.'},
                {'id': 'new', 'role': 'user', 'content': 'Correction: staging only.'}]
        (tmp_path / 'history.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
        judge = HistoryJudge()
        tool = SemanticTools(cfg(tmp_path), judge, options={'history_strategy': 'constraints'})
        result = await tool.select_materials('history.jsonl', 'Latest constraints',
            format='history', topics={'environment': 'Which environment?', 'status': 'Is deployment verified?'})
        assert [r['id'] for r in result['results']] == ['history.jsonl:old', 'history.jsonl:claim', 'history.jsonl:new']
        assert result['results'][1]['evidence_kind'] == 'reported_statement'
        assert all(link['earlier_id'] == 'history.jsonl:old' and
                   link['later_id'] == 'history.jsonl:new' and link['requires_source_review']
                   for link in result['possible_overrides'])
        assert result['relationship_candidates']
        assert all('relation' in request.questions for request in judge.requests)
        assert all('claim' not in link['earlier_id'] for link in result['possible_overrides'])
        with pytest.raises(ValueError):
            await tool.select_materials('history.jsonl', 'History', format='history', labels={'a': 'A', 'b': 'B'})
    asyncio.run(run())


def test_truncated_history_preserves_role_from_original_record(tmp_path):
    async def run():
        (tmp_path / 'history.jsonl').write_text(json.dumps(
            {'id': 'long', 'content': 'x' * 10000, 'role': 'user'}))
        items, _ = await MaterialReader(cfg(tmp_path)).read('history.jsonl', format='history')
        assert items[0].truncated and items[0].role == 'user'
    asyncio.run(run())


def test_history_budget_keeps_later_corrections_and_reports_partial_coverage(tmp_path):
    async def run():
        rows = [{'id': 'old', 'role': 'user', 'content': 'Deploy to production.'}]
        rows += [{'id': str(i), 'role': 'assistant', 'content': 'UI discussion.'} for i in range(20)]
        rows.append({'id': 'new', 'role': 'user', 'content': 'Correction: staging only.'})
        (tmp_path / 'history.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
        tool = SemanticTools(cfg(tmp_path), HistoryJudge(), options={
            'history_strategy': 'constraints', 'max_candidates': 2})
        result = await tool.select_materials('history.jsonl', 'Latest deployment', format='history')
        assert [row['id'] for row in result['results']] == ['history.jsonl:old', 'history.jsonl:new']
        assert result['coverage'] == 'partial'
        assert result['counts']['unprocessed'] == 20
    asyncio.run(run())


@pytest.mark.parametrize('extension', ['jsonl', 'ndjson'])
def test_original_ids_are_complete_beyond_the_preview(tmp_path, extension):
    path = 'items.' + extension
    rows = [{'id': f'A:{i:02d}', 'note': 'relevant'} for i in range(8)]
    (tmp_path / path).write_text('\n'.join(json.dumps(r) for r in rows))
    tool = SemanticTools(cfg(tmp_path), Judge(), options={'selection_delivery': 'compact'})
    result = asyncio.run(tool.select_materials(path, 'Relevant?'))
    assert result['ready']
    assert len(result['results']) == 3
    expected = [row['id'] for row in rows]
    assert result['record_groups']['matched'] == expected
    assert result['groups']['matched'] == [path + ':' + key for key in expected]
    receipt = json.loads((tmp_path / result['artifact_path']).read_text())
    assert receipt['record_groups'] == result['record_groups']
    assert len(receipt['results']) == 8


@pytest.mark.parametrize('extra', [
    {'id': 'x', 'note': 'UNAVAILABLE'}, {'id': 123},
    {'id': ' '}, {'note': 'No original identifier'}, {'id': 'dup'}
])
def test_no_unqualified_delivery_when_source_is_incomplete_or_ambiguous(tmp_path, extra):
    rows = [{'id': 'dup', 'note': 'relevant'}, extra]
    (tmp_path / 'items.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
    tool = SemanticTools(cfg(tmp_path), Judge(), options={'selection_delivery': 'compact'})
    result = asyncio.run(tool.select_materials('items.jsonl', 'Relevant?'))
    assert 'record_groups' not in result
