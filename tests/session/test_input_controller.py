import asyncio
import json

import pytest

from ms_agent.session.input_controller import (InputConflict,
                                               SessionInputController,
                                               skipped_tool_result)
from ms_agent.session.session_log import SessionLog


def controller(tmp_path):
    return SessionInputController(SessionLog(tmp_path, session_key='test'))


async def prepare(request):
    return {'prompt': request['message']['content']}


async def accept(c, identity, mode='queue', target=None):
    return await c.accept(identity, {'message': {'role': 'user', 'content': identity}},
                          prepare, mode, target)


def deliver(c, item):
    c.append_message({'role': 'user', 'content': item['prepared']['prompt'],
                      'input_id': item['input_id']})


@pytest.mark.asyncio
async def test_queue_and_steering_have_distinct_consumption_boundaries(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'a')
    deliver(c, c.start_next())
    turn = c.active_turn
    await accept(c, 'q1')
    await accept(c, 'q2')
    await accept(c, 's1', 'steer', turn)
    await accept(c, 's2', 'steer', turn)
    assert c.finish() is False
    batch = c.take_steering()
    assert [i['input_id'] for i in batch] == ['s1', 's2']
    assert all(item['delivery'] == 'steer' and item['target_turn_id'] == turn
               for item in batch)
    assert all(not c.inputs[identity].get('claimed') for identity in ['q1', 'q2'])
    for item in batch:
        deliver(c, item)
    assert c.active_turn == turn
    assert c.finish()
    turns = [turn]
    for identity in ['q1', 'q2']:
        next_input = c.start_next()
        assert next_input['input_id'] == identity
        assert next_input['delivery'] == 'queue' and next_input['target_turn_id'] is None
        assert c.active_turn not in turns
        turns.append(c.active_turn)
        deliver(c, next_input)
        assert c.take_steering() == []
        assert c.finish()
    assert c.start_next() is None
    rows = c.log.get_all_messages()
    assert [row['input_id'] for row in rows] == ['a', 's1', 's2', 'q1', 'q2']
    assert [row['turn_id'] for row in rows] == [turn, turn, turn, *turns[1:]]


@pytest.mark.asyncio
async def test_concurrent_retry_and_disconnect_do_not_repeat_preparation(tmp_path):
    c = controller(tmp_path)
    gate = asyncio.Event()
    count = 0

    async def slow(request):
        nonlocal count
        count += 1
        await gate.wait()
        return await prepare(request)

    request = {'message': {'content': 'hello'}}
    first = asyncio.create_task(c.accept('same', request, slow))
    await asyncio.sleep(0)
    retry = asyncio.create_task(c.accept('same', request, slow))
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    gate.set()
    receipt = await retry
    assert receipt['state'] == 'pending'
    assert count == 1
    assert len(c.pending()) == 1
    with pytest.raises(InputConflict):
        await c.accept('same', {'message': {'content': 'different'}}, slow)


@pytest.mark.asyncio
async def test_stop_holds_new_inputs_until_resume_without_replaying_delivery(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'a')
    deliver(c, c.start_next())
    await accept(c, 'b')
    c.hold()
    assert (await accept(c, 'during-stop'))['held'] == 'stopped'
    c.stopped()
    assert (await accept(c, 'after-stop'))['held'] == 'stopped'
    identities = ['b', 'during-stop', 'after-stop']
    assert [item['input_id'] for item in c.pending()] == identities
    assert all(item['held'] == 'stopped' for item in c.pending())
    assert c.start_next() is None
    assert [row['input_id'] for row in c.log.get_all_messages()] == ['a']
    c.resume()
    for identity in identities:
        item = c.start_next()
        assert item['input_id'] == identity
        deliver(c, item)
        assert c.finish()
    assert c.start_next() is None
    assert [row['input_id'] for row in c.log.get_all_messages()] == ['a', *identities]
    assert controller(tmp_path).pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['stopped', 'error', 'restart'])
@pytest.mark.parametrize('mode', ['queue', 'steer'])
async def test_new_queue_and_idle_steering_inherit_held_pending(tmp_path, reason, mode):
    c = controller(tmp_path)
    await accept(c, 'old')
    if reason == 'restart':
        c = controller(tmp_path)
    else:
        c.hold(reason)
        c.stopped()
    receipt = await accept(c, 'new', mode)
    assert receipt['held'] == reason
    assert receipt['delivery'] == 'queue' and receipt['target_turn_id'] is None
    assert [item['input_id'] for item in c.pending()] == ['old', 'new']
    assert c.start_next() is None and c.log.get_all_messages() == []
    restored = controller(tmp_path)
    assert [item['held'] for item in restored.pending()] == [reason, reason]
    assert restored.start_next() is None


@pytest.mark.asyncio
async def test_withdrawing_last_held_input_allows_new_queue_without_resume(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'old')
    c.hold()
    c.stopped()
    c.withdraw('old', 1)
    receipt = await accept(c, 'new')
    assert receipt['held'] is None
    assert c.start_next()['input_id'] == 'new'


