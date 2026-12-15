"""Service commit provenance and cancellation ownership regressions."""
import asyncio
import gc
import os
import shutil
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from threading import Event, get_ident

import pytest

from ms_agent.project.manager import ProjectManager
from ms_agent.skill.catalog import SkillCatalog
from ms_agent.skill.management import (ManagedSource, SkillManagementError,
                                       SkillManagementService, SkillScope)
from ms_agent.skill.management import service as module, usage
from ms_agent.skill.management.content import manifest
from ms_agent.skill.management.models import SourceCollection
from ms_agent.skill.sources import parse_skill_source


def write_skill(root, name='sample', text='First version', version='latest'):
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: Sample\nversion: {version}\n---\n{text}\n')
    (path / 'asset.bin').write_bytes(b'\x00\xff')
    return path


class Provider:

    def __init__(self, root):
        self.root = root
        self.revision = 'a' * 40
        self.closed = False

    async def resolve(self, label):
        return ManagedSource('github', f'example/{label}', 'main', self.revision)

    async def latest(self, source):
        return replace(source, revision=self.revision)

    async def materialize(self, source, destination):
        shutil.copytree(self.root, destination)
        return destination

    async def aclose(self):
        self.closed = True


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home))
    monkeypatch.setattr(
        'ms_agent.config.skills_manager.global_standard_skills_tree',
        lambda: tmp_path / 'empty')
    provider = Provider(tmp_path / 'upstream')
    write_skill(provider.root)
    return SkillManagementService(str(home), provider), provider


async def install(service, scope, label='skills', name='sample'):
    preview = await service.inspect_source(scope, label)
    candidate = next(c for c in preview.candidates if c.runtime_skill_id == name)
    plan = await service.prepare_install(scope, preview.id, [candidate.id])
    result, = await service.apply_plan(plan.id, request_id=label)
    assert result.status == 'succeeded', result
    return result.installation_id


async def prepare(service, provider, scope, kind):
    if kind.startswith('link'):
        write_skill(service.tree(scope), text=(
            'Local customization' if kind == 'link-replace' else 'First version'))
        preview = await service.inspect_source(scope, 'skills')
        return await service.prepare_link(scope, 'sample', preview.id,
                                          preview.candidates[0].id)
    identity = await install(service, scope)
    if kind != 'noop':
        write_skill(provider.root, text='Second version')
        provider.revision = 'b' * 40
    plan = await service.prepare_update(scope, identity)
    if kind == 'restore':
        result, = await service.apply_plan(plan.id, request_id='update')
        assert result.status == 'succeeded'
        return await service.prepare_restore(scope, identity)
    return plan


@pytest.mark.parametrize('kind,project,managed_source', [
    ('update', False, False), ('noop', True, True), ('link', False, True),
    ('link-replace', True, False), ('restore', False, True)])
def test_apply_rejects_new_effective_source_without_changing_managed_state(
        setup, tmp_path, kind, project, managed_source):

    async def run():
        service, provider = setup
        scope = SkillScope(str(tmp_path / 'project') if project else None)
        try:
            plan = await prepare(service, provider, scope, kind)
            target = service.tree(scope) / 'sample'
            before, inode = manifest(target)[0], target.stat().st_ino
            records = service.installations(scope)
            backups = set((service.tree(scope).parent / 'skill-state/backups').glob('*'))
            notices = []
            service.on_change = notices.append
            base = Path(scope.project_path) if project else service.root.parent
            source = base / ('external/.ms_agent/skills' if managed_source else 'external')
            external = write_skill(source, text='External winner', version='v2')
            # Exercise the existing scope-relative anchoring and last-source-wins
            # catalog semantics, including a different version of the same ID.
            raw = './' + source.relative_to(base).as_posix()
            scope_name = 'project' if project else 'global'
            service.config.add_source(raw, scope_name, scope.project_path)
            settings = (service.config.load_project(scope.project_path) if project
                        else service.config.load_global())
            catalog = SkillCatalog()
            catalog.load_from_sources([parse_skill_source(s) for s in settings['sources']])
            assert catalog.get_enabled_skills()['sample'].skill_path == external
            result, = await service.apply_plan(
                plan.id, request_id='stale', local_changes_policy='replace')
            assert result.status == 'failed'
            assert result.error['code'] == 'PLAN_STALE'
            assert manifest(target)[0] == before
            assert target.stat().st_ino == inode
            assert service.installations(scope) == records
            assert set((service.tree(scope).parent / 'skill-state/backups').glob('*')) == backups
            assert notices == []
            assert 'External winner' in (external / 'SKILL.md').read_text()
            service.config.remove_source(raw, scope_name, scope.project_path)
            result, = await service.apply_plan(
                plan.id, request_id='retry', local_changes_policy='replace')
            assert result.status == 'succeeded', result
            assert notices == [scope]
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('alias', [False, True])
def test_apply_uses_catalog_source_order_and_canonical_dedup(setup, tmp_path, alias):

    async def run():
        service, provider = setup
        scope = SkillScope()
        try:
            plan = await prepare(service, provider, scope, 'update')
            source = tmp_path / 'external'
            external = write_skill(source, text='External content')
            service.config.add_source(str(source))
            managed = service.tree(scope)
            if alias:
                managed = tmp_path / 'managed-alias'
                managed.symlink_to(service.tree(scope), target_is_directory=True)
            service.config.add_source(str(managed))
            catalog = SkillCatalog()
            catalog.load_from_sources([
                parse_skill_source(s) for s in service.config.load_global()['sources']])
            winner = external if alias else service.tree(scope) / 'sample'
            assert catalog.get_enabled_skills()['sample'].skill_path == winner
            before = manifest(service.tree(scope) / 'sample')[0]
            result, = await service.apply_plan(plan.id, request_id='source-order')
            if alias:
                assert result.error['code'] == 'PLAN_STALE'
                assert manifest(service.tree(scope) / 'sample')[0] == before
            else:
                assert result.status == 'succeeded', result
                assert 'Second version' in (service.tree(scope) / 'sample/SKILL.md').read_text()
        finally:
            await service.aclose()

    asyncio.run(run())


def test_apply_rejects_unverifiable_remote_source(setup):

    async def run():
        service, provider = setup
        scope = SkillScope()
        try:
            plan = await prepare(service, provider, scope, 'update')
            before = manifest(service.tree(scope) / 'sample')[0]
            records = service.installations(scope)
            service.config.add_source('modelscope://example/other')
            result, = await service.apply_plan(plan.id, request_id='remote')
            assert result.error['code'] == 'SOURCE_CONFLICT'
            assert manifest(service.tree(scope) / 'sample')[0] == before
            assert service.installations(scope) == records
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('kind,project', [
    ('update', False), ('noop', True), ('link', False),
    ('link-replace', True), ('restore', True)])
