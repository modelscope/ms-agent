import asyncio
import json

import pytest
from omegaconf import OmegaConf

from ms_agent.decision.batch import DecisionBatchRunner
from ms_agent.decision.sources import MaterialReader, split_material
from ms_agent.decision.types import DecisionError, DecisionResponse
from ms_agent.tools.semantic import SemanticTools


class Judge:
    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or {'type': 'noul', 'noul': 0.95}

    async def decide(self, request, **kwargs):
        self.calls.append(request)
        if 'UNAVAILABLE' in request.state['material']['content']:
            raise DecisionError('Unavailable')
        return DecisionResponse({'result': self.answer}, 'judge', {'input_tokens': 12})


def cfg(root):
    return OmegaConf.create({'output_dir': str(root), 'tools': {}})


def test_selection_then_find_preserves_original_ids_and_unknowns(tmp_path):
    async def run():
        (tmp_path / 'history.jsonl').write_text('\n'.join(json.dumps(r) for r in [
            {'id': 'A', 'role': 'user', 'content': 'Old request'},
            {'id': 'B', 'role': 'user', 'content': 'Correction: skip the merge'}]))
        tool = SemanticTools(cfg(tmp_path), Judge())
        selected = await tool.select_materials('history.jsonl', 'Relevant to merging?')
        result = await tool.semantic_find('Latest merge correction', path='history.jsonl',
                                         ids=[selected['results'][1]['id'], 'missing'])
        assert result['results'][0]['id'] == 'history.jsonl:B'
        assert result['results'][0]['start_line'] == 2
        assert result['coverage'] == 'partial'
        assert result['source']['unknown_ids'] == ['missing']
    asyncio.run(run())


def test_search_budget_exposes_unreviewed_candidates(tmp_path):
    async def run():
        (tmp_path / 'records.jsonl').write_text('\n'.join(
            json.dumps({'id': str(i), 'text': 'Relevant evidence'}) for i in range(5)))
        result = await SemanticTools(cfg(tmp_path), Judge(), options={'search_candidates': 2}).semantic_find(
            'Relevant evidence', path='records.jsonl')
        assert result['coverage'] == 'partial'
        assert result['counts']['not_reviewed'] == 3
    asyncio.run(run())


def test_failed_item_is_not_excluded_and_ids_stay_attached(tmp_path):
    async def run():
        source = tmp_path / 'items.jsonl'
        source.write_text('\n'.join(json.dumps(r) for r in [
            {'id': 'A', 'text': 'Broken'}, {'id': 'B', 'text': 'UNAVAILABLE'}]))
        tool = SemanticTools(cfg(tmp_path), Judge())
        result = await tool.select_materials('items.jsonl', 'Is it broken?')
        assert result['groups']['matched'] == ['items.jsonl:A']
        assert result['groups']['unprocessed'] == ['items.jsonl:B']
        assert result['coverage'] == 'partial'
        assert result['usage']['requests'] == 2
        assert result['usage']['usage_complete'] is False
        for row in result['results']:
            original = json.loads(source.read_text().splitlines()[row['start_line'] - 1])
            assert row['id'] == 'items.jsonl:' + original['id']
    asyncio.run(run())


def test_truncated_record_cannot_be_silently_rejected(tmp_path):
    async def run():
        (tmp_path / 'data.jsonl').write_text(json.dumps({'id': 'x', 'text': 'a' * 9000}))
        tool = SemanticTools(cfg(tmp_path), Judge({'type': 'noul', 'noul': 0}))
        result = await tool.select_materials('data.jsonl', 'Is it relevant?')
        assert result['results'][0]['status'] == 'uncertain'
        assert result['results'][0]['truncated']
    asyncio.run(run())


def test_sources_enforce_scope_symlinks_and_sensitive_paths(tmp_path):
    async def run():
        root = tmp_path / 'workspace'; root.mkdir()
        secret = tmp_path / 'private.txt'; secret.write_text('private')
        (root / 'link.txt').symlink_to(secret)
        (root / '.env').write_text('credential')
        reader = MaterialReader(cfg(root))
        for path in ('../private.txt', 'link.txt', '.env'):
            with pytest.raises(ValueError):
                await reader.read(path)
    asyncio.run(run())


def test_file_blacklist_is_checked_on_internal_reads(tmp_path):
    from ms_agent.permission.config import PermissionConfig
    from ms_agent.permission.enforcer import PermissionEnforcer
    async def run():
        (tmp_path / 'blocked.py').write_text('private')
        enforcer = PermissionEnforcer(PermissionConfig(
            mode='full', blacklist=('file_system---read_file:*blocked.py',)))
        reader = MaterialReader(cfg(tmp_path), permissions=enforcer)
        with pytest.raises(ValueError):
            await reader.read('blocked.py')
    asyncio.run(run())