@pytest.mark.asyncio
async def test_promoted_task_accepts_steering_without_releasing_held_queue(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'old')
    await accept(c, 'promoted')
    c.hold()
    c.stopped()
    promoted = c.promote('promoted', 1, None)
    assert promoted['held'] is None and promoted['revision'] == 2
    assert c.inputs['old']['held'] == 'stopped'
    assert (await accept(c, 'before-dispatch'))['held'] == 'stopped'
    item = c.start_next()
    assert item['input_id'] == 'promoted'
    deliver(c, item)
    turn = c.active_turn
    assert (await accept(c, 'queued'))['held'] == 'stopped'
    steered = await accept(c, 'steered', 'steer', turn)
    assert steered['held'] is None
    assert steered['delivery'] == 'steer' and steered['target_turn_id'] == turn
    assert c.finish() is False
    batch = c.take_steering()
    assert [item['input_id'] for item in batch] == ['steered']
    deliver(c, batch[0])
    assert c.active_turn == turn and c.take_steering() == []
    assert c.finish() and c.start_next() is None
    assert (await accept(c, 'after-dispatch'))['held'] == 'stopped'
    assert [item['input_id'] for item in c.pending()] == [
        'old', 'before-dispatch', 'queued', 'after-dispatch']
    assert all(item['held'] == 'stopped' for item in c.pending())
    assert [row['input_id'] for row in c.log.get_all_messages()] == ['promoted', 'steered']
    assert all(row['turn_id'] == turn for row in c.log.get_all_messages())


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['resume', 'error'])
async def test_preparation_observes_resume_and_intervening_stop(tmp_path, action):
    c = controller(tmp_path)
    await accept(c, 'old')
    c.hold()
    c.stopped()
    entered, gate = asyncio.Event(), asyncio.Event()

    async def slow(request):
        entered.set()
        await gate.wait()
        return await prepare(request)

    task = asyncio.create_task(c.accept('slow', {'message': {'content': 'slow'}}, slow))
    try:
        await entered.wait()
        if action == 'resume':
            c.resume()
        else:
            c.hold(action)
            c.stopped()
        gate.set()
        receipt = await task
        if action == 'resume':
            assert all(item['held'] is None for item in c.pending())
            for identity in ['old', 'slow']:
                item = c.start_next()
                assert item['input_id'] == identity
                deliver(c, item)
                assert c.finish()
        else:
            assert receipt['held'] == 'stopped'
            assert c.inputs['old']['held'] == action
        assert c.start_next() is None
    finally:
        gate.set()
        await c.close()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_recovery_uses_user_row_as_delivery_commit(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'delivered')
    deliver(c, c.start_next())
    await accept(c, 'pending')
    restored = controller(tmp_path)
    assert restored.inputs['delivered']['state'] == 'delivered'
    assert restored.pending()[0]['held'] == 'restart'
    assert restored.start_next() is None
    restored.resume()
    assert restored.start_next()['input_id'] == 'pending'
    records = restored.log.records()
    seqs = [r['seq'] for r in records if 'seq' in r]
    assert seqs == sorted(set(seqs))
    assert sum(row['role'] == 'user' for row in restored.log.get_all_messages()) == 1
    assert restored.log.get_all_messages()[-1]['interrupted'] is True


@pytest.mark.asyncio
async def test_edit_cannot_race_delivery_or_overwrite_new_revision(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'a')
    await c.edit('a', 1, {'message': {'content': 'edited'}}, prepare)
    with pytest.raises(InputConflict):
        c.withdraw('a', 1)
    item = c.start_next()
    assert item['prepared']['prompt'] == 'edited'
    with pytest.raises(InputConflict):
        await c.edit('a', 2, {'message': {'content': 'too late'}}, prepare)
    deliver(c, item)
    assert c.pending() == []


@pytest.mark.asyncio
async def test_steering_preparation_cannot_land_in_later_task(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'a')
    deliver(c, c.start_next())
    old_turn = c.active_turn
    gate = asyncio.Event()

    async def slow(request):
        await gate.wait()
        return await prepare(request)

    submission = asyncio.create_task(c.accept(
        'late', {'message': {'content': 'late'}}, slow, 'steer', old_turn))
    await asyncio.sleep(0)
    assert c.finish()
    await accept(c, 'b')
    c.start_next()
    gate.set()
    with pytest.raises(InputConflict):
        await submission
    assert 'late' not in c.inputs


def test_skipped_tool_is_explicit_non_success_without_fabricated_output():
    message = skipped_tool_result({'id': 'write-1', 'tool_name': 'write_file'})
    result = json.loads(message.content)
    assert message.tool_call_id == 'write-1'
    assert message.is_error is True
    assert result['result'] is None
    assert result['status'] == 'not_executed'
    assert 'stdout' not in result and 'exit_code' not in result
    assert message.execution_status == 'skipped'


def test_anthropic_pairs_every_skipped_result_before_followup_text():
    from ms_agent.llm.transport.anthropic_messages import AnthropicMessagesTransport
    from ms_agent.llm.utils import Message
    transport = AnthropicMessagesTransport.__new__(AnthropicMessagesTransport)
    transport._vision = None
    transport._vision_supported = False
    calls = [{'id': str(i), 'tool_name': 'write_file', 'arguments': '{}'} for i in range(2)]
    wire = transport._format_input_message([
        Message(role='assistant', tool_calls=calls),
        *(skipped_tool_result(call) for call in calls),
        Message(role='user', content='Do not write the files'),
    ])
    assert [part['tool_use_id'] for part in wire[1]['content']] == ['0', '1']
    assert all(part['is_error'] for part in wire[1]['content'])
    assert wire[2]['content'][0]['text'] == 'Do not write the files'


@pytest.mark.asyncio
async def test_preparation_crossing_stop_is_held_even_after_stop_returns(tmp_path):
    c = controller(tmp_path)
    gate = asyncio.Event()
    async def slow(request):
        await gate.wait()
        return await prepare(request)
    task = asyncio.create_task(c.accept('slow', {'message': {'content': 'slow'}}, slow))
    await asyncio.sleep(0)
    c.hold()
    c.stopped()
    gate.set()
    assert (await task)['held'] == 'stopped'
    assert c.start_next() is None