def test_replace_excludes_concurrent_readers_through_record_commit(
        setup, tmp_path, monkeypatch, kind, project):

    async def run():
        service, provider = setup
        scope = SkillScope(str(tmp_path / 'project') if project else None)
        try:
            plan = await prepare(service, provider, scope, kind)
            sources = [tmp_path / 'a/.ms_agent/skills',
                       tmp_path / 'z/.ms-agent/skills']
            for i, source in enumerate(sources):
                skill = write_skill(source, name=f'existing-{i}')
                # A source may point inside another managed tree, not its root.
                service.config.add_source(str(skill), 'project' if project else 'global',
                                          scope.project_path)
            trees = sorted(usage.scope_skill_trees(service.config, sources, scope.project_path))
            records_path = service._records_path(scope)
            scope_name = 'project' if project else 'global'
            original = module.atomic_write_json
            checked, probe_futures = [], []

            def admit(started, tree=None):
                started.set()
                if tree is None:
                    service.config.set_skill_enabled('sample', True, scope_name,
                                                     scope.project_path)
                else:
                    with usage.skill_read([tree]):
                        pass
                return True

            def write(path, data):
                if Path(path) == records_path:
                    args = [(tree,) for tree in trees] + [()]
                    started = [Event() for _ in args]
                    futures = [pool.submit(admit, event, *arg)
                               for event, arg in zip(started, args)]
                    probe_futures.extend(futures)
                    for event in started:
                        assert event.wait(5)
                    # Concurrent reader admission and config writes must stay
                    # blocked until the synchronous record commit finishes.
                    done, _ = futures_wait(futures, timeout=0.25)
                    assert not done
                    checked.append(True)
                return original(path, data)

            with ThreadPoolExecutor(max_workers=len(trees) + 1) as pool:
                monkeypatch.setattr(module, 'atomic_write_json', write)
                result, = await service.apply_plan(
                    plan.id, request_id='locked', local_changes_policy='replace')
                assert result.status == 'succeeded', result
                assert checked == [True]
                for future in probe_futures:
                    assert future.result(5)
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('kind', ['update', 'link', 'restore'])
def test_replace_retries_sorted_source_gates_when_config_changes_while_waiting(
        setup, tmp_path, monkeypatch, kind):
    service, provider = setup
    scope = SkillScope()
    plan = asyncio.run(prepare(service, provider, scope, kind))
    source = tmp_path / 'a/.ms_agent/skills'
    write_skill(source, name='existing')
    service.config.add_source(str(source))
    new_source = tmp_path / '0/.ms-agent/skills'
    write_skill(new_source, text='New effective source')
    target = service.tree(scope)
    waiting = Event()
    attempts = []
    original_read = usage.skill_read
    main_ident = get_ident()

    @contextmanager
    def observe_read(trees):
        trees = set(trees)
        if source in trees and get_ident() != main_ident:
            attempts.append(trees)
            if len(attempts) == 1:
                waiting.set()
        with original_read(trees):
            yield

    def apply():
        return asyncio.run(service.apply_plan(
            plan.id, request_id='sorted', local_changes_policy='replace'))

    def probe_target():
        # While the commit waits for the source gate, a concurrent reader on
        # the destination tree must still be admitted (sorted acquisition).
        with usage.skill_read([target]):
            return True

    monkeypatch.setattr(usage, 'skill_read', observe_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with usage.skill_read([source]):
            future = pool.submit(apply)
            assert waiting.wait(5)
            assert pool.submit(probe_target).result(5)
            service.config.add_source(str(new_source))
        results = future.result(10)
    assert results[0].error['code'] == 'PLAN_STALE'
    assert new_source not in attempts[0]
    assert new_source in attempts[1]
    asyncio.run(service.aclose())


@pytest.mark.parametrize('fail_cleanup', [False, True])
def test_repeated_cancel_and_shutdown_join_downloads_revisions_and_remove_folders(
        setup, monkeypatch, fail_cleanup):

    async def run():
        service, provider = setup
        scope = SkillScope()
        write_skill(provider.root, name='second')
        await install(service, scope, 'first')
        await install(service, scope, 'second', 'second')
        entered = {stage: asyncio.Event() for stage in ('download', 'revision')}
        cleaning = {stage: asyncio.Event() for stage in entered}
        release = asyncio.Event()
        owned, completed, folders = set(), set(), []

        async def latest(source):
            if source.repository == 'example/first':
                return replace(source, revision='b' * 40)
            owned.add(asyncio.current_task())
            entered['revision'].set()
            try:
                await asyncio.Future()
            finally:
                cleaning['revision'].set()
                await release.wait()
                completed.add('revision')

        async def download(source, destination):
            owned.add(asyncio.current_task())
            destination.mkdir(parents=True)
            (destination / 'partial.zip').write_bytes(b'partial')
            folders.append(destination)
            entered['download'].set()
            try:
                await asyncio.Future()
            finally:
                cleaning['download'].set()
                await release.wait()
                # Real final IO must finish before staging is removed.
                (destination / 'closed').write_text('download closed')
                completed.add('download')
                if fail_cleanup:
                    raise OSError('Download cleanup failed')

        monkeypatch.setattr(provider, 'latest', latest)
        monkeypatch.setattr(provider, 'materialize', download)
        task = asyncio.create_task(service.check_updates(scope, force=True))
        close = None
        try:
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered.values())), 5)
            internal, = service._checks.values()
            owned.add(internal)
            task.cancel()
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in cleaning.values())), 5)
            task.cancel()
            internal.cancel()
            await asyncio.sleep(0)
            assert internal.cancelling() >= 2
            # Shutdown cancels the internal check again while both children are
            # in their actual finally blocks, not a fabricated timeout path.
            close = asyncio.create_task(service.aclose())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            close.cancel()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not close.done()
            assert not provider.closed
            assert all(folder.is_dir() for folder in folders)
        finally:
            release.set()
            results = await asyncio.gather(task, *([close] if close else []),
                                           return_exceptions=True)
            if close is None:
                await service.aclose()
        error = OSError if fail_cleanup else asyncio.CancelledError
        assert all(isinstance(result, error) for result in results), results
        if fail_cleanup:
            assert all(str(result) == 'Download cleanup failed' for result in results)
        assert completed == {'download', 'revision'}
        assert all(task.done() for task in owned)
        assert not list((service.root / 'checks').glob('*'))
        assert not service._checks and not service._check_waiters
        assert not service._closing_checks
        assert provider.closed

    asyncio.run(run())


def test_repeated_cancel_joins_checks_still_finishing_filesystem_io(setup, monkeypatch):

    async def run():
        service, _ = setup
        scope = SkillScope()
        await install(service, scope)
        entered, release = Event(), Event()
        finished = []
        original = service._local_state

        def local_state(*args):
            entered.set()
            assert release.wait(5)
            result = original(*args)
            finished.append(True)
            return result

        monkeypatch.setattr(service, '_local_state', local_state)
        task = asyncio.create_task(service.check_updates(scope, force=True))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, asyncio.CancelledError)
        assert finished == [True]
        assert not service._checks and not service._closing_checks

    asyncio.run(run())