def test_duplicate_ids_do_not_leave_ambiguous_partial_records(tmp_path):
    async def run():
        (tmp_path / 'bad.jsonl').write_text('{"id":"same","text":"a"}\n{"id":"same","text":"b"}')
        items, coverage = await MaterialReader(cfg(tmp_path)).read('bad.jsonl')
        assert not items
        assert coverage['skipped'][0]['reason'] == 'invalid_records'
    asyncio.run(run())


def test_history_keeps_turn_order_and_does_not_duplicate_compaction():
    rows = list(split_material('# user\nDo A\n# assistant\nPlan A\n# user\nCancel A', 'history', 1000))
    assert [(r[1], r[2]) for r in rows] == [(1, 2), (3, 4), (5, 6)]
    raw = '\n'.join(json.dumps(r) for r in [
        {'seq': 1, 'role': 'user', 'content': 'Do A'},
        {'seq': 2, '_source': 'compaction', 'role': 'user', 'content': 'Do A'},
        {'seq': 3, 'role': 'user', 'content': 'Cancel A'}])
    assert [r[0] for r in split_material(raw, 'jsonl', 1000)] == ['1', '3']


def test_history_format_also_preserves_jsonl_turn_ids(tmp_path):
    async def run():
        (tmp_path / 'history.jsonl').write_text('\n'.join(json.dumps(r) for r in [
            {'id': 'old', 'role': 'user', 'content': 'Do A'},
            {'id': 'new', 'role': 'user', 'content': 'Cancel A'}]))
        reader = MaterialReader(cfg(tmp_path))
        items, coverage = await reader.read('history.jsonl', format='history')
        assert [item.id for item in items] == ['history.jsonl:old', 'history.jsonl:new']
        assert [item.start_line for item in items] == [1, 2]
        assert not any(item.truncated for item in items)
        assert not coverage['skipped']
    asyncio.run(run())


def test_budget_cancels_owned_work_and_external_cancel_propagates():
    async def run():
        active = 0
        peak = 0
        class Slow:
            async def decide(self, *args, **kwargs):
                nonlocal active, peak
                active += 1; peak = max(peak, active)
                try:
                    await asyncio.sleep(30)
                finally:
                    active -= 1
        runner = DecisionBatchRunner(Slow(), concurrency=2)
        results, _ = await runner.run([{}] * 8, {}, budget_seconds=.02)
        assert all(r['status'] == 'unprocessed' for r in results)
        assert active == 0 and peak == 2
        task = asyncio.create_task(runner.run([{}] * 8, {}))
        await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert active == 0
    asyncio.run(run())


def test_both_tools_share_sources_and_can_compose(tmp_path):
    async def run():
        (tmp_path / 'history.jsonl').write_text(json.dumps({'id': 'latest', 'role': 'user', 'text': 'Cancel the old plan'}))
        tool = SemanticTools(cfg(tmp_path), Judge())
        names = [t['tool_name'] for t in (await tool._get_tools_inner())['semantic']]
        assert set(names) == {'semantic_find', 'select_materials'}
        found = await tool.semantic_find('plan changes', path='history.jsonl')
        selected = await tool.select_materials('history.jsonl', 'Is this a correction?',
                                              ids=[found['results'][0]['id']])
        assert selected['counts']['matched'] == 1
        assert selected['results'][0]['content_hash'] == found['results'][0]['content_hash']
    asyncio.run(run())


def test_old_profiles_do_not_enable_new_tools():
    from ms_agent.config.decision import profile
    assert 'retrieval' not in profile({})
    assert profile({'policy_version': 'v2'})['retrieval']['enabled']
    with pytest.raises(ValueError):
        profile({'retrieval': {'enabled': True}})
    with pytest.raises(ValueError):
        profile({'policy_version': 'v2', 'retrieval': {'concurrency': True}})


def test_default_selection_saves_all_bounded_rows_in_a_json_receipt(tmp_path):
    path = tmp_path / 'items.jsonl'
    path.write_text(''.join(json.dumps({'id': str(i), 'text': 'refund'}) + '\n'
                            for i in range(20)))
    result = asyncio.run(SemanticTools(cfg(tmp_path), Judge()).select_materials(
        path.name, 'Does the message request a refund?'))
    assert len(result['results']) < 20
    assert result['artifact_format'] == 'json'
    assert len(json.loads((tmp_path / result['artifact_path']).read_text())['results']) == 20
    assert not result.get('ready')