@pytest.mark.parametrize('attachment', [
    {'path': 'note.txt'},
    {'path': 'gallery.png', 'type': 'folder'},
])
@pytest.mark.asyncio
async def test_missing_attachment_is_held_before_delivery_and_survives_restart(
        tmp_path, attachment):
    from ms_agent.project import Workspace
    workspace = Workspace(tmp_path / 'workspace')
    path = attachment['path']
    if attachment.get('type') == 'folder':
        (workspace.root / path).mkdir()
    else:
        workspace.write_file(path, 'secret fixture')
    c = controller(tmp_path)
    c.workspace = workspace
    await c.accept('file', {'message': {'content': 'read this', 'files': [attachment]}}, prepare)
    workspace.delete(path)
    with pytest.raises(ValueError, match='no longer available'):
        c.start_next()
    assert c.log.get_all_messages() == []
    restored = controller(tmp_path)
    assert restored.pending()[0]['held'] == 'unavailable'
    assert path in restored.pending()[0]['error']


@pytest.mark.asyncio
async def test_renamed_references_still_reach_queued_and_steered_turns(tmp_path):
    from ms_agent.project import Workspace
    c = controller(tmp_path)
    c.workspace = Workspace(tmp_path / 'workspace')
    c.workspace.write_file('note.txt', 'fixture')
    await accept(c, 'active')
    deliver(c, c.start_next())
    request = {'message': {'content': 'read', 'files': [{
        'path': 'note.txt', 'reference': True
    }]}}
    await c.accept('queued', request, prepare)
    c.workspace.delete('note.txt')
    await accept(c, 'update')
    edited = await c.edit('update', 1, request, prepare)
    c.promote('update', edited['revision'], c.active_turn)
    update, = c.take_steering()
    assert update['input_id'] == 'update'
    deliver(c, update)
    assert c.finish()
    assert c.start_next()['input_id'] == 'queued'


@pytest.mark.parametrize('attachment, error', [
    ({'path': 'docs'}, 'no longer available'),
    ({'path': 'note.txt', 'type': 'folder'}, 'no longer available'),
    ({'path': '../outside', 'type': 'folder'}, 'outside the workspace'),
    ({'path': '../missing.txt', 'reference': True}, 'Invalid workspace reference'),
])
def test_attachment_kind_and_workspace_boundary(tmp_path, attachment, error):
    from ms_agent.project import Workspace
    c = controller(tmp_path)
    c.workspace = Workspace(tmp_path / 'workspace')
    (c.workspace.root / 'docs').mkdir()
    (tmp_path / 'outside').mkdir()
    c.workspace.write_file('note.txt', 'file')
    with pytest.raises(ValueError, match=error):
        c.validate_files({'message': {'files': [attachment]}})


@pytest.mark.asyncio
@pytest.mark.parametrize('attempts', [1, 2])
async def test_restart_never_fabricates_success_for_unrecorded_tool_outcome(tmp_path, attempts):
    c = controller(tmp_path)
    for attempt in range(attempts):
        await accept(c, f'task-{attempt}')
        deliver(c, c.start_next())
        c.append_message({'role': 'assistant', 'tool_calls': [
            {'id': 'effect', 'tool_name': 'shell', 'arguments': '{}'}]})
        c = controller(tmp_path)
    rows = c.log.get_all_messages()
    results = [row for row in rows if row.get('tool_call_id') == 'effect']
    assert len(results) == attempts
    for result in results:
        assert result['is_error'] and 'unknown' in result['content']
        assert 'not executed' not in result['content']
    assert rows[-1]['interrupted']
    assert c.pending() == []
    assert len(controller(tmp_path).log.get_all_messages()) == len(rows)


@pytest.mark.asyncio
async def test_limit_includes_preparing_inputs_and_retries_do_not_use_slots(tmp_path):
    c = controller(tmp_path)
    c.MAX_PENDING = 1
    await accept(c, 'one')
    assert (await accept(c, 'one'))['input_id'] == 'one'
    with pytest.raises(InputConflict, match='limit'):
        await accept(c, 'two')


@pytest.mark.asyncio
async def test_task_end_record_distinguishes_final_text_from_finished_execution(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'task')
    deliver(c, c.start_next())
    c.append_message({'role': 'assistant', 'content': 'provisional final'})
    # A Stop hook (or steering) may still keep the logical task open here.
    restored = controller(tmp_path)
    assert restored.log.get_all_messages()[-1]['interrupted']
    assert restored.log.records()[-1]['task']['state'] == 'interrupted'
    await accept(restored, 'new')
    deliver(restored, restored.start_next())
    restored.append_message({'role': 'assistant', 'content': 'complete'})
    restored.finish()
    assert controller(tmp_path).log.get_all_messages()[-1]['content'] == 'complete'


def order_refs(c, identities=None):
    identities = identities if identities is not None else [
        item['input_id'] for item in c.pending()]
    return [{'input_id': identity, 'revision': c.inputs[identity]['revision']}
            for identity in identities]