@pytest.mark.parametrize('action', ['share', 'cancel', 'close', 'cancel-close'])
@pytest.mark.parametrize('fail_cleanup', [False, True])
def test_same_key_check_joins_retiring_result_io_before_new_work(
        setup, monkeypatch, action, fail_cleanup):

    async def run():
        service, provider = setup
        scope = SkillScope()
        identity = await install(service, scope)
        before = service.installation(scope, identity)
        # Download unchanged content so the old current check owns real staging.
        provider.revision = 'b' * 40
        entered, release = Event(), Event()
        owner_join, handoff_join, close_join = (asyncio.Event() for _ in range(3))
        reads, revisions, saves, folders, descriptors, owned = [], [], [], [], [], []
        original_read = service._check_installations
        original_latest = provider.latest
        original_download = provider.materialize
        original_save = service._save_check_result
        original_join = module._cancel_and_join
        original_remove = module._remove_check_folder
        old = None
        joins = 0

        def read(location):
            reads.append(True)
            if len(reads) > 1:
                assert old.done()
                assert not folders[0].exists()
                for fd in descriptors:
                    with pytest.raises(OSError):
                        os.fstat(fd)
            return original_read(location)

        async def latest(source):
            revisions.append(asyncio.current_task())
            return await original_latest(source)

        async def download(source, destination):
            owned.append(asyncio.current_task())
            folders.append(destination)
            return await original_download(source, destination)

        def save(location, selected, row, result):
            saves.append(result['remote_status'])
            if len(saves) == 1:
                assert result['remote_status'] == 'current'
                # Pause the offloaded worker BEFORE the real records lock/write.
                with (folders[0] / 'sample/SKILL.md').open('rb') as stream:
                    descriptors.append(stream.fileno())
                    entered.set()
                    assert release.wait(5)
                    return original_save(location, selected, row, result)
            return original_save(location, selected, row, result)

        async def join(tasks, **kwargs):
            nonlocal joins
            tasks = tuple(tasks)
            if old is not None and old in tasks:
                joins += 1
                if joins == 1:
                    owner_join.set()
                if joins == 3:
                    handoff_join.set()
                if joins == 4:
                    close_join.set()
            return await original_join(tasks, **kwargs)

        def remove(folder):
            original_remove(folder)
            if fail_cleanup and folder == folders[0]:
                raise OSError('Retiring check cleanup failed')

        monkeypatch.setattr(service, '_check_installations', read)
        monkeypatch.setattr(provider, 'latest', latest)
        monkeypatch.setattr(provider, 'materialize', download)
        monkeypatch.setattr(service, '_save_check_result', save)
        monkeypatch.setattr(module, '_cancel_and_join', join)
        monkeypatch.setattr(module, '_remove_check_folder', remove)
        owner = asyncio.create_task(service.check_updates(scope, [identity], force=True))
        successors, close = [], None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            old, = service._checks.values()
            owner.cancel()
            await asyncio.wait_for(owner_join.wait(), 5)
            assert not service._checks and old in service._closing_checks
            write_skill(provider.root, text='Second version')
            provider.revision = 'c' * 40
            started = [asyncio.Event(), asyncio.Event()]

            async def successor(event):
                event.set()
                return await service.check_updates(scope, [identity], force=True)

            successors = [asyncio.create_task(successor(event)) for event in started]
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), 5)
            # Each caller has entered check_updates and reached its first await.
            # No new owner, record read, network operation or commit may start.
            assert not service._checks
            assert reads == [True] and len(revisions) == 1 and saves == ['current']
            assert len(folders) == 1
            await asyncio.wait_for(handoff_join.wait(), 5)
            assert service._retiring_checks == {(None, (identity,), True): old}
            if 'cancel' in action:
                for _ in range(3):
                    owner.cancel()
                    for task in successors:
                        task.cancel()
                    await asyncio.sleep(0)
            if 'close' in action:
                close = asyncio.create_task(service.aclose())
                await asyncio.wait_for(close_join.wait(), 5)
                with pytest.raises(RuntimeError, match='closed'):
                    await service.check_updates(scope, [identity], force=True)
                assert not provider.closed
            assert all(not task.done() for task in [owner, old, *successors])
            assert reads == [True] and len(revisions) == 1 and saves == ['current']
            assert folders[0].is_dir()
            assert all(os.fstat(fd).st_size > 0 for fd in descriptors)
        finally:
            release.set()
            results = await asyncio.gather(owner, *successors, *([close] if close else []),
                                           return_exceptions=True)
            if close is None:
                await service.aclose()
        if fail_cleanup:
            # Even cancelled handoff callers must see the old cleanup failure,
            # never a new available/failed item result or ordinary cancellation.
            assert all(isinstance(result, OSError) for result in results), results
            assert all(str(result) == 'Retiring check cleanup failed' for result in results)
        else:
            assert isinstance(results[0], asyncio.CancelledError), results
            for result in results[1:3]:
                if 'cancel' in action:
                    assert isinstance(result, asyncio.CancelledError), results
                elif action == 'close':
                    assert isinstance(result, RuntimeError) and 'closed' in str(result)
                else:
                    assert result[0]['remote_status'] == 'available'
            if close is not None:
                assert results[-1] is None
        if action == 'share' and not fail_cleanup:
            assert results[1] == results[2]
            assert reads == [True, True] and len(revisions) == 2
            assert saves == ['current', 'available'] and len(folders) == 2
        else:
            assert reads == [True] and len(revisions) == 1 and saves == ['current']
        live = service.installation(scope, identity)
        assert live['generation'] == before['generation']
        assert live['update']['remote_status'] == (
            'available' if action == 'share' and not fail_cleanup else 'current')
        assert old.done() and all(task.done() for task in [*owned, *revisions])
        assert not list((service.root / 'checks').glob('*'))
        assert not service._checks and not service._check_waiters
        assert not service._retiring_checks and not service._closing_checks
        assert provider.closed
        for fd in descriptors:
            with pytest.raises(OSError):
                os.fstat(fd)

    asyncio.run(run())


@pytest.mark.parametrize('stage', ['latest', 'materialize'])
def test_checks_keep_translated_provider_errors_as_item_results(setup, monkeypatch, stage):

    async def run():
        service, provider = setup
        scope = SkillScope()
        await install(service, scope)
        provider.revision = 'b' * 40

        async def fail(*args):
            raise SkillManagementError('SOURCE_UNAVAILABLE', 'Offline')

        monkeypatch.setattr(provider, stage, fail)
        try:
            result, = await service.check_updates(scope, force=True)
            assert result['remote_status'] == 'failed'
            assert result['error']['code'] == 'SOURCE_UNAVAILABLE'
            assert not list((service.root / 'checks').glob('*'))
            assert not service._checks and not service._closing_checks
        finally:
            await service.aclose()

    asyncio.run(run())


def test_check_cleanup_failure_is_not_hidden(setup, monkeypatch):

    async def run():
        service, provider = setup
        scope = SkillScope()
        await install(service, scope)
        provider.revision = 'b' * 40
        write_skill(provider.root, text='Second version')
        original = module.shutil.rmtree
        failed = []

        def remove(path, *args, **kwargs):
            if Path(path).parent == service.root / 'checks':
                failed.append(Path(path))
                raise OSError('Cannot remove check staging')
            return original(path, *args, **kwargs)

        monkeypatch.setattr(module.shutil, 'rmtree', remove)
        try:
            with pytest.raises(OSError, match='Cannot remove check staging'):
                await service.check_updates(scope, force=True)
            assert failed
            assert not service._checks and not service._closing_checks
        finally:
            for path in failed:
                original(path)
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('fail_cleanup', [False, True])
def test_repeated_cleanup_without_task_cancelling_api(fail_cleanup):

    class LegacyTask(asyncio.Task):

        def __init__(self, coroutine):
            self.cancel_count = 0
            super().__init__(coroutine)

        def __getattribute__(self, name):
            if name == 'cancelling':
                raise AttributeError(name)
            return super().__getattribute__(name)

        def cancel(self, *args, **kwargs):
            self.cancel_count += 1
            return super().cancel(*args, **kwargs)

    async def run():
        entered, cleaning, release = (asyncio.Event() for _ in range(3))
        finished = []

        async def work():
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                finished.append(True)
                if fail_cleanup:
                    raise OSError('Legacy task cleanup failed')

        task = LegacyTask(work())
        joins = []
        try:
            await asyncio.wait_for(entered.wait(), 5)
            first = asyncio.create_task(module._finish_cleanup(
                module._cancel_and_join([task])))
            joins.append(first)
            await asyncio.wait_for(cleaning.wait(), 5)
            second = asyncio.create_task(module._finish_cleanup(
                module._cancel_and_join([task])))
            joins.append(second)
            for _ in range(3):
                first.cancel()
                await asyncio.sleep(0)
            assert not first.done() and not second.done()
            assert task.cancel_count == 1
            assert finished == []
        finally:
            release.set()
            if not cleaning.is_set() and not task.done():
                task.cancel()
            results = await asyncio.gather(*joins, return_exceptions=True)
            await asyncio.gather(task, return_exceptions=True)
        assert finished == [True] and task.done()
        if fail_cleanup:
            assert all(isinstance(result, OSError) for result in results)
        else:
            assert isinstance(results[0], asyncio.CancelledError)
            assert results[1] is None

    asyncio.run(run())


@pytest.mark.parametrize('already_cancelling,fail_cleanup,legacy_api', [
    (False, False, False), (True, True, True),
    (False, True, True), (True, False, False)])
