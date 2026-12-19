"""HTTP-host adaptation of the SDK Skill lifecycle. No execution or file copies."""
from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from fastapi import HTTPException

from app.backends.ms_agent.common import home, pm
from app.core.events import event_bus
from ms_agent.skill.management import SkillManagementError, SkillManagementService, SkillScope
from ms_agent.skill.management.operations import SkillOperations
from ms_agent.skill.management.service import _finish_cleanup
from ms_agent.skill.management.usage import skill_mutation

logger = logging.getLogger(__name__)

_services = {}
_operations = {}
_monitor = None


def sdk_scope(scope):
    from app.backends.ms_agent.skills import _project_path, _valid_scope
    _valid_scope(scope)
    return SkillScope(_project_path(scope) if scope != 'global' else None)


def _notification_scopes(scope):
    """Return None when dependencies need an unscoped broadcast."""
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.sources import SkillSourceType, parse_skill_source

    try:
        if not isinstance(scope, SkillScope):
            scope = sdk_scope(scope)
        if scope.project_path is None:
            return ['global']
        projects = pm().list()
        config = SkillsConfigManager(home())
        root = Path(scope.project_path).resolve()
        trees = [root / name / 'skills' for name in ('.ms_agent', '.ms-agent')]
        owners = [f'project:{p.id}' for p in projects
                  if p.path and Path(p.path).expanduser().resolve() == root]
        consumers = []
        for value, path in [('global', None), *[
                (f'project:{p.id}', p.path) for p in projects if p.path]]:
            data = config.load_project(path) if path else config.load_global()
            for raw in data.get('sources', []):
                source = parse_skill_source(str(raw))
                if source.type != SkillSourceType.LOCAL_DIR or not source.path:
                    continue
                dependency = Path(source.path).expanduser().resolve()
                if any(dependency == tree or dependency in tree.parents
                       or tree in dependency.parents for tree in trees):
                    consumers.append(value)
                    break
        return list(dict.fromkeys([*owners, *consumers]))
    except Exception:
        logger.warning('Skill notification dependencies could not be resolved',
                       exc_info=True)
        return None


def _all_notification_scopes():
    return ['global', *[f'project:{p.id}' for p in pm().list()]]


def _changed(scope):
    if _monitor is not None:
        _monitor.refresh.set()
    from app.backends.ms_agent.skill_change_tracker import skill_change_tracker
    from app.backends.ms_agent.skill_index import skill_index
    scopes = _notification_scopes(scope)
    event = {'path': '/api/skills', 'method': 'PATCH'}
    if scopes is not None and 'global' not in scopes:
        event['scopes'] = scopes
    try:
        # Global disabled IDs and globally configured sources feed every runtime.
        affected = (_all_notification_scopes()
                    if scopes is None or 'global' in scopes else scopes)
        for value in affected:
            skill_change_tracker.mark_dirty(value)
            skill_index.invalidate(value)
    finally:
        # Even unavailable project storage must not suppress the broad refresh.
        event_bus.publish(event)


@contextmanager
def _link_content(scope, content_id, runtime_id):
    from app.backends.ms_agent import sidecar
    from ms_agent.config.skills_manager import SkillsConfigManager

    source_scope, skill_id = content_id.split('\x1f', 1)
    with sidecar.transaction_lock():
        row = sidecar.get('skills', skill_id)
        if row and (row['scope'] != source_scope or
                    (scope.project_path is None) != (source_scope == 'global')):
            raise SkillManagementError('PLAN_STALE', 'The Skill scope changed.')

        def commit():
            config = SkillsConfigManager(home())
            target_scope = 'project' if scope.project_path else 'global'
            config.set_skill_enabled(runtime_id, row['enabled'],
                                     scope=target_scope,
                                     project_path=scope.project_path)
            if row['name'] != runtime_id:
                config.set_skill_enabled(row['name'], True, scope=target_scope,
                                         project_path=scope.project_path)
            sidecar.drop('skills', skill_id)

        yield None if row is None else {**row, 'commit': commit}


def service():
    key = home()
    if key not in _services:
        _services[key] = SkillManagementService(
            key, on_change=_changed, project_manager=lambda: pm(),
            link_content=_link_content)
    return _services[key]


def operations():
    key = home()
    if key not in _operations:
        _operations[key] = SkillOperations(service().root / 'operations',
                                           _completed)
    return _operations[key]