@pytest.mark.asyncio
async def test_reorder_is_one_durable_event_and_survives_resume(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'delivered')
    deliver(c, c.start_next())
    c.finish()
    await accept(c, 'a')
    await accept(c, 'cancelled')
    c.withdraw('cancelled', 1)
    await accept(c, 'b')
    before = len(c.log.records())
    notifications = []
    c.on_change = lambda: notifications.append(c.pending())
    result = c.reorder(order_refs(c, ['b', 'a']))
    assert [item['input_id'] for item in result] == ['b', 'a']
    assert [item['revision'] for item in result] == [2, 2]
    assert len(c.log.records()) == before + 1
    assert c.log.records()[-1]['input_order'] == order_refs(c)
    assert len(notifications) == 1
    assert list(c.inputs) == ['delivered', 'b', 'cancelled', 'a']
    # A later admission must not be lost by replaying an older ordering event.
    await accept(c, 'new')
    restored = controller(tmp_path)
    assert list(restored.inputs) == list(c.inputs)
    assert order_refs(restored) == order_refs(c)
    assert all(item['held'] == 'restart' for item in restored.pending())
    assert restored.inputs['delivered']['state'] == 'delivered'
    assert restored.inputs['cancelled']['state'] == 'cancelled'
    assert restored.start_next() is None
    restored.resume()
    turns = []
    for identity in ['b', 'a', 'new']:
        item = restored.start_next()
        assert item['input_id'] == identity
        assert restored.active_turn not in turns
        turns.append(restored.active_turn)
        deliver(restored, item)
        assert restored.take_steering() == []
        assert restored.finish()
    assert restored.start_next() is None
    assert [row['input_id'] for row in restored.log.get_all_messages()
            if row['role'] == 'user'] == ['delivered', 'b', 'a', 'new']
    assert controller(tmp_path).pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['stale', 'duplicate', 'incomplete', 'unknown', 'claimed'])
async def test_reorder_rejects_changed_snapshots_without_mutation(tmp_path, case):
    c = controller(tmp_path)
    await accept(c, 'a')
    await accept(c, 'b')
    refs = order_refs(c, ['b', 'a'])
    if case == 'stale':
        refs[0]['revision'] = 0
    elif case == 'duplicate':
        refs[1] = refs[0].copy()
    elif case == 'incomplete':
        refs.pop()
    elif case == 'unknown':
        refs[0]['input_id'] = 'missing'
    else:
        c.start_next()
    before = c.pending()
    records = len(c.log.records())
    c.on_change = lambda: pytest.fail('Rejected reorder notified')
    with pytest.raises(InputConflict):
        c.reorder(refs)
    assert c.pending() == before
    assert len(c.log.records()) == records


@pytest.mark.asyncio
async def test_reorder_conflicts_with_competing_edit_promote_and_admission(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'a')
    await accept(c, 'b')
    old_refs = order_refs(c)
    gate, entered = asyncio.Event(), asyncio.Event()
    async def slow(request):
        entered.set()
        await gate.wait()
        return await prepare(request)
    editing = asyncio.create_task(c.edit('a', 1, {'message': {'content': 'edited'}}, slow))
    await entered.wait()
    c.reorder(order_refs(c, ['b', 'a']))
    gate.set()
    with pytest.raises(InputConflict):
        await editing
    with pytest.raises(InputConflict):
        c.reorder(old_refs)
    with pytest.raises(InputConflict):
        c.promote('a', 1, None)
    assert c.inputs['a']['prepared']['prompt'] == 'a'
    current_refs = order_refs(c)
    c.promote('a', 2, None)
    with pytest.raises(InputConflict):
        c.reorder(current_refs)
    current_refs = order_refs(c)
    gate.clear()
    entered.clear()
    admission = asyncio.create_task(c.accept('new', {'message': {'content': 'new'}}, slow))
    await entered.wait()
    c.reorder(order_refs(c, ['b', 'a']))
    gate.set()
    await admission
    assert [item['input_id'] for item in c.pending()] == ['b', 'a', 'new']
    with pytest.raises(InputConflict):
        c.reorder(current_refs)
    assert order_refs(controller(tmp_path)) == order_refs(c)


@pytest.mark.asyncio
async def test_reorder_controls_steering_order_and_keeps_queue_separate(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'task')
    deliver(c, c.start_next())
    turn = c.active_turn
    await accept(c, 'queue')
    await accept(c, 's1', 'steer', turn)
    await accept(c, 's2', 'steer', turn)
    c.reorder(order_refs(c, ['s2', 'queue', 's1']))
    batch = c.take_steering()
    assert [item['input_id'] for item in batch] == ['s2', 's1']
    with pytest.raises(InputConflict):
        c.reorder(order_refs(c))
    for item in batch:
        deliver(c, item)
    assert c.finish()
    assert c.start_next()['input_id'] == 'queue'


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [False, True])
async def test_reorder_after_queue_start_controls_later_turns(tmp_path, restart):
    c = controller(tmp_path)
    await accept(c, 'first')
    await accept(c, 'second')
    deliver(c, c.start_next())
    first_turn = c.active_turn
    await accept(c, 'third')
    result = c.reorder(order_refs(c, ['third', 'second']))
    assert [item['input_id'] for item in result] == ['third', 'second']
    assert [item['revision'] for item in result] == [2, 2]
    assert c.active_turn == first_turn
    assert c.take_steering() == []
    assert not c.has_steering()
    assert c.finish()
    if restart:
        c = controller(tmp_path)
        assert [item['input_id'] for item in c.pending()] == ['third', 'second']
        assert c.start_next() is None
        c.resume()
    turns = [first_turn]
    for identity in ['third', 'second']:
        item = c.start_next()
        assert item['input_id'] == identity and item['revision'] == 2
        assert c.active_turn not in turns
        turns.append(c.active_turn)
        deliver(c, item)
        assert c.take_steering() == []
        assert c.finish()
    assert c.pending() == [] and c.start_next() is None
    rows = [row for row in c.log.get_all_messages() if row['role'] == 'user']
    assert [row['input_id'] for row in rows] == ['first', 'third', 'second']
    assert [row['turn_id'] for row in rows] == turns