def test_collection_repeated_cancel_joins_real_descriptors_and_snapshot_removal(
        setup, monkeypatch, already_cancelling, fail_cleanup, legacy_api):

    class TrackedTask(module._OwnedTask):

        def __init__(self, coroutine):
            self.cancel_count = 0
            super().__init__(coroutine)

        def __getattribute__(self, name):
            if (legacy_api and name == 'cancelling'
                    and self.get_coro().__name__ == 'inspect_member'):
                raise AttributeError(name)
            return super().__getattribute__(name)

        def cancel(self, *args, **kwargs):
            self.cancel_count += 1
            return super().cancel(*args, **kwargs)

    monkeypatch.setattr(module, '_OwnedTask', TrackedTask)

    async def run():
        service, provider = setup
        members = ['example/first', 'example/second']
        entered = {member: asyncio.Event() for member in members}
        cleaning = {member: asyncio.Event() for member in members}
        release = asyncio.Event()
        removing, remove_release = Event(), Event()
        owned, descriptors, folders, completed = {}, {}, {}, set()
        original_remove = module.shutil.rmtree
        loop = asyncio.get_running_loop()
        unhandled = []
        loop.set_exception_handler(lambda _, context: unhandled.append(context))

        async def resolve(_):
            return SourceCollection('example/tools', 'collection', 'Tools', members)

        async def resolve_member(member):
            return ManagedSource('github', member, 'main', provider.revision)

        async def materialize(source, destination):
            member = source.repository
            owned[member] = asyncio.current_task()
            folders[member] = destination
            destination.mkdir(parents=True)
            fd = os.open(destination / 'partial.zip', os.O_CREAT | os.O_WRONLY, 0o600)
            descriptors[member] = fd
            entered[member].set()
            try:
                await asyncio.Future()
            finally:
                cleaning[member].set()
                # Repeated cancellation here would leak the descriptor.
                await release.wait()
                os.write(fd, b'closed')
                os.close(fd)
                completed.add(member)
                if fail_cleanup and member == members[0]:
                    raise OSError('Collection provider cleanup failed')

        def remove(folder, *args, **kwargs):
            if Path(folder).parent == service.root / 'sources':
                assert completed == set(members)
                removing.set()
                assert remove_release.wait(5)
            return original_remove(folder, *args, **kwargs)

        monkeypatch.setattr(provider, 'resolve', resolve)
        monkeypatch.setattr(provider, 'resolve_member', resolve_member, raising=False)
        monkeypatch.setattr(provider, 'materialize', materialize)
        monkeypatch.setattr(module.shutil, 'rmtree', remove)
        task = asyncio.create_task(service.inspect_source(SkillScope(), 'collection'))
        try:
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered.values())), 5)
            if already_cancelling:
                owned[members[0]].cancel()
                await asyncio.wait_for(cleaning[members[0]].wait(), 5)
            task.cancel()
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in cleaning.values())), 5)
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done()
            assert all(child.cancel_count == 1 for child in owned.values())
            if legacy_api:
                assert all(not hasattr(child, 'cancelling') for child in owned.values())
            assert all(folder.is_dir() for folder in folders.values())
            assert all(os.fstat(fd).st_size == 0 for fd in descriptors.values())
            release.set()
            assert await asyncio.to_thread(removing.wait, 5)
            # Cancellation during removal must preserve provider cleanup errors.
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            remove_release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await asyncio.gather(*owned.values(), return_exceptions=True)
            await service.aclose()
            # Avoid leaking real FDs even when exercising a broken implementation.
            leaked = []
            for member, fd in descriptors.items():
                if member not in completed:
                    leaked.append(member)
                    os.close(fd)
        assert leaked == []
        for fd in descriptors.values():
            with pytest.raises(OSError):
                os.fstat(fd)
        assert completed == set(members)
        assert all(child.done() for child in owned.values())
        assert not list((service.root / 'sources').glob('*'))
        if fail_cleanup:
            assert isinstance(result, OSError), result
            assert str(result) == 'Collection provider cleanup failed'
        else:
            assert isinstance(result, asyncio.CancelledError), result
        del task, result
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []

    asyncio.run(run())


@pytest.mark.parametrize('fail_cleanup', [False, True])
def test_collection_timeout_joins_provider_cleanup_and_translates_error(
        setup, monkeypatch, fail_cleanup):

    async def run():
        service, provider = setup
        entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        completed, owned, folders = [], [], []
        original_wait = asyncio.wait_for

        async def resolve(_):
            return SourceCollection('example/tools', 'collection', 'Tools', ['example/first'])

        async def resolve_member(member):
            return ManagedSource('github', member, 'main', provider.revision)

        async def materialize(source, destination):
            owned.append(asyncio.current_task())
            destination.mkdir(parents=True)
            folders.append(destination)
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                (destination / 'closed').write_text('closed')
                completed.append(True)
                if fail_cleanup:
                    raise OSError('Timeout cleanup failed')

        async def expire(awaitable, timeout):
            if timeout == 240:
                await entered.wait()
                # Trigger the actual timeout path without a wall-clock delay.
                timeout = 0
            return await original_wait(awaitable, timeout)

        monkeypatch.setattr(provider, 'resolve', resolve)
        monkeypatch.setattr(provider, 'resolve_member', resolve_member, raising=False)
        monkeypatch.setattr(provider, 'materialize', materialize)
        monkeypatch.setattr(module.asyncio, 'wait_for', expire)
        task = asyncio.create_task(service.inspect_source(SkillScope(), 'collection'))
        try:
            await original_wait(cleaning.wait(), 5)
            assert not task.done()
            assert all(folder.is_dir() for folder in folders)
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        if fail_cleanup:
            assert isinstance(result, OSError), result
            assert str(result) == 'Timeout cleanup failed'
        else:
            assert isinstance(result, SkillManagementError), result
            assert result.code == 'SOURCE_UNAVAILABLE'
        assert completed == [True]
        assert all(child.done() for child in owned)
        assert not list((service.root / 'sources').glob('*'))

    asyncio.run(run())


def test_collection_success_keeps_ordinary_member_errors_and_snapshot(setup, monkeypatch):

    async def run():
        service, provider = setup
        members = ['example/good', 'example/offline', 'example/broken']

        async def resolve(_):
            return SourceCollection('example/tools', 'collection', 'Tools', members)

        async def resolve_member(member):
            if member == members[1]:
                raise SkillManagementError('SOURCE_UNAVAILABLE', 'Offline')
            return ManagedSource('github', member, 'main', provider.revision)

        original = provider.materialize

        async def materialize(source, destination):
            if source.repository == members[2]:
                destination.mkdir(parents=True)
                raise OSError('Ordinary member failure')
            return await original(source, destination)

        monkeypatch.setattr(provider, 'resolve', resolve)
        monkeypatch.setattr(provider, 'resolve_member', resolve_member, raising=False)
        monkeypatch.setattr(provider, 'materialize', materialize)
        try:
            preview = await service.inspect_source(SkillScope(), 'collection')
            good, offline, broken = preview.candidates
            assert good.runtime_skill_id == 'sample' and good.error is None
            assert good.source.repository == members[0]
            assert offline.error['code'] == 'SOURCE_UNAVAILABLE'
            assert broken.error['code'] == 'OPERATION_FAILED'
            folder, data = service._load('sources', preview.id)
            assert (folder / data['roots'][good.id] / 'sample/SKILL.md').is_file()
            assert len(list(folder.iterdir())) == 2  # record plus successful member
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.fixture(params=[False, True], ids=['manager', 'factory'])
def project_setup(setup, request):
    service, provider = setup
    manager = ProjectManager(str(service.root.parent))
    project = manager.create('check lifecycle', init_workspace=False)
    service.project_manager = (lambda: manager) if request.param else manager
    return service, provider, manager, project, SkillScope(project.path)


def test_check_project_available_result_and_cached_local_read(project_setup, monkeypatch):

    async def run():
        service, provider, manager, project, scope = project_setup
        identity = await install(service, scope)
        provider.revision = 'b' * 40
        write_skill(provider.root, text='Second version')
        try:
            result, = await service.check_updates(scope, [identity], force=True)
            assert result['remote_status'] == 'available'
            assert result['local_status'] == 'clean'
            assert result['latest']['revision'] == provider.revision
            assert result['stale'] is False and result['error'] is None
            assert service.installation(scope, identity)['update'] == {
                key: value for key, value in result.items() if key != 'installation_id'}
            assert manager.get(project.id) == project

            async def unexpected_remote(*args):
                pytest.fail('A fresh cached check must not perform remote IO')

            monkeypatch.setattr(provider, 'latest', unexpected_remote)
            write_skill(service.tree(scope), text='Local customization')
            cached, = await service.check_updates(scope, [identity])
            assert cached['local_status'] == 'modified'
            assert cached['remote_status'] == 'available'
            assert cached['checked_at'] == result['checked_at']
            assert service.installation(scope, identity)['update']['local_status'] == 'modified'
        finally:
            await service.aclose()

    asyncio.run(run())


