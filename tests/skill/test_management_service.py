"""Service commit provenance and cancellation ownership regressions."""
import asyncio
import gc
import os
import shutil
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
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


@pytest.mark.parametrize('kind', ['update', 'noop', 'link', 'link-replace', 'restore'])
@pytest.mark.parametrize('project', [False, True])
@pytest.mark.parametrize('managed_source', [False, True])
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


@pytest.mark.parametrize('kind', ['update', 'noop', 'link', 'link-replace', 'restore'])
@pytest.mark.parametrize('project', [False, True])
def test_replace_keeps_source_and_scope_locks_through_record_commit(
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
            trees = usage.scope_skill_trees(service.config, sources, scope.project_path)
            resources = [usage._gate(tree) for tree in trees]
            defaults = usage.scope_skill_trees(service.config, [], scope.project_path)
            resources.extend(tree.parent / 'skills.json' for tree in defaults)
            records_path = service._records_path(scope)
            original = module.atomic_write_json
            checked = []

            def probe(resource):
                with pytest.raises(TimeoutError):
                    with usage.file_lock(resource, timeout=0):
                        pass

            def write(path, data):
                if Path(path) == records_path:
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        for resource in resources:
                            pool.submit(probe, resource).result(5)
                    checked.append(True)
                return original(path, data)

            monkeypatch.setattr(module, 'atomic_write_json', write)
            result, = await service.apply_plan(
                plan.id, request_id='locked', local_changes_policy='replace')
            assert result.status == 'succeeded', result
            assert checked == [True]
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
    waiting = Event()
    worker = []
    attempts = []
    original_lock, original_read = usage.file_lock, usage.skill_read

    @contextmanager
    def observe_lock(resource):
        if worker and get_ident() == worker[0] and Path(resource) == usage._gate(source):
            waiting.set()
        with original_lock(resource, timeout=5):
            yield

    def probe_target():
        with original_lock(usage._gate(service.tree(scope)), timeout=0):
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:

        @contextmanager
        def observe_read(trees):
            if worker and get_ident() == worker[0]:
                attempts.append(set(trees))
                if len(attempts) == 2:
                    assert pool.submit(probe_target).result(5)
            with original_read(trees):
                yield

        def apply():
            worker.append(get_ident())
            return service._apply_item(plan.id, plan.items[0].id, 'replace', 'apply', False)

        monkeypatch.setattr(usage, 'file_lock', observe_lock)
        monkeypatch.setattr(usage, 'skill_read', observe_read)
        with original_lock(usage._gate(source)):
            future = pool.submit(apply)
            assert waiting.wait(5)
            service.config.add_source(str(new_source))
        result = future.result(10)
    assert result.error['code'] == 'PLAN_STALE'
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


@pytest.mark.parametrize('already_cancelling', [False, True])
@pytest.mark.parametrize('fail_cleanup', [False, True])
def test_collection_repeated_cancel_joins_real_descriptors_and_snapshot_removal(
        setup, monkeypatch, already_cancelling, fail_cleanup):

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
            assert all(child.cancelling() == 1 for child in owned.values())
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


@pytest.mark.parametrize('mutation', ['none', 'generation', 'removed'])
@pytest.mark.parametrize('project', [False, True])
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