@pytest.mark.asyncio
@pytest.mark.parametrize('claimed', [False, True])
async def test_reorder_after_steering_arrival_respects_claim_boundary(tmp_path, claimed):
    c = controller(tmp_path)
    await accept(c, 'first')
    deliver(c, c.start_next())
    turn = c.active_turn
    await accept(c, 'second', 'steer', turn)
    batch = c.take_steering() if claimed else []
    await accept(c, 'third', 'steer', turn)
    before = c.pending()
    records = len(c.log.records())
    notifications = []
    c.on_change = lambda: notifications.append(c.pending())
    if claimed:
        with pytest.raises(InputConflict):
            c.reorder(order_refs(c, ['third', 'second']))
        assert c.pending() == before
        assert len(c.log.records()) == records
        assert notifications == []
        assert [item['input_id'] for item in batch] == ['second']
        deliver(c, batch[0])
        batch = c.take_steering()
        expected = ['first', 'second', 'third']
    else:
        result = c.reorder(order_refs(c, ['third', 'second']))
        assert [item['input_id'] for item in result] == ['third', 'second']
        assert [item['revision'] for item in result] == [2, 2]
        assert len(c.log.records()) == records + 1
        assert notifications == [result]
        batch = c.take_steering()
        expected = ['first', 'third', 'second']
    assert [item['input_id'] for item in batch] == (['third'] if claimed else ['third', 'second'])
    for item in batch:
        deliver(c, item)
    assert c.take_steering() == [] and c.finish()
    rows = c.log.get_all_messages()
    assert [row['input_id'] for row in rows] == expected
    assert all(row['turn_id'] == turn for row in rows)


@pytest.mark.asyncio
async def test_edit_after_reorder_preserves_order_and_model_on_replay(tmp_path):
    c = controller(tmp_path)
    async def original(request):
        return {'prompt': 'original', 'model_id': 'selected',
                'reasoning_effort': 'high'}
    async def changed(request):
        return {'prompt': 'edited', 'model_id': 'different',
                'reasoning_effort': 'low'}
    await c.accept('a', {'message': {'content': 'original'}}, original)
    await accept(c, 'b')
    c.reorder(order_refs(c, ['b', 'a']))
    await c.edit('a', 2, {'message': {'content': 'edited'}}, changed)
    restored = controller(tmp_path)
    assert order_refs(restored) == [
        {'input_id': 'b', 'revision': 2}, {'input_id': 'a', 'revision': 3}]
    assert restored.inputs['a']['prepared'] == {
        'prompt': 'edited', 'model_id': 'selected', 'reasoning_effort': 'high'}
    promoted = restored.promote('a', 3, None)
    assert promoted['prepared'] == c.inputs['a']['prepared']
    assert promoted['request'] == c.inputs['a']['request']
    assert order_refs(controller(tmp_path)) == order_refs(restored)


@pytest.mark.asyncio
async def test_promote_active_input_is_steering_once_with_frozen_preparation(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'task')
    deliver(c, c.start_next())
    turn = c.active_turn
    await accept(c, 'q1')
    request = {'message': {'content': 'original'}, 'model_id': 'selected'}
    prepared = {'prompt': 'expanded', 'model_id': 'selected',
                'reasoning_effort': 'high', 'attachments': [{'path': 'a'}],
                'marker': {'original_text': 'original'},
                'hook_attachments': [{'content': 'hook'}], 'command': False}
    async def frozen(request):
        return prepared
    original = await c.accept('promoted', request, frozen)
    await accept(c, 'q2')
    before = len(c.log.records())
    notifications = []
    c.on_change = lambda: notifications.append(c.pending())
    promoted = c.promote('promoted', 1, turn)
    assert promoted['input_id'] == original['input_id']
    assert promoted['request'] == original['request']
    assert promoted['prepared'] == original['prepared']
    assert promoted['delivery'] == 'steer' and promoted['target_turn_id'] == turn
    assert promoted['revision'] == 2 and promoted['held'] is None
    assert promoted['submitted_at'] > 0
    assert notifications[0][1]['submitted_at'] == promoted['submitted_at']
    assert len(c.log.records()) == before + 1 and len(notifications) == 1
    event = c.log.records()[-1]
    assert event['input'] == promoted and event['input_order'] == order_refs(c)
    assert c.active_turn == turn and c.inputs['q1']['delivery'] == 'queue'
    batch = c.take_steering()
    assert [item['input_id'] for item in batch] == ['promoted']
    assert c.take_steering() == []
    with pytest.raises(InputConflict):
        c.promote('promoted', 2, turn)
    deliver(c, batch[0])
    deliver(c, batch[0])
    assert c.take_steering() == []
    assert [item['input_id'] for item in c.pending()] == ['q1', 'q2']
    user_rows = [row for row in c.log.get_all_messages() if row['role'] == 'user']
    assert [row['input_id'] for row in user_rows] == ['task', 'promoted']
    assert user_rows[-1]['delivery'] == 'steer' and user_rows[-1]['turn_id'] == turn
    restored = controller(tmp_path)
    assert restored.inputs['promoted']['state'] == 'delivered'
    assert restored.inputs['promoted']['revision'] == 2
    assert restored.inputs['promoted']['prepared'] == original['prepared']
    assert c.finish() and c.start_next()['input_id'] == 'q1'