def assert_project_absent(manager, project):
    assert manager.get(project.id) is None
    assert manager.find_by_path(project.path) is None
    assert not manager._meta_file(project.id).exists()
    assert not Path(project.path).exists()
    for internal in ('.ms_agent', '.ms-agent'):
        assert not (Path(project.path) / internal).exists()


@pytest.mark.parametrize('selected', [False, True])
def test_check_deleted_project_before_snapshot_does_not_create_locks(project_setup, selected):

    async def run():
        service, _, manager, project, scope = project_setup
        identity = await install(service, scope)
        await asyncio.to_thread(manager.delete, project.id)
        try:
            with pytest.raises(SkillManagementError) as caught:
                await service.check_updates(scope, [identity] if selected else None, force=True)
            assert caught.value.code == 'PROJECT_NOT_FOUND'
            assert_project_absent(manager, project)
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('stage', ['latest', 'materialize'])
@pytest.mark.parametrize('remote_failure', [False, True])
def test_check_project_deleted_during_remote_io_is_not_a_stale_success(
        project_setup, monkeypatch, stage, remote_failure):

    async def run():
        service, provider, manager, project, scope = project_setup
        identity = await install(service, scope)
        provider.revision = 'b' * 40
        write_skill(provider.root, text='Second version')
        entered, release = asyncio.Event(), asyncio.Event()
        original = getattr(provider, stage)

        async def remote(*args):
            entered.set()
            await release.wait()
            if remote_failure:
                raise SkillManagementError('SOURCE_UNAVAILABLE', 'Offline')
            return await original(*args)

        monkeypatch.setattr(provider, stage, remote)
        task = asyncio.create_task(service.check_updates(scope, [identity], force=True))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            # Deletion must succeed while remote work is suspended.
            await asyncio.wait_for(asyncio.to_thread(manager.delete, project.id), 5)
            assert_project_absent(manager, project)
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, SkillManagementError), result
        assert result.code == 'PROJECT_NOT_FOUND'
        assert_project_absent(manager, project)
        assert not list((service.root / 'checks').glob('*'))
        assert not service._checks and not service._closing_checks

    asyncio.run(run())


def test_check_lifecycle_precedes_local_state_tree_gate(project_setup, monkeypatch):

    async def run():
        service, _, manager, project, scope = project_setup
        identity = await install(service, scope)
        entered, release = Event(), Event()
        original_io = module.complete_io

        async def pause(function, *args):
            if function in (service._local_state, service._check_local_state):
                entered.set()
                assert await asyncio.to_thread(release.wait, 5)
            return await original_io(function, *args)

        monkeypatch.setattr(module, 'complete_io', pause)
        task = asyncio.create_task(service.check_updates(scope, [identity], force=True))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await asyncio.wait_for(asyncio.to_thread(manager.delete, project.id), 5)
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, SkillManagementError), result
        assert result.code == 'PROJECT_NOT_FOUND'
        assert_project_absent(manager, project)

    asyncio.run(run())


def test_check_commit_lifecycle_precedes_project_file_lock(project_setup, monkeypatch):

    async def run():
        service, provider, manager, project, scope = project_setup
        identity = await install(service, scope)
        provider.revision = 'b' * 40
        write_skill(provider.root, text='Second version')
        entered, release = Event(), Event()
        original_lifecycle = service._project_lifecycle
        original_lock = module.file_lock
        snapshots, admitted = [], set()
        records_path = service._records_path(scope)
        loop_thread = get_ident()

        @contextmanager
        def lifecycle(location):
            snapshots.append(True)
            if len(snapshots) == 3:  # snapshot, local state, result commit
                assert get_ident() != loop_thread
                entered.set()
                assert release.wait(5)
            with original_lifecycle(location):
                admitted.add(get_ident())
                try:
                    yield
                finally:
                    admitted.remove(get_ident())

        @contextmanager
        def file_gate(path, *args, **kwargs):
            if Path(path) == records_path:
                assert get_ident() != loop_thread
                assert get_ident() in admitted
            with original_lock(path, *args, **kwargs):
                yield

        monkeypatch.setattr(service, '_project_lifecycle', lifecycle)
        monkeypatch.setattr(module, 'file_lock', file_gate)
        task = asyncio.create_task(service.check_updates(scope, [identity], force=True))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            # The commit is waiting BEFORE lifecycle admission. Delete now;
            # the later admission must reject it before any project file lock.
            await asyncio.wait_for(asyncio.to_thread(manager.delete, project.id), 5)
            assert_project_absent(manager, project)
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, SkillManagementError), result
        assert result.code == 'PROJECT_NOT_FOUND'
        assert len(snapshots) == 3
        assert_project_absent(manager, project)
        assert not list((service.root / 'checks').glob('*'))

    asyncio.run(run())


@pytest.mark.parametrize('mutation,project', [
    ('none', False), ('none', True), ('generation', True),
    ('removed', False), ('removed', True)])
def test_check_current_result_only_persists_for_live_generation(
        setup, tmp_path, monkeypatch, mutation, project):

    async def run():
        service, provider = setup
        manager = ProjectManager(str(service.root.parent)) if project else None
        scope = SkillScope(manager.create('current check', init_workspace=False).path) if project else SkillScope()
        service.project_manager = (lambda: manager) if project else None
        identity = await install(service, scope)
        before = service.installation(scope, identity)
        original_latest = provider.latest
        original_materialize = provider.materialize
        downloads = []

        async def latest(source):
            if mutation != 'none':
                def change_generation():
                    with service._project_lifecycle(scope), module.file_lock(service._records_path(scope)):
                        data = service._read_records(scope)
                        if mutation == 'removed':
                            data['installations'].pop(identity)
                        else:
                            data['installations'][identity]['generation'] += 1
                        module.atomic_write_json(service._records_path(scope), data)
                await module.complete_io(change_generation)
            return await original_latest(source)

        async def materialize(*args):
            downloads.append(True)
            return await original_materialize(*args)

        monkeypatch.setattr(provider, 'latest', latest)
        monkeypatch.setattr(provider, 'materialize', materialize)
        try:
            result, = await service.check_updates(scope, [identity], force=True)
            assert result['remote_status'] == 'current'
            assert result['local_status'] == 'clean'
            assert result['stale'] is False and result['error'] is None
            assert downloads == []
            records = service.installations(scope)
            if mutation == 'removed':
                assert identity not in records
            elif mutation == 'generation':
                assert records[identity]['generation'] == before['generation'] + 1
                assert records[identity]['update'] == before['update']
            else:
                assert records[identity]['generation'] == before['generation']
                assert records[identity]['update'] == {
                    key: value for key, value in result.items() if key != 'installation_id'}
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('operation,stage,fail_cleanup', [
    ('single', 'resolve', False), ('single', 'materialize', True),
    ('collection', 'resolve_member', False), ('collection', 'materialize', True),
    ('update', 'latest', False), ('update', 'materialize', True)])