def _completed(scope, kind):
    if kind == 'checking':
        # Checks change metadata only. Previewing a download must not force a
        # running catalog to reload its unchanged files on the next turn.
        scopes = _notification_scopes(scope)
        event = {'path': '/api/skills', 'method': 'PATCH'}
        if scopes is not None and 'global' not in scopes:
            event['scopes'] = scopes
        event_bus.publish(event)


async def shutdown():

    async def close():
        global _monitor
        if _monitor is not None:
            await asyncio.to_thread(_monitor.stop)
            _monitor = None
        try:
            results = await asyncio.gather(*(
                manager.aclose() for manager in list(_operations.values())),
                return_exceptions=True)
            results.extend(await asyncio.gather(*(
                manager.aclose() for manager in list(_services.values())),
                return_exceptions=True))
            for result in results:
                if (isinstance(result, BaseException)
                        and not isinstance(result, asyncio.CancelledError)):
                    raise result
            for result in results:
                if isinstance(result, asyncio.CancelledError):
                    raise result
        finally:
            _operations.clear()
            _services.clear()

    await _finish_cleanup(close())


def start_monitor():
    from app.backends.ms_agent.skill_history import SkillHistoryMonitor
    from app.backends.ms_agent.skills import _scopes_to_scan
    global _monitor
    if _monitor is None:
        _monitor = SkillHistoryMonitor(service(), lambda: _scopes_to_scan(None), _changed)
        _monitor.start()


def recover():
    from app.backends.ms_agent.skills import _scopes_to_scan
    for scope, path in _scopes_to_scan(None):
        try:
            service().recover(SkillScope(path))
        except (SkillManagementError, OSError):
            # The scope gate itself may be held by a different host.
            logger.warning("Skill recovery deferred for %s", scope, exc_info=True)


def guarded_call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except SkillManagementError as exc:
        status = (410 if exc.code == 'PLAN_EXPIRED' else
                  404 if exc.code in ('INSTALLATION_NOT_FOUND',
                                      'OPERATION_NOT_FOUND',
                                      'FILE_NOT_FOUND') else 409)
        raise HTTPException(status, str(exc)) from exc


def settings():
    return service().settings()


def save_settings(auto_check):
    return service().save_settings(auto_check)


def identify(skill_id):
    from app.backends.ms_agent.skills import _SRC, _dec_src, _skill_dir_for
    if not skill_id.startswith(_SRC):
        raise HTTPException(422, 'This Skill does not have a managed source.')
    scope, runtime_id = _dec_src(skill_id)
    sdk = sdk_scope(scope)
    effective = _skill_dir_for(skill_id)
    expected = service().tree(sdk) / runtime_id
    if effective.resolve() != expected:
        raise HTTPException(409,
                            'Another source currently supplies this Skill.')
    for identity, row in service().installations(sdk, include_local=True).items():
        if row['runtime_skill_id'] == runtime_id:
            return scope, sdk, identity
    raise HTTPException(422, 'This Skill is not linked to an update source.')


def enrich(rows, scope):
    """No network or content hashing during normal list requests."""
    from app.backends.ms_agent.skills import _dec_src
    try:
        records = service().installations(sdk_scope(scope), include_local=True)
    except SkillManagementError:
        return rows
    by_runtime = {
        r['runtime_skill_id']: (identity, r)
        for identity, r in records.items()
    }
    for skill in rows:
        if skill.scope != scope or skill.origin != 'managed':
            continue
        _, runtime_id = _dec_src(skill.id)
        found = by_runtime.get(runtime_id)
        if not found:
            skill.capabilities = {'can_link': True}
            continue
        identity, row = found
        if row.get('content_name'):
            skill.name = row['content_name']
        if not row['source']:
            skill.capabilities = {'can_link': True, 'can_restore': bool(row.get('backup'))}
            skill.backup_at = (row.get('backup') or {}).get('created_at')
            continue
        skill.installation = {
            'id': identity,
            'source': row['source'],
            'version_label': row['installed'].get('version_label'),
            'revision_short': (row['installed'].get('revision') or '')[:7],
            'updated_at': row['installed'].get('updated_at'),
            'backup_at': (row.get('backup') or {}).get('created_at'),
        }
        skill.update = row.get('update') or {
            'remote_status': 'unchecked',
            'local_status': 'unknown'
        }
        skill.capabilities = {
            'can_link': True,
            'can_check': True,
            'can_update': row['source']['selector_kind'] == 'branch',
            'can_restore': bool(row.get('backup') or (
                row.get('baseline_known', True)
                and row['installed'].get('revision')
                and skill.update['local_status'] == 'modified'
                and (not row.get('snapshot') or row.get('legacy_restore')
                     or row['snapshot']['digest']
                     == row['installed']['content_digest'])))
        }
    return rows