@pytest.mark.asyncio
async def test_promote_idle_front_and_hold_release_survive_restart(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'a')
    await accept(c, 'b')
    async def command(request):
        return {'prompt': '/status', 'command': True}
    await c.accept('c', {'message': {'content': '/status'}}, command)
    c = controller(tmp_path)
    promoted = c.promote('c', 1, None)
    assert promoted['prepared']['command'] is True
    assert promoted['delivery'] == 'queue' and promoted['target_turn_id'] is None
    assert promoted['held'] is None
    assert [item['input_id'] for item in c.pending()] == ['c', 'a', 'b']
    assert all(c.inputs[identity]['held'] == 'restart' for identity in ['a', 'b'])
    assert all(c.inputs[identity]['delivery'] == 'queue' and
               c.inputs[identity]['target_turn_id'] is None for identity in ['a', 'b'])
    restored = controller(tmp_path)
    assert order_refs(restored) == order_refs(c)
    assert restored.pending()[0]['submitted_at'] == promoted['submitted_at']
    restored.resume()
    turns = []
    for identity in ['c', 'a', 'b']:
        item = restored.start_next()
        assert item['input_id'] == identity
        assert restored.active_turn not in turns
        turns.append(restored.active_turn)
        if item['prepared'].get('command'):
            restored.deliver_command(identity)
        else:
            deliver(restored, item)
        assert restored.take_steering() == []
        assert restored.finish()
    assert restored.start_next() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['stale_target', 'null_target', 'ended_target',
                                 'stopping', 'command', 'stale_revision', 'claimed'])
async def test_promote_rejects_stale_or_unsafe_input_without_mutation(tmp_path, case):
    c = controller(tmp_path)
    await accept(c, 'task')
    deliver(c, c.start_next())
    await accept(c, 'queued')
    target = c.active_turn
    revision = 1
    if case == 'stale_target':
        target = 'old'
    elif case == 'null_target':
        target = None
    elif case == 'ended_target':
        c.finish()
    elif case == 'stopping':
        c.hold()
    elif case == 'command':
        c.inputs['queued']['prepared']['command'] = True
    elif case == 'stale_revision':
        revision = 0
    else:
        c.finish()
        c.start_next()
        target = c.active_turn
    before = c.pending()
    records = len(c.log.records())
    c.on_change = lambda: pytest.fail('Rejected promotion notified')
    with pytest.raises(InputConflict):
        c.promote('queued', revision, target)
    assert c.pending() == before
    assert len(c.log.records()) == records


@pytest.mark.asyncio
async def test_promote_validates_files_without_holding_other_inputs(tmp_path):
    from ms_agent.project import Workspace
    c = controller(tmp_path)
    c.workspace = Workspace(tmp_path / 'workspace')
    c.workspace.write_file('note.txt', 'fixture')
    await accept(c, 'other')
    await c.accept('file', {'message': {'content': 'read', 'files': [{'path': 'note.txt'}]}}, prepare)
    c.workspace.delete('note.txt')
    before = c.pending()
    records = len(c.log.records())
    with pytest.raises(ValueError, match='no longer available'):
        c.promote('file', 1, None)
    assert c.pending() == before and not c.stopping
    assert len(c.log.records()) == records


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['reorder', 'promote'])
async def test_order_mutations_publish_only_after_journal_commit(tmp_path, monkeypatch, operation):
    c = controller(tmp_path)
    await accept(c, 'a')
    await accept(c, 'b')
    before = c.pending()
    def fail(event):
        raise OSError('journal unavailable')
    monkeypatch.setattr(c.log, 'record_input_event', fail)
    c.on_change = lambda: pytest.fail('Uncommitted mutation notified')
    with pytest.raises(OSError):
        if operation == 'reorder':
            c.reorder(order_refs(c, ['b', 'a']))
        else:
            c.promote('b', 1, None)
    assert c.pending() == before


@pytest.mark.asyncio
async def test_withdraw_edit_and_reaccept_uses_new_identity_at_tail(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'original')
    await accept(c, 'waiting')
    draft = c.inputs['original']['request'].copy()
    c.withdraw('original', 1)
    draft['message'] = {'role': 'user', 'content': 'edited draft'}
    accepted = await c.accept('new', draft, prepare, 'queue')
    assert accepted['input_id'] != 'original' and accepted['revision'] == 1
    assert [item['input_id'] for item in c.pending()] == ['waiting', 'new']
    assert c.inputs['original']['state'] == 'cancelled'
    assert order_refs(controller(tmp_path)) == order_refs(c)


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['queue', 'idle-promote'])
async def test_ready_queue_uses_independent_turns_and_preserves_order_after_restart(tmp_path, entry):
    c = controller(tmp_path)
    identities = [f'input-{i}' for i in range(c.MAX_PENDING)]
    for identity in identities:
        await accept(c, identity)
    if entry == 'idle-promote':
        c.promote(identities[-1], 1, None)
        identities = [identities[-1], *identities[:-1]]
    turns = []
    for index, identity in enumerate(identities):
        item = c.start_next()
        assert item['input_id'] == identity
        assert item['delivery'] == 'queue' and item['target_turn_id'] is None
        assert c.active_turn not in turns
        turns.append(c.active_turn)
        deliver(c, item)
        assert [pending['input_id'] for pending in c.pending()] == identities[index + 1:]
        assert all(not pending.get('claimed') for pending in c.pending())
        assert c.take_steering() == []
        c.append_message({'role': 'assistant', 'content': f'answer to {identity}'})
        assert c.finish()
        if index == 0:
            c = controller(tmp_path)
            assert c.inputs[identity]['state'] == 'delivered'
            assert [pending['input_id'] for pending in c.pending()] == identities[1:]
            assert c.start_next() is None
            c.resume()
    assert c.start_next() is None
    rows = [row for row in c.log.get_all_messages() if row['role'] == 'user']
    assert [row['input_id'] for row in rows] == identities
    assert [row['turn_id'] for row in rows] == turns
    assert all(row['delivery'] == 'queue' for row in rows)
    restored = controller(tmp_path)
    assert restored.pending() == [] and restored.start_next() is None
    assert [row['input_id'] for row in restored.log.get_all_messages()
            if row['role'] == 'user'] == identities


