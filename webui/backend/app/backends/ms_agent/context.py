"""Context operations use the SDK and the existing session/runtime owner."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from uuid import uuid4

from app.backends.errors import Conflict, NotFound
from app.backends.ms_agent.common import find_session
from app.backends.ms_agent.runtime import registry, _context_fingerprint, _settings_fingerprint

if TYPE_CHECKING:
    from ms_agent.session.session_log import SessionLog

logger = logging.getLogger(__name__)


def _check_input_owner(session_id: str) -> SessionLog:
    # A direct POST may arrive before the first event subscription. Create
    # the controller before the runtime so both use one journal writer.
    from app.backends.ms_agent.conversations import get
    controller = get(session_id).controller
    if controller.active_turn:
        raise Conflict('Wait for the current task to finish before changing its context.')
    return controller.log


def is_busy(session_id: str) -> bool:
    rt = registry.peek_exact(session_id)
    task = getattr(rt, 'context_task', None)
    operation = getattr(getattr(rt, 'agent', None), 'context_operation', None)
    return bool(operation and operation['status'] == 'running') or bool(
        task and not task.done()) or bool(getattr(rt, 'context_resuming', False))


def status(session_id: str) -> dict:
    from ms_agent.session.context_status import context_snapshot, manual_compaction_policy, reported_usage
    from app.backends.ms_agent import session_models
    from app.backends.ms_agent.models import generation_defaults

    found = find_session(session_id)
    if not found:
        raise NotFound('Conversation not found.')
    project, session, manager = found
    rt = registry.peek_exact(session_id)
    task = getattr(rt, 'context_task', None)
    operation = getattr(rt, 'context_state', None)
    sdk_operation = getattr(getattr(rt, 'agent', None), 'context_operation', None)
    compacting = bool(sdk_operation and sdk_operation['status'] == 'running')
    if sdk_operation and (compacting or (sdk_operation['trigger'] in ('auto', 'retry')
                                        and not (task and not task.done()))):
        operation = sdk_operation
    path = manager.sessions_dir / session.id / f'{session.session_key}.jsonl'
    if not path.is_file():
        return {'snapshot': None, 'operation': operation, 'can_compact': False}
    log = manager.get_session_log(session)
    metadata = log.get_metadata()
    snapshot = metadata.get('context_snapshot')
    rows = log.get_visible_messages()
    running = registry.is_running(session_id)
    busy = is_busy(session_id)
    try:
        _, model = session_models.prepare(project, session)
        defaults = generation_defaults(*model.key)
        revision = defaults.catalog.revision if defaults.catalog else None
        # Older snapshots used the full runtime fingerprint.
        fingerprint = (_context_fingerprint if isinstance(snapshot, dict)
                       and str(snapshot.get('signature')).startswith('context:')
                       else _settings_fingerprint)
        if rows and snapshot is None and defaults.context_budget:
            # Older sessions have no request snapshot. Preserve the ability to
            # compact them without showing local counts as provider usage.
            snapshot = context_snapshot(
                [dict(row, _usage_invalidated=True) for row in rows],
                defaults.context_budget.model_dump())
            config = getattr(model, 'settings', {}).get('compaction') or {}
            snapshot['auto_compaction'] = config.get('enabled', True)
        elif (not rows or not isinstance(snapshot, dict)
              or snapshot.get('signature') != fingerprint(project, model)
              or snapshot.get('catalog_revision') != revision
              or not isinstance(snapshot.get('buckets'), dict)
              or not {'tools', 'system', 'messages'} <= snapshot['buckets'].keys()):
            snapshot = None
        else:
            snapshot = dict(snapshot)
            previous = snapshot.pop('last_reported', None)
            current = (snapshot.get('tail_seq') == rows[-1]['seq']
                       and snapshot.get('window_start') == log.last_consolidated)
            usage = reported_usage(rows) if current else None
            if (running or busy) and not usage and previous:
                snapshot.update(reported_usage=previous['reported_usage'],
                                estimated_breakdown=previous['estimated_breakdown'])
            elif current:
                snapshot['reported_usage'] = usage
            else:
                snapshot = None
    except Exception:
        logger.debug('Unable to calculate the current context budget', exc_info=True)
        snapshot = None
    if not operation:
        operations = log.get_context_operations()
        operation = operations[-1] if operations else operation
        if operation and operation.get('status') == 'running':
            operation = dict(operation, status='interrupted')
    if running or busy:
        threshold, reason = None, 'busy'
    else:
        threshold, reason = manual_compaction_policy(rows, snapshot)
    return {'snapshot': snapshot, 'operation': operation,
            'can_compact': not reason,
            'manual_threshold': threshold, 'compact_reason': reason,
            'pending': metadata.get('pending_context'),
            'resuming': bool(getattr(rt, 'context_resuming', False)),
            'busy': busy}


async def start(session_id: str) -> dict:
    found = find_session(session_id)
    if not found:
        raise NotFound('Conversation not found.')
    project, session, _ = found
    _check_input_owner(session_id)
    if registry.is_running(session_id):
        raise Conflict('Wait for the current turn to finish before compacting.')
    state = await asyncio.to_thread(status, session_id)
    if not state['can_compact']:
        raise Conflict('Context cannot be compacted yet. Check the context meter for details.')
    rt = await registry.get(project, session)
    log = _check_input_owner(session_id)
    if rt.turn_lock.locked():
        raise Conflict('A conversation or compaction is already running.')
    await rt.turn_lock.acquire()
    rt.context_state = {'status': 'running', 'trigger': 'manual'}
    rt.agent.context_operation = None
    rt.context_task = asyncio.create_task(_run(rt))

    def finish(task):
        # Cancellation before the first step never enters _run. Readiness
        # and tool discovery can also fail before the SDK owns the journal.
        try:
            if task.cancelled() and rt.context_state['status'] == 'running':
                rt.context_state = {'status': 'cancelled', 'trigger': 'manual'}
            status = rt.context_state['status']
            if rt.agent.context_operation is None and status in ('cancelled', 'failed', 'blocked'):
                operation = {'id': uuid4().hex, 'trigger': 'manual', 'status': status}
                log.record_context_operation(operation)
                rt.context_state.update(operation)
        except OSError:
            logger.warning('Could not record manual compaction result')
        finally:
            rt.needs_rebuild = True
            rt.turn_lock.release()

    rt.context_task.add_done_callback(finish)
    return {'status': 'running'}


async def _run(rt) -> None:
    """Wait for the SDK input boundary; no fake prompt and no conversation call."""
    waiting = asyncio.create_task(rt.input_source.waiting.wait())
    from ms_agent.session.context_assembler import ContextBudgetExceeded
    try:
        done, _ = await asyncio.wait((waiting, rt.run_task), timeout=30,
                                     return_when=asyncio.FIRST_COMPLETED)
        if waiting not in done or rt.run_task.done():
            raise RuntimeError('Agent did not become ready for context compaction')
        result = await rt.agent.compact_context(force=True, trigger='manual')
        messages = result.pop('messages', None)
        if result['status'] == 'unavailable':
            rt.context_state = {'status': 'failed', 'trigger': 'manual'}
            return
        rt.context_state = result
        if messages is not None:
            messages = await rt.agent.condense_memory(messages)
            await rt.agent.update_context_snapshot(messages)
    except asyncio.CancelledError:
        if rt.context_state['status'] == 'running':
            rt.context_state = {'status': 'cancelled', 'trigger': 'manual'}
        raise
    except ContextBudgetExceeded:
        rt.context_state = {'status': 'blocked', 'trigger': 'manual'}
    except Exception as error:
        if rt.context_state['status'] == 'running':
            rt.context_state = {'status': 'failed', 'trigger': 'manual',
                                'error_type': type(error).__name__}
        else:
            logger.warning('Could not refresh the context after compaction: %s',
                           type(error).__name__)
    finally:
        # Preserve the recorded id and reason even when compact_context raised.
        operation = getattr(rt.agent, 'context_operation', None)
        if operation and operation['status'] == rt.context_state['status']:
            rt.context_state = operation
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def retry(session_id: str) -> dict:
    """Continue the persisted request using the SDK's typed input operation."""
    from app.backends.ms_agent.chat import _acquire_live_runtime, _drain_abandoned_turn
    from ms_agent.ui.input import ResumeContext
    import time

    found = find_session(session_id)
    if not found:
        raise NotFound('Conversation not found.')
    project, session, manager = found
    _check_input_owner(session_id)
    if registry.is_running(session_id):
        raise Conflict('A conversation is already running.')
    pending = manager.get_session_log(session).get_metadata().get('pending_context')
    if not pending or pending.get('status') != 'paused':
        raise Conflict('No paused context request to resume.')
    rt = await _acquire_live_runtime(project, session)
    try:
        _check_input_owner(session_id)
        current = manager.get_session_log(session).get_metadata().get('pending_context')
        if not current or current.get('status') != 'paused' or current.get('id') != pending['id']:
            raise Conflict('The paused request has already been handled.')
        rt.context_resuming = True
        rt.sink.new_turn()
        rt.turn_user = None
        rt.turn_started_at = time.monotonic()
        await rt.enqueue(ResumeContext())
        async def drain():
            try:
                await _drain_abandoned_turn(rt, 0, session_id)
            finally:
                rt.context_resuming = False
        # Owned like the normal turn's background drain; aclose cancels it.
        rt.context_retry_task = asyncio.create_task(drain())
    except BaseException:
        rt.context_resuming = False
        rt.turn_lock.release()
        raise
    return {'status': 'running'}
