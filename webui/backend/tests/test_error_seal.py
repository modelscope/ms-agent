"""_seal_errored_turn: a failed turn must survive a reload — exactly once.

The DRIVER_ERROR branch calls this before the done frame. Its contract:

- a PRE-AGENT failure (credential resolution, agent construction) persisted
  nothing — the user's prompt must be written, else refresh blanks the view;
- once an agent exists, the SDK owns turn persistence (it consumed the prompt
  and its exception handler seals the round) — the seal here must never
  re-append the prompt, or every in-round failure doubles the whole turn;
- the sealing row is flagged ``errored``, never ``interrupted`` (UIs render
  the latter as a user-initiated Stop badge);
- the error record is written at most once per turn.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.backends.ms_agent.chat as chat
from app.backends.ms_agent.chat import _INTERRUPTED_PLACEHOLDER, _seal_errored_turn


class _StubLog:
    """Just enough SessionLog: append/get_all_messages/get_errors/record_error."""

    def __init__(self, rows=None, errors=None):
        self.rows = list(rows or [])
        self.errors = list(errors or [])

    def _next_seq(self):
        seqs = [r.get("seq", -1) for r in self.rows + self.errors]
        return (max(seqs) + 1) if seqs else 0

    def get_all_messages(self):
        return list(self.rows)

    def append(self, record):
        record = dict(record)
        record.setdefault("seq", self._next_seq())
        self.rows.append(record)
        return record["seq"]

    def get_errors(self):
        return list(self.errors)

    def record_error(self, event):
        event = dict(event)
        event.setdefault("seq", self._next_seq())
        self.errors.append(event)


def _rt_with_agent(log):
    return SimpleNamespace(agent=SimpleNamespace(session_log=log))


def _rt_without_agent(monkeypatch, log):
    """Construction failed before the runtime exposed an agent; the seal must
    reach the log the way replay does (find_session -> get_session_log)."""
    sm = SimpleNamespace(get_session_log=lambda _session: log)
    monkeypatch.setattr(chat, "find_session",
                        lambda _sid: (object(), object(), sm))
    return SimpleNamespace(agent=None)


def test_pre_agent_failure_writes_prompt_seal_and_error(monkeypatch):
    log = _StubLog()  # only the metadata header existed on disk
    rt = _rt_without_agent(monkeypatch, log)

    _seal_errored_turn(rt, "sid", "你好", message="ValueError: no key")

    assert [r["role"] for r in log.rows] == ["user", "assistant"]
    assert log.rows[0]["content"] == "你好"
    seal = log.rows[1]
    assert seal["errored"] is True
    assert seal["content_placeholder"] is True
    assert seal["content"] == _INTERRUPTED_PLACEHOLDER
    assert "interrupted" not in seal  # errored must not render as a Stop badge
    assert [e["message"] for e in log.errors] == ["ValueError: no key"]
    assert log.errors[0]["recoverable"] is False


def test_in_round_failure_already_sealed_by_sdk_adds_nothing():
    """The regression that doubled every failed turn: the SDK's own seal closes
    the tail, and a closed tail must NOT be read as "turn never persisted"."""
    log = _StubLog(
        rows=[
            {"role": "user", "content": "测试", "seq": 1},
            {"role": "assistant", "content": _INTERRUPTED_PLACEHOLDER,
             "content_placeholder": True, "errored": True, "seq": 2},
        ],
        errors=[{"message": "AuthenticationError: 401", "round": 0, "seq": 3}],
    )

    _seal_errored_turn(
        _rt_with_agent(log), "sid", "测试",
        message="AuthenticationError: 401")

    assert [r["role"] for r in log.rows] == ["user", "assistant"]  # unchanged
    assert len(log.errors) == 1  # SDK's record stands; no duplicate


def test_in_round_failure_with_open_tail_seals_without_duplicating_prompt():
    # The SDK persisted this turn's user row and a dangling tool tail, but its
    # own seal could not run (e.g. the failure predated pre_step_len capture).
    log = _StubLog(rows=[
        {"role": "user", "content": "搜新闻", "seq": 0},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}],
         "seq": 1},
        {"role": "tool", "content": "results", "tool_call_id": "c1", "seq": 2},
    ])

    _seal_errored_turn(
        _rt_with_agent(log), "sid", "搜新闻", message="APIError: <400> x")

    users = [r for r in log.rows if r["role"] == "user"]
    assert len(users) == 1  # the SDK's copy is the only copy
    assert log.rows[-1]["errored"] is True  # tail is sealed
    assert len(log.errors) == 1  # reason recorded (SDK never got to it)


def test_error_already_recorded_for_this_turn_is_not_duplicated():
    log = _StubLog(
        rows=[{"role": "user", "content": "hi", "seq": 0}],
        errors=[{"message": "APIError: boom", "seq": 1}],
    )

    _seal_errored_turn(
        _rt_with_agent(log), "sid", "hi", message="APIError: boom")

    assert len(log.errors) == 1
    assert log.rows[-1]["errored"] is True  # the seal itself still happens


def test_consecutive_pre_agent_failures_each_get_their_own_record(monkeypatch):
    log = _StubLog()
    rt = _rt_without_agent(monkeypatch, log)
    _seal_errored_turn(rt, "sid", "第一次", message="E: 1")
    _seal_errored_turn(rt, "sid", "第二次", message="E: 2")
    _seal_errored_turn(rt, "sid", "第三次", message="E: 3")

    assert [r["role"] for r in log.rows] == [
        "user", "assistant", "user", "assistant", "user", "assistant"
    ]
    assert [e["message"] for e in log.errors] == ["E: 1", "E: 2", "E: 3"]


@pytest.mark.asyncio
@pytest.mark.parametrize('command', [False, True])
async def test_controller_seal_preserves_sdk_error_and_deduplicates_same_input(tmp_path, command):
    from ms_agent.session.input_controller import SessionInputController
    from ms_agent.session.session_log import SessionLog

    log = SessionLog(tmp_path, session_key='error-identity')
    c = SessionInputController(log)
    reason = 'RuntimeError: fixture failed'
    for identity in ['old', 'current']:
        prepared = {'prompt': '/help' if command else 'hello', 'command': command}
        await c.accept(identity, {'message': {'role': 'user', 'content': prepared['prompt']}},
                       AsyncMock(return_value=prepared))
        c.start_next()
        if command:
            if identity == 'current':
                c.deliver_command(identity)
        else:
            c.append_message({'role': 'user', 'content': 'hello'})
        if identity == 'current':
            log.record_error({'message': reason, 'round': 2, 'recoverable': False})
        _seal_errored_turn(None, 'sid', prepared['prompt'], message=reason, controller=c)
        _seal_errored_turn(None, 'sid', prepared['prompt'], message=reason, controller=c)
        assert len(log.get_errors()) == (1 if identity == 'old' else 2)
        c.stopped()
    errors = log.get_errors()
    assert errors[0]['input_id'] == 'old'
    assert errors[1]['round'] == 2 and 'input_id' not in errors[1]
    restored_log = SessionLog(tmp_path, session_key='error-identity')
    restored = SessionInputController(restored_log)
    records = list(restored_log.records())
    for identity in ['old', 'current']:
        item = await restored.accept(identity, c.inputs[identity]['request'], AsyncMock())
        assert item['state'] == 'delivered'
    assert restored_log.records() == records
    assert all(m['content'] != '/help' for m in restored_log.get_all_messages())


@pytest.mark.asyncio
async def test_same_input_error_identity_survives_a_new_task_start_and_reload(tmp_path):
    from ms_agent.session.input_controller import SessionInputController
    from ms_agent.session.session_log import SessionLog

    log = SessionLog(tmp_path, session_key='error-retry')
    c = SessionInputController(log)
    await c.accept('same', {'message': {'role': 'user', 'content': '/help'}},
                   AsyncMock(return_value={'prompt': '/help', 'command': True}))
    c.start_next()
    c.deliver_command('same')
    _seal_errored_turn(None, 'sid', '/help', message='RuntimeError: failure', controller=c)
    c.stopped()
    restored = SessionInputController(SessionLog(tmp_path, session_key='error-retry'))
    restored.active_input = 'same'
    restored.active_turn = 'retry-turn'
    restored._task_event('started', 'retry-turn')
    _seal_errored_turn(None, 'sid', '/help', message='RuntimeError: failure', controller=restored)
    assert len(restored.log.get_errors()) == 1
    assert restored.log.get_all_messages() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('tail', ['assistant', 'user', 'tool'])
@pytest.mark.parametrize('sdk_error', [False, True])
async def test_completed_turn_seal_keeps_identity_and_same_errors_are_per_turn(
        tmp_path, tail, sdk_error):
    from ms_agent.session.input_controller import SessionInputController
    from ms_agent.session.session_log import SessionLog

    log = SessionLog(tmp_path, session_key='completed-error')
    c = SessionInputController(log)
    reason = 'RuntimeError: memory ingestion failed'
    for input_id in ['first', 'second']:
        await c.accept(input_id, {'message': {'role': 'user', 'content': 'hello'}},
                       AsyncMock(return_value={'prompt': 'hello'}))
        c.start_next()
        identity = {'input_id': c.active_input, 'turn_id': c.active_turn,
                    'segment_id': c.segment_id}
        c.append_message({'role': 'user', 'content': 'hello'})
        if tail != 'user':
            c.append_message({'role': tail, 'content': 'reply'})
        assert c.finish()
        assert c.active_input is c.active_turn is c.segment_id is None
        if sdk_error:
            log.record_error({'message': reason, 'round': 1, 'recoverable': False})
        records = log.records()
        _seal_errored_turn(None, 'sid', 'hello', message=reason, controller=c)
        assert log.records() == records  # no snapshot: never guess from the last ordinary user
        for _ in range(2):
            _seal_errored_turn(None, 'sid', 'hello', message=reason,
                               controller=c, turn_identity=identity)
        assert len(log.get_errors()) == (1 if input_id == 'first' else 2)
        rows = [m for m in log.get_all_messages() if m['turn_id'] == identity['turn_id']]
        assert rows[-1]['role'] == 'assistant'
        assert rows[-1]['segment_id'] == identity['segment_id']
        if tail != 'assistant':
            assert rows[-1]['errored'] is True
            assert rows[-1]['input_id'] == input_id
            assert rows[-1]['message_id'] == identity['segment_id']
        else:
            assert 'errored' not in rows[-1]  # do not rewrite the SDK's answer
        if not sdk_error:
            error = log.get_errors()[-1]
            assert error['input_id'] == input_id
            assert error['turn_id'] == identity['turn_id']
    assert all(m.get('turn_id') is not None for m in log.get_all_messages())
    assert all(e.get('turn_id', 'sdk') is not None and e.get('input_id', 'sdk') is not None
               for e in log.get_errors())


@pytest.mark.asyncio
async def test_completed_seal_does_not_use_another_tasks_untagged_error(tmp_path):
    from ms_agent.session.input_controller import SessionInputController
    from ms_agent.session.session_log import SessionLog

    log = SessionLog(tmp_path, session_key='later-error')
    c = SessionInputController(log)
    identities = []
    for input_id in ['first', 'second']:
        await c.accept(input_id, {'message': {'role': 'user', 'content': 'hello'}},
                       AsyncMock(return_value={'prompt': 'hello'}))
        c.start_next()
        identities.append({'input_id': c.active_input, 'turn_id': c.active_turn,
                           'segment_id': c.segment_id})
        c.append_message({'role': 'user', 'content': 'hello'})
        c.append_message({'role': 'assistant', 'content': 'reply'})
        c.finish()
    reason = 'RuntimeError: memory ingestion failed'
    log.record_error({'message': reason, 'round': 2})
    for identity in identities:
        _seal_errored_turn(None, 'sid', 'hello', message=reason,
                           controller=c, turn_identity=identity)
    assert len(log.get_errors()) == 2
    assert log.get_errors()[-1]['input_id'] == 'first'


@pytest.mark.asyncio
@pytest.mark.parametrize('sdk_error', [False, True])
async def test_run_turn_driver_error_after_finish_records_each_execution_once(
        tmp_path, monkeypatch, sdk_error):
    import asyncio
    import json
    import time
    from app.backends.ms_agent import runtime
    from app.schemas.chat import ChatMessage, ChatRequest
    from ms_agent.session.input_controller import SessionInputController
    from ms_agent.session.session_log import SessionLog

    log = SessionLog(tmp_path, session_key='driver-error')
    c = SessionInputController(log)
    project = SimpleNamespace(id='pid', path=str(tmp_path), memory_enabled=False)
    session = SimpleNamespace(id='sid', name='Existing conversation')
    runtimes = []
    reason = 'RuntimeError: memory ingestion failed'

    def build(*args, event_sink, input_source, **kwargs):
        async def run(*args, **kwargs):
            async def events():
                prompt = await input_source.read_prompt()
                c.append_message({'role': 'user', 'content': prompt})
                c.append_message({'role': 'assistant', 'content': 'completed answer'})
                c.finish()
                if sdk_error:
                    log.record_error({'message': reason, 'round': 1, 'recoverable': False})
                    event_sink.push({'type': 'error', 'message': reason})
                raise RuntimeError('memory ingestion failed')
                yield None
            return events()
        return SimpleNamespace(run=run, session_log=log, cleanup_tools=AsyncMock())

    async def start(project, session, user_msg, prompt, attachments, prepared):
        rt = runtime.SessionRuntime(project, session, {},
                                    model_snapshot=SimpleNamespace(key=('offline', 'model')))
        runtimes.append(rt)
        await rt.turn_lock.acquire()
        rt.turn_started_at = time.monotonic()
        await rt.enqueue(prompt)
        return rt, True, '', prompt

    monkeypatch.setattr(runtime, 'build_agent', build)
    monkeypatch.setattr(runtime, '_settings_fingerprint', lambda *args: 'settings')
    monkeypatch.setattr(runtime, '_mcp_fingerprint', lambda *args: 'mcp')
    monkeypatch.setattr(chat, '_resolve_or_create', lambda req: (project, session))
    monkeypatch.setattr(chat, 'autoname_session', lambda *args: None)
    monkeypatch.setattr(chat, '_start_turn', start)
    try:
        for input_id in ['first', 'second']:
            req = ChatRequest(session_id='sid', message=ChatMessage(role='user', content='hello'))
            await c.accept(input_id, req.model_dump(mode='json'),
                           AsyncMock(return_value={'prompt': 'hello'}))
            c.start_next()
            identity = {'input_id': c.active_input, 'turn_id': c.active_turn,
                        'segment_id': c.segment_id}
            prepared = {'_input_controller': c, 'started_at': time.monotonic()}
            async def consume():
                return [json.loads(frame['data']) async for frame in chat.run_turn(req, prepared)]
            frames = await asyncio.wait_for(consume(), 2)
            assert frames[-1]['type'] == 'done'
            assert [f['meta']['message'] for f in frames if f['type'] == 'error'] == [reason]
            assert c.active_input is c.active_turn is None
            _seal_errored_turn(runtimes[-1], 'sid', 'hello', message=reason,
                               controller=c, turn_identity=identity)
            assert len(log.get_errors()) == (1 if input_id == 'first' else 2)
            assert not runtimes[-1].turn_lock.locked()
            if not sdk_error:
                assert log.get_errors()[-1]['input_id'] == input_id
                assert log.get_errors()[-1]['turn_id'] == identity['turn_id']
        assert [m['role'] for m in log.get_all_messages()] == [
            'user', 'assistant', 'user', 'assistant']
        assert all(m.get('turn_id') is not None for m in log.get_all_messages())
        assert all(e.get('input_id', 'sdk') is not None and e.get('turn_id', 'sdk') is not None
                   for e in log.get_errors())
    finally:
        for rt in runtimes:
            await rt.aclose()