@pytest.mark.asyncio
async def test_queue_arrivals_after_start_keep_each_input_in_its_own_turn(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'first')
    await accept(c, 'second')
    deliver(c, c.start_next())
    turns = [c.active_turn]
    await accept(c, 'later')
    assert c.take_steering() == []
    assert [item['input_id'] for item in c.pending()] == ['second', 'later']
    assert c.finish()
    for identity in ['second', 'later']:
        item = c.start_next()
        assert item['input_id'] == identity
        assert c.active_turn not in turns
        turns.append(c.active_turn)
        deliver(c, item)
        assert c.take_steering() == []
        assert c.finish()
    assert c.start_next() is None
    rows = c.log.get_all_messages()
    assert [row['input_id'] for row in rows] == ['first', 'second', 'later']
    assert [row['turn_id'] for row in rows] == turns


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['command', 'first-command', 'model_id', 'reasoning_effort'])
async def test_queue_inputs_keep_independent_turns_and_frozen_model_settings(tmp_path, boundary):
    c = controller(tmp_path)
    expected = {}
    for identity in ['first', 'boundary', 'last']:
        prepared = {'prompt': identity, 'model_id': 'model', 'reasoning_effort': 'high'}
        if boundary == 'first-command' and identity == 'first':
            prepared['command'] = True
        elif identity == 'boundary':
            if boundary == 'command':
                prepared['command'] = True
            elif boundary in ('model_id', 'reasoning_effort'):
                prepared[boundary] = 'different'
        expected[identity] = prepared.copy()
        await c.accept(identity, {'message': {'content': identity}},
                       lambda request, prepared=prepared: asyncio.sleep(0, result=prepared))
    turns = []
    for identity in ['first', 'boundary', 'last']:
        item = c.start_next()
        assert item['input_id'] == identity
        assert item['prepared'] == expected[identity]
        assert c.active_turn not in turns
        turns.append(c.active_turn)
        if item['prepared'].get('command'):
            c.deliver_command(identity)
        else:
            deliver(c, item)
        assert c.inputs[identity]['state'] == 'delivered'
        assert c.inputs[identity]['turn_id'] == c.active_turn
        assert c.take_steering() == []
        assert c.finish()
    assert c.start_next() is None
    assert c.pending() == []


@pytest.mark.asyncio
async def test_queue_stop_and_restart_resume_each_input_without_replaying_delivery(tmp_path):
    c = controller(tmp_path)
    for identity in ['first', 'second', 'third']:
        await accept(c, identity)
    deliver(c, c.start_next())
    turns = [c.active_turn]
    assert c.take_steering() == []
    c.hold()
    c.stopped()
    assert c.take_steering() == [] and c.start_next() is None
    restored = controller(tmp_path)
    assert restored.inputs['first']['state'] == 'delivered'
    assert [item['input_id'] for item in restored.pending()] == ['second', 'third']
    assert all(item['held'] == 'stopped' for item in restored.pending())
    assert restored.start_next() is None
    restored.resume()
    for identity in ['second', 'third']:
        item = restored.start_next()
        assert item['input_id'] == identity
        assert restored.active_turn not in turns
        turns.append(restored.active_turn)
        deliver(restored, item)
        assert restored.take_steering() == []
        assert restored.finish()
    assert restored.start_next() is None
    recovered = controller(tmp_path)
    assert recovered.pending() == [] and recovered.start_next() is None
    rows = [row for row in recovered.log.get_all_messages() if row['role'] == 'user']
    assert [row['input_id'] for row in rows] == ['first', 'second', 'third']
    assert [row['turn_id'] for row in rows] == turns


@pytest.mark.asyncio
async def test_missing_queue_attachment_is_held_only_when_its_turn_starts(tmp_path):
    from ms_agent.project import Workspace
    c = controller(tmp_path)
    c.workspace = Workspace(tmp_path / 'workspace')
    c.workspace.write_file('note.txt', 'fixture')
    await accept(c, 'first')
    await c.accept('second', {'message': {'content': 'read', 'files': [{'path': 'note.txt'}]}}, prepare)
    c.workspace.delete('note.txt')
    first = c.start_next()
    assert first['input_id'] == 'first'
    deliver(c, first)
    assert c.take_steering() == []
    assert c.inputs['second']['held'] is None and not c.stopping
    assert c.finish()
    with pytest.raises(ValueError, match='no longer available'):
        c.start_next()
    assert c.active_turn is None and c.stopping
    assert c.inputs['first']['state'] == 'delivered'
    assert c.inputs['first']['held'] is None and 'error' not in c.inputs['first']
    assert [row['input_id'] for row in c.log.get_all_messages()] == ['first']
    assert [item['input_id'] for item in c.pending()] == ['second']
    assert c.inputs['second']['held'] == 'unavailable'
    assert 'note.txt' in c.inputs['second']['error']
    restored = controller(tmp_path)
    assert restored.inputs['first']['state'] == 'delivered'
    assert [item['input_id'] for item in restored.pending()] == ['second']
    assert restored.pending()[0]['held'] == 'unavailable'
    assert 'note.txt' in restored.pending()[0]['error']
    assert restored.start_next() is None