def test_direct_close_owns_remote_operations_until_provider_and_staging_cleanup(
        setup, monkeypatch, operation, stage, fail_cleanup):

    async def run():
        service, provider = setup
        scope = SkillScope()
        identity = await install(service, scope) if operation == 'update' else None
        entered, cleaning, release = (asyncio.Event() for _ in range(3))
        removing, remove_release = Event(), Event()
        owned, descriptors, folders, completed, closes = [], [], [], [], []
        original_remove = module.shutil.rmtree
        original_close = provider.aclose

        async def remote(*args):
            owned.append(asyncio.current_task())
            if stage == 'materialize':
                destination = args[1]
                destination.mkdir(parents=True)
                folders.append(destination)
                descriptors.append(os.open(destination / 'partial.zip',
                                           os.O_CREAT | os.O_WRONLY, 0o600))
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                for fd in descriptors:
                    os.write(fd, b'closed')
                    os.close(fd)
                completed.append(True)
                if fail_cleanup:
                    raise OSError('Owned provider cleanup failed')

        async def collection(_):
            return SourceCollection('example/tools', 'collection', 'Tools', ['example/first'])

        async def member(label):
            return ManagedSource('github', label, 'main', provider.revision)

        async def close_provider():
            assert completed == [True]
            assert all(task.done() for task in owned)
            assert all(not folder.exists() for folder in folders)
            closes.append(True)
            await original_close()

        def remove(path, *args, **kwargs):
            if Path(path).parent in (service.root / 'sources', service.root / 'downloads'):
                assert completed == [True]
                removing.set()
                assert remove_release.wait(5)
            return original_remove(path, *args, **kwargs)

        if operation == 'collection':
            monkeypatch.setattr(provider, 'resolve', collection)
            monkeypatch.setattr(provider, 'resolve_member', member, raising=False)
        monkeypatch.setattr(provider, stage, remote, raising=False)
        monkeypatch.setattr(provider, 'aclose', close_provider)
        monkeypatch.setattr(module.shutil, 'rmtree', remove)
        call = (service.prepare_update(scope, identity) if operation == 'update'
                else service.inspect_source(scope, operation))
        task = asyncio.create_task(call)
        closers = []
        try:
            await asyncio.wait_for(entered.wait(), 5)
            closers.append(asyncio.create_task(service.aclose()))
            await asyncio.wait_for(cleaning.wait(), 5)
            closers.append(asyncio.create_task(service.aclose()))
            for _ in range(2):
                closers[0].cancel()
                task.cancel()
                await asyncio.sleep(0)
            for call in (service.inspect_source(scope, 'late'),
                         service.prepare_update(scope, identity),
                         service.check_updates(scope, force=True)):
                with pytest.raises(RuntimeError, match='service is closed'):
                    await call
            assert not provider.closed and not task.done()
            assert all(not close.done() for close in closers)
            assert all(os.fstat(fd).st_size == 0 for fd in descriptors)
            release.set()
            if stage == 'materialize':
                assert await asyncio.to_thread(removing.wait, 5)
                for _ in range(2):
                    closers[0].cancel()
                    task.cancel()
                    await asyncio.sleep(0)
                assert not provider.closed and not task.done()
        finally:
            release.set()
            remove_release.set()
            results = await asyncio.gather(task, *closers, return_exceptions=True)
            if not completed:
                for fd in descriptors:
                    os.close(fd)
        assert completed == [True] and closes == [True]
        assert provider.closed and not service._operations
        assert all(child.done() for child in owned)
        assert all(not folder.exists() for folder in folders)
        for fd in descriptors:
            with pytest.raises(OSError):
                os.fstat(fd)
        if fail_cleanup:
            assert all(isinstance(result, OSError) for result in results), results
        else:
            assert isinstance(results[0], asyncio.CancelledError), results
            assert isinstance(results[1], asyncio.CancelledError), results
            assert results[2] is None, results
            await service.aclose()
            assert closes == [True]

    asyncio.run(run())


@pytest.mark.parametrize('stage', ['latest', 'materialize'])
def test_check_unconsumed_completed_provider_cleanup_error_propagates(setup, monkeypatch, stage):

    async def run():
        service, provider = setup
        scope = SkillScope()
        await install(service, scope)
        provider.revision = 'b' * 40
        entered, cleaning, release = (asyncio.Event() for _ in range(3))
        joined, join_release = asyncio.Event(), asyncio.Event()
        owned, folders, consumers = [], [], []
        original_join = module._cancel_and_join

        async def remote(*args):
            owned.append(asyncio.current_task())
            if stage == 'materialize':
                destination = args[1]
                destination.mkdir(parents=True)
                folders.append(destination)
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                raise OSError('Unconsumed provider cleanup failed')

        async def join(tasks, **kwargs):
            tasks = tuple(tasks)
            result = await original_join(tasks, **kwargs)
            if tasks and all(task.get_coro().__name__ == 'check' for task in tasks):
                consumers.extend(tasks)
                joined.set()
                await join_release.wait()
            return result

        monkeypatch.setattr(provider, stage, remote)
        monkeypatch.setattr(module, '_cancel_and_join', join)
        task = asyncio.create_task(service.check_updates(scope, force=True))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            await asyncio.wait_for(joined.wait(), 5)
            assert all(consumer.done() for consumer in consumers)
            owned[0].cancel()
            await asyncio.wait_for(cleaning.wait(), 5)
            release.set()
            result, = await asyncio.gather(*owned, return_exceptions=True)
            assert isinstance(result, OSError) and owned[0].done()
        finally:
            release.set()
            join_release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, OSError), result
        assert str(result) == 'Unconsumed provider cleanup failed'
        assert not service._checks and not service._closing_checks
        assert all(not folder.exists() for folder in folders)

    asyncio.run(run())


@pytest.mark.parametrize('stage', ['latest', 'materialize'])
def test_shared_provider_failure_is_translated_for_each_installation(setup, monkeypatch, stage):

    async def run():
        service, provider = setup
        scope = SkillScope()
        write_skill(provider.root, name='second')
        identities = [await install(service, scope),
                      await install(service, scope, name='second')]
        provider.revision = 'b' * 40
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def fail(*args):
            calls.append(args)
            entered.set()
            await release.wait()
            raise SkillManagementError('SOURCE_UNAVAILABLE', 'Shared remote failure')

        monkeypatch.setattr(provider, stage, fail)
        task = asyncio.create_task(service.check_updates(scope, identities, force=True))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.sleep(0)
            release.set()
            results = await task
            assert len(calls) == 1
            assert [result['installation_id'] for result in results] == identities
            assert all(result['remote_status'] == 'failed' for result in results)
            assert all(result['error']['code'] == 'SOURCE_UNAVAILABLE' for result in results)
            assert not list((service.root / 'checks').glob('*'))
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize('collection', [False, True])
@pytest.mark.parametrize('stage', ['before', 'download', 'conflict'])
def test_inspection_deleted_project_never_recreates_scope_gates(
        project_setup, monkeypatch, collection, stage):

    async def run():
        service, provider, manager, project, scope = project_setup
        entered, release = Event(), Event()
        original_download, original_conflict = provider.materialize, service._conflict

        async def resolve(_):
            return SourceCollection('example/tools', 'collection', 'Tools', ['example/first'])

        async def resolve_member(member):
            return ManagedSource('github', member, 'main', provider.revision)

        async def download(*args):
            entered.set()
            assert await asyncio.to_thread(release.wait, 5)
            return await original_download(*args)

        def conflict(*args):
            entered.set()
            assert release.wait(5)
            return original_conflict(*args)

        if collection:
            monkeypatch.setattr(provider, 'resolve', resolve)
            monkeypatch.setattr(provider, 'resolve_member', resolve_member, raising=False)
        if stage == 'download':
            monkeypatch.setattr(provider, 'materialize', download)
        elif stage == 'conflict':
            monkeypatch.setattr(service, '_conflict', conflict)
        else:
            await asyncio.to_thread(manager.delete, project.id)
        task = asyncio.create_task(service.inspect_source(scope, 'skills'))
        try:
            if stage != 'before':
                assert await asyncio.to_thread(entered.wait, 5)
                await asyncio.wait_for(asyncio.to_thread(manager.delete, project.id), 5)
            assert_project_absent(manager, project)
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, SkillManagementError), result
        assert result.code == 'PROJECT_NOT_FOUND'
        assert_project_absent(manager, project)
        assert not list((service.root / 'sources').glob('*'))

    asyncio.run(run())


