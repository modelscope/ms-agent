"""Lifecycle contracts: real files and transactions, deterministic upstream."""
import asyncio
import io
import json
import shutil
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from ms_agent.skill.management import (ManagedSource, SkillManagementError,
                                       SkillManagementService, SkillScope,
                                       SkillUseLease)
from ms_agent.skill.management.content import (copy_content, extract_archive,
                                               file_diff, manifest)


def write_skill(root, name='sample', text='First version'):
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: A sample skill\n---\n{text}\n')
    (path / 'asset.bin').write_bytes(b'\x00\xff\x01')
    return path


class Provider:

    def __init__(self, root):
        self.root = root
        self.revision = 'a' * 40
        self.downloads = 0
        self.fail = False

    async def resolve(self, source):
        return ManagedSource(
            'github',
            'example/skills',
            'main',
            self.revision,
            url='https://github.com/example/skills')

    async def latest(self, source):
        if self.fail:
            raise SkillManagementError('SOURCE_UNAVAILABLE', 'Offline')
        return replace(source, revision=self.revision)

    async def materialize(self, source, destination):
        self.downloads += 1
        shutil.copytree(self.root, destination)
        return destination

    async def aclose(self):
        pass


@pytest.mark.parametrize('crash', [False, True])
def test_physical_state_aliases_protect_across_processes(tmp_path, crash):
    import subprocess
    import sys
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage

    root = tmp_path / 'workspace'
    tree = root / 'outer/.ms_agent/skills'
    tree.mkdir(parents=True)
    physical = root / 'ordinary/state-data'
    physical.mkdir(parents=True)
    (tree.parent / 'skill-state').symlink_to(physical, target_is_directory=True)
    script = '''
import os, sys
from ms_agent.skill.management.usage import SkillUseLease
lease = SkillUseLease([sys.argv[1]])
lease.__enter__()
print(lease.files[0][0].resolve(), flush=True)
sys.stdin.readline()
if sys.argv[2] == 'True':
    os._exit(0)
lease.close()
'''
    with subprocess.Popen([sys.executable, '-c', script, str(tree), str(crash)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as process:
        try:
            path = Path(process.stdout.readline().strip())
            assert path.is_file()
            assert (tree, physical) in usage.managed_skill_state_aliases(root)
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                Workspace(root).delete(str(path.relative_to(root)))
            assert path.read_bytes() == b'1'
        finally:
            process.communicate('\n', timeout=10)
        assert process.returncode == 0
    assert usage.managed_skill_state_aliases(root) == set()
    Workspace(root).delete('ordinary')


@pytest.mark.parametrize('moved', ['state', 'readers', 'aliases'])
@pytest.mark.parametrize('cross_process', [False, True])
def test_lease_survives_physical_bookkeeping_moves(tmp_path, monkeypatch, moved,
                                                  cross_process):
    import os
    import subprocess
    import sys
    from contextlib import ExitStack
    from ms_agent.skill.management import usage

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    tree = tmp_path / 'workspace/.ms_agent/skills'
    tree.mkdir(parents=True)
    skill = write_skill(tree)
    if moved == 'aliases':
        state = tree.parent / 'skill-state'
        physical = tmp_path / 'physical-state'
        physical.mkdir()
        state.symlink_to(physical, target_is_directory=True)
    with ExitStack() as stack:
        process = None
        if cross_process:
            script = '''
import os, sys
from ms_agent.skill.management.usage import SkillUseLease
lease = SkillUseLease([sys.argv[1]])
lease.__enter__()
print(lease.files[0][0], flush=True)
sys.stdin.readline()
print(os.fstat(lease.files[0][1]).st_ino, flush=True)
sys.stdin.readline()
lease.close()
'''
            process = stack.enter_context(subprocess.Popen(
                [sys.executable, '-c', script, str(tree)], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, text=True))
            path = Path(process.stdout.readline().strip())
        else:
            lease = stack.enter_context(SkillUseLease([tree]))
            path, fd = lease.files[0]
        source = {'state': tree.parent / 'skill-state',
                  'readers': path.parent,
                  'aliases': usage._alias_directory()}[moved]
        relocated = tmp_path / 'relocated'
        source.rename(relocated)
        actual = relocated / path.relative_to(source) if moved != 'aliases' else path
        try:
            assert actual.is_file()
            if process is not None:
                process.stdin.write('\n')
                process.stdin.flush()
                assert int(process.stdout.readline()) == actual.stat().st_ino
            else:
                assert os.fstat(fd).st_ino == actual.stat().st_ino
            with pytest.raises(SkillManagementError) as error:
                with usage.skill_mutation(tree):
                    shutil.rmtree(skill)
            assert error.value.code == 'SKILL_BUSY'
            assert skill.is_dir()
        finally:
            if process is not None:
                process.communicate('\n', timeout=10)
                assert process.returncode == 0
    with usage.skill_mutation(tree):
        shutil.rmtree(skill)
    assert not skill.exists()


@pytest.mark.parametrize('owner', ['turn-lock', 'lease', 'agent'])
def test_turn_lock_cleanup_timeout_releases_lock_and_descriptors(tmp_path,
                                                                monkeypatch,
                                                                owner):
    import os
    from contextlib import contextmanager
    from ms_agent.skill.management import usage

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    tree = tmp_path / 'workspace/.ms_agent/skills'
    tree.mkdir(parents=True)
    physical = tmp_path / 'physical'
    physical.mkdir()
    (tree.parent / 'skill-state').symlink_to(physical, target_is_directory=True)
    lease = SkillUseLease([tree])
    lease.__enter__()
    descriptors = [fd for _, fd in (*lease.files, *lease.aliases,
                                    *lease.ownerships)]
    lock = usage.SkillTurnLock()
    asyncio.run(lock.acquire())
    if owner == 'turn-lock':
        lock.skill_lease = lease
    original = usage.file_lock

    @contextmanager
    def fail_index(resource, *args, **kwargs):
        if Path(resource).name == 'index-gate':
            raise TimeoutError('Injected index-gate contention')
        with original(resource, *args, **kwargs):
            yield

    monkeypatch.setattr(usage, 'file_lock', fail_index)
    if owner == 'lease':
        usage.close_skill_lease(lease)
    elif owner == 'agent':
        from types import SimpleNamespace
        from ms_agent.agent.llm_agent import LLMAgent

        agent = SimpleNamespace(_skill_usage=lease)
        LLMAgent._release_skill_usage(agent)
        assert agent._skill_usage is None
    lock.release()
    assert not lock.locked()
    assert lock.skill_lease is None
    assert lease.files == lease.aliases == lease.ownerships == []
    for fd in descriptors:
        with pytest.raises(OSError):
            os.fstat(fd)
    monkeypatch.setattr(usage, 'file_lock', original)
    with usage.skill_mutation(tree):
        pass
    assert not list(usage._ownership_directory().glob('*.json'))
    assert not list(usage._alias_directory().glob('*.json'))


def test_ordinary_writes_do_not_traverse_workspace(tmp_path, monkeypatch):
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage

    def traverse(*args, **kwargs):
        pytest.fail('Ordinary writes must not traverse the workspace')

    monkeypatch.setattr(usage.os, 'walk', traverse)
    monkeypatch.setattr(Path, 'rglob', traverse)
    workspace = Workspace(tmp_path / 'workspace')
    workspace.write_file('notes.txt', 'text')
    assert workspace.read_file('notes.txt') == 'text'


@pytest.mark.parametrize('operation', ['write', 'delete'])
def test_lease_alias_admitted_during_workspace_lock_is_rechecked(tmp_path, monkeypatch, operation):
    from contextlib import contextmanager
    from ms_agent.project.workspace import Workspace

    workspace = Workspace(tmp_path / 'workspace')
    tree = workspace.root / 'outer/.ms_agent/skills'
    tree.mkdir(parents=True)
    physical = workspace.root / 'ordinary/state-data'
    physical.mkdir(parents=True)
    (tree.parent / 'skill-state').symlink_to(physical, target_is_directory=True)
    original = workspace.write_lock

    @contextmanager
    def admit():
        with original(), SkillUseLease([tree]) as lease:
            try:
                yield
            finally:
                assert lease.files[0][0].read_bytes() == b'1'

    monkeypatch.setattr(workspace, 'write_lock', admit)
    error = PermissionError if operation == 'write' else SkillManagementError
    with pytest.raises(error):
        if operation == 'write':
            workspace.write_file('ordinary/state-data/new.txt', 'not admitted')
        else:
            workspace.delete('ordinary')
    assert not (physical / 'new.txt').exists()
    assert physical.is_dir()


def test_alias_registration_failure_closes_owned_state(tmp_path, monkeypatch):
    from ms_agent.skill.management import usage

    tree = tmp_path / 'ordinary/skills'
    lease = SkillUseLease([tree])
    original = usage.os.open

    def fail(path, flags, *args):
        if str(path).endswith('.lease'):
            raise OSError('lease failed')
        return original(path, flags, *args)

    monkeypatch.setattr(usage.os, 'open', fail)
    with pytest.raises(OSError, match='lease failed'):
        lease.__enter__()
    assert lease.files == lease.aliases == []
    assert not list(usage._alias_directory().glob('*.json'))


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
def test_external_state_alias_preserves_older_lease(tmp_path, internal):
    import os
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage

    root = tmp_path / 'workspace'
    tree = root / 'nested' / internal / 'skills'
    skill = tree / 'demo/SKILL.md'
    skill.parent.mkdir(parents=True)
    skill.write_text('original')
    first = tmp_path / 'first-state'
    second = tmp_path / 'second-state'
    first.mkdir()
    second.mkdir()
    state = tree.parent / 'skill-state'
    state.symlink_to(first, target_is_directory=True)
    workspace = Workspace(root)
    with SkillUseLease([tree]) as lease:
        path, fd = lease.files[0]
        state.unlink()
        state.symlink_to(second, target_is_directory=True)
        assert (tree, first) in usage.managed_skill_state_aliases(root)
        with pytest.raises(SkillManagementError) as error:
            workspace.delete(str(skill.relative_to(root)))
        assert error.value.code == 'SKILL_BUSY'
        assert skill.read_text() == 'original'
        assert path.read_bytes() == b'1'
        assert os.fstat(fd).st_ino == path.stat().st_ino
    assert not path.exists()
    workspace.delete(str(skill.relative_to(root)))


def test_alias_snapshot_skips_locked_ownership_byte(tmp_path, monkeypatch):
    import os
    from ms_agent.skill.management import usage

    tree = tmp_path / 'ordinary/skills'
    with SkillUseLease([tree]):
        original = os.fdopen
        offsets = []

        def read(fd, *args, **kwargs):
            offsets.append(os.lseek(fd, 0, os.SEEK_CUR))
            return original(fd, *args, **kwargs)

        monkeypatch.setattr(usage.os, 'fdopen', read)
        assert (tree, tree.parent / 'skill-state') in usage.managed_skill_state_aliases(tmp_path)
        assert offsets == [1, 1]


def test_alias_cleanup_serializes_with_index_snapshot(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from ms_agent.skill.management import usage

    tree = tmp_path / 'outer/.ms_agent/skills'
    tree.mkdir(parents=True)
    state = tree.parent / 'skill-state'
    first = tmp_path / 'first-state'
    second = tmp_path / 'second-state'
    first.mkdir()
    second.mkdir()
    state.symlink_to(first, target_is_directory=True)
    lease = SkillUseLease([tree])
    lease.__enter__()
    path, _ = lease.files[0]
    alias, alias_fd = lease.aliases[0]
    state.unlink()
    state.symlink_to(second, target_is_directory=True)
    original_lock, original_close = usage.file_lock, usage.os.close
    locked = False

    @contextmanager
    def index_lock(resource, *args, **kwargs):
        nonlocal locked
        with original_lock(resource, *args, **kwargs):
            if Path(resource).name == 'index-gate':
                locked = True
            try:
                yield
            finally:
                locked = False

    def close(fd):
        if fd == alias_fd:
            assert locked
        original_close(fd)

    monkeypatch.setattr(usage, 'file_lock', index_lock)
    monkeypatch.setattr(usage.os, 'close', close)
    try:
        lease.close()
    finally:
        monkeypatch.setattr(usage.os, 'close', original_close)
        lease.close()
    assert not path.exists()
    assert not alias.exists()
    assert list(second.iterdir()) == []


@pytest.mark.parametrize('contention', [False, True],
                         ids=['injected', 'cross-thread'])
def test_close_index_lock_timeout_preserves_alias_for_retry(
        tmp_path, monkeypatch, contention):
    import errno
    import os
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack, contextmanager
    from ms_agent.skill.management import usage

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    tree = tmp_path / 'workspace/.ms_agent/skills'
    tree.mkdir(parents=True)
    physical = tmp_path / 'physical-state'
    physical.mkdir()
    state = tree.parent / 'skill-state'
    state.symlink_to(physical, target_is_directory=True)
    lease = SkillUseLease([tree])
    lease.__enter__()
    assert len(lease.files) == len(lease.aliases) == 1
    path, reader_fd = lease.files[0]
    alias, alias_fd = lease.aliases[0]
    contents = alias.read_bytes()
    index_gate = alias.parent / 'index-gate'
    original_lock, original_close = usage.file_lock, usage.os.close
    entered, release = threading.Event(), threading.Event()
    alias_closes = []
    fail_once = True

    @contextmanager
    def index_lock(resource, *args, **kwargs):
        nonlocal fail_once
        if Path(resource) == index_gate and fail_once:
            fail_once = False
            if not contention:
                raise TimeoutError('Injected timeout locking index-gate')
            kwargs['timeout'] = 0.01
        with original_lock(resource, *args, **kwargs):
            yield

    def close(fd):
        if fd == alias_fd:
            alias_closes.append(fd)
        original_close(fd)

    def hold_index():
        with original_lock(index_gate):
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(usage, 'file_lock', index_lock)
    monkeypatch.setattr(usage.os, 'close', close)
    with ExitStack() as stack:
        holder = None
        try:
            if contention:
                pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
                holder = pool.submit(hold_index)
                assert entered.wait(2)
            with pytest.raises(TimeoutError, match='index-gate'):
                lease.close()
            assert lease.files == []
            assert not path.exists()
            with pytest.raises(OSError) as error:
                os.fstat(reader_fd)
            assert error.value.errno == errno.EBADF
            assert alias.is_file()
            assert alias.read_bytes() == contents
            assert os.fstat(alias_fd).st_ino == alias.stat().st_ino
            assert alias_closes == []
            assert lease.aliases == [(alias, alias_fd)]
            assert state.is_symlink() and state.resolve() == physical

            release.set()
            if holder is not None:
                holder.result(2)
            lease.close()
            assert lease.files == lease.aliases == []
            assert not alias.exists()
            assert alias_closes == [alias_fd]
            with pytest.raises(OSError) as error:
                os.fstat(alias_fd)
            assert error.value.errno == errno.EBADF
            lease.close()
            assert alias_closes == [alias_fd]
        finally:
            release.set()
            if holder is not None:
                holder.result(2)
            monkeypatch.setattr(usage, 'file_lock', original_lock)
            lease.close()
            # Clean up the leaked descriptor even when the regression fails.
            if not alias_closes:
                original_close(alias_fd)
            alias.unlink(missing_ok=True)


def test_nested_workspace_write_lock_preserves_admission_order(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event, get_ident
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage

    workspace = Workspace(tmp_path / 'workspace')
    source = tmp_path / 'imported.txt'
    source.write_text('imported')
    attempted, admitted = Event(), Event()
    owner = get_ident()
    original = usage.skill_admission

    @contextmanager
    def observe():
        worker = get_ident() != owner
        if worker:
            attempted.set()
        with original():
            if worker:
                admitted.set()
            yield

    monkeypatch.setattr(usage, 'skill_admission', observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with workspace.write_lock():
            write = pool.submit(workspace.write_file, 'worker.txt', 'worker')
            assert attempted.wait(5)
            assert not admitted.wait(0.05)
            workspace.import_path(str(source))
            assert workspace.read_file('imported.txt') == 'imported'
        write.result(timeout=5)
    assert workspace.read_file('worker.txt') == 'worker'


@pytest.mark.parametrize('target', ['home', 'ancestor', 'locks', 'locks-ancestor', 'lock-file'])
@pytest.mark.parametrize('linked', [False, True])
def test_workspace_preserves_admission_lock_storage(tmp_path, monkeypatch, target, linked):
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage

    workspace = Workspace(tmp_path / 'workspace')
    home = workspace.root / 'ordinary/admission'
    home.mkdir(parents=True)
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(usage, '_admission_directory', lambda: home)
    if linked:
        physical = workspace.root / 'other/lock-data'
        physical.mkdir(parents=True)
        (home / '.locks').symlink_to(physical, target_is_directory=True)
    with usage.skill_admission():
        locks = (home / '.locks').resolve()
        path = next(locks.glob('*.lock'))
        inode = path.stat().st_ino
        targets = {'home': home, 'ancestor': home.parent, 'locks': locks,
                   'locks-ancestor': locks.parent, 'lock-file': path}
        with pytest.raises(PermissionError, match='Reserved Skill state'):
            workspace.delete(str(targets[target].relative_to(workspace.root)))
        assert path.stat().st_ino == inode
        workspace.write_file('notes.txt', 'writable')
    assert workspace.read_file('notes.txt') == 'writable'


def test_checks_do_not_merge_native_and_mirrored_modelscope_repositories(
        tmp_path):
    roots = {}
    for label in ('native', 'mirrored'):
        roots[label] = tmp_path / label
        write_skill(roots[label], name=label)

    class RegistryProvider(Provider):

        async def resolve(self, label):
            return ManagedSource(
                'modelscope',
                'owner/sample',
                'master',
                'a' * 40,
                registry_id='owner/sample'
                if label == 'native' else '@owner/sample')

        async def latest(self, source):
            return replace(
                source,
                revision=('b' if source.registry_id.startswith('@') else 'c')
                * 40)

        async def materialize(self, source, destination):
            label = 'mirrored' if source.registry_id.startswith(
                '@') else 'native'
            shutil.copytree(roots[label], destination)
            return destination

    async def run():
        service = SkillManagementService(
            str(tmp_path / 'home'), RegistryProvider(tmp_path))
        scope = SkillScope()
        try:
            for label in ('native', 'mirrored'):
                preview = await service.inspect_source(scope, label)
                plan = await service.prepare_install(
                    scope, preview.id, [preview.candidates[0].id])
                result = await service.apply_plan(plan.id, request_id=label)
                assert result[0].status == 'succeeded'
                (roots[label] / label / 'SKILL.md').write_text(
                    f'---\nname: {label}\ndescription: Updated\n---\nSecond version'
                )
            result = await service.check_updates(scope, force=True)
            assert len(result) == 2
            assert {row['remote_status'] for row in result} == {'available'}
            assert {row['latest']['revision']
                    for row in result} == {'b' * 40, 'c' * 40}
        finally:
            await service.aclose()

    asyncio.run(run())


@pytest.fixture
def setup(tmp_path, monkeypatch):
    upstream = tmp_path / 'upstream'
    write_skill(upstream)
    monkeypatch.setattr(
        'ms_agent.config.skills_manager.global_standard_skills_tree',
        lambda: tmp_path / 'empty')
    provider = Provider(upstream)
    service = SkillManagementService(str(tmp_path / 'home'), provider)
    return service, provider, SkillScope()


async def install(service, scope):
    preview = await service.inspect_source(
        scope, 'https://github.com/example/skills')
    plan = await service.prepare_install(scope, preview.id,
                                         [x.id for x in preview.candidates])
    result = await service.apply_plan(plan.id, request_id='install')
    assert all(x.status == 'succeeded' for x in result), result
    return result


def test_install_update_restore_preserves_binary_disabled_and_local_customization(
        setup):

    async def run():
        service, provider, scope = setup
        identity = (await install(service, scope))[0].installation_id
        target = service.tree(scope) / 'sample'
        assert (target / 'asset.bin').read_bytes() == b'\x00\xff\x01'
        service.config.set_skill_enabled('sample', False)
        (target / 'team.md').write_text('Local rules')
        write_skill(provider.root, text='Second version')
        provider.revision = 'b' * 40
        checked = await service.check_updates(scope, force=True)
        assert checked[0]['remote_status'] == 'available'
        assert checked[0]['local_status'] == 'modified'
        plan = await service.prepare_update(scope, identity)
        assert any(x.path == 'team.md' and x.kind == 'removed'
                   for x in plan.items[0].changes)
        blocked = await service.apply_plan(plan.id, request_id='blocked')
        assert blocked[0].error['code'] == 'LOCAL_MODIFIED'
        result = await service.apply_plan(
            plan.id, request_id='confirmed', local_changes_policy='replace')
        assert result[0].status == 'succeeded'
        assert not (target / 'team.md').exists()
        assert 'sample' in service.config.load_global()['disabled']
        restored = await service.prepare_restore(scope, identity)
        result = await service.apply_plan(restored.id, request_id='restore')
        assert result[0].status == 'succeeded'
        assert (target / 'team.md').read_text() == 'Local rules'
        assert service.installation(
            scope, identity)['update']['local_status'] == 'modified'
        assert 'sample' in service.config.load_global()['disabled']

    asyncio.run(run())


def test_install_multi_select_and_partial_conflict_retry(setup):

    async def run():
        service, provider, scope = setup
        write_skill(provider.root, 'second')
        preview = await service.inspect_source(scope, 'source')
        plan = await service.prepare_install(
            scope, preview.id, [x.id for x in preview.candidates])
        write_skill(service.tree(scope), 'second', 'Existing user content')
        results = await service.apply_plan(plan.id, request_id='batch')
        assert [x.status for x in results] == ['succeeded', 'failed']
        assert results[1].error['code'] == 'NAME_CONFLICT'
        assert 'Existing user content' in (service.tree(scope)
                                           / 'second/SKILL.md').read_text()
        shutil.rmtree(service.tree(scope) / 'second')
        retry = await service.apply_plan(plan.id, request_id='retry')
        assert all(x.status == 'succeeded' for x in retry)
        assert retry[0].installation_id == results[0].installation_id
        assert len(service.installations(scope)) == 2

    asyncio.run(run())


def test_apply_notifies_once_per_commit_before_progress_outside_content_locks(
        setup):
    from concurrent.futures import ThreadPoolExecutor
    from ms_agent.utils.file_lock import file_lock

    async def run():
        service, provider, scope = setup
        write_skill(provider.root, 'second')
        preview = await service.inspect_source(scope, 'source')
        plan = await service.prepare_install(
            scope, preview.id, [x.id for x in preview.candidates])
        notifications = []
        progress = []

        def changed(changed_scope):
            assert changed_scope == scope

            def read_committed():
                gate = service.tree(scope).parent / 'skill-state/content-gate'
                # A different thread cannot hide held locks through reentrancy.
                with file_lock(gate, timeout=0), file_lock(
                        service._records_path(scope), timeout=0):
                    records = service.installations(scope)
                    for row in records.values():
                        assert manifest(service.tree(scope)
                                        / row['runtime_skill_id'])[0] == (
                                            row['installed']['content_digest'])
                    return len(records)

            with ThreadPoolExecutor(max_workers=1) as executor:
                notifications.append(executor.submit(read_committed).result(5))

        def save_progress(results, total):
            assert notifications == list(range(1, len(results) + 1))
            assert total == 2
            progress.append(len(results))

        service.on_change = changed
        results = await service.apply_plan(
            plan.id, request_id='batch', on_progress=save_progress)
        assert all(x.status == 'succeeded' for x in results)
        assert notifications == [1, 2]
        assert progress == [1, 2]
        assert await service.apply_plan(plan.id, request_id='replay') == results
        assert notifications == [1, 2]

    asyncio.run(run())


def test_progress_failure_does_not_interrupt_commits_or_receipts(
        setup, monkeypatch):

    async def run():
        from ms_agent.skill.management import service as module
        service, provider, scope = setup
        write_skill(provider.root, 'second')
        preview = await service.inspect_source(scope, 'source')
        plan = await service.prepare_install(scope, preview.id,
                                             [x.id for x in preview.candidates])
        notifications, warnings = [], []
        service.on_change = notifications.append
        monkeypatch.setattr(module.logger, 'warning',
                            lambda *args, **kwargs: warnings.append(args))

        def fail_progress(results, total):
            assert total == 2 and results[-1].status == 'succeeded'
            raise OSError('Progress persistence failed')

        results = await service.apply_plan(
            plan.id, request_id='first', on_progress=fail_progress)
        assert [x.status for x in results] == ['succeeded', 'succeeded']
        assert notifications == [scope, scope]
        assert len(warnings) == 2
        assert all(args[1] == 'on_progress' for args in warnings)
        assert len(service.installations(scope)) == 2
        receipt = service._directory('plans', plan.id) / 'record.json'
        assert all(x['status'] == 'succeeded' for x in
                   service._read_json(receipt)['results'].values())
        assert await service.apply_plan(plan.id, request_id='retry') == results
        assert notifications == [scope, scope]

    asyncio.run(run())


@pytest.mark.parametrize('lose_receipt', [False, True])
def test_change_callback_failure_preserves_success_and_idempotent_retry(
        setup, monkeypatch, lose_receipt):

    async def run():
        from ms_agent.skill.management import service as module
        service, provider, scope = setup
        write_skill(provider.root, 'second')
        preview = await service.inspect_source(scope, 'source')
        plan = await service.prepare_install(scope, preview.id,
                                             [x.id for x in preview.candidates])
        receipt = service._directory('plans', plan.id) / 'record.json'
        write = module.atomic_write_json
        notifications, warnings = [], []

        def changed(changed_scope):
            notifications.append(changed_scope)
            raise RuntimeError('Observer failed')

        def fail_receipt(path, data):
            if lose_receipt and Path(path) == receipt and 'results' in data:
                raise OSError('Lost receipt')
            return write(path, data)

        service.on_change = changed
        monkeypatch.setattr(module, 'atomic_write_json', fail_receipt)
        monkeypatch.setattr(module.logger, 'warning',
                            lambda *args, **kwargs: warnings.append(args))
        if lose_receipt:
            with pytest.raises(OSError, match='Lost receipt'):
                await service.apply_plan(plan.id, request_id='first')
            assert notifications == [scope]
            assert 'results' not in service._read_json(receipt)
        else:
            results = await service.apply_plan(plan.id, request_id='first')
            assert all(x.status == 'succeeded' for x in results)
            assert notifications == [scope, scope]
            assert all(x['status'] == 'succeeded' for x in
                       service._read_json(receipt)['results'].values())
        assert all(args[1] == 'on_change' for args in warnings)
        assert len(warnings) == len(notifications)
        before = service.installations(scope)
        monkeypatch.setattr(module, 'atomic_write_json', write)
        retry = await service.apply_plan(plan.id, request_id='retry')
        assert all(x.status == 'succeeded' for x in retry)
        for identity, row in before.items():
            assert service.installation(scope, identity) == row
        assert len(service.installations(scope)) == 2
        notices = len(notifications)
        assert await service.apply_plan(plan.id, request_id='replay') == retry
        assert len(notifications) == notices

    asyncio.run(run())


def test_preview_pins_download_and_local_edit_invalidates_confirmation(setup):

    async def run():
        service, provider, scope = setup
        identity = (await install(service, scope))[0].installation_id
        write_skill(provider.root, text='Previewed version')
        plan = await service.prepare_update(scope, identity)
        write_skill(provider.root, text='New upstream after preview')
        assert (await
                service.apply_plan(plan.id,
                                   request_id='pin'))[0].status == 'succeeded'
        path = service.tree(scope) / 'sample/SKILL.md'
        assert 'Previewed version' in path.read_text()
        plan = await service.prepare_update(scope, identity)
        path.write_text(path.read_text() + '\nConcurrent edit')
        result = await service.apply_plan(
            plan.id, request_id='stale', local_changes_policy='replace')
        assert result[0].error['code'] == 'PLAN_STALE'
        assert 'Concurrent edit' in path.read_text()

    asyncio.run(run())


def test_update_busy_while_read_lease_and_works_after_release(setup):

    async def run():
        service, provider, scope = setup
        identity = (await install(service, scope))[0].installation_id
        write_skill(provider.root, text='Update')
        provider.revision = 'b' * 40
        plan = await service.prepare_update(scope, identity)
        with SkillUseLease([service.tree(scope)]):
            result = await service.apply_plan(plan.id, request_id='busy')
            assert result[0].error['code'] == 'SKILL_BUSY'
            assert (await service.check_updates(
                scope, force=True))[0]['remote_status'] == 'available'
        assert (await
                service.apply_plan(plan.id,
                                   request_id='idle'))[0].status == 'succeeded'

    asyncio.run(run())


def test_source_check_reuses_download_and_ignores_other_skill_change(setup):

    async def run():
        service, provider, scope = setup
        write_skill(provider.root, 'second')
        await install(service, scope)
        before = provider.downloads
        write_skill(provider.root, 'second', 'Changed')
        provider.revision = 'b' * 40
        result = await service.check_updates(scope, force=True)
        assert sorted(x['remote_status']
                      for x in result) == ['available', 'current']
        assert provider.downloads == before + 1
        provider.fail = True
        result = await service.check_updates(scope, force=True)
        assert all(x['remote_status'] == 'failed' for x in result)
        assert any(x['last_known_status'] == 'available' for x in result)

    asyncio.run(run())


def test_project_scope_and_new_target_are_bound_to_plan(setup, tmp_path):

    async def run():
        service, provider, _ = setup
        scope = SkillScope(str(tmp_path / 'project'))
        preview = await service.inspect_source(scope, 'source')
        with pytest.raises(SkillManagementError, match='location changed'):
            await service.prepare_install(SkillScope(), preview.id,
                                          [preview.candidates[0].id])
        result = await install(service, scope)
        assert (service.tree(scope) / 'sample/SKILL.md').is_file()
        assert not service.installations(SkillScope())
        assert result[0].installation_id in service.installations(scope)

    asyncio.run(run())


def test_damaged_and_future_records_are_not_reset(setup):
    service, _, scope = setup
    path = service._records_path(scope)
    path.parent.mkdir(parents=True)
    for content in ('{broken', '{"schema_version":99,"installations":{}}'):
        path.write_text(content)
        with pytest.raises(SkillManagementError):
            service.installations(scope)
        assert path.read_text() == content


@pytest.mark.parametrize(
    'name',
    ['../escape', '/escape', 'a/../../escape', 'a\\escape', 'C:/escape'])
def test_archive_paths_rejected(tmp_path, name):
    archive = tmp_path / 'source.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr(name, 'unsafe')
    with pytest.raises(SkillManagementError):
        extract_archive(archive, tmp_path / 'unpack')


def test_fingerprint_covers_binary_hidden_user_files_and_exec_bits(tmp_path):
    skill = write_skill(tmp_path)
    baseline = manifest(skill)[0]
    (skill / '__pycache__').mkdir()
    (skill / '__pycache__/ignored.pyc').write_bytes(b'cache')
    assert manifest(skill)[0] == baseline
    (skill / '.user-notes').write_text('keep')
    assert manifest(skill)[0] != baseline
    (skill / '.user-notes').unlink()
    (skill / 'asset.bin').write_bytes(b'\x00\xfe\x01')
    assert manifest(skill)[0] != baseline
    (skill / 'asset.bin').write_bytes(b'\x00\xff\x01')
    previous = tmp_path / 'previous'
    copy_content(skill, previous)
    (skill / 'SKILL.md').chmod(0o755)
    assert manifest(skill)[0] != baseline
    assert file_diff(
        previous, skill,
        'SKILL.md')['diff'] == ('old mode 100644\nnew mode 100755')


def test_unchanged_revision_avoids_archive_download(setup):

    async def run():
        service, provider, scope = setup
        await install(service, scope)
        count = provider.downloads
        assert (await service.check_updates(
            scope, force=True))[0]['remote_status'] == 'current'
        assert provider.downloads == count

    asyncio.run(run())


@pytest.mark.parametrize('same', [True, False])
def test_link_legacy_skill_requires_explicit_replace_and_restores_unknown_baseline(
        setup, same):

    async def run():
        service, provider, scope = setup
        tree = service.tree(scope)
        write_skill(
            tree,
            text='First version' if same else 'Local custom instructions')
        original = manifest(tree / 'sample')[0]
        inode = (tree / 'sample').stat().st_ino
        preview = await service.inspect_source(scope, 'source')
        plan = await service.prepare_link(scope, 'sample', preview.id,
                                          preview.candidates[0].id)
        result = await service.apply_plan(plan.id, request_id='link')
        if same:
            assert result[0].status == 'succeeded'
            assert (tree / 'sample').stat().st_ino == inode
            assert not service.installation(
                scope, result[0].installation_id).get('backup')
        else:
            assert result[0].error['code'] == 'BASELINE_UNKNOWN'
            assert not service.installations(scope)
            result = await service.apply_plan(
                plan.id,
                request_id='replace-link',
                local_changes_policy='replace')
            assert result[0].status == 'succeeded'
            restore = await service.prepare_restore(scope,
                                                    result[0].installation_id)
            assert (await service.apply_plan(
                restore.id, request_id='restore'))[0].status == 'succeeded'
            assert manifest(tree / 'sample')[0] == original
            assert service._local_state(
                scope, service.installation(
                    scope, result[0].installation_id))[0] == 'unknown'

    asyncio.run(run())


@pytest.mark.parametrize('failure', ['rename', 'records'])
def test_failed_commit_restores_files_and_records_then_can_retry(
        setup, monkeypatch, failure):

    async def run():
        service, provider, scope = setup
        identity = (await install(service, scope))[0].installation_id
        original = service.installation(scope, identity)
        original_hash = manifest(service.tree(scope) / 'sample')[0]
        notifications = []
        service.on_change = notifications.append
        write_skill(provider.root, text='Second version')
        plan = await service.prepare_update(scope, identity)
        from ms_agent.skill.management import service as module
        write = module.atomic_write_json
        rename = Path.rename
        armed = True

        def failing_write(path, data, *args, **kwargs):
            nonlocal armed
            if armed and Path(path) == service._records_path(scope):
                armed = False
                raise OSError('Injected record write failure')
            return write(path, data, *args, **kwargs)

        def failing_rename(path, target):
            nonlocal armed
            if armed and path.name == 'incoming':
                armed = False
                raise OSError('Injected rename failure')
            return rename(path, target)

        monkeypatch.setattr(module, 'atomic_write_json',
                            failing_write if failure == 'records' else write)
        monkeypatch.setattr(Path, 'rename',
                            failing_rename if failure == 'rename' else rename)
        assert (await
                service.apply_plan(plan.id,
                                   request_id='failure'))[0].status == 'failed'
        assert service.installation(scope, identity) == original
        assert manifest(service.tree(scope) / 'sample')[0] == original_hash
        assert notifications == []
        assert (await service.apply_plan(
            plan.id, request_id='retry'))[0].status == 'succeeded'
        assert notifications == [scope]

    asyncio.run(run())


def test_install_retry_after_lost_receipt_does_not_duplicate(
        setup, monkeypatch):

    async def run():
        service, _, scope = setup
        preview = await service.inspect_source(scope, 'source')
        plan = await service.prepare_install(scope, preview.id,
                                             [preview.candidates[0].id])
        from ms_agent.skill.management import service as module
        write = module.atomic_write_json
        receipt = service._directory('plans', plan.id) / 'record.json'
        notifications = []
        service.on_change = notifications.append

        def fail_receipt(path, data, *args, **kwargs):
            if Path(path) == receipt and 'results' in data:
                raise OSError('Lost acknowledgement')
            return write(path, data, *args, **kwargs)

        monkeypatch.setattr(module, 'atomic_write_json', fail_receipt)
        with pytest.raises(OSError, match='Lost acknowledgement'):
            await service.apply_plan(plan.id, request_id='first')
        assert notifications == [scope]
        records = service.installations(scope)
        assert len(records) == 1
        assert manifest(service.tree(scope) / 'sample')[0] == (
            plan.items[0].candidate_digest)
        assert 'results' not in service._read_json(receipt)
        monkeypatch.setattr(module, 'atomic_write_json', write)
        assert (await service.apply_plan(
            plan.id, request_id='retry'))[0].status == 'succeeded'
        assert len(service.installations(scope)) == 1

    asyncio.run(run())


@pytest.mark.parametrize('succeeded', [True, False])
def test_cancel_apply_waits_for_commit_and_only_notifies_success(
        setup, monkeypatch, succeeded):
    import threading

    async def run():
        service, _, scope = setup
        preview = await service.inspect_source(scope, 'source')
        plan = await service.prepare_install(scope, preview.id,
                                             [preview.candidates[0].id])
        notifications = []
        service.on_change = notifications.append
        entered, release = threading.Event(), threading.Event()
        commit = service._commit

        def waiting_commit(*args):
            entered.set()
            assert release.wait(5)
            if not succeeded:
                raise OSError('Commit failed')
            return commit(*args)

        monkeypatch.setattr(service, '_commit', waiting_commit)
        task = asyncio.create_task(service.apply_plan(
            plan.id, request_id='cancel'))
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
        assert isinstance(result, asyncio.CancelledError)
        assert notifications == ([scope] if succeeded else [])
        assert len(service.installations(scope)) == int(succeeded)
        assert (service.tree(scope) / 'sample/SKILL.md').exists() == succeeded

    asyncio.run(run())


def test_operation_cancel_before_start_and_during_io_preserves_completed_commit(
        setup):
    from ms_agent.skill.management.operations import SkillOperations

    async def run():
        service, _, scope = setup
        operations = SkillOperations(service.root / 'operations')
        called = False

        async def work():
            nonlocal called
            called = True

        operation = operations.submit('preparing', 'global', work)
        assert (await
                operations.cancel(operation['id']))['status'] == 'cancelled'
        assert not called and not operations.tasks
        started = asyncio.Event()

        async def waiting():
            started.set()
            await asyncio.Future()

        operation = operations.submit('checking', 'global', waiting)
        await started.wait()
        assert (await
                operations.cancel(operation['id']))['status'] == 'cancelled'
        assert not operations.tasks

    asyncio.run(run())


def test_cancel_check_joins_owned_download_and_removes_staging(
        setup, monkeypatch):

    async def run():
        service, provider, scope = setup
        await install(service, scope)
        provider.revision = 'b' * 40
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def download(source, destination):
            destination.mkdir(parents=True)
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        monkeypatch.setattr(provider, 'materialize', download)
        task = asyncio.create_task(service.check_updates(scope, force=True))
        await started.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert cancelled.is_set()
        assert not list((service.root / 'checks').glob('*'))
        assert not service._checks

    asyncio.run(run())


def test_crash_recovery_restores_previous_tree_before_next_writer(
        setup, monkeypatch):

    async def run():
        service, provider, scope = setup
        identity = (await install(service, scope))[0].installation_id
        original = service.installation(scope, identity)
        before = manifest(service.tree(scope) / 'sample')[0]
        write_skill(provider.root, text='Updated')
        plan = await service.prepare_update(scope, identity)
        rename = Path.rename

        def fail(path, target):
            if path.name == 'incoming':
                raise OSError('Process stopped after the first rename')
            return rename(path, target)

        with monkeypatch.context() as patch:
            patch.setattr(Path, 'rename', fail)
            patch.setattr(service, '_recover_locked', lambda scope: None)
            assert (await service.apply_plan(
                plan.id, request_id='crash'))[0].status == 'failed'
        assert not (service.tree(scope) / 'sample').exists()
        restarted = SkillManagementService(str(service.root.parent), provider)
        restarted.recover(scope)
        assert manifest(service.tree(scope) / 'sample')[0] == before
        assert restarted.installation(scope, identity) == original
        assert (await restarted.apply_plan(
            plan.id, request_id='retry'))[0].status == 'succeeded'

    asyncio.run(run())


def test_noop_update_preserves_previous_version_backup(setup):

    async def run():
        service, provider, scope = setup
        identity = (await install(service, scope))[0].installation_id
        write_skill(provider.root, text='Updated')
        plan = await service.prepare_update(scope, identity)
        await service.apply_plan(plan.id, request_id='update')
        before = service.installation(scope, identity)
        plan = await service.prepare_update(scope, identity)
        assert not plan.items[0].changes
        assert (await
                service.apply_plan(plan.id,
                                   request_id='noop'))[0].status == 'succeeded'
        after = service.installation(scope, identity)
        assert after['backup'] == before['backup']
        assert after['generation'] == before['generation']

    asyncio.run(run())


def test_two_previews_cannot_overwrite_each_other(setup):

    async def run():
        service, provider, scope = setup
        identity = (await install(service, scope))[0].installation_id
        write_skill(provider.root, text='Updated')
        plans = await asyncio.gather(
            service.prepare_update(scope, identity),
            service.prepare_update(scope, identity))
        results = await asyncio.gather(
            *(service.apply_plan(p.id, request_id=p.id) for p in plans))
        assert sorted(r[0].status for r in results) == ['failed', 'succeeded']
        assert next(r[0] for r in results
                    if r[0].status == 'failed').error['code'] == 'PLAN_STALE'

    asyncio.run(run())


def test_same_check_can_outlive_one_cancelled_subscriber(setup, monkeypatch):

    async def run():
        service, provider, scope = setup
        await install(service, scope)
        entered, release = asyncio.Event(), asyncio.Event()
        original = provider.latest

        async def latest(source):
            entered.set()
            await release.wait()
            return await original(source)

        monkeypatch.setattr(provider, 'latest', latest)
        first = asyncio.create_task(service.check_updates(scope, force=True))
        await entered.wait()
        second = asyncio.create_task(service.check_updates(scope, force=True))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        release.set()
        assert (await second)[0]['remote_status'] == 'current'
        assert not service._checks

    asyncio.run(run())


def test_corrupt_runtime_identity_cannot_target_the_entire_tree(setup):

    async def run():
        service, _, scope = setup
        await install(service, scope)
        path = service._records_path(scope)
        data = json.loads(path.read_text())
        next(iter(data['installations'].values()))['runtime_skill_id'] = '.'
        path.write_text(json.dumps(data))
        with pytest.raises(SkillManagementError) as exc:
            service.installations(scope)
        assert exc.value.code == 'STATE_INVALID'
        assert (service.tree(scope) / 'sample/SKILL.md').is_file()

    asyncio.run(run())


def test_install_rechecks_sources_changed_while_waiting_and_retries_unlocked(
        setup, tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from ms_agent.skill.management import usage

    service, _, scope = setup
    source = tmp_path / 'a/.ms_agent/skills'
    write_skill(source, 'existing')
    service.config.add_source(str(source))

    async def prepare():
        preview = await service.inspect_source(scope, 'source')
        return await service.prepare_install(scope, preview.id,
                                             [preview.candidates[0].id])

    plan = asyncio.run(prepare())
    new_source = tmp_path / '0/.ms-agent/skills'
    write_skill(new_source)
    waiting = threading.Event()
    writer_id = []
    original_lock, original_read = usage.file_lock, usage.skill_read
    attempts = []

    @contextmanager
    def observed_lock(resource):
        if (writer_id and threading.get_ident() == writer_id[0]
                and Path(resource) == usage._gate(source)):
            waiting.set()
        with original_lock(resource, timeout=3):
            yield

    def probe_target():
        with original_lock(usage._gate(service.tree(scope)), timeout=0):
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        @contextmanager
        def observed_read(trees):
            if writer_id and threading.get_ident() == writer_id[0]:
                attempts.append(set(trees))
                if len(attempts) == 2 and new_source in trees:
                    # A retry must release the previous destination gate first.
                    assert pool.submit(probe_target).result(2)
            with original_read(trees):
                yield

        def apply():
            writer_id.append(threading.get_ident())
            return service._apply_item(plan.id, plan.items[0].id, 'abort',
                                       'install', False)

        monkeypatch.setattr(usage, 'file_lock', observed_lock)
        monkeypatch.setattr(usage, 'skill_read', observed_read)
        with original_lock(usage._gate(source)):
            future = pool.submit(apply)
            assert waiting.wait(2)
            service.config.add_source(str(new_source))
        result = future.result(5)
    assert result.status == 'failed'
    assert result.error['code'] == 'NAME_CONFLICT'
    assert new_source not in attempts[0]
    assert new_source in attempts[1]
    assert not (service.tree(scope) / 'sample').exists()
    assert not service.installations(scope)


@pytest.mark.parametrize('project', [False, True])
def test_install_keeps_all_source_and_config_locks_through_commit(
        setup, tmp_path, monkeypatch, project):
    from concurrent.futures import ThreadPoolExecutor
    from ms_agent.skill.management import usage

    service, _, _ = setup
    scope = SkillScope(str(tmp_path / 'project') if project else None)
    sources = [tmp_path / 'a/.ms_agent/skills',
               tmp_path / 'z/.ms-agent/skills']
    for i, source in enumerate(sources):
        write_skill(source, 'existing' + str(i))
        service.config.add_source(str(source),
                                  scope='project' if project else 'global',
                                  project_path=scope.project_path)
    rename = Path.rename
    checked = []
    resources = [usage._gate(source) for source in sources]
    resources.append(usage._gate(service.tree(scope)))
    resources.append(service.config._resolve_path(
        'project' if project else 'global', scope.project_path))

    def probe(resource):
        with pytest.raises(TimeoutError):
            with usage.file_lock(resource, timeout=0):
                pass

    def guarded_rename(path, target):
        if path.name == 'incoming':
            with ThreadPoolExecutor(max_workers=1) as pool:
                for resource in resources:
                    pool.submit(probe, resource).result(2)
            checked.append(True)
        return rename(path, target)

    monkeypatch.setattr(Path, 'rename', guarded_rename)
    result = asyncio.run(install(service, scope))
    assert checked == [True]
    assert result[0].status == 'succeeded'


@pytest.mark.parametrize('layout', ['modern', 'legacy', 'global', 'record'])
def test_loader_uses_shared_managed_tree_rule(tmp_path, monkeypatch, layout):
    from ms_agent.skill.loader import SkillLoader
    from ms_agent.skill.management import usage

    home = tmp_path / 'custom-home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home))
    parent = {'modern': tmp_path / '.ms_agent',
              'legacy': tmp_path / '.ms-agent',
              'global': home, 'record': tmp_path / 'recorded'}[layout]
    tree = parent / 'skills'
    skill = write_skill(tree)
    if layout == 'record':
        (parent / 'skill-installs.json').write_text('{}')
    assert usage.managed_skill_trees([str(skill)]) == {tree}
    assert SkillLoader().discover_skills(str(skill))
    assert (parent / 'skill-state/.locks').is_dir()


@pytest.mark.parametrize('parent_name', ['.agents', 'ordinary'])
def test_loader_does_not_create_state_in_ordinary_sources(
        tmp_path, parent_name):
    from ms_agent.skill.loader import SkillLoader
    from ms_agent.skill.management import usage

    parent = tmp_path / parent_name
    tree = parent / 'skills'
    skill = write_skill(tree)
    before = set(parent.rglob('*'))
    assert usage.managed_skill_trees([str(tree), str(skill)]) == set()
    assert SkillLoader().discover_skills(str(tree))
    assert SkillLoader().load_skills(str(skill))
    assert set(parent.rglob('*')) == before


def test_repeated_cancel_waits_for_file_commit(tmp_path):
    import threading
    from ms_agent.skill.management.io import complete_io

    async def run():
        entered, release = threading.Event(), threading.Event()
        target = tmp_path / 'committed'

        def commit():
            entered.set()
            release.wait(5)
            target.write_text('complete')

        task = asyncio.create_task(complete_io(commit))
        try:
            while not entered.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            result, = await asyncio.gather(task, return_exceptions=True)
        assert isinstance(result, asyncio.CancelledError)
        assert target.read_text() == 'complete'

    asyncio.run(run())


def test_project_lifecycle_is_checked_before_each_plan_item(setup, tmp_path, monkeypatch):
    from ms_agent.project.manager import ProjectManager

    service, provider, _ = setup
    manager = ProjectManager(str(tmp_path / 'home'))
    project = manager.create('multiple commits', init_workspace=False)
    scope = SkillScope(project.path)
    write_skill(provider.root, name='second')
    service.project_manager = lambda: manager
    committed = []

    def progress(results, total):
        committed.append(results[-1].status)
        if len(results) == 1:
            manager.delete(project.id)

    async def run():
        preview = await service.inspect_source(scope, 'fixture')
        plan = await service.prepare_install(
            scope, preview.id, [candidate.id for candidate in preview.candidates])
        result = await service.apply_plan(plan.id, request_id='multiple',
                                          on_progress=progress)
        assert result[0].status == 'succeeded'
        assert result[1].status == 'failed'
        assert result[1].error['code'] == 'PROJECT_NOT_FOUND'
        assert not Path(project.path).exists()

    asyncio.run(run())
    assert committed == ['succeeded', 'failed']


def test_project_manager_resolver_is_not_a_stale_home_snapshot(setup, tmp_path):
    from ms_agent.project.manager import ProjectManager

    service, _, _ = setup
    before = ProjectManager(str(tmp_path / 'home'))
    project = before.create('old home', init_workspace=False)
    current = [before]
    service.project_manager = lambda: current[0]
    scope = SkillScope(project.path)

    async def run():
        preview = await service.inspect_source(scope, 'fixture')
        plan = await service.prepare_install(scope, preview.id,
                                             [preview.candidates[0].id])
        current[0] = ProjectManager(str(tmp_path / 'new-home'))
        with pytest.raises(SkillManagementError) as error:
            await service.apply_plan(plan.id, request_id='old-home')
        assert error.value.code == 'PROJECT_NOT_FOUND'
        assert not service.tree(scope).exists()
        assert before.get(project.id) is not None

    asyncio.run(run())