def submit_check(scope, force=False, skill_ids=None):
    sdk = sdk_scope(scope)
    identities = None
    if skill_ids is not None:
        identities = []
        for sid in skill_ids:
            current_scope, _, identity = identify(sid)
            if current_scope != scope:
                raise HTTPException(
                    409, 'The selected Skill belongs to another location.')
            identities.append(identity)
    if not force and not settings()['auto_check']:
        return operations().submit('checking', scope, _empty)
    return operations().submit(
        'checking', scope,
        lambda: service().check_updates(sdk, identities, force))


async def _empty():
    return []


def submit_inspect(scope, source):
    sdk = sdk_scope(scope)
    return operations().submit('resolving', scope,
                               lambda: service().inspect_source(sdk, source))


def submit_install(scope, snapshot, candidates):
    sdk = sdk_scope(scope)
    return operations().submit(
        'preparing', scope,
        lambda: service().prepare_install(sdk, snapshot, candidates))


def submit_replace(skill_id, kind):
    scope, sdk, identity = identify(skill_id)
    prepare = service().prepare_restore if kind == 'restore' else service(
    ).prepare_update
    return operations().submit('preparing', scope,
                               lambda: prepare(sdk, identity))


def submit_link(skill_id, snapshot, candidate):
    from app.backends.ms_agent.skills import get_skill, _SRC, _dec_src
    from ms_agent.skill.management.content import skill_directory_name

    skill = get_skill(skill_id)
    scope = skill.scope
    runtime_id = (_dec_src(skill_id)[1] if skill_id.startswith(_SRC)
                  else skill_directory_name(skill.name))
    content_id = None if skill_id.startswith(_SRC) else f'{scope}\x1f{skill_id}'
    sdk = sdk_scope(scope)
    return operations().submit(
        'preparing', scope,
        lambda: service().prepare_link(sdk, runtime_id, snapshot, candidate,
                                       content_id=content_id))


def submit_apply(plan_id, policy, request_id):
    plan = guarded_call(service().get_plan, plan_id)
    scope = 'global'
    if plan.scope.project_path:
        project = next(
            (p for p in pm().list()
             if str(Path(p.path).resolve()) == plan.scope.project_path), None)
        if not project:
            raise HTTPException(409, 'The project no longer exists.')
        scope = f'project:{project.id}'

    def recovered_results():
        _, data = service()._load('plans', plan_id)
        return list(data.get('results', {}).values())

    manager = operations()

    async def apply():
        return await service().apply_plan(
            plan_id,
            local_changes_policy=policy,
            request_id=request_id,
            on_progress=lambda results, total: manager.progress(
                operation['id'], results, total))

    operation = manager.submit(
        'applying', scope, apply, recovery_result=recovered_results)
    return operation


def coordinated_mutation(scope_for, *, input_paths_for=None):
    """Keep legacy WebUI import/delete paths in the same SDK mutation gate."""

    def decorate(function):

        @wraps(function)
        def wrapped(*args, **kwargs):
            scope = scope_for(*args, **kwargs)
            sdk = sdk_scope(scope)
            from app.backends.ms_agent.skill_index import skill_index

            input_paths = (input_paths_for(*args, **kwargs)
                           if input_paths_for is not None else ())
            try:
                # read_scope also holds the project lifecycle. Keep it through
                # metadata cleanup so deletion cannot leave a recreated folder.
                with skill_index.read_scope(scope, sdk.project_path,
                                            input_paths=input_paths):
                    with skill_mutation(service().tree(sdk)):
                        result = function(*args, **kwargs)
            except SkillManagementError as exc:
                raise HTTPException(409, str(exc)) from exc
            else:
                try:
                    _changed(sdk)
                except Exception:
                    logger.warning(
                        "Skill mutation committed but change notification "
                        "failed for %s", scope, exc_info=True)
            return result

        return wrapped

    return decorate