@pytest.mark.asyncio
async def test_edit_and_withdraw_queued_items_preserve_identity_in_the_next_turn(tmp_path):
    c = controller(tmp_path)
    for identity in ['first', 'edited', 'withdrawn']:
        await accept(c, identity)
    deliver(c, c.start_next())
    first_turn = c.active_turn
    await c.edit('edited', 1, {'message': {'content': 'updated'}}, prepare)
    c.withdraw('withdrawn', 1)
    assert c.take_steering() == []
    assert [item['input_id'] for item in c.pending()] == ['edited']
    assert c.finish()
    item = c.start_next()
    assert item['input_id'] == 'edited' and item['revision'] == 2
    assert item['delivery'] == 'queue' and item['target_turn_id'] is None
    assert item['prepared']['prompt'] == 'updated'
    assert c.active_turn != first_turn
    edited_turn = c.active_turn
    deliver(c, item)
    assert c.take_steering() == []
    assert c.finish() and c.start_next() is None
    assert c.inputs['withdrawn']['state'] == 'cancelled'
    rows = c.log.get_all_messages()
    assert [(row['input_id'], row['content']) for row in rows] == [
        ('first', 'first'), ('edited', 'updated')]
    assert [row['turn_id'] for row in rows] == [first_turn, edited_turn]


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [None, '', 'RuntimeError: preparation failed'])
async def test_failed_preparation_cannot_be_promoted_into_healthy_turn(tmp_path, error):
    c = controller(tmp_path)
    await accept(c, 'task')
    deliver(c, c.start_next())
    turn = c.active_turn
    await accept(c, 'healthy', 'steer', turn)
    request = {'message': {'content': 'queued'}}

    async def failed(request):
        return {**await prepare(request), 'initialization_error': error}

    await c.accept('queued', request, failed)
    before, records = c.pending(), c.log.records()
    notifications = []
    c.on_change = lambda: notifications.append(c.pending())
    with pytest.raises(ValueError) as rejected:
        c.promote('queued', 1, turn)
    assert str(rejected.value) == str(error)
    assert c.pending() == before and c.log.records() == records
    assert not notifications and c.active_turn == turn and not c.stopping
    batch = c.take_steering()
    assert [item['input_id'] for item in batch] == ['healthy']
    deliver(c, batch[0])
    # The failed queued item remains editable; a successful retry can steer.
    edited = await c.edit('queued', 1, request, prepare)
    promoted = c.promote('queued', edited['revision'], turn)
    assert 'initialization_error' not in promoted['prepared']
    deliver(c, c.take_steering()[0])
    assert c.finish() and c.pending() == []
    assert controller(tmp_path).inputs['queued']['state'] == 'delivered'


@pytest.mark.asyncio
@pytest.mark.parametrize('delivery', ['steer', 'queue', 'idle-steer'])
async def test_edit_failed_preparation_preserves_healthy_steering_and_queue_retry(tmp_path, delivery):
    c = controller(tmp_path)
    if delivery != 'idle-steer':
        await accept(c, 'task')
        deliver(c, c.start_next())
    turn = c.active_turn
    request = {'message': {'content': 'original'}}

    async def original(request):
        return {**await prepare(request), 'model_id': 'selected', 'reasoning_effort': 'high'}

    await c.accept('edited', request, original,
                   'steer' if delivery != 'queue' else 'queue', turn)
    before, records = c.pending(), c.log.records()
    notifications = []
    c.on_change = lambda: notifications.append(c.pending())
    changed = {'message': {'content': 'replacement'}}

    async def failed(request):
        return {**await prepare(request), 'initialization_error': 'preparation failed',
                'model_id': 'different', 'reasoning_effort': 'low'}

    if delivery == 'steer':
        with pytest.raises(ValueError, match='preparation failed'):
            await c.edit('edited', 1, changed, failed)
        assert c.pending() == before and c.log.records() == records and not notifications
        assert c.active_turn == turn and not c.stopping
        item = c.take_steering()[0]
        assert item['prepared'] == before[0]['prepared']
        deliver(c, item)
        assert c.finish()
    else:
        failed_edit = await c.edit('edited', 1, changed, failed)
        assert failed_edit['revision'] == 2 and failed_edit['delivery'] == 'queue'
        assert failed_edit['prepared']['initialization_error'] == 'preparation failed'
        assert failed_edit['prepared']['model_id'] == 'selected'
        assert failed_edit['prepared']['reasoning_effort'] == 'high'
        retry = await c.edit('edited', 2, changed, prepare)
        assert retry['revision'] == 3 and 'initialization_error' not in retry['prepared']
        assert retry['prepared']['model_id'] == 'selected'
        if turn:
            assert c.take_steering() == [] and c.finish()
        deliver(c, c.start_next())
        assert c.finish()
    assert controller(tmp_path).inputs['edited']['state'] == 'delivered'


@pytest.mark.asyncio
async def test_edit_rechecks_steering_mode_after_async_preparation(tmp_path):
    c = controller(tmp_path)
    await accept(c, 'task')
    deliver(c, c.start_next())
    turn = c.active_turn
    await accept(c, 'queued')
    entered, release = asyncio.Event(), asyncio.Event()

    async def failed(request):
        entered.set()
        await release.wait()
        return {'prompt': 'replacement', 'initialization_error': 'preparation failed'}

    editing = asyncio.create_task(c.edit('queued', 1, {'message': {'content': 'replacement'}}, failed))
    try:
        await entered.wait()
        c.promote('queued', 1, turn)
        before, records = c.pending(), c.log.records()
        release.set()
        # Promotion changes the revision while prepare is suspended; the edit
        # must not overwrite that committed steering input.
        with pytest.raises(InputConflict):
            await editing
        assert c.pending() == before and c.log.records() == records
        assert c.active_turn == turn and not c.stopping
    finally:
        release.set()
        await asyncio.gather(editing, return_exceptions=True)
