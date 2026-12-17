"""Skill installation lifecycle, independent of HTTP and UI frameworks."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from weakref import WeakSet

from ms_agent.config.skills_manager import SkillsConfigManager
from ms_agent.skill.loader import SkillLoader
from ms_agent.utils.atomic_file import atomic_write_json
from ms_agent.utils.file_lock import file_lock
from . import history
from .content import (changes, copy_content, file_diff, manifest,
                      relative_path, skill_directory_name)
from .io import complete_io
from .models import (FileChange, ItemResult, ManagedSource, PlanItem,
                     SkillManagementError, SkillPlan, SkillScope,
                     SourceCandidate, SourceCollection, SourcePreview,
                     management_error)
from .providers import SkillSourceProvider
from .usage import skill_mutation, skill_read, skill_scope_read

logger = logging.getLogger(__name__)

PLAN_TTL = 1800
CHECK_TTL = 24 * 3600
_cancelled_tasks = WeakSet()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _expires():
    return datetime.fromtimestamp(time.time() + PLAN_TTL,
                                  timezone.utc).isoformat()


def _id():
    return uuid.uuid4().hex


async def _finish_cleanup(coroutine):
    """Join owned cleanup even when its caller is cancelled repeatedly."""
    task = asyncio.create_task(coroutine)
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancellation = exc
    # Propagate cleanup failures rather than reporting incomplete cleanup as
    # cancellation. The task is always finished before ownership is released.
    result = task.result()
    if cancellation is not None:
        raise cancellation
    return result


class _OwnedTask(asyncio.Task):

    def __init__(self, coroutine):
        self.cancel_requested = False
        super().__init__(coroutine)

    def cancel(self, *args, **kwargs):
        # Record external cancellation even on Python 3.10.
        self.cancel_requested = True
        return super().cancel(*args, **kwargs)


def _is_cancelling(task):
    cancelling = getattr(task, 'cancelling', None)
    return (isinstance(task, _OwnedTask) and task.cancel_requested
            or task in _cancelled_tasks or bool(cancelling and cancelling()))


async def _cancel_and_join(tasks, *, consumed_errors=()):
    tasks = tuple(tasks)
    pending = {task for task in tasks if not task.done()}
    for task in pending:
        cancel = not _is_cancelling(task)
        _cancelled_tasks.add(task)
        if cancel:
            task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for task, result in zip(tasks, results):
        if task in consumed_errors:
            continue
        if isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError):
            raise result


def _remove_check_folder(folder):
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        # Only absence of the root is completion, not an interrupted removal.
        if folder.exists():
            raise


class SkillManagementService:

    def __init__(self,
                 global_dir: str,
                 provider=None,
                 on_change=None,
                 project_manager=None,
                 link_content=None):
        self.config = SkillsConfigManager(global_dir)
        self.root = self.config.global_skills_tree().resolve(
        ).parent / 'skill-state'
        self._provider = provider
        self.on_change = on_change
        self.project_manager = project_manager
        self.link_content = link_content
        self._checks = {}
        self._check_waiters = {}
        self._retiring_checks = {}
        self._closing_checks = set()
        self._operations = set()
        self._close_task = None

    @property
    def provider(self):
        if self._provider is None:
            self._provider = SkillSourceProvider()
        return self._provider

    def _ensure_open(self):
        if self._close_task is not None:
            raise RuntimeError('The Skill management service is closed.')

    async def _run_owned(self, worker, *args):
        self._ensure_open()
        task = _OwnedTask(worker(*args))
        self._operations.add(task)
        try:
            return await asyncio.shield(task)
        finally:
            try:
                await _finish_cleanup(_cancel_and_join([task]))
            finally:
                self._operations.discard(task)

    async def aclose(self):

        async def close():
            pending = {
                *self._checks.values(), *self._closing_checks,
                *self._operations
            }
            try:
                await _cancel_and_join(pending)
            finally:
                if self._provider is not None:
                    await self._provider.aclose()

        if self._close_task is None:
            self._close_task = asyncio.create_task(close())

        async def join():
            return await asyncio.shield(self._close_task)

        await _finish_cleanup(join())

    def tree(self, scope: SkillScope) -> Path:
        return (self.config.project_skills_tree(scope.project_path)
                if scope.project_path else
                self.config.global_skills_tree()).resolve()

    def _records_path(self, scope):
        return self.tree(scope).parent / 'skill-installs.json'

    @staticmethod
    def _read_json(path):
        try:
            return json.loads(path.read_text('utf-8'))
        except (ValueError, OSError) as exc:
            raise SkillManagementError(
                'STATE_INVALID',
                'The installation record is unreadable.') from exc

    def _read_records(self, scope):
        path = self._records_path(scope)
        if not path.exists():
            return {'schema_version': 1, 'installations': {}}
        data = self._read_json(path)
        if (not isinstance(data, dict) or data.get('schema_version') != 1
                or not isinstance(data.get('installations'), dict)):
            raise SkillManagementError(
                'STATE_INVALID', 'Unsupported installation record format.')
        try:
            local = data.pop('local', {})
            if not isinstance(
                    local,
                    dict) or local.keys() & data['installations'].keys():
                raise ValueError('Invalid local history')
            data['installations'].update(local)
            for identity, row in data['installations'].items():
                self._directory('validation', identity)
                name = row['runtime_skill_id']
                if not name or name == '.' or relative_path(
                        name).as_posix() != name or '/' in name:
                    raise ValueError('Invalid Skill directory')
                if identity not in local:
                    ManagedSource(**row['source'])
                elif row['source'] is not None:
                    raise ValueError('Unexpected local source')
                if row.get('snapshot'):
                    history.location(path.parent, row['snapshot'])
                    if not row['snapshot'].get('digest'):
                        raise ValueError('Invalid snapshot')
                if not isinstance(
                        row['generation'],
                        int) or not row['installed']['content_digest']:
                    raise ValueError('Invalid installation')
                if row.get('backup'):
                    history.location(path.parent, row['backup'])
        except (KeyError, TypeError, ValueError, SkillManagementError) as exc:
            raise SkillManagementError('STATE_INVALID',
                                       'Invalid installation record.') from exc
        return data

    @staticmethod
    def _save_records(path, data):
        # Keep unlinked histories out of the remote installation list, including
        # for older SDKs sharing this workspace.
        remote, local = {}, {}
        for identity, row in data['installations'].items():
            (remote if row.get('source') else local)[identity] = row
        result = {**data, 'installations': remote}
        if local:
            result['local'] = local
        atomic_write_json(path, result)

    def checkpoint(self, scope, names):
        """Copy settled files without replacing anything a running task reads."""
        tree = self.tree(scope)
        with self._project_lifecycle(scope), skill_read([tree]):
            return self.record_local(scope, {name: None for name in names})

    def record_local(self, scope, previous):
        """Publish a batch while the caller holds the tree gate."""
        tree = self.tree(scope)
        state = tree.parent / 'skill-state'
        path = self._records_path(scope)
        with file_lock(path):
            data = self._read_records(scope)
            rows = data['installations']
            ids = {r['runtime_skill_id']: i for i, r in rows.items()}
            staged = []
            try:
                for name, before in previous.items():
                    if not name or name.startswith(
                            '.'
                    ) or '/' in name or relative_path(name).as_posix() != name:
                        raise SkillManagementError('INVALID_PACKAGE',
                                                   'Invalid Skill ID.')
                    target = tree / name
                    if not (target / 'SKILL.md').is_file():
                        continue
                    identity = ids.get(name) or _id()
                    old = rows.get(identity)
                    row = history.edited(state, target, old, before)
                    if row:
                        staged.append((old, row))
                        rows[identity] = row
                if staged:
                    self._save_records(path, data)
            except BaseException:
                for old, row in staged:
                    history.discard(state, row, old)
                raise
            for old, row in staged:
                history.discard(state, old, row)
            return bool(staged)

    def settings(self):
        path = self.root / 'settings.json'
        if not path.exists():
            return {'auto_check': True}
        return {
            'auto_check': self._read_json(path).get('auto_check', True) is True
        }

    def save_settings(self, auto_check: bool):
        path = self.root / 'settings.json'
        with file_lock(path):
            atomic_write_json(path, {'auto_check': bool(auto_check)})
        return {'auto_check': bool(auto_check)}

    def installations(self, scope: SkillScope, *, include_local=False) -> dict:
        with file_lock(self._records_path(scope)):
            rows = self._read_records(scope)['installations']
            return {
                i: r
                for i, r in rows.items() if include_local or r['source']
            }

    def installation(self, scope, installation_id):
        row = self.installations(
            scope, include_local=True).get(installation_id)
        if row is None:
            raise SkillManagementError('INSTALLATION_NOT_FOUND',
                                       'The installation no longer exists.')
        return row

    def _directory(self, category, identity):
        if not isinstance(identity, str) or len(identity) != 32:
            raise SkillManagementError('PLAN_EXPIRED',
                                       'This preview has expired.')
        try:
            int(identity, 16)
        except ValueError:
            raise SkillManagementError('PLAN_EXPIRED',
                                       'This preview has expired.') from None
        return self.root / category / identity

    def _load(self, category, identity):
        folder = self._directory(category, identity)
        if not (folder / 'record.json').exists():
            raise SkillManagementError('PLAN_EXPIRED',
                                       'This preview has expired.')
        data = self._read_json(folder / 'record.json')
        if datetime.fromisoformat(
                data['expires_at']).timestamp() < time.time():
            raise SkillManagementError('PLAN_EXPIRED',
                                       'This preview has expired.')
        return folder, data

    def cleanup(self):
        """Only remove expired, unlocked previews. Never touch recovery logs."""
        for category in ('sources', 'plans'):
            for folder in (self.root / category).glob('*'):
                if not folder.is_dir():
                    continue
                try:
                    with file_lock(folder, timeout=0):
                        record = folder / 'record.json'
                        if record.exists():
                            expired = datetime.fromisoformat(
                                self._read_json(record)
                                ['expires_at']).timestamp() < time.time()
                        else:
                            expired = folder.stat(
                            ).st_mtime + PLAN_TTL < time.time()
                        if expired:
                            shutil.rmtree(folder)
                except (TimeoutError, OSError, SkillManagementError):
                    continue

    async def inspect_source(self, scope: SkillScope,
                             source: str) -> SourcePreview:
        return await self._run_owned(self._inspect_source, scope, source)

    async def _inspect_source(self, scope, source):
        await complete_io(self.cleanup)
        resolved = await self.provider.resolve(source)
        identity = _id()
        folder = self._directory('sources', identity)
        try:
            if isinstance(resolved, SourceCollection):
                return await self._inspect_collection(scope, resolved, folder,
                                                      identity)
            root = await self.provider.materialize(resolved, folder)
            preview = await complete_io(self._discover, scope, resolved, root,
                                        identity)
            atomic_write_json(folder / 'record.json', {
                **asdict(preview), 'root':
                root.relative_to(folder).as_posix()
            })
            return preview
        except BaseException:
            try:
                await _finish_cleanup(
                    complete_io(_remove_check_folder, folder))
            except asyncio.CancelledError:
                # Removal has finished; preserve the original failure.
                pass
            raise

    async def _inspect_collection(self, scope, collection, folder, identity):
        semaphore = asyncio.Semaphore(4)
        roots = {}
        total_bytes = 0

        async def inspect_member(member):
            nonlocal total_bytes
            member_folder = folder / _id()
            async with semaphore:
                try:
                    source = await self.provider.resolve_member(member)
                    root = await self.provider.materialize(
                        source, member_folder)
                    preview = await complete_io(self._discover, scope, source,
                                                root, identity)
                    size = await complete_io(lambda: sum(p.stat(
                    ).st_size for p in root.rglob('*') if p.is_file()))
                    if total_bytes + size > 256 * 1024 * 1024:
                        raise SkillManagementError(
                            'PACKAGE_TOO_LARGE',
                            'The collection is too large.')
                    total_bytes += size
                    for candidate in preview.candidates:
                        candidate.source = source
                        candidate.source_label = member
                        roots[candidate.id] = root.relative_to(
                            folder).as_posix()
                    return preview.candidates
                except Exception as exc:
                    # Cancellation cleanup failures must not become ordinary member errors.
                    if (_is_cancelling(asyncio.current_task()) or getattr(
                            exc, 'code', None) == 'PROJECT_NOT_FOUND'):
                        raise
                    await _finish_cleanup(
                        complete_io(_remove_check_folder, member_folder))
                    return [
                        SourceCandidate(
                            _id(),
                            member.split('/')[-1],
                            '',
                            '',
                            '',
                            source_label=member,
                            error=management_error(exc))
                    ]

        tasks = [
            _OwnedTask(inspect_member(member)) for member in collection.members
        ]
        batch = asyncio.gather(*tasks)

        async def cleanup():
            try:
                await _cancel_and_join(tasks)
            finally:
                # Consume late batch failures even if joining a child failed.
                await asyncio.gather(batch, return_exceptions=True)

        try:
            groups = await asyncio.wait_for(asyncio.shield(batch), timeout=240)
        except asyncio.TimeoutError as exc:
            raise SkillManagementError(
                'SOURCE_UNAVAILABLE',
                'The collection inspection timed out.') from exc
        finally:
            # Shield children until cleanup finishes, before removing their snapshot.
            await _finish_cleanup(cleanup())
        candidates = [candidate for group in groups for candidate in group]
        if len(candidates) > 100:
            raise SkillManagementError(
                'PACKAGE_TOO_LARGE',
                'The collection contains too many Skills.')
        preview = SourcePreview(identity, scope, collection, candidates,
                                _expires())
        await complete_io(atomic_write_json, folder / 'record.json', {
            **asdict(preview), 'roots': roots
        })
        return preview

    @staticmethod
    def _candidate_source(folder, data, candidate):
        if candidate.get('error'):
            raise SkillManagementError('INVALID_SELECTION',
                                       'This Skill could not be inspected.')
        source = replace(
            ManagedSource(**(candidate.get('source') or data['source'])),
            subdir=candidate['subdir'])
        root = (
            data['roots'][candidate['id']]
            if 'roots' in data else data['root'])
        return source, folder / root / candidate['subdir']

    def _discover(self, scope, source, root, identity):
        search = root / source.subdir if source.subdir else root
        manifest(
            root)  # Includes binaries, rejects links and unexpected files.
        loader = SkillLoader()
        roots = (search, ) if (
            search
            / 'SKILL.md').is_file() else loader._iter_skill_directories(search)
        rows = [
            skill for path in roots
            for skill in loader.discover_skills(str(path)).values()
        ]
        candidates = []
        seen = set()
        for skill in rows:
            metadata = loader.parser.parse_yaml_frontmatter(
                skill.content) or {}
            # Archive wrappers contain commit IDs. They must never become an
            # installation's name when SKILL.md omits YAML metadata.
            display_name = str(
                metadata.get('name')
                or (source.repository.split('/')[-1] if skill.skill_path
                    == root else skill.skill_path.name)).strip()
            description = str(metadata.get('description') or display_name)
            name = skill_directory_name(display_name)
            conflict = self._conflict(scope, name, display_name, source)
            if name in seen:
                conflict = 'NAME_CONFLICT'
            seen.add(name)
            version = str(skill.version or '')
            candidates.append(
                SourceCandidate(
                    _id(), display_name, description,
                    skill.skill_path.relative_to(root).as_posix(), name,
                    version if version not in ('', 'latest') else None,
                    conflict))
        counts = {}
        for candidate in candidates:
            counts[candidate.runtime_skill_id] = counts.get(
                candidate.runtime_skill_id, 0) + 1
        for candidate in candidates:
            if counts[candidate.runtime_skill_id] > 1:
                candidate.conflict = 'NAME_CONFLICT'
        if not candidates:
            raise SkillManagementError('SKILL_NOT_FOUND',
                                       'No Skill was found at this location.')
        if len(candidates) > 100:
            raise SkillManagementError(
                'PACKAGE_TOO_LARGE',
                'Use a link to a smaller Skill directory.')
        return SourcePreview(identity, scope, source, candidates, _expires())

    def _conflict(self, scope, runtime_id, name, source=None):
        with self._project_lifecycle(scope):
            with skill_scope_read(self.config, scope.project_path) as settings:
                return self._conflict_locked(scope, runtime_id, name, settings,
                                             source)

    def _conflict_locked(self, scope, runtime_id, name, settings, source=None):
        tree = self.tree(scope)
        if (tree / runtime_id).exists():
            for row in self.installations(scope).values():
                if (row['runtime_skill_id'] == runtime_id and source
                        and ManagedSource(**row['source']).identity
                        == source.identity):
                    return 'ALREADY_INSTALLED'
            return 'NAME_CONFLICT'
        from ms_agent.skill.sources import SkillSourceType, parse_skill_source
        for raw in settings.get('sources', []):
            parsed = parse_skill_source(str(raw))
            if parsed.type != SkillSourceType.LOCAL_DIR:
                # A pre-existing remote configuration can shadow the new tree;
                # do not claim a managed install is active without resolving it.
                return 'SOURCE_CONFLICT'
            for skill in SkillLoader().discover_skills(parsed.path).values():
                if (skill.skill_id == runtime_id or skill_directory_name(
                        skill.name) == skill_directory_name(name)):
                    return 'NAME_CONFLICT'
        return None

    def _new_plan(self, kind, scope):
        plan = SkillPlan(_id(), kind, scope, [], _expires())
        folder = self._directory('plans', plan.id)
        folder.mkdir(parents=True)
        return plan, folder

    async def _prepare_local(self, prepare, scope, *args):

        def worker():
            with self._project_lifecycle(scope):
                return prepare(scope, *args)

        # Shield the IO owner so cancellation cannot consume cleanup failures.
        return await _finish_cleanup(complete_io(worker))

    async def prepare_install(self, scope, source_snapshot_id, candidate_ids):
        return await self._run_owned(self._prepare_local,
                                     self._prepare_install, scope,
                                     source_snapshot_id, list(candidate_ids))

    def _prepare_install(self, scope, source_snapshot_id, candidate_ids):
        if not candidate_ids or len(candidate_ids) > 100 or len(
                set(candidate_ids)) != len(candidate_ids):
            raise SkillManagementError('INVALID_SELECTION',
                                       'Select one or more Skills.')
        source_folder = self._directory('sources', source_snapshot_id)
        with file_lock(source_folder):
            _, data = self._load('sources', source_snapshot_id)
            if data['scope'] != asdict(scope):
                raise SkillManagementError(
                    'PLAN_STALE', 'The installation location changed.')
            candidates = {x['id']: x for x in data['candidates']}
            if any(identity not in candidates for identity in candidate_ids):
                raise SkillManagementError('INVALID_SELECTION',
                                           'Unknown Skill selection.')
            names = [candidates[i]['runtime_skill_id'] for i in candidate_ids]
            if len(names) != len(set(names)):
                raise SkillManagementError('NAME_CONFLICT',
                                           'Select only one Skill per name.')
            plan, folder = self._new_plan('install', scope)
            try:
                for identity in candidate_ids:
                    candidate = candidates[identity]
                    source, src = self._candidate_source(
                        source_folder, data, candidate)
                    dst = folder / identity / 'candidate'
                    digest = copy_content(src, dst)
                    item = PlanItem(
                        identity,
                        candidate['runtime_skill_id'],
                        candidate['name'],
                        source,
                        digest,
                        None,
                        version_label=candidate['version_label'])
                    item.conflict = self._conflict(scope,
                                                   item.runtime_skill_id,
                                                   item.name, source)
                    item.changes = changes(None, dst)
                    self._validate_package(dst)
                    plan.items.append(item)
                atomic_write_json(folder / 'record.json', plan.to_dict())
                return plan
            except BaseException:
                _remove_check_folder(folder)
                raise

    def _validate_package(self, path):
        skill = SkillLoader().load_skills(str(path))
        if not skill:
            raise SkillManagementError('INVALID_PACKAGE',
                                       'Invalid SKILL.md content.')

    def _local_state(self, scope, row):
        target = self.tree(scope) / row['runtime_skill_id']
        try:
            with skill_read([self.tree(scope)]):
                digest, _ = manifest(target)
        except (SkillManagementError, OSError) as exc:
            return ('missing' if getattr(exc, 'code', None)
                    == 'CONTENT_MISSING' else 'unknown'), None
        baseline = row.get('installed', {}).get('content_digest') if row.get(
            'baseline_known', True) else None
        return ('unknown' if not baseline else
                'clean' if baseline == digest else 'modified'), digest

    async def prepare_link(self,
                           scope,
                           runtime_skill_id,
                           source_snapshot_id,
                           candidate_id,
                           *,
                           content_id=None):
        """Associate an existing Skill with an upstream after explicit review."""
        return await self._run_owned(self._prepare_local, self._prepare_link,
                                     scope, runtime_skill_id,
                                     source_snapshot_id, candidate_id,
                                     content_id)

    @staticmethod
    def _validate_link_name(local: Path,
                            candidate: Path,
                            runtime_id: str,
                            source: ManagedSource,
                            local_name=None) -> str:
        parser = SkillLoader().parser
        metadata = parser.parse_yaml_frontmatter(
            (local / 'SKILL.md').read_text('utf-8')) or {}
        local_name = str(local_name or metadata.get('name')
                         or runtime_id).strip()
        metadata = parser.parse_yaml_frontmatter(
            (candidate / 'SKILL.md').read_text('utf-8')) or {}
        # Match discovery's fallback, not the temporary snapshot directory.
        source_name = str(
            metadata.get('name') or Path(source.subdir).name
            or source.repository.split('/')[-1]).strip()
        if local_name != source_name:
            raise SkillManagementError(
                'NAME_MISMATCH',
                'Skill names do not match. Cannot link this source.')
        return source_name

    def _prepare_link(self,
                      scope,
                      runtime_id,
                      snapshot,
                      candidate_id,
                      content_id=None):
        if runtime_id == '.' or '/' in runtime_id or relative_path(
                runtime_id).as_posix() != runtime_id:
            raise SkillManagementError('INVALID_REQUEST',
                                       'Invalid Skill identity.')
        with file_lock(self._directory('sources', snapshot)):
            source_folder, data = self._load('sources', snapshot)
            if data['scope'] != asdict(scope):
                raise SkillManagementError(
                    'PLAN_STALE', 'The installation location changed.')
            selected = next(
                (c for c in data['candidates'] if c['id'] == candidate_id),
                None)
            if selected is None:
                raise SkillManagementError('INVALID_SELECTION',
                                           'Unknown Skill selection.')
            identity, row = next(((identity, row)
                                  for identity, row in self.installations(
                                      scope, include_local=True).items()
                                  if row['runtime_skill_id'] == runtime_id),
                                 (None, {
                                     'runtime_skill_id': runtime_id,
                                     'generation': 0,
                                     'baseline_known': False,
                                     'installed': {
                                         'content_digest': None,
                                         'version_label': None
                                     }
                                 }))
            source, src = self._candidate_source(source_folder, data, selected)
            return self._prepare_replace(
                'link',
                scope,
                identity,
                row,
                source,
                src,
                content_id=content_id)

    async def check_updates(self, scope, installation_ids=None, force=False):
        self._ensure_open()
        selected = None if installation_ids is None else tuple(
            sorted(installation_ids))
        key = (scope.project_path, selected, force)
        while (retiring := self._retiring_checks.get(key)) is not None:
            # An old result's offloaded write must finish before new reads/IO.
            await _finish_cleanup(_cancel_and_join([retiring]))
            self._ensure_open()
        task = self._checks.get(key)
        if task is None:
            task = _OwnedTask(
                self._check_updates(scope, installation_ids, force))
            self._checks[key] = task
        self._check_waiters[key] = self._check_waiters.get(key, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            self._check_waiters[key] -= 1
            if not self._check_waiters[key]:
                self._check_waiters.pop(key)
                self._checks.pop(key, None)
                self._retiring_checks[key] = task
                # Keep shutdown aware of work no longer shared with callers.
                self._closing_checks.add(task)
                try:
                    await _finish_cleanup(_cancel_and_join([task]))
                finally:
                    self._closing_checks.discard(task)
                    if self._retiring_checks.get(key) is task:
                        self._retiring_checks.pop(key)

    def _check_installations(self, scope):
        with self._project_lifecycle(scope):
            return self.installations(scope)

    def _check_local_state(self, scope, row):
        # Reject deleted projects before tree gates or content-error translation.
        with self._project_lifecycle(scope):
            return self._local_state(scope, row)

    def _save_check_result(self, scope, identity, row, result):
        with self._project_lifecycle(scope):
            with file_lock(self._records_path(scope)):
                data = self._read_records(scope)
                live = data['installations'].get(identity)
                if live and live['generation'] == row['generation']:
                    live['update'] = result
                    self._save_records(self._records_path(scope), data)

    async def _check_updates(self, scope, installation_ids, force):
        # Lifecycle and file locks are thread-owned and never span remote IO.
        records = await complete_io(self._check_installations, scope)
        ids = list(installation_ids) if installation_ids is not None else list(
            records)
        if any(identity not in records for identity in ids):
            raise SkillManagementError('INSTALLATION_NOT_FOUND',
                                       'The installation no longer exists.')
        semaphore = asyncio.Semaphore(4)
        downloads = {}
        revisions = {}
        folders = []
        consumed_errors = set()

        async def latest_source(source):
            key = (*source.identity, source.ref, source.selector_kind)
            if key not in revisions:
                revisions[key] = _OwnedTask(self.provider.latest(source))
            latest = await asyncio.shield(revisions[key])
            return replace(latest, subdir=source.subdir, url=source.url)

        async def candidate(source):
            key = (*source.identity, source.revision)
            if key not in downloads:

                async def fetch():
                    folder = self.root / 'checks' / _id()
                    folders.append(folder)
                    return await self.provider.materialize(source, folder)

                downloads[key] = _OwnedTask(fetch())
            return await asyncio.shield(downloads[key])

        async def check(identity):
            async with semaphore:
                row = records.get(identity)
                if row is None:
                    return {
                        'installation_id': identity,
                        'remote_status': 'unsupported'
                    }
                local_status, _ = await complete_io(self._check_local_state,
                                                    scope, row)
                old = row.get('update') or {}
                checked = old.get('checked_at')
                ttl = max(60, (old.get('error') or {}).get('retry_after')
                          or 0) if old.get('error') else CHECK_TTL
                if not force and checked and (
                        datetime.fromisoformat(checked).timestamp() + ttl >
                        time.time()):
                    result = {**old, 'local_status': local_status}
                else:
                    result = {
                        'remote_status': 'current',
                        'local_status': local_status,
                        'checked_at': _now(),
                        'stale': False,
                        'error': None
                    }
                    try:
                        source = ManagedSource(**row['source'])
                        if source.selector_kind != 'branch':
                            result['remote_status'] = 'pinned'
                        else:
                            latest = await latest_source(source)
                            known = old.get('latest') or {}
                            if latest.revision == row['installed'].get(
                                    'revision'):
                                digest = row['installed']['content_digest']
                            elif latest.revision == known.get(
                                    'revision') and known.get(
                                        'content_digest'):
                                digest = known['content_digest']
                            else:
                                root = await asyncio.wait_for(
                                    candidate(latest), 150)
                                content = root / source.subdir
                                if not (content / 'SKILL.md').is_file():
                                    raise SkillManagementError(
                                        'SKILL_MOVED_OR_REMOVED',
                                        'The Skill was moved or removed.')
                                digest, _ = await complete_io(
                                    manifest, content)
                            result['remote_status'] = (
                                'current'
                                if digest == row['installed']['content_digest']
                                else 'available')
                            result['latest'] = {
                                'revision': latest.revision,
                                'content_digest': digest
                            }
                    except Exception as exc:
                        if _is_cancelling(asyncio.current_task()):
                            raise
                        for task in (*downloads.values(), *revisions.values()):
                            if (task.done() and not task.cancelled()
                                    and task.exception() is exc):
                                consumed_errors.add(task)
                        result.update(
                            remote_status='failed',
                            stale=True,
                            error=management_error(exc),
                            latest=old.get('latest'),
                            last_known_status=old.get('last_known_status')
                            or old.get('remote_status'))
                await complete_io(self._save_check_result, scope, identity,
                                  row, result)
                return {'installation_id': identity, **result}

        checks = [_OwnedTask(check(identity)) for identity in ids]

        async def cleanup():
            # Checks can still register downloads/revisions while finishing IO.
            try:
                await _cancel_and_join(checks)
            finally:
                try:
                    await _cancel_and_join(
                        [*downloads.values(), *revisions.values()],
                        consumed_errors=consumed_errors)
                finally:
                    results = await asyncio.gather(
                        *(complete_io(_remove_check_folder, folder)
                          for folder in folders),
                        return_exceptions=True)
                    for result in results:
                        if isinstance(result, BaseException):
                            raise result

        try:
            return await asyncio.wait_for(asyncio.gather(*checks), 180)
        finally:
            await _finish_cleanup(cleanup())

    async def prepare_update(self, scope, installation_id):
        return await self._run_owned(self._prepare_update, scope,
                                     installation_id)

    async def _prepare_update(self, scope, installation_id):

        def read():
            with self._project_lifecycle(scope):
                return self.installation(scope, installation_id)

        row = await complete_io(read)
        if not row['source']:
            raise SkillManagementError('UNSUPPORTED_SOURCE',
                                       'No update source.')
        source = ManagedSource(**row['source'])
        if source.selector_kind != 'branch':
            raise SkillManagementError('PINNED_VERSION',
                                       'This Skill follows a fixed version.')
        latest = await self.provider.latest(source)
        staging = self.root / 'downloads' / _id()
        try:
            root = await self.provider.materialize(latest, staging)

            def prepare():
                with self._project_lifecycle(scope):
                    return self._prepare_replace('update', scope,
                                                 installation_id, row, latest,
                                                 root / source.subdir)

            # Preserve strict plan-cleanup failures even if cancelled during IO.
            return await _finish_cleanup(complete_io(prepare))
        finally:
            await _finish_cleanup(complete_io(_remove_check_folder, staging))

    async def prepare_restore(self, scope, installation_id):
        return await self._run_owned(self._prepare_restore, scope,
                                     installation_id)

    async def _prepare_restore(self, scope, installation_id):

        def read(scope):
            row = self.installation(scope, installation_id)
            if row.get('snapshot'):
                self.checkpoint(scope, [row['runtime_skill_id']])
                row = self.installation(scope, installation_id)
            if not row.get('backup') and (
                (row.get('snapshot') and not row.get('legacy_restore'))
                    or not row.get('source')
                    or not row.get('baseline_known', True)
                    or not row['installed'].get('revision')
                    or self._local_state(scope, row)[0] != 'modified'):
                raise SkillManagementError(
                    'BACKUP_MISSING', 'No previous version is available.')
            return row

        row = await self._prepare_local(read, scope)
        backup = row.get('backup')
        restored = backup['record'] if backup else row
        source_data = restored.get('source') or row['source']
        source = ManagedSource(**source_data) if source_data else None

        def prepare(scope, content):
            if not backup and manifest(
                    content)[0] != row['installed']['content_digest']:
                raise SkillManagementError(
                    'SOURCE_UNAVAILABLE',
                    'The source no longer matches the installed version.')
            return self._prepare_replace(
                'restore',
                scope,
                installation_id,
                row,
                source,
                content,
                restore_record=restored)

        if backup:
            content = history.location(
                self.tree(scope).parent / 'skill-state', backup) / 'content'
            return await self._prepare_local(prepare, scope, content)
        source = replace(source, revision=row['installed']['revision'])
        staging = self.root / 'downloads' / _id()
        try:
            root = await self.provider.materialize(source, staging)
            return await self._prepare_local(prepare, scope,
                                             root / source.subdir)
        finally:
            await _finish_cleanup(complete_io(_remove_check_folder, staging))

    def _prepare_replace(self,
                         kind,
                         scope,
                         identity,
                         row,
                         source,
                         content,
                         *,
                         content_id=None,
                         restore_record=None):
        plan, folder = self._new_plan(kind, scope)
        item_id = _id()
        item_folder = folder / item_id
        try:
            digest = copy_content(content, item_folder / 'candidate')
            if kind == 'restore' and (row.get('backup') or {}).get(
                    'digest', digest) != digest:
                raise SkillManagementError('STATE_INVALID',
                                           'Backup content changed.')
            link = {}
            target = self.tree(scope) / row['runtime_skill_id']
            with skill_scope_read(self.config, scope.project_path) as settings:
                if content_id:
                    if self.link_content is None:
                        raise SkillManagementError(
                            'INVALID_REQUEST',
                            'This host does not support content-backed Skills.'
                        )
                    with self.link_content(scope, content_id,
                                           row['runtime_skill_id']) as current:
                        if current is None or target.exists() or identity:
                            raise SkillManagementError(
                                'PLAN_STALE', 'The local Skill changed.')
                        conflict = self._conflict_locked(
                            scope, row['runtime_skill_id'], current['name'],
                            settings)
                        if conflict:
                            raise SkillManagementError(
                                conflict, 'Another Skill uses this identity.')
                        before = item_folder / 'before'
                        before.mkdir()
                        (before / 'SKILL.md').write_text(
                            current['content'], encoding='utf-8')
                        local_digest = manifest(before)[0]
                        local = 'unknown'
                        link = {
                            'content_id': content_id,
                            'name': current['name']
                        }
                else:
                    path = (
                        self._effective_skill_path(settings,
                                                   row['runtime_skill_id'])
                        if kind == 'link' else target)
                    if path != target and (target.exists() or identity):
                        raise SkillManagementError(
                            'SOURCE_CONFLICT',
                            'Another managed Skill uses this identity.')
                    local, local_digest = (
                        self._local_state(scope, row) if path == target else
                        ('unknown', manifest(path)[0]))
                    if local_digest is None:
                        raise SkillManagementError(
                            'BASELINE_UNKNOWN',
                            'The local content cannot be verified.')
                    copy_content(path, item_folder / 'before')
                    if kind == 'link':
                        link = {'path': str(path)}
                        if row.get('content_name'):
                            link['name'] = row['content_name']
            if manifest(item_folder / 'before')[0] != local_digest:
                raise SkillManagementError('PLAN_STALE',
                                           'Content changed. Review again.')
            loader = SkillLoader()
            skill = next(
                iter(
                    loader.discover_skills(str(item_folder
                                               / 'candidate')).values()))
            metadata = loader.parser.parse_yaml_frontmatter(
                skill.content) or {}
            name = str(metadata.get('name') or row['runtime_skill_id'])
            if kind == 'restore' and restore_record.get('content_name'):
                name = restore_record['content_name']
            if kind == 'link':
                name = self._validate_link_name(item_folder / 'before',
                                                item_folder / 'candidate',
                                                row['runtime_skill_id'],
                                                source, link.get('name'))
            item = PlanItem(
                item_id, row['runtime_skill_id'], name, source, digest,
                local_digest, identity, row['generation'], local,
                None if skill.version == 'latest' else str(skill.version),
                row['installed'].get('version_label'),
                changes(item_folder / 'before', item_folder / 'candidate'))
            if kind == 'link' and local_digest == digest:
                item.local_status = 'clean'
            self._validate_package(item_folder / 'candidate')
            plan.items.append(item)
            data = plan.to_dict()
            if kind == 'link':
                data['link'] = link
            if kind == 'restore':
                data['restore_record'] = restore_record
            atomic_write_json(folder / 'record.json', data)
            return plan
        except BaseException:
            _remove_check_folder(folder)
            raise

    def get_plan(self, identity):
        _, data = self._load('plans', identity)
        return SkillPlan(
            data['id'], data['kind'], SkillScope(**data['scope']), [
                PlanItem(
                    **{
                        **x, 'source':
                        ManagedSource(**x['source']) if x['source'] else None,
                        'changes': [FileChange(**f) for f in x['changes']]
                    }) for x in data['items']
            ], data['expires_at'])

    def diff(self, plan_id, item_id, path):
        folder, data = self._load('plans', plan_id)
        item = next((x for x in data['items'] if x['id'] == item_id), None)
        if item is None or path not in {f['path'] for f in item['changes']}:
            raise SkillManagementError('FILE_NOT_FOUND',
                                       'File not in this preview.')
        before = folder / item_id / 'before'
        return file_diff(before if before.exists() else None,
                         folder / item_id / 'candidate', path)

    async def apply_plan(self,
                         plan_id,
                         *,
                         local_changes_policy='abort',
                         request_id,
                         acknowledge_risk=False,
                         on_progress=None):
        """应用计划；acknowledge_risk 仅保留为兼容参数并被忽略。"""
        return await self._run_owned(self._apply_plan, plan_id,
                                     local_changes_policy, request_id,
                                     on_progress)

    async def _apply_plan(self, plan_id, local_changes_policy, request_id,
                          on_progress):
        if local_changes_policy not in (
                'abort', 'replace') or not request_id or len(request_id) > 128:
            raise SkillManagementError('INVALID_REQUEST',
                                       'Invalid apply request.')
        plan = await complete_io(self.get_plan, plan_id)
        # Each individual commit also validates while owning the deletion
        # lifecycle.
        await complete_io(self.validate_scope, plan.scope)
        results = []
        for item in plan.items:
            await asyncio.sleep(0)  # Cancellation between independent commits.
            result = await complete_io(self._apply_item, plan_id, item.id,
                                       local_changes_policy, request_id)
            results.append(result)
            self._notify('on_progress', on_progress, results, len(plan.items))
        return results

    def _apply_item(self, plan_id, item_id, policy, request_id):
        folder = self._directory('plans', plan_id)
        with file_lock(folder):
            _, plan = self._load('plans', plan_id)
            item = next(x for x in plan['items'] if x['id'] == item_id)
            completed = plan.get('results', {}).get(item_id)
            if completed and completed['status'] == 'succeeded':
                return ItemResult(**completed)
            scope = SkillScope(**plan['scope'])
            try:
                result = self._commit(scope, plan, item, folder, policy,
                                      request_id)
            except Exception as exc:
                result = ItemResult(
                    item_id, 'failed', error=management_error(exc))
            plan.setdefault('results', {})[item_id] = asdict(result)
            try:
                atomic_write_json(folder / 'record.json', plan)
            finally:
                # Receipt failure cannot undo content or suppress its notice.
                if result.status == 'succeeded':
                    self._notify('on_change', self.on_change, scope)
            return result

    @staticmethod
    def _notify(name, callback, *args):
        if callback:
            try:
                callback(*args)
            except Exception:
                logger.warning('Skill %s callback failed', name, exc_info=True)

    @contextmanager
    def _project_lifecycle(self, scope):
        if scope.project_path and self.project_manager is not None:
            manager = (
                self.project_manager()
                if callable(self.project_manager) else self.project_manager)
            with manager.skill_lifecycle(scope.project_path):
                yield
        else:
            yield

    def validate_scope(self, scope):
        with self._project_lifecycle(scope):
            pass

    @contextmanager
    def _commit_gate(self, scope, tree, *, input_paths=()):
        # Keep deletion excluded until all content and recovery writes finish.
        # Crucially this precedes gates which create files under the workspace.
        with self._project_lifecycle(scope):
            with skill_scope_read(
                    self.config,
                    scope.project_path,
                    input_paths=[tree, *input_paths]) as settings:
                if self.tree(scope) != tree:
                    raise SkillManagementError(
                        'PLAN_STALE', 'The installation location changed.')
                # All source and destination gates precede configuration locks;
                # the destination mutation gate is reentrant in this sorted set.
                with skill_mutation(tree):
                    yield settings

    @staticmethod
    def _effective_skill_path(settings, runtime_id):
        from ms_agent.skill.sources import SkillSourceType, parse_skill_source

        loader = SkillLoader()
        # Use the existing anchored/implicit source list and discovery rules.
        # As in the catalog, repeated canonical sources are loaded only once.
        sources = [
            parse_skill_source(str(raw))
            for raw in settings.get('sources', [])
        ]
        for index in range(len(sources) - 1, -1, -1):
            source = sources[index]
            if source in sources[:index]:
                continue
            # Only the last source exposing this runtime identity is effective.
            if source.type != SkillSourceType.LOCAL_DIR:
                raise SkillManagementError(
                    'SOURCE_CONFLICT',
                    'The effective Skill source cannot be verified locally.')
            matches = [
                skill
                for skill in loader.discover_skills(source.path).values()
                if skill.skill_id == runtime_id
            ]
            if matches:
                return matches[-1].skill_path.resolve()
        raise SkillManagementError(
            'PLAN_STALE', 'The effective Skill source changed. Review again.')

    @classmethod
    def _assert_managed_source(cls, settings, runtime_id, target):
        if cls._effective_skill_path(settings, runtime_id) != target.resolve():
            raise SkillManagementError(
                'PLAN_STALE',
                'The effective Skill source changed. Review again.')

    def _commit(self, scope, plan, item, folder, policy, request_id):
        tree = self.tree(scope)
        state = tree.parent / 'skill-state'
        records_path = self._records_path(scope)
        candidate = folder / item['id'] / 'candidate'
        # Validate again at apply: a preview must never become permission to
        # replace a different tree, source, local version or downloaded payload.
        if manifest(candidate)[0] != item['candidate_digest']:
            raise SkillManagementError('PLAN_STALE',
                                       'The preview content changed.')
        target = tree / item['runtime_skill_id']
        link = plan.get('link') or {}
        local_path = Path(link.get('path') or target)
        converting = bool(link.get('content_id')) or local_path != target
        metadata = (
            self.link_content(scope, link['content_id'],
                              item['runtime_skill_id'])
            if link.get('content_id') else nullcontext())
        with self._commit_gate(scope, tree, input_paths=[local_path]) as settings, \
                metadata as current_content, file_lock(records_path):
            self._recover_locked(scope, item['runtime_skill_id'])
            data = self._read_records(scope)
            for saved_id, saved in data['installations'].items():
                if saved.get('last_plan_item') == item['id']:
                    return ItemResult(item['id'], 'succeeded', saved_id,
                                      item['runtime_skill_id'])
            identity = item['installation_id']
            if plan['kind'] == 'install':
                identity = next(
                    (i for i, r in data['installations'].items()
                     if not r['source']
                     and r['runtime_skill_id'] == item['runtime_skill_id']),
                    None)
            identity = identity or _id()
            old = data['installations'].get(identity)
            prior_record = old
            if plan['kind'] != 'install' and not link.get('content_id'):
                self._assert_managed_source(settings, item['runtime_skill_id'],
                                            local_path)
            if plan['kind'] == 'install':
                conflict = self._conflict_locked(scope,
                                                 item['runtime_skill_id'],
                                                 item['name'], settings)
                if conflict:
                    raise SkillManagementError(
                        conflict, 'A Skill already uses this name.')
            elif plan['kind'] == 'link':
                if item['installation_id']:
                    if (not old or old['generation'] != item['generation']
                            or old['runtime_skill_id'] !=
                            item['runtime_skill_id']):
                        raise SkillManagementError(
                            'PLAN_STALE', 'The installation changed.')
                elif any(r['runtime_skill_id'] == item['runtime_skill_id']
                         for r in data['installations'].values()):
                    raise SkillManagementError(
                        'PLAN_STALE',
                        'This Skill already has an update source.')
                before = folder / item['id'] / 'before'
                if converting and target.exists():
                    raise SkillManagementError('PLAN_STALE',
                                               'The installation changed.')
                if link.get('content_id'):
                    if self._conflict_locked(scope, item['runtime_skill_id'],
                                             item['name'], settings):
                        raise SkillManagementError(
                            'PLAN_STALE',
                            'The effective Skill source changed.')
                    preview = before / 'SKILL.md'
                    if (current_content is None
                            or current_content['name'] != link['name']
                            or current_content['content'] !=
                            preview.read_text('utf-8')):
                        raise SkillManagementError('PLAN_STALE',
                                                   'The local Skill changed.')
                elif manifest(local_path)[0] != item['local_digest']:
                    raise SkillManagementError(
                        'PLAN_STALE', 'Content changed. Review again.')
                if manifest(before)[0] != item['local_digest']:
                    raise SkillManagementError('PLAN_STALE',
                                               'The preview content changed.')
                self._validate_link_name(before, candidate,
                                         item['runtime_skill_id'],
                                         ManagedSource(**item['source']),
                                         link.get('name'))
                if item['local_status'] != 'clean' and policy != 'replace':
                    raise SkillManagementError(
                        'LOCAL_MODIFIED'
                        if old and old.get('baseline_known', True) else
                        'BASELINE_UNKNOWN',
                        'Confirm replacement of local changes.')
                if old is None and (not converting or item['changes']):
                    old = {
                        'runtime_skill_id': item['runtime_skill_id'],
                        'name': item['name'],
                        'source': item['source'],
                        'generation': 0,
                        'baseline_known': False,
                        'installed': {
                            'content_digest': item['local_digest'],
                            'revision': None,
                            'version_label': None,
                            'installed_at': _now()
                        }
                    }
            else:
                if not old or old['generation'] != item['generation']:
                    raise SkillManagementError('PLAN_STALE',
                                               'The installation changed.')
                local, digest = self._local_state(scope, old)
                if digest != item['local_digest']:
                    raise SkillManagementError(
                        'PLAN_STALE', 'Content changed. Review again.')
                if local != 'clean' and policy != 'replace':
                    raise SkillManagementError(
                        'LOCAL_MODIFIED',
                        'Confirm replacement of local changes.')
                if (plan['kind'] == 'update' and local == 'clean'
                        and digest == item['candidate_digest']):
                    # Rechecking an unchanged Skill must not consume the one
                    # useful backup or manufacture another installed version.
                    old['update'] = {
                        'remote_status': 'current',
                        'local_status': 'clean',
                        'checked_at': _now(),
                        'stale': False,
                        'error': None,
                        'latest': {
                            'revision': item['source']['revision'],
                            'content_digest': digest
                        }
                    }
                    self._save_records(records_path, data)
                    return ItemResult(item['id'], 'succeeded', identity,
                                      item['runtime_skill_id'])
            transaction = _id()
            work = state / 'transactions' / transaction
            work.mkdir(parents=True)
            incoming = work / 'incoming'
            backup_id = _id()
            backup = state / 'backups' / backup_id
            try:
                copy_content(candidate, incoming)
                backup.mkdir(parents=True)
                if converting and old:
                    copy_content(before, backup / 'content')
            except BaseException:
                shutil.rmtree(work, ignore_errors=True)
                shutil.rmtree(backup, ignore_errors=True)
                raise
            new_record = {
                'runtime_skill_id': item['runtime_skill_id'],
                'name': item['name'],
                'generation': (prior_record or {}).get('generation', 0) + 1,
                'source': item['source'],
                'installed': {
                    'revision':
                    item['source']['revision'] if item['source'] else None,
                    'version_label':
                    item.get('version_label'),
                    'content_digest':
                    item['candidate_digest'],
                    'manifest_version':
                    1,
                    'updated_at':
                    _now(),
                    'installed_at':
                    (old or {}).get('installed',
                                    {}).get('installed_at', _now())
                },
                'update': {
                    'remote_status': 'unchecked',
                    'local_status': 'clean',
                    'checked_at': None,
                    'stale': False,
                    'error': None
                },
                'last_request_id': request_id,
                'last_plan_item': item['id'],
            }
            try:
                new_record['snapshot'] = history.snapshot(state, incoming)
            except BaseException:
                shutil.rmtree(work, ignore_errors=True)
                shutil.rmtree(backup, ignore_errors=True)
                raise
            if plan['kind'] == 'restore':
                restored = plan['restore_record']
                # Plain-text Skills have a name independent of frontmatter.
                if restored.get('content_name'):
                    new_record['content_name'] = restored['content_name']
                # A pre-link local copy retains its new update source.
                if not restored.get('source') or not restored.get(
                        'baseline_known', True):
                    restored = old
                new_record['source'] = restored['source']
                if restored['source']:
                    new_record['installed'] = {
                        **restored['installed'], 'updated_at': _now()
                    }
                    new_record['baseline_known'] = restored.get(
                        'baseline_known', True)
                    new_record['update']['local_status'] = (
                        'unknown' if not new_record['baseline_known'] else
                        'clean' if item['candidate_digest']
                        == restored['installed']['content_digest'] else
                        'modified')
            if (old and not item['changes'] and not converting
                    and plan['kind'] in ('link', 'update')):
                # Matching files can still include a pending external edit.
                stable = (prior_record or {}).get('snapshot')
                if stable and stable['digest'] != item['local_digest']:
                    new_record['backup'] = history.backup(stable, prior_record)
                elif prior_record and prior_record.get('backup'):
                    new_record['backup'] = prior_record['backup']
                data['installations'][identity] = new_record
                try:
                    self._save_records(records_path, data)
                except BaseException:
                    history.discard(state, new_record, prior_record)
                    raise
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                    shutil.rmtree(backup, ignore_errors=True)
                history.discard(state, prior_record, new_record)
                return ItemResult(item['id'], 'succeeded', identity,
                                  item['runtime_skill_id'])
            if old and plan['kind'] not in ('install', 'restore'):
                if link.get('content_id'):
                    old['content_name'] = link['name']
                new_record['backup'] = history.backup(
                    {
                        'id': backup_id,
                        'digest': item['local_digest']
                    }, old)
            journal = {
                'installation_id':
                identity,
                'runtime_skill_id':
                item['runtime_skill_id'],
                'old':
                prior_record,
                'new':
                new_record,
                'backup_id':
                backup_id,
                'had_target':
                target.exists(),
                'candidate_digest':
                item['candidate_digest'],
                'register_source':
                converting and not link.get('content_id'),
                'link_content': ({
                    'id': link['content_id'],
                    'name': current_content['name'],
                    'content': current_content['content']
                } if link.get('content_id') else None),
                'phase':
                'prepared'
            }
            try:
                atomic_write_json(work / 'journal.json', journal)
            except BaseException:
                history.discard(state, new_record, prior_record)
                shutil.rmtree(work, ignore_errors=True)
                shutil.rmtree(backup, ignore_errors=True)
                raise
            try:
                tree.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    target.rename(backup / 'content')
                incoming.rename(target)
                journal['phase'] = 'replaced'
                atomic_write_json(work / 'journal.json', journal)
                data['installations'][identity] = new_record
                self._save_records(records_path, data)
                if journal['register_source']:
                    # Explicit roots outrank implicit trees; pin only this Skill.
                    self.config.add_source(
                        str(target),
                        scope='project' if scope.project_path else 'global',
                        project_path=scope.project_path)
                journal['phase'] = 'committed'
                atomic_write_json(work / 'journal.json', journal)
            except BaseException:
                self._recover_locked(scope, item['runtime_skill_id'])
                if self._read_records(scope)['installations'].get(
                        identity) != new_record:
                    raise
            self._finish_link_content(scope, journal)
            shutil.rmtree(work, ignore_errors=True)
            history.discard(state, prior_record, new_record)
            if not new_record.get('backup'):
                shutil.rmtree(backup, ignore_errors=True)
            return ItemResult(item['id'], 'succeeded', identity,
                              item['runtime_skill_id'])

    def _finish_link_content(self, scope, journal):
        original = journal.get('link_content')
        if original is None:
            return
        with self.link_content(scope, original['id'],
                               journal['runtime_skill_id']) as current:
            if current is not None:
                if any(current[key] != original[key]
                       for key in ('name', 'content')):
                    raise SkillManagementError('PLAN_STALE',
                                               'The local Skill changed.')
                current['commit']()

    def recover(self, scope):
        if not any((self.tree(scope).parent / 'skill-state'
                    / 'transactions').glob('*/journal.json')):
            return
        with self._commit_gate(scope, self.tree(scope)), file_lock(
                self._records_path(scope)):
            self._recover_locked(scope)

    def _recover_locked(self, scope, runtime_id=None):
        tree = self.tree(scope)
        state = tree.parent / 'skill-state'
        for work in (state / 'transactions').glob('*'):
            journal_path = work / 'journal.json'
            if not journal_path.exists():
                continue
            try:
                journal = self._read_json(journal_path)
                if runtime_id and journal['runtime_skill_id'] != runtime_id:
                    continue
                self._recover_transaction(scope, work, journal)
                shutil.rmtree(work)
            except Exception:
                # Keep the journal for retry. A failed startup recovery must
                # not block other Skills, but a writer must not overtake it.
                if runtime_id:
                    raise
                logger.warning(
                    'Skill recovery deferred for %s', work.name, exc_info=True)

    def _recover_transaction(self, scope, work, journal):
        tree = self.tree(scope)
        state = tree.parent / 'skill-state'
        identity = journal['installation_id']
        name = journal['runtime_skill_id']
        if name.startswith('.') or relative_path(name).name != name:
            raise SkillManagementError('STATE_INVALID', 'Invalid Skill ID.')
        target = tree / name
        backup = history.location(state, {'id': journal['backup_id']})
        current = self._read_records(scope)['installations'].get(identity)
        old, new = journal['old'], journal['new']
        # Publishing the record commits the file swap. Checks and local edits
        # can change both metadata and live files before journal cleanup.
        published = current == new or (current and new.get('last_plan_item')
                                       and current.get('last_plan_item')
                                       == new['last_plan_item'])
        if published or journal['phase'] == 'committed':
            if not published:
                # Superseded or deleted. Never replay its registration.
                return
            if target.is_dir() and not target.is_symlink():
                if (journal.get('register_source')
                        and journal['phase'] != 'committed'):
                    self.config.add_source(
                        str(target),
                        scope='project' if scope.project_path else 'global',
                        project_path=scope.project_path)
                try:
                    self._finish_link_content(scope, journal)
                except SkillManagementError as exc:
                    if exc.code != 'PLAN_STALE':
                        raise
                    logger.warning(
                        'Keeping independently edited Skill after link')
            history.discard(state, old, current)
            if not new.get('backup'):
                shutil.rmtree(backup, ignore_errors=True)
            return

        # The previous record is still authoritative. Roll back only files
        # placed by this transaction, never an unrelated or edited directory.
        if current != old:
            raise SkillManagementError('PLAN_STALE',
                                       'The installation changed.')
        had_target = journal.get('had_target', old is not None)
        previous = backup / 'content'
        if target.exists() and not (work / 'incoming').exists() and (
                not had_target or previous.exists()):
            if manifest(target)[0] != journal['candidate_digest']:
                raise SkillManagementError('PLAN_STALE',
                                           'The local Skill changed.')
            target.rename(work / 'incoming')
        if had_target and previous.exists():
            if target.exists():
                raise SkillManagementError('PLAN_STALE',
                                           'The local Skill changed.')
            previous.rename(target)
        if had_target and not target.exists():
            raise SkillManagementError(
                'RESTORE_FAILED',
                'Could not restore the previous Skill files.')
        shutil.rmtree(backup, ignore_errors=True)
        history.discard(state, new, old)

    def forget(self, scope, runtime_skill_id):
        """Called by a coordinated delete; never touches unrelated installs."""
        with file_lock(self._records_path(scope)):
            data = self._read_records(scope)
            ids = [
                i for i, r in data['installations'].items()
                if r['runtime_skill_id'] == runtime_skill_id
            ]
            for identity in ids:
                row = data['installations'].pop(identity)
                state = self.tree(scope).parent / 'skill-state'
                shutil.rmtree(
                    state / 'baselines' / identity, ignore_errors=True)
                history.discard(state, row, None)
            if ids:
                self._save_records(self._records_path(scope), data)

    def invalidate_local(self, scope):
        with file_lock(self._records_path(scope)):
            data = self._read_records(scope)
            for row in data['installations'].values():
                row.setdefault('update', {})['local_status'] = 'unknown'
            if data['installations']:
                self._save_records(self._records_path(scope), data)
