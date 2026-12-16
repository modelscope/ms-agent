"""Session transport: one execution owner, independent reconnectable viewers.

Scheduling and durable state live in the SDK controller. This adapter reuses
the existing runtime, stream mapper, history reconstruction and title handling.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from copy import deepcopy
from dataclasses import asdict
from uuid import uuid4

from app.backends.errors import BadRequest, Conflict, NotFound
from app.backends.ms_agent.common import find_session, home, sm_for
from app.schemas.chat import ChatRequest
from ms_agent.config.interaction_settings import InteractionSettings
from ms_agent.session.input_controller import InputConflict, SessionInputController

logger = logging.getLogger(__name__)
conversations: dict[str, Conversation] = {}
_admissions: set[asyncio.Task] = set()
_closing = False


class Conversation:
    def __init__(self, project, session):
        self.project, self.session = project, session
        self.epoch = uuid4().hex
        self.sequence = 0
        self.events = deque(maxlen=2048)
        self.pulse = asyncio.Event()
        self.worker = None
        self.admissions = set()
        self.edits = set()
        self.retirement = None
        self.viewers = 0
        self.last_active = time.monotonic()
        self.turn_id = None
        self.started_at = None
        self.active_frames = []
        self.history = self._history()
        log = sm_for(project).get_session_log(session)
        from ms_agent.project import Workspace
        self.controller = SessionInputController(log, workspace=Workspace(project.path))
        self.controller.on_change = self._changed

    def _history(self):
        from app.backends.ms_agent.sessions import list_messages
        return [m.model_dump(mode='json') for m in list_messages(self.session.id)]

    def state(self):
        from app.backends.ms_agent.context import is_busy

        items = self.controller.pending()
        dispatching = self.controller.active_input
        if not self.controller.active_turn and not self.controller.stopping and not is_busy(self.session.id):
            dispatching = next((item['input_id'] for item in items if not item.get('held')), None)
        # Prepared prompts/hook context are SDK-only; never send them to the UI.
        pending = [{**{k: deepcopy(v) for k, v in item.items()
                       if k not in ('prepared', 'claimed')},
                    'dispatching': item['input_id'] == dispatching and not item.get('held')
                                   and not self.controller.stopping}
                   for item in items]
        return dict(pending=pending, turn_id=self.turn_id or self.controller.active_turn,
                    running=bool(self.turn_id), stopping=self.controller.stopping)

    def publish(self, event):
        self.sequence += 1
        envelope = {**event, 'cursor': f'{self.epoch}:{self.sequence}'}
        self.events.append(envelope)
        self.pulse.set()

    def _changed(self):
        self.publish({'type': 'state', **self.state()})

    def snapshot(self):
        if not self.turn_id:
            self.history = self._history()
        frames = deepcopy(self.active_frames)
        if self.started_at is not None and self.turn_id:
            frames.append({'type': 'turn', 'content': '', 'meta': {
                'elapsed_ms': int((time.monotonic() - self.started_at) * 1000)}})
        return dict(type='snapshot', cursor=f'{self.epoch}:{self.sequence}',
                    session_id=self.session.id, project_id=self.project.id,
                    history=self.history, frames=frames,
                    **self.state())

    async def prepare(self, request):
        from app.backends.ms_agent import chat
        from app.backends.ms_agent.runtime import registry
        from fastapi import HTTPException
        from ms_agent.hooks.context import apply_hook_result_to_messages
        from ms_agent.llm.utils import Message
        req = ChatRequest.model_validate(request)
        if req.message is None or req.message.role != 'user':
            raise BadRequest('A user message is required')
        prompt, attachments = chat._compose_turn(req.message)
        typed, skills = chat._content_parts(req.message)
        if not prompt and not skills:
            raise BadRequest('The message is empty')
        marker = {'original_text': prompt, 'skill_ids': skills}
        file_references = [f.path for f in req.message.files if f.reference]
        if file_references:
            marker['file_references'] = file_references
        if isinstance(req.message.content, list):
            marker['segments'] = [s.model_dump() for s in req.message.content]
        prepared = dict(prompt=prompt, attachments=attachments, marker=marker)
        if prompt.startswith('/'):
            from ms_agent.command import CommandRouter, register_builtin_commands
            router = CommandRouter()
            register_builtin_commands(router)
            if router.resolve(router.parse_input(prompt)[0]) is not None:
                prepared['command'] = True
        try:
            rt = await registry.get(self.project, self.session)
        except Exception as exc:
            message = exc.detail if isinstance(exc, HTTPException) else f'{type(exc).__name__}: {exc}'
            return {**prepared, 'initialization_error': message}
        rt.agent._input_controller = self.controller
        # On cold build the SDK initializes hooks/tools before reading input.
        if not getattr(rt.agent, 'session_log', None) or rt.run_task.done():
            waiting = asyncio.create_task(rt.input_source.waiting.wait())
            try:
                done, _ = await asyncio.wait(
                    [waiting, rt.run_task], return_when=asyncio.FIRST_COMPLETED)
                if rt.run_task in done:
                    return {**prepared, 'initialization_error': rt.sink.error_message
                            or 'The agent stopped before it could accept input.'}
            finally:
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
        if rt.input_source.waiting.is_set():
            chat._sync_runtime_skills(rt, self.project)
        router = rt.agent._get_command_router()
        command = router.resolve(router.parse_input(prompt)[0]) if prompt.startswith('/') else None
        if command is not None and self.controller.active_turn:
            raise Conflict('Administrative commands are available after the current task finishes')
        if skills or '/' in prompt:
            expanded = chat._expand_skill_request(rt, prompt, skills)
            if expanded:
                kind, prompt, expanded_marker = expanded
                if kind != 'submit':
                    raise BadRequest('This command cannot be submitted as a message')
                marker = expanded_marker or marker
        if file_references:
            marker['file_references'] = file_references
        if isinstance(req.message.content, list):
            marker['segments'] = [s.model_dump() for s in req.message.content]
        message = Message(role='user', content=prompt)
        hooks = getattr(rt.agent, '_hook_runtime', None)
        if hooks is not None and not hooks.is_empty and command is None:
            result = await hooks.run_user_prompt_submit(prompt)
            if result.action in ('deny', 'block'):
                raise BadRequest(result.reason or 'The input hook declined this message')
            apply_hook_result_to_messages([message], result, hook_event='UserPromptSubmit')
        from app.backends.ms_agent import session_models
        from app.backends.ms_agent.mapping import encode_model_id
        current, snapshot = session_models.prepare(self.project, self.session)
        model_id = encode_model_id(*snapshot.key)
        effort = current.reasoning_efforts[snapshot.key[0]][snapshot.key[1]]
        return dict(prompt=prompt, attachments=attachments, marker=marker,
                    command=command is not None,
                    model_id=model_id, reasoning_effort=effort,
                    hook_attachments=[asdict(a) for a in message.hook_attachments or []])

    async def edit(self, input_id, revision, request):
        if self.retirement is not None:
            raise Conflict('The conversation is closing')
        task = asyncio.current_task()
        self.edits.add(task)

        async def prepare(request):
            prepared = await self.prepare(request)
            if self.retirement is not None:
                raise Conflict('The conversation is closing')
            return prepared
        try:
            return await self.controller.edit(input_id, revision, request, prepare)
        finally:
            self.edits.discard(task)

    def kick(self):
        if self.retirement is not None:
            return
        self.last_active = time.monotonic()
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run())

    async def _run(self):
        from app.backends.ms_agent.chat import run_turn, _seal_errored_turn, _LOCK_ACQUIRE_TIMEOUT
        from fastapi import HTTPException
        from app.backends.ms_agent.runtime import RuntimeRetired, registry
        from ms_agent.config.skills_manager import SkillsConfigManager
        from ms_agent.skill.management.io import complete_io
        from ms_agent.skill.management.usage import (
            SkillUseLease, close_skill_lease)

        lease = None
        try:
            while True:
                # Manual compaction/context retry can own the runtime without
                # an inbox task. Do not assign the next task's identity to SDK
                # messages that still belong to that operation.
                rt = registry.peek_exact(self.session.id)
                if rt is not None and rt.turn_lock.locked():
                    try:
                        await asyncio.wait_for(rt.turn_lock.acquire(), _LOCK_ACQUIRE_TIMEOUT)
                    except RuntimeRetired:
                        continue
                    rt.turn_lock.release()
                    continue
                item = self.controller.start_next()
                if item is None:
                    break
                self.started_at = time.monotonic() - item['prepared'].get('preparation_ms', 0) / 1000
                if lease is None:
                    # Keep managed skill mutations blocked across consecutive
                    # queued turns, including the gap between runtime locks.
                    manager = SkillsConfigManager(home())
                    lease = SkillUseLease(manager=manager, project_path=self.project.path)
                    await complete_io(lease.__enter__)
                self.history = self._history()
                self.turn_id = self.controller.active_turn
                self.active_frames = []
                self.publish({'type': 'begin', 'turn_id': self.turn_id,
                              'elapsed_ms': int((time.monotonic() - self.started_at) * 1000)})
                # A queue item keeps its selected model even if settings changed
                # while it waited. The normal SDK resolver revalidates access.
                from app.backends.ms_agent import session_models
                from app.backends.ms_agent.mapping import decode_model_id
                current = sm_for(self.project).get(self.session.id)
                model_id = item['prepared'].get('model_id')
                prepared = item['prepared']
                if model_id:
                    try:
                        key = decode_model_id(model_id)
                        session_models.validate_selection(*key)
                        efforts = deepcopy(current.reasoning_efforts)
                        efforts.setdefault(key[0], {})[key[1]] = prepared['reasoning_effort']
                        self.session = sm_for(self.project).update(
                            current.id, model_provider=key[0], model=key[1], reasoning_efforts=efforts)
                    except Exception as exc:
                        message = exc.detail if isinstance(exc, HTTPException) else f'{type(exc).__name__}: {exc}'
                        prepared = {**prepared, 'initialization_error': message}
                is_command = item['prepared'].get('command')
                if is_command:
                    self.controller.deliver_command(item['input_id'])
                    chunk = {'type': 'input', 'content': '', 'meta': {
                        'input_id': item['input_id'], 'turn_id': self.turn_id,
                        'segment_id': self.controller.segment_id,
                        'message': item['request']['message']}}
                    self._append_frame(chunk)
                    self.publish({'type': 'chunk', 'chunk': chunk, 'turn_id': self.turn_id})
                req = ChatRequest.model_validate({**item['request'],
                                                  'session_id': self.session.id})
                failed = False
                command_output = []
                async for frame in run_turn(req, prepared={**prepared, 'started_at': self.started_at,
                                                         '_input_controller': self.controller}):
                    chunk = json.loads(frame['data'])
                    if chunk['type'] == 'done' and not self.viewers and not self.controller.stopping:
                        from app.backends.ms_agent import sidecar
                        sidecar.merge('sessions', self.session.id, {'unread': True})
                    failed = failed or chunk['type'] == 'error'
                    # InteractiveSession emits command replies as untagged info
                    # notices. Runtime warnings/status and coded notices already
                    # have their own display records; do not duplicate them.
                    meta = chunk.get('meta') or {}
                    if is_command and (chunk['type'] == 'text' or (
                            chunk['type'] == 'notice' and not meta.get('code')
                            and meta.get('level', 'info') == 'info')):
                        command_output.append(chunk.get('content', ''))
                    self._append_frame(chunk)
                    self.publish({'type': 'chunk', 'chunk': chunk,
                                  'turn_id': self.turn_id})
                if self.controller.stopping:
                    return
                if is_command and command_output:
                    self.controller.complete_command(item['input_id'], ''.join(command_output))
                if failed:
                    self.controller.hold('error')
                    self.controller.stopped()
                elif self.controller.active_turn:
                    # EOF/max-round completion paths do not pass after_tool_call.
                    if not self.controller.finish():
                        self.controller.hold('error')
                        self.controller.stopped()
                self.turn_id = None
                self.active_frames = []
                self.history = self._history()
                self.publish(self.snapshot())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.controller.stopping:
                raise
            logger.exception('Conversation task failed')
            message = exc.detail if isinstance(exc, HTTPException) else f'{type(exc).__name__}: {exc}'
            active = self.controller.inputs.get(self.controller.active_input)
            if active is not None:
                _seal_errored_turn(
                    None, self.session.id, active['prepared']['prompt'], message=message,
                    controller=self.controller, attachments=active['prepared'].get('attachments'))
                self.controller.log.record_loop_end({
                    'duration_ms': int((time.monotonic() - self.started_at) * 1000),
                    'changed_files': []})
                if not self.viewers:
                    from app.backends.ms_agent import sidecar
                    sidecar.merge('sessions', self.session.id, {'unread': True})
            self.controller.hold('error')
            self.controller.stopped()
            self.turn_id = None
            self.active_frames = []
            self.publish(self.snapshot())
            if active is None:
                self.publish({'type': 'failure', 'message': message})
        finally:
            if lease is not None:
                from app.backends.ms_agent.skill_management import task_finished
                close_skill_lease(lease)
                task_finished(getattr(lease, "trees", ()))
            self.last_active = time.monotonic()

    def _append_frame(self, chunk):
        # Snapshot buffers grow with content, not token count. Event replay is
        # bounded independently; an old cursor falls back to this snapshot.
        if chunk['type'] == 'turn':
            return  # snapshot() supplies the current elapsed time once
        previous = self.active_frames[-1] if self.active_frames else None
        if (previous and chunk['type'] in ('text', 'thought')
                and previous['type'] == chunk['type']
                and (previous.get('meta') == chunk.get('meta') or (
                    chunk['type'] == 'thought'
                    and previous.get('meta', {}).get('block') == chunk.get('meta', {}).get('block')))):
            previous['content'] += chunk['content']
            previous['meta'] = {**previous.get('meta', {}), **chunk.get('meta', {})}
        else:
            self.active_frames.append(deepcopy(chunk))

    async def subscribe(self, cursor=None):
        self.viewers += 1
        try:
            async for event in self._subscribe(cursor):
                yield event
        finally:
            self.viewers -= 1
            self.last_active = time.monotonic()

    async def _subscribe(self, cursor=None):
        position = None
        if cursor:
            try:
                epoch, seq = cursor.split(':')
                if epoch == self.epoch:
                    position = int(seq)
            except (ValueError, TypeError):
                pass
        while True:
            earliest = self.sequence - len(self.events)
            if position is None or position < earliest or position > self.sequence:
                snapshot = self.snapshot()
                position = self.sequence
                yield {'id': snapshot['cursor'], 'data': json.dumps(snapshot)}
            for event in list(self.events):
                sequence = int(event['cursor'].rsplit(':', 1)[1])
                if sequence > position:
                    position = sequence
                    yield {'id': event['cursor'], 'data': json.dumps(event)}
            self.pulse.clear()
            if position != self.sequence:
                continue
            await self.pulse.wait()


def pending_status(state):
    items = [item for item in state['pending']
             if item.get('held') or (not item['dispatching'] and
                                     item.get('submitted_at') is None)]
    if any(item.get('held') for item in items):
        return 'paused'
    return 'queued' if items else None


def get(session_id):
    found = find_session(session_id)
    if not found:
        raise NotFound('Conversation not found')
    if session_id not in conversations:
        conversations[session_id] = Conversation(found[0], found[1])
    conversation = conversations[session_id]
    if conversation.retirement is not None:
        raise Conflict('The conversation is closing')
    conversation.last_active = time.monotonic()
    return conversation


def _admission_done(task):
    _admissions.discard(task)
    if not task.cancelled():
        task.exception()


async def submit(req: ChatRequest):
    if _closing:
        raise Conflict('Conversations are closing')
    if not req.input_id:
        req = req.model_copy(update={'input_id': uuid4().hex})
    # Own the entire admission-to-kick operation, for existing sessions too.
    # HTTP cancellation only detaches its waiter; retirement cancels and joins
    # these tasks together with the controller's preparation tasks.
    task = asyncio.create_task(_submit(req))
    _admissions.add(task)
    task.add_done_callback(_admission_done)
    return await asyncio.shield(task)


async def _submit(req):
    started_at = time.monotonic()
    from app.backends.ms_agent.chat import _resolve_or_create

    _, session = _resolve_or_create(req)
    conversation = get(session.id)
    task = asyncio.current_task()
    conversation.admissions.add(task)
    try:
        return await _accept(req, conversation, started_at)
    finally:
        conversation.admissions.discard(task)


async def _accept(req, conversation, started_at):
    from app.backends.ms_agent.context import is_busy

    async def prepare(request):
        prepared = await conversation.prepare(request)
        if admission_mode == 'steer' and 'initialization_error' in prepared:
            raise BadRequest(str(prepared['initialization_error']))
        return {**prepared, 'preparation_ms': int((time.monotonic() - started_at) * 1000)}

    project, session = conversation.project, conversation.session
    request = req.model_dump(exclude={
        'input_id', 'expected_turn_id', 'expected_input_id', 'session_id', 'project_id', 'delivery'})
    mode = req.delivery or InteractionSettings(home()).get()
    controller = conversation.controller
    known_input = req.input_id in controller.inputs or req.input_id in controller._preparing
    if not known_input and is_busy(session.id):
        if req.delivery == 'steer':
            raise Conflict('Wait for context compaction to finish before inserting a message.')
        mode = 'queue'
    if mode == 'steer' and controller.active_turn and not known_input:
        if req.model_id or req.reasoning_effort:
            raise Conflict('An in-task input cannot change the model')
    target = req.expected_turn_id
    if mode == 'steer' and req.expected_input_id and not known_input:
        anchor = controller.inputs.get(req.expected_input_id)
        if (not anchor or anchor['state'] == 'cancelled'
                or (not controller.active_turn and anchor['state'] != 'pending')):
            raise Conflict('The target input is no longer available; submit again')
        if controller.active_turn:
            if (controller.active_input != req.expected_input_id
                    and anchor.get('turn_id') != controller.active_turn):
                raise Conflict('The target task has ended; submit again')
            if target and target != controller.active_turn:
                raise Conflict('The target task has ended; submit again')
            target = controller.active_turn
    admission_mode = mode if controller.active_turn else 'queue'
    try:
        receipt = await controller.accept(
            req.input_id, request, prepare, mode, target)
    except InputConflict as exc:
        raise Conflict(str(exc)) from None
    except ValueError as exc:
        raise BadRequest(str(exc)) from None
    conversation.kick()
    state = conversation.state()
    return dict(session_id=session.id, project_id=project.id,
                cursor=f'{conversation.epoch}:{conversation.sequence}',
                input={**{k: v for k, v in receipt.items() if k not in ('prepared', 'claimed')},
                       'dispatching': any(item['input_id'] == req.input_id and item['dispatching']
                                          for item in state['pending'])},
                **state)


async def interrupt(session_id, expected_turn_id=None):
    from app.backends.ms_agent.runtime import registry
    conversation = get(session_id)
    if expected_turn_id and expected_turn_id != conversation.controller.active_turn:
        raise Conflict('The target task has ended')
    conversation.controller.hold('stopped')
    rt = registry.peek_exact(session_id)
    context_task = getattr(rt, 'context_task', None)
    if rt is not None and (context_task is None or context_task.done()):
        rt.explicit_stop_turn = getattr(getattr(rt, 'sink', None), '_events', None)

    async def cleanup():
        # Stop also owns the startup window before the SDK has a live turn.
        # Cancel admission-to-execution first, so it cannot rebuild a runtime
        # after registry.interrupt has closed the previous one.
        if conversation.worker and not conversation.worker.done():
            conversation.worker.cancel()
            await asyncio.gather(conversation.worker, return_exceptions=True)
        stopped = await registry.interrupt(session_id)
        conversation.controller.stopped()
        conversation.turn_id = None
        conversation.active_frames = []
        conversation.publish(conversation.snapshot())
        return stopped

    return await registry._complete_cleanup(cleanup())


async def close_all():
    from app.backends.ms_agent.runtime import registry

    async def cleanup():
        global _closing
        _closing = True
        try:
            admissions = list(_admissions)
            for task in admissions:
                task.cancel()
            error = None
            for session_id in list(conversations):
                try:
                    await discard(session_id)
                except (Exception, asyncio.CancelledError) as exc:
                    error = error or exc
            await asyncio.gather(*admissions, return_exceptions=True)
            if error is not None:
                raise error
        finally:
            _closing = False

    await registry._complete_cleanup(cleanup())


async def _retire(conversation):
    controller = conversation.controller
    tasks = set(conversation.admissions) | conversation.edits
    tasks.update(task for _, task in controller._preparing.values())
    if conversation.worker is not None:
        tasks.add(conversation.worker)
    for task in tasks:
        task.cancel()
    try:
        try:
            controller.hold('restart')
        finally:
            await controller.close()
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)
        if conversations.get(conversation.session.id) is conversation:
            conversations.pop(conversation.session.id)


async def discard(session_id):
    from app.backends.ms_agent.runtime import registry

    conversation = conversations.get(session_id)
    if conversation is None:
        return
    if conversation.retirement is None:
        conversation.retirement = asyncio.create_task(_retire(conversation))
        conversation.retirement.add_done_callback(
            lambda task: None if task.cancelled() else task.exception())

    async def join():
        await conversation.retirement

    await registry._complete_cleanup(join())


def sweep_idle(ttl, limit):
    from app.backends.ms_agent.runtime import registry
    idle = sorted((c for c in conversations.values()
                   if not c.viewers and not c.controller._preparing
                   and not c.admissions and not c.edits and c.retirement is None
                   and registry.peek_exact(c.session.id) is None
                   and (c.worker is None or c.worker.done())),
                  key=lambda c: c.last_active)
    overflow = max(0, len(conversations) - limit)
    for index, conversation in enumerate(idle):
        if index < overflow or time.monotonic() - conversation.last_active > ttl:
            conversations.pop(conversation.session.id, None)
