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


@pytest.mark.asyncio
async def test_selection_then_find_preserves_original_ids_and_unknowns(tmp_path):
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
    match = result['results'][0]
    narrowed = await tool.select_materials('history.jsonl', 'Is this a correction?', ids=[match['id']])
    assert narrowed['counts']['matched'] == 1
    assert narrowed['results'][0]['content_hash'] == match['content_hash']


@pytest.mark.asyncio
async def test_search_budget_exposes_unreviewed_candidates(tmp_path):
    (tmp_path / 'records.jsonl').write_text('\n'.join(
        json.dumps({'id': str(i), 'text': 'Relevant evidence'}) for i in range(5)))
    result = await SemanticTools(cfg(tmp_path), Judge(), options={'search_candidates': 2}).semantic_find(
        'Relevant evidence', path='records.jsonl')
    assert result['coverage'] == 'partial'
    assert result['counts']['not_reviewed'] == 3


@pytest.mark.asyncio
async def test_failed_item_is_not_excluded_and_ids_stay_attached(tmp_path):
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


@pytest.mark.asyncio
async def test_truncated_record_cannot_be_silently_rejected(tmp_path):
    (tmp_path / 'data.jsonl').write_text(json.dumps({'id': 'x', 'text': 'a' * 9000}))
    tool = SemanticTools(cfg(tmp_path), Judge({'type': 'noul', 'noul': 0}))
    result = await tool.select_materials('data.jsonl', 'Is it relevant?')
    assert result['results'][0]['status'] == 'uncertain'
    assert result['results'][0]['truncated']


@pytest.mark.asyncio
async def test_sources_reject_paths_and_symlinks_outside_the_workspace(tmp_path):
    root = tmp_path / 'workspace'
    root.mkdir()
    secret = tmp_path / 'private.txt'
    secret.write_text('private')
    (root / 'link.txt').symlink_to(secret)
    reader = MaterialReader(cfg(root))
    for path in ('../private.txt', 'link.txt'):
        with pytest.raises(ValueError):
            await reader.read(path)


@pytest.mark.parametrize('source', ['.env', '.git/config', '.ms_agent/settings.json',
                                    '.npmrc', '.pypirc', '.git-credentials', 'prod.env'])
@pytest.mark.asyncio
async def test_explicit_source_cannot_bypass_private_file_exclusions(tmp_path, source):
    path = tmp_path / source
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('private')
    with pytest.raises(ValueError, match='allowed workspace path'):
        await MaterialReader(cfg(tmp_path)).read(source)


@pytest.mark.asyncio
async def test_credentials_in_plain_text_stay_out_of_candidates_and_receipts(tmp_path):
    key = 'sk-' + '3a8FzNdB' * 4
    (tmp_path / 'log.txt').write_text(f'retry with {key}')
    judge = Judge()
    result = await SemanticTools(cfg(tmp_path), judge).select_materials('log.txt', 'Find errors')
    assert not judge.calls and result['coverage'] == 'partial'
    assert key not in json.dumps(result)


@pytest.mark.asyncio
async def test_file_blacklist_is_checked_on_internal_reads(tmp_path):
    from ms_agent.permission.config import PermissionConfig
    from ms_agent.permission.enforcer import PermissionEnforcer
    (tmp_path / 'blocked.py').write_text('private')
    enforcer = PermissionEnforcer(PermissionConfig(
        mode='full', blacklist=('file_system---read_file:*blocked.py',)))
    reader = MaterialReader(cfg(tmp_path), permissions=enforcer)
    with pytest.raises(ValueError):
        await reader.read('blocked.py')


@pytest.mark.asyncio
async def test_duplicate_ids_do_not_leave_ambiguous_partial_records(tmp_path):
    (tmp_path / 'bad.jsonl').write_text('{"id":"same","text":"a"}\n{"id":"same","text":"b"}')
    items, coverage = await MaterialReader(cfg(tmp_path)).read('bad.jsonl')
    assert not items
    assert coverage['skipped'][0]['reason'] == 'invalid_records'


def test_markdown_history_keeps_turn_boundaries():
    rows = list(split_material('# user\nDo A\n# assistant\nPlan A\n# user\nCancel A', 'history', 1000))
    assert [(r[1], r[2]) for r in rows] == [(1, 2), (3, 4), (5, 6)]


@pytest.mark.asyncio
async def test_history_preserves_jsonl_turns_without_repeating_compacted_rows(tmp_path):
    (tmp_path / 'history.jsonl').write_text('\n'.join(json.dumps(r) for r in [
        {'id': 'old', 'role': 'user', 'content': 'Do A'},
        {'_source': 'compaction', 'role': 'user', 'content': 'Do A'},
        {'id': 'new', 'role': 'user', 'content': 'Cancel A'}]))
    reader = MaterialReader(cfg(tmp_path))
    items, coverage = await reader.read('history.jsonl', format='history')
    assert [item.id for item in items] == ['history.jsonl:old', 'history.jsonl:new']
    assert [item.start_line for item in items] == [1, 3]
    assert not any(item.truncated for item in items)
    assert not coverage['skipped']


@pytest.mark.asyncio
async def test_deadline_cancels_active_judgments_and_marks_unprocessed():
    active = peak = 0

    class Slow:
        async def decide(self, *args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(30)
            finally:
                active -= 1

    runner = DecisionBatchRunner(Slow(), concurrency=2)
    results, _ = await runner.run([{}] * 8, {}, budget_seconds=.02)
    assert all(r['status'] == 'unprocessed' for r in results)
    assert active == 0 and peak == 2


def test_old_profiles_do_not_enable_new_tools():
    from ms_agent.config.decision import profile
    assert 'retrieval' not in profile({})
    assert profile({'policy_version': 'v2'})['retrieval']['enabled']


@pytest.mark.asyncio
async def test_default_selection_saves_all_bounded_rows_in_a_json_receipt(tmp_path):
    path = tmp_path / 'items.jsonl'
    path.write_text(''.join(json.dumps({'id': str(i), 'text': 'refund'}) + '\n'
                            for i in range(20)))
    result = await SemanticTools(cfg(tmp_path), Judge()).select_materials(
        path.name, 'Does the message request a refund?')
    assert len(result['results']) < 20
    assert result['artifact_format'] == 'json'
    assert len(json.loads((tmp_path / result['artifact_path']).read_text())['results']) == 20
    assert not result.get('ready')