@pytest.mark.parametrize('stage', ['before', 'latest', 'materialize', 'prepare'])
def test_prepare_update_deleted_project_never_recreates_scope_gates(
        project_setup, monkeypatch, stage):

    async def run():
        service, provider, manager, project, scope = project_setup
        identity = await install(service, scope)
        before = set((service.root / 'plans').glob('*'))
        entered, release = asyncio.Event(), asyncio.Event()
        original_io = module.complete_io

        async def pause(function, *args):
            if function.__name__ == 'prepare':
                entered.set()
                await release.wait()
            return await original_io(function, *args)

        if stage in ('latest', 'materialize'):
            original = getattr(provider, stage)

            async def remote(*args):
                entered.set()
                await release.wait()
                return await original(*args)

            monkeypatch.setattr(provider, stage, remote)
        elif stage == 'prepare':
            monkeypatch.setattr(module, 'complete_io', pause)
        else:
            await asyncio.to_thread(manager.delete, project.id)
        task = asyncio.create_task(service.prepare_update(scope, identity))
        try:
            if stage != 'before':
                await asyncio.wait_for(entered.wait(), 5)
                await asyncio.wait_for(asyncio.to_thread(manager.delete, project.id), 5)
            assert_project_absent(manager, project)
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, SkillManagementError), result
        assert result.code == 'PROJECT_NOT_FOUND'
        assert_project_absent(manager, project)
        assert not list((service.root / 'downloads').glob('*'))
        assert set((service.root / 'plans').glob('*')) == before

    asyncio.run(run())


async def local_operation(service, provider, scope, operation):
    """Build real inputs before installing concurrency or filesystem probes."""
    if operation == 'restore':
        plan = await prepare(service, provider, scope, 'restore')
        identity = plan.items[0].installation_id
        return lambda: service.prepare_restore(scope, identity)
    if operation == 'link':
        write_skill(service.tree(scope))
    preview = await service.inspect_source(scope, 'skills')
    candidate = preview.candidates[0].id
    if operation == 'link':
        return lambda: service.prepare_link(scope, 'sample', preview.id, candidate)
    if operation == 'install':
        return lambda: service.prepare_install(scope, preview.id, [candidate])
    plan = await service.prepare_install(scope, preview.id, [candidate])
    return lambda: service.apply_plan(plan.id, request_id='owned-local')


@pytest.mark.parametrize('operation', ['install', 'link', 'restore', 'apply'])
def test_closed_local_entrypoints_do_not_start_filesystem_work(setup, monkeypatch, operation):

    async def run():
        service, provider = setup
        call = await local_operation(service, provider, SkillScope(), operation)
        await service.aclose()
        touched = []

        def unexpected(*args, **kwargs):
            touched.append(args)
            pytest.fail('Closed entrypoint started filesystem work')

        monkeypatch.setattr(service, '_load', unexpected)
        monkeypatch.setattr(service, 'installation', unexpected)
        monkeypatch.setattr(service, '_project_lifecycle', unexpected)
        with pytest.raises(RuntimeError, match='service is closed'):
            await call()
        assert touched == [] and not service._operations

    asyncio.run(run())


@pytest.mark.parametrize('operation,cancel_first', [
    ('install', True), ('link', False), ('restore', True),
    ('apply-read', False), ('apply-commit', True)])
def test_local_transactions_join_real_io_before_close(
        setup, monkeypatch, operation, cancel_first):

    async def run():
        service, provider = setup
        scope = SkillScope()
        call = await local_operation(service, provider, scope, operation)
        entered, release = Event(), Event()
        closing = asyncio.Event()
        descriptors, completed, notices, progress = [], [], [], []
        service.on_change = notices.append
        original_copy = module.copy_content
        original_read = service._read_json
        original_write = module.atomic_write_json
        original_join = module._cancel_and_join
        original_close = provider.aclose

        def pause(path):
            fd = os.open(path, os.O_RDONLY)
            descriptors.append(fd)
            try:
                entered.set()
                assert release.wait(5)
                assert os.read(fd, 1)
                completed.append(True)
            finally:
                os.close(fd)

        def copy(src, dst):
            if not descriptors:
                pause(Path(src) / 'SKILL.md')
            return original_copy(src, dst)

        def read(path):
            if not descriptors:
                pause(path)
            return original_read(path)

        def write(path, data):
            if Path(path) == service._records_path(scope):
                pause(service.tree(scope) / 'sample/SKILL.md')
            return original_write(path, data)

        async def join(tasks, **kwargs):
            if asyncio.current_task().get_coro().__name__ == 'close':
                closing.set()
            return await original_join(tasks, **kwargs)

        async def close_provider():
            assert completed == [True]
            await original_close()

        if operation == 'apply-read':
            monkeypatch.setattr(service, '_read_json', read)
        elif operation == 'apply-commit':
            monkeypatch.setattr(module, 'atomic_write_json', write)
            # Capture the original public callback contract at commit completion.
            plan = next(p for p in (service.root / 'plans').glob('*'))
            call = lambda: service.apply_plan(
                plan.name, request_id='owned-local',
                on_progress=lambda *args: progress.append(args))
        else:
            monkeypatch.setattr(module, 'copy_content', copy)
        monkeypatch.setattr(module, '_cancel_and_join', join)
        monkeypatch.setattr(provider, 'aclose', close_provider)
        task = asyncio.create_task(call())
        closers = []
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            internal, = service._operations
            if cancel_first:
                task.cancel()
                await asyncio.sleep(0)
            closers.append(asyncio.create_task(service.aclose()))
            await asyncio.wait_for(closing.wait(), 5)
            closers.append(asyncio.create_task(service.aclose()))
            for _ in range(3):
                task.cancel()
                internal.cancel()
                closers[0].cancel()
                await asyncio.sleep(0)
            assert not task.done() and all(not close.done() for close in closers)
            assert not provider.closed and completed == []
            assert all(os.fstat(fd).st_size > 0 for fd in descriptors)
        finally:
            release.set()
            results = await asyncio.gather(task, *closers, return_exceptions=True)
            await service.aclose()
        assert isinstance(results[0], asyncio.CancelledError), results
        assert isinstance(results[1], asyncio.CancelledError), results
        assert results[2] is None, results
        assert completed == [True] and provider.closed and not service._operations
        for fd in descriptors:
            with pytest.raises(OSError):
                os.fstat(fd)
        if operation == 'apply-commit':
            assert notices == [scope]
            assert progress == []  # Cancelled transaction still commits, not progress.
            _, data = service._load('plans', plan.name)
            assert next(iter(data['results'].values()))['status'] == 'succeeded'
            assert len(service.installations(scope)) == 1
        elif operation == 'apply-read':
            assert notices == [] and not service.installations(scope)

    asyncio.run(run())


@pytest.mark.parametrize('operation', ['install', 'link', 'restore'])
@pytest.mark.parametrize('stage', ['before', 'queued'])
def test_local_prepare_rejects_deleted_project_before_any_gates(
        project_setup, monkeypatch, operation, stage):

    async def run():
        service, provider, manager, project, scope = project_setup
        call = await local_operation(service, provider, scope, operation)
        before = set((service.root / 'plans').glob('*'))
        entered, release = Event(), Event()
        original = service._project_lifecycle
        loop_thread = get_ident()
        gates = []

        @contextmanager
        def lifecycle(location):
            assert get_ident() != loop_thread
            entered.set()
            if stage == 'queued':
                assert release.wait(5)
            with original(location):
                yield

        @contextmanager
        def unexpected_gate(*args, **kwargs):
            gates.append(args)
            pytest.fail('Deleted project reached a source, records or tree gate')
            yield

        monkeypatch.setattr(service, '_project_lifecycle', lifecycle)
        monkeypatch.setattr(module, 'file_lock', unexpected_gate)
        monkeypatch.setattr(module, 'skill_read', unexpected_gate)
        if stage == 'before':
            await asyncio.to_thread(manager.delete, project.id)
        task = asyncio.create_task(call())
        try:
            if stage == 'queued':
                assert await asyncio.to_thread(entered.wait, 5)
                await asyncio.wait_for(asyncio.to_thread(manager.delete, project.id), 5)
            assert_project_absent(manager, project)
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await service.aclose()
        assert isinstance(result, SkillManagementError), result
        assert result.code == 'PROJECT_NOT_FOUND'
        assert gates == [] and not service._operations
        assert set((service.root / 'plans').glob('*')) == before
        assert_project_absent(manager, project)

    asyncio.run(run())


@pytest.mark.parametrize('operation', ['install', 'link', 'restore'])
def test_local_prepare_holds_lifecycle_from_reads_through_transaction(
        project_setup, monkeypatch, operation):

    async def run():
        service, provider, manager, project, scope = project_setup
        call = await local_operation(service, provider, scope, operation)
        entered, release, deleting = Event(), Event(), Event()
        original_lifecycle = service._project_lifecycle
        original_lock = module.file_lock
        original_copy = module.copy_content
        original_deleting = manager.deleting
        admitted, copied, reads = {}, [], []
        loop_thread = get_ident()

        @contextmanager
        def lifecycle(location):
            assert get_ident() != loop_thread
            with original_lifecycle(location):
                thread = get_ident()
                admitted[thread] = admitted.get(thread, 0) + 1
                try:
                    yield
                finally:
                    admitted[thread] -= 1

        @contextmanager
        def gate(path, *args, **kwargs):
            assert get_ident() != loop_thread and admitted.get(get_ident(), 0)
            reads.append(Path(path))
            with original_lock(path, *args, **kwargs):
                yield

        @contextmanager
        def delete_gate(identity):
            deleting.set()
            with original_deleting(identity) as live:
                yield live

        def copy(src, dst):
            assert admitted.get(get_ident(), 0)
            if not copied:
                entered.set()
                assert release.wait(5)
            result = original_copy(src, dst)
            copied.append(True)
            return result

        monkeypatch.setattr(service, '_project_lifecycle', lifecycle)
        monkeypatch.setattr(module, 'file_lock', gate)
        monkeypatch.setattr(module, 'copy_content', copy)
        monkeypatch.setattr(manager, 'deleting', delete_gate)
        task = asyncio.create_task(call())
        deletion = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            deletion = asyncio.create_task(asyncio.to_thread(manager.delete, project.id))
            assert await asyncio.to_thread(deleting.wait, 5)
            # Deletion is admitted but cannot complete while prepare owns the
            # lifecycle gate; the project must still exist.
            await asyncio.sleep(0.05)
            assert not deletion.done() and manager.get(project.id) is not None
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            if deletion is not None:
                await asyncio.wait_for(deletion, 5)
            await service.aclose()
        assert not isinstance(result, BaseException), result
        assert copied and reads and not any(admitted.values())
        assert_project_absent(manager, project)

    asyncio.run(run())


@pytest.mark.parametrize('operation,fail_cleanup,cancel', [
    ('source', False, False), ('source', True, True),
    ('collection', False, True), ('collection', True, False),
    ('install', False, False), ('replace', True, True),
    ('replace-update', False, True), ('replace-restore', True, False)])
def test_invalid_packages_join_strict_root_cleanup(
        setup, monkeypatch, operation, fail_cleanup, cancel):

    async def run():
        service, provider = setup
        scope = SkillScope()
        original_download = provider.materialize
        original_remove = module.shutil.rmtree
        entered, release = Event(), Event()
        closing = asyncio.Event()
        original_join = module._cancel_and_join
        folders, descriptors, removed = [], [], []

        async def join(tasks, **kwargs):
            if asyncio.current_task().get_coro().__name__ == 'close':
                closing.set()
            return await original_join(tasks, **kwargs)

        def invalidate(skill):
            (skill / 'unsupported').symlink_to('SKILL.md')

        async def download(source, destination):
            root = await original_download(source, destination)
            invalidate(root / 'sample')
            return root

        async def resolve(_):
            return SourceCollection('example/tools', 'collection', 'Tools', ['example/invalid'])

        async def resolve_member(member):
            return ManagedSource('github', member, 'main', provider.revision)

        if operation == 'replace-update':
            identity = await install(service, scope)
            provider.revision = 'b' * 40
            monkeypatch.setattr(provider, 'materialize', download)
            call = lambda: service.prepare_update(scope, identity)
            category = service.root / 'plans'
        elif operation == 'replace-restore':
            plan = await prepare(service, provider, scope, 'restore')
            identity = plan.items[0].installation_id
            backup = service.installation(scope, identity)['backup']
            invalidate(service.tree(scope).parent / 'skill-state' / 'backups' / backup['id'] / 'content')
            call = lambda: service.prepare_restore(scope, identity)
            category = service.root / 'plans'
        elif operation in ('install', 'replace'):
            if operation == 'replace':
                write_skill(service.tree(scope))
            preview = await service.inspect_source(scope, 'skills')
            folder, data = service._load('sources', preview.id)
            invalidate(folder / data['root'] / 'sample')
            candidate = preview.candidates[0].id
            call = (lambda: service.prepare_install(scope, preview.id, [candidate])) if (
                operation == 'install') else (
                lambda: service.prepare_link(scope, 'sample', preview.id, candidate))
            category = service.root / 'plans'
        else:
            monkeypatch.setattr(provider, 'materialize', download)
            if operation == 'collection':
                monkeypatch.setattr(provider, 'resolve', resolve)
                monkeypatch.setattr(provider, 'resolve_member', resolve_member, raising=False)
            call = lambda: service.inspect_source(scope, operation)
            category = service.root / 'sources'

        def remove(path, *args, **kwargs):
            folder = Path(path)
            if (folder.parent == category or folder.parent.parent == category) and folder.exists():
                folders.append(folder)
                fd = os.open(folder / 'cleanup-owned', os.O_CREAT | os.O_RDWR, 0o600)
                descriptors.append(fd)
                try:
                    os.write(fd, b'owned')
                    entered.set()
                    assert release.wait(5)
                finally:
                    os.close(fd)
                if fail_cleanup:
                    raise PermissionError('Cannot remove owned snapshot')
                result = original_remove(path, *args, **kwargs)
                removed.append(folder)
                return result
            return original_remove(path, *args, **kwargs)

        monkeypatch.setattr(module.shutil, 'rmtree', remove)
        monkeypatch.setattr(module, '_cancel_and_join', join)
        task = asyncio.create_task(call())
        close = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            internal, = service._operations
            if cancel:
                close = asyncio.create_task(service.aclose())
                await asyncio.wait_for(closing.wait(), 5)
                for _ in range(3):
                    task.cancel()
                    internal.cancel()
                    close.cancel()
                    await asyncio.sleep(0)
                assert not task.done() and not close.done() and not provider.closed
            assert all(folder.exists() for folder in folders)
            assert all(os.fstat(fd).st_size == 5 for fd in descriptors)
        finally:
            release.set()
            results = await asyncio.gather(task, *([close] if close else []), return_exceptions=True)
            # The close task may report the same strict cleanup failure.
            try:
                await service.aclose()
            except PermissionError:
                assert fail_cleanup
            except SkillManagementError as exc:
                assert not fail_cleanup and exc.code == 'INVALID_PACKAGE'
        try:
            if fail_cleanup:
                assert all(isinstance(result, PermissionError) for result in results), results
                assert all(str(result) == 'Cannot remove owned snapshot' for result in results)
                assert all(folder.exists() for folder in folders) and removed == []
            else:
                assert all(not folder.exists() for folder in folders)
                if operation == 'collection':
                    if cancel:
                        assert isinstance(results[0], asyncio.CancelledError), results
                    else:
                        assert results[0].candidates[0].error['code'] == 'INVALID_PACKAGE'
                else:
                    assert isinstance(results[0], SkillManagementError), results
                    assert results[0].code == 'INVALID_PACKAGE'
            assert not service._operations and provider.closed
            for fd in descriptors:
                with pytest.raises(OSError):
                    os.fstat(fd)
        finally:
            for folder in folders:
                if folder.exists():
                    original_remove(folder)

    asyncio.run(run())
