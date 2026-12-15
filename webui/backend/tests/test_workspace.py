"""Workspace adapter: binary-safe upload + type-aware read (ms_agent backend).

Guards the upload regression where files were persisted empty and binary
content was corrupted by UTF-8 coercion. Uses the real on-disk SDK workspace
(conftest isolates MS_AGENT_HOME), no LLM/network needed.
"""
import hashlib
import io
import os
import re
import shutil
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backends.errors import BadRequest, Conflict, NotFound
from app.schemas.workspace import WorkspaceFileCreate, WorkspaceFileUpdate

from app.backends.ms_agent import workspace
from app.backends.ms_agent.bootstrap import bootstrap
from app.backends.ms_agent.projects import create_project
from app.schemas.project import ProjectCreate

# 1x1 transparent PNG — real binary bytes that are NOT valid UTF-8.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082"
)


def _new_project(name: str) -> str:
    bootstrap()
    return create_project(ProjectCreate(name=name)).id


def test_upload_text_roundtrips_content_and_type():
    pid = _new_project("ws-text")
    body = "hello\nworld\n"
    workspace.save_upload(pid, "notes/readme.md", body.encode("utf-8"))

    got = workspace.get_file(pid, "notes/readme.md")
    assert got.content == body            # full text is returned for editing
    assert got.size == len(body.encode())
    assert got.content_type == "text/markdown"


@pytest.mark.skipif(os.name != 'posix', reason='POSIX directory permissions')
@pytest.mark.parametrize('binary', [False, True])
def test_read_only_workspace_preview_reuses_shared_lock(tmp_path, monkeypatch, binary):
    if os.geteuid() == 0:
        pytest.skip('root can write read-only directories')
    root = tmp_path / 'workspace'
    root.mkdir()
    name, data = ('a.png', _PNG) if binary else ('a.txt', b'original\r\ntext')
    (root / name).write_bytes(data)
    monkeypatch.setattr(workspace, '_project_path', lambda _pid: str(root))
    # Initialize the shared resource while writable, as cooperating writes do.
    with workspace._ws('readonly').write_lock():
        pass
    lock_files = list((root / '.locks').iterdir())
    root.chmod(0o555)
    try:
        preview = workspace.get_file('readonly', name)
        assert preview.version == hashlib.sha256(data).hexdigest()
        assert preview.size == len(data)
        assert preview.content is None if binary else preview.content == data.decode()
        assert list((root / '.locks').iterdir()) == lock_files
        with workspace.raw_file('readonly', name)[0] as source:
            assert source.read() == data
    finally:
        root.chmod(0o755)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX replacement commit')
def test_sdk_delete_waits_for_api_versioned_save(monkeypatch):
    from ms_agent.project.workspace import Workspace

    pid = _new_project('ws-save-delete')
    workspace.save_upload(pid, 'a.txt', b'original')
    preview = workspace.get_file(pid, 'a.txt')
    root = Path(workspace._project_path(pid))
    sdk = Workspace(root)
    staged, attempted, proceed = (threading.Event() for _ in range(3))
    original_replace = os.replace
    original_lock = sdk.mutation_lock

    def delayed_replace(source, target, *args, **kwargs):
        if str(target) == 'a.txt':
            staged.set()
            assert proceed.wait(5)
        return original_replace(source, target, *args, **kwargs)

    def observed_lock(*paths):
        attempted.set()
        return original_lock(*paths)

    monkeypatch.setattr(workspace.os, 'replace', delayed_replace)
    monkeypatch.setattr(sdk, 'mutation_lock', observed_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        save = pool.submit(workspace.update_file, pid, 'a.txt', WorkspaceFileUpdate(
            content='replacement', expected_version=preview.version))
        try:
            assert staged.wait(5)
            delete = pool.submit(sdk.delete, 'a.txt')
            assert attempted.wait(5)
            assert not delete.done()
            assert (root / 'a.txt').read_bytes() == b'original'
        finally:
            proceed.set()
        save.result(timeout=5)
        delete.result(timeout=5)
    assert not (root / 'a.txt').exists()


@pytest.mark.parametrize('binary', [False, True])
def test_get_waits_for_sdk_stream_upload(monkeypatch, binary):
    from contextlib import contextmanager
    from ms_agent.project.workspace import Workspace
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-stream-read')
    root = Path(workspace._project_path(pid))
    name = 'a.png' if binary else 'a.txt'
    data = (b'\xff' if binary else b'A') * (128 * 1024) + b'\r\ncomplete tail\r\n'
    paused, proceed, attempted = (threading.Event() for _ in range(3))

    class Stream:
        calls = 0

        def read(self, _size):
            self.calls += 1
            if self.calls == 1:
                return data[:-17]
            if self.calls == 2:
                paused.set()
                assert proceed.wait(5)
                return data[-17:]
            return b''

    original_lock = workspace._write_lock

    @contextmanager
    def observed_lock(ws, *paths):
        attempted.set()
        with original_lock(ws, *paths):
            yield

    monkeypatch.setattr(workspace, '_write_lock', observed_lock)
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with TestClient(application) as client, ThreadPoolExecutor(max_workers=2) as pool:
        upload = pool.submit(Workspace(root).save_upload, name, Stream())
        assert paused.wait(5)
        read = pool.submit(client.get, f'/api/projects/{pid}/workspace/files/{name}')
        try:
            assert attempted.wait(5)
            assert not read.done()
        finally:
            proceed.set()
        upload.result(timeout=5)
        response = read.result(timeout=5)
    assert response.status_code == 200
    got = response.json()['data']
    assert got['version'] == hashlib.sha256(data).hexdigest()
    assert got['size'] == len(data)
    assert got['content'] is None if binary else got['content'] == data.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize('cancellations', [0, 1, 2])
async def test_upload_route_keeps_loop_live_and_joins_cancelled_lock_waits(
        tmp_path, monkeypatch, cancellations):
    import asyncio

    import httpx
    from ms_agent.project.workspace import Workspace

    from app.api.workspace import router

    root = tmp_path / 'uploads'
    root.mkdir()
    monkeypatch.setattr(workspace, '_project_path', lambda _pid: str(root))
    workspace.save_upload('p', 'a.bin', b'original')
    application = FastAPI()
    application.include_router(router)
    held, release = threading.Event(), threading.Event()
    attempted = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    worker_threads = []
    real_lock = workspace._write_lock

    def observed_lock(*args):
        worker_threads.append(threading.get_ident())
        if len(worker_threads) == 2:
            loop.call_soon_threadsafe(attempted.set)
        return real_lock(*args)

    def hold_root():
        with Workspace(root).write_lock():
            held.set()
            release.wait(3)  # Bounded safety release if a regression freezes the loop.

    monkeypatch.setattr(workspace, '_write_lock', observed_lock)
    first_data, second_data = b'first\x00\xff', b'second\x00\xfe'
    tasks = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold_root)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application),
                                    base_url='http://test') as client:
            try:
                assert await asyncio.to_thread(held.wait, 1)
                for data in (first_data, second_data):
                    tasks.append(asyncio.create_task(client.post(
                        '/api/projects/p/workspace/files/upload',
                        files={'file': ('a.bin', data)}, data={'dedup': 'true'})))
                await asyncio.wait_for(attempted.wait(), 1)
                assert all(thread != loop_thread for thread in worker_threads)
                assert all(not task.done() for task in tasks)
                # Even repeated cancellation must keep ownership until the
                # offloaded write finishes, rather than detach an orphan thread.
                for _ in range(cancellations):
                    tasks[0].cancel()
                    await asyncio.sleep(0)
                    assert not tasks[0].done()
                release.set()
                if cancellations:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(tasks[0], 2)
                else:
                    assert (await asyncio.wait_for(tasks[0], 2)).status_code == 201
                second = await asyncio.wait_for(tasks[1], 2)
                assert second.status_code == 201
                saved = second.json()['data']
                assert saved['path'] != 'a.bin' and (root / saved['path']).read_bytes() == second_data
                assert (root / 'a.bin').read_bytes() == b'original'
                assert {file.read_bytes() for file in root.glob('a*.bin')} == {
                    b'original', first_data, second_data}
                assert len(list(root.glob('a*.bin'))) == 3
                assert not list(root.rglob(f'{workspace._WRITE_PREFIX}*'))
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
                holder.result(timeout=2)


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('operation', ['update', 'upload', 'delete', 'delete-tree',
                                      'delete-parent', 'move', 'move-in', 'copy', 'copy-in', 'create', 'mkdir'])
def test_workspace_mutations_reject_managed_skill_lease(internal, operation):
    from ms_agent.skill.management.usage import SkillUseLease

    pid = _new_project('ws-skill-busy')
    root = Path(workspace._project_path(pid))
    tree = root / internal / 'skills'
    relative = f'{internal}/skills/demo/SKILL.md'
    workspace.save_upload(pid, relative, b'original')
    workspace.save_upload(pid, 'incoming.txt', b'incoming')
    version = workspace.get_file(pid, relative).version
    with SkillUseLease([tree]):
        with pytest.raises(Conflict) as error:
            if operation == 'update':
                workspace.update_file(pid, relative, WorkspaceFileUpdate(
                    content='replacement', expected_version=version))
            elif operation == 'upload':
                workspace.save_upload(pid, relative, b'replacement')
            elif operation.startswith('delete'):
                workspace.delete_file(pid, relative if operation == 'delete' else (
                    f'{internal}/skills' if operation == 'delete-tree' else internal))
            elif operation == 'move':
                workspace.move_file(pid, f'{internal}/skills', 'moved')
            elif operation == 'move-in':
                workspace.move_file(pid, 'incoming.txt', f'{internal}/skills/incoming.txt')
            elif operation == 'copy':
                workspace.copy_file(pid, f'{internal}/skills', 'copied')
            elif operation == 'copy-in':
                workspace.copy_file(pid, 'incoming.txt', f'{internal}/skills/incoming.txt')
            else:
                workspace.create_file(pid, WorkspaceFileCreate(
                    path=f'{internal}/skills/new', kind='folder' if operation == 'mkdir' else 'file'))
        assert error.value.status_code == 409
    assert (root / relative).read_bytes() == b'original'
    assert (root / 'incoming.txt').read_bytes() == b'incoming'
    assert not (tree / 'new').exists()
    workspace.save_upload(pid, relative, b'released')


def test_workspace_skill_busy_is_http_409():
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-busy-route')
    root = Path(workspace._project_path(pid))
    relative = '.ms_agent/skills/demo/SKILL.md'
    workspace.save_upload(pid, relative, b'original')
    version = workspace.get_file(pid, relative).version
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with SkillUseLease([root / '.ms_agent/skills']), TestClient(application) as client:
        url = f'/api/projects/{pid}/workspace/files/{relative}'
        for response in (client.put(url, json={'content': 'replacement', 'expected_version': version}),
                         client.delete(url)):
            assert response.status_code == response.json()['code'] == 409
        assert (root / relative).read_bytes() == b'original'


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent', '.Ms_AgEnT', '.Ms-AgEnT'])
@pytest.mark.parametrize('prefix', ['', 'outer/nested/'])
def test_skill_state_is_reserved_for_all_workspace_operations(internal, prefix):
    from ms_agent.skill.management.usage import SkillUseLease

    pid = _new_project('ws-reserved-skill-state')
    root = Path(workspace._project_path(pid))
    container = f'{prefix}{internal}'
    tree = root / container / 'skills'
    workspace.save_upload(pid, f'{container}/skills/demo/SKILL.md', b'original')
    workspace.save_upload(pid, 'incoming.txt', b'incoming')
    with SkillUseLease([tree]) as lease:
        path, _ = lease.files[0]
        state = path.parent.parent
        before = {p.relative_to(state): p.read_bytes() if p.is_file() else None
                  for p in state.rglob('*')}
        identity = path.stat().st_ino
        targets = [path, path.parent, state, state / 'content-gate',
                   path.parent / 'new.lease', state / 'new/nested.txt']
        # Mixed casing is reserved even on case-sensitive filesystems.
        targets += [root / container / 'SkIlL-StAtE/ReAdErS/new.lease']
        for target in targets:
            relative = target.relative_to(root).as_posix()
            actions = [
                lambda: workspace.get_file(pid, relative),
                lambda: workspace.raw_file(pid, relative),
                lambda: workspace.archive(pid, relative),
                lambda: workspace.delete_file(pid, relative),
                lambda: workspace.update_file(pid, relative, WorkspaceFileUpdate(
                    content='replacement', expected_version=hashlib.sha256(b'1').hexdigest())),
                lambda: workspace.save_upload(pid, relative, b'replacement'),
                lambda: workspace.save_upload(pid, relative, b'replacement', dedup=True),
                lambda: workspace.create_file(pid, WorkspaceFileCreate(path=relative)),
                lambda: workspace.create_file(pid, WorkspaceFileCreate(path=relative, kind='folder')),
                lambda: workspace.move_file(pid, relative, 'relocated'),
                lambda: workspace.move_file(pid, 'incoming.txt', relative),
            ]
            for action in actions:
                with pytest.raises(NotFound):
                    action()
        assert path.stat().st_ino == identity
        assert {p.relative_to(state): p.read_bytes() if p.is_file() else None
                for p in state.rglob('*')} == before
        paths = {entry.path for entry in workspace.list_files(pid)}
        assert not any(p == f'{container}/skill-state' or
                       p.startswith(f'{container}/skill-state/') for p in paths)
        _, members = _unzip(pid)
        assert not any(p.startswith(f'{container}/skill-state/') for p in members)
    assert (root / 'incoming.txt').read_bytes() == b'incoming'
    assert not (root / 'relocated').exists()
    workspace.save_upload(pid, f'{container}/skills/demo/SKILL.md', b'released')


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('prefix', ['', 'outer/'])
def test_http_lease_unlink_cannot_bypass_skill_busy(internal, prefix):
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-http-lease-exploit')
    root = Path(workspace._project_path(pid))
    container = f'{prefix}{internal}'
    tree = root / container / 'skills'
    relative = f'{container}/skills/demo/SKILL.md'
    workspace.save_upload(pid, relative, b'original')
    workspace.save_upload(pid, 'incoming.txt', b'incoming')
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with TestClient(application) as client:
        api = f'/api/projects/{pid}/workspace'
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            for target in (path, path.parent, path.parent.parent):
                url = f'{api}/files/{target.relative_to(root).as_posix()}'
                response = client.delete(url)
                assert response.status_code == response.json()['code'] == 404
                response = client.delete(f'{api}/files/{container}/skills/demo')
                assert response.status_code == response.json()['code'] == 409
                assert path.read_bytes() == b'1'
            assert (root / relative).read_bytes() == b'original'
            # Busy containers must enter the SDK gate before any path-level rejection.
            for source in ([container, 'outer'] if prefix else [container]):
                response = client.delete(f'{api}/files/{source}')
                assert response.status_code == response.json()['code'] == 409
                response = client.post(f'{api}/files/move', json={'src': source, 'dst': 'relocated'})
                assert response.status_code == response.json()['code'] == 409
            # User-facing state and unrelated files remain writable while busy.
            for name in ('notes.txt', f'{container}/instructions/guide.md',
                         f'{container}/memory/MEMORY.md', 'idle/.ms_agent/skills/demo/SKILL.md'):
                workspace.save_upload(pid, name, b'human content')
                version = workspace.get_file(pid, name).version
                workspace.update_file(pid, name, WorkspaceFileUpdate(
                    content='edited', expected_version=version))
                assert workspace.get_file(pid, name).content == 'edited'
        response = client.put(f'{api}/files/{relative}', json={
            'content': 'released', 'expected_version': hashlib.sha256(b'original').hexdigest()})
        assert response.status_code == 200
        response = client.delete(f'{api}/files/{container}/skills/demo')
        assert response.status_code == 200
    assert not (root / relative).exists()
    assert not (root / 'relocated').exists()


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('operation', ['delete', 'move'])
def test_ancestor_mutation_preserves_lease_before_first_skill_install(internal, operation):
    from ms_agent.skill.management.usage import SkillUseLease

    pid = _new_project('ws-empty-skill-lease')
    root = Path(workspace._project_path(pid))
    tree = root / 'outer/nested' / internal / 'skills'
    with SkillUseLease([tree]) as lease:
        path, _ = lease.files[0]
        assert not tree.exists()
        with pytest.raises(Conflict) as error:
            if operation == 'delete':
                workspace.delete_file(pid, 'outer')
            else:
                workspace.move_file(pid, 'outer', 'relocated')
        assert error.value.status_code == 409
        assert path.read_bytes() == b'1'
    if operation == 'delete':
        workspace.delete_file(pid, 'outer')
    else:
        workspace.move_file(pid, 'outer', 'relocated')


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('target_kind', ['lease', 'readers', 'state'])
def test_live_skill_state_symlink_alias_is_reserved(internal, target_kind):
    from ms_agent.skill.management.usage import SkillUseLease

    pid = _new_project('ws-skill-state-alias')
    root = Path(workspace._project_path(pid))
    tree = root / 'outer' / internal / 'skills'
    tree.mkdir(parents=True)
    workspace.save_upload(pid, 'incoming.txt', b'incoming')
    with SkillUseLease([tree]) as lease:
        path, _ = lease.files[0]
        target = {'lease': path, 'readers': path.parent, 'state': path.parent.parent}[target_kind]
        alias = root / 'alias'
        alias.symlink_to(target, target_is_directory=target_kind != 'lease')
        relative = ('alias' if target_kind == 'lease' else
                    f'alias/{path.name}' if target_kind == 'readers' else f'alias/readers/{path.name}')
        for action in (
            lambda: workspace.get_file(pid, relative),
            lambda: workspace.raw_file(pid, relative),
            lambda: workspace.archive(pid, 'alias'),
            lambda: workspace.delete_file(pid, relative),
            lambda: workspace.delete_file(pid, 'alias'),
            lambda: workspace.update_file(pid, relative, WorkspaceFileUpdate(
                content='replacement', expected_version=hashlib.sha256(b'1').hexdigest())),
            lambda: workspace.save_upload(pid, relative, b'replacement', dedup=True),
            lambda: workspace.create_file(pid, WorkspaceFileCreate(path=relative)),
            lambda: workspace.move_file(pid, relative, 'relocated'),
            lambda: workspace.move_file(pid, 'incoming.txt', relative),
        ):
            with pytest.raises(NotFound):
                action()
        assert path.read_bytes() == b'1'
        assert 'alias' not in {entry.path for entry in workspace.list_files(pid)}
        _, members = _unzip(pid)
        assert not any(p == 'alias' or p.startswith('alias/') for p in members)
    assert alias.is_symlink()
    assert (root / 'incoming.txt').read_bytes() == b'incoming'


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
@pytest.mark.parametrize('prefix', ['', 'outer/nested/'])
def test_symlinked_skill_state_physical_mutations_are_reserved(internal, prefix):
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-physical-skill-state')
    root = Path(workspace._project_path(pid))
    tree = root / f'{prefix}{internal}/skills'
    relative_skill = f'{prefix}{internal}/skills/demo/SKILL.md'
    workspace.save_upload(pid, relative_skill, b'original')
    workspace.save_upload(pid, 'incoming.txt', b'incoming')
    physical = root / 'ordinary/state-data'
    physical.parent.mkdir()
    state = tree.parent / 'skill-state'
    if state.exists():
        state.rename(physical)
    else:
        physical.mkdir()
    state.symlink_to(physical, target_is_directory=True)
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with SkillUseLease([tree]) as lease, TestClient(application) as client:
        path, fd = lease.files[0]
        before = {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                  for p in (physical, *physical.rglob('*'))}
        for target in (physical, physical / 'readers', path.resolve(),
                       next((physical / '.locks').glob('*.lock'))):
            relative = target.relative_to(root).as_posix()
            for action in (
                lambda: workspace.delete_file(pid, relative),
                lambda: workspace.update_file(pid, relative, WorkspaceFileUpdate(
                    content='replacement', expected_version=hashlib.sha256(b'1').hexdigest())),
                lambda: workspace.save_upload(pid, relative, b'replacement'),
                lambda: workspace.create_file(pid, WorkspaceFileCreate(path=relative)),
                lambda: workspace.move_file(pid, relative, 'relocated'),
                lambda: workspace.move_file(pid, 'incoming.txt', relative),
            ):
                with pytest.raises(NotFound):
                    action()
            response = client.delete(f'/api/projects/{pid}/workspace/files/{relative}')
            assert response.status_code == response.json()['code'] == 404
            response = client.delete(f'/api/projects/{pid}/workspace/files/{relative_skill}')
            assert response.status_code == response.json()['code'] == 409
        for action in (lambda: workspace.delete_file(pid, 'ordinary'),
                       lambda: workspace.move_file(pid, 'ordinary', 'relocated')):
            with pytest.raises(Conflict):
                action()
        assert {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                for p in (physical, *physical.rglob('*'))} == before
        assert os.fstat(fd).st_ino == path.stat().st_ino
        workspace.save_upload(pid, 'ordinary/notes.txt', b'unrelated')
    assert not path.exists()
    workspace.save_upload(pid, relative_skill, b'released')
    assert (root / 'incoming.txt').read_bytes() == b'incoming'
    assert not (root / 'relocated').exists()


@pytest.mark.skipif(os.name != 'posix', reason='POSIX descriptor-based HTTP commits')
@pytest.mark.parametrize('operation', ['delete', 'update'])
def test_http_cross_project_lease_admission_waits_for_commit(tmp_path, monkeypatch, operation):
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    sdk = Workspace(tmp_path / 'workspace')
    other = Workspace(tmp_path / 'other-project')
    roots = {'state-owner': sdk.root, 'skill-owner': other.root}
    monkeypatch.setattr(workspace, '_project_path', lambda pid: str(roots[pid]))
    tree = other.root / '.ms_agent/skills'
    (tree / 'demo').mkdir(parents=True)
    (tree / 'demo/SKILL.md').write_text('original')
    physical = sdk.root / 'ordinary/state-data'
    physical.mkdir(parents=True)
    (physical / 'notes.txt').write_text('ordinary data')
    state = tree.parent / 'skill-state'
    state.symlink_to(physical, target_is_directory=True)
    assert not tree.is_relative_to(sdk.root)
    assert usage.managed_skill_state_aliases(sdk.root) == set()
    assert not usage._alias_directory().exists()
    started, proceed, committed, attempted, contended, admitted, release = (
        threading.Event() for _ in range(7))
    reader_thread, leases, admitted_after_commit = [], [], []
    real_lock, real_scandir = usage.file_lock, os.scandir
    real_rmtree, real_replace = shutil.rmtree, os.replace
    identity = (physical.parent.stat().st_dev, physical.parent.stat().st_ino)

    def scandir(path):
        if isinstance(path, int):
            metadata = os.fstat(path)
            if (metadata.st_dev, metadata.st_ino) == identity:
                started.set()  # Inside real secure rmtree, after SDK preflight.
                assert proceed.wait(5), 'HTTP deletion was not unblocked'
        return real_scandir(path)

    def rmtree(path, *args, **kwargs):
        result = real_rmtree(path, *args, **kwargs)
        if path == 'ordinary':
            committed.set()
        return result

    def replace(source, target, *args, **kwargs):
        if target == 'notes.txt':
            started.set()  # Staged bytes are ready; the actual atomic commit is pending.
            assert proceed.wait(5), 'HTTP replacement was not unblocked'
        result = real_replace(source, target, *args, **kwargs)
        if target == 'notes.txt':
            committed.set()
        return result

    @contextmanager
    def observed_lock(resource, *args, **kwargs):
        if (reader_thread and threading.get_ident() == reader_thread[0]
                and not attempted.is_set()):
            # Observe actual contention, not a specific admission-lock pathname.
            with ExitStack() as probe:
                try:
                    probe.enter_context(real_lock(resource, timeout=0))
                except TimeoutError:
                    contended.set()
                attempted.set()
                if not contended.is_set():
                    yield
                    return
        with real_lock(resource, *args, **kwargs):
            yield

    def use_skill():
        reader_thread.append(threading.get_ident())
        with usage.SkillUseLease([tree]) as lease:
            leases.append(lease)
            admitted_after_commit.append(committed.is_set())
            admitted.set()
            assert release.wait(5), 'HTTP test did not release the lease'

    monkeypatch.setattr(usage, 'file_lock', observed_lock)
    if operation == 'delete':
        rmtree.avoids_symlink_attacks = real_rmtree.avoids_symlink_attacks
        monkeypatch.setattr(os, 'scandir', scandir)
        monkeypatch.setattr(shutil, 'rmtree', rmtree)
    else:
        monkeypatch.setattr(os, 'replace', replace)
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with TestClient(application) as client, ThreadPoolExecutor(max_workers=2) as pool:
        api = '/api/projects/state-owner/workspace/files'
        if operation == 'delete':
            mutation = pool.submit(client.delete, f'{api}/ordinary')
        else:
            mutation = pool.submit(client.put, f'{api}/ordinary/state-data/notes.txt', json={
                'content': 'committed', 'expected_version': hashlib.sha256(b'ordinary data').hexdigest(),
            })
        try:
            assert started.wait(5), 'HTTP mutation never reached the filesystem commit'
            reader = pool.submit(use_skill)
            try:
                assert attempted.wait(5), 'Lease never attempted admission'
                assert contended.is_set(), 'Lease admission bypassed the in-flight HTTP commit'
                assert not admitted.is_set()
            finally:
                # Do not require admission to finish while the commit is paused.
                proceed.set()
            response = mutation.result(timeout=5)
            assert response.status_code == 200, response.text
            assert admitted.wait(5)
            assert admitted_after_commit == [True]
            path, fd = leases[0].files[0]
            assert path.parent == physical / 'readers'
            assert path.read_bytes() == b'1'
            assert os.fstat(fd).st_ino == path.stat().st_ino
            assert os.fstat(fd).st_nlink == 1
            before = {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                      for p in (physical, *physical.rglob('*'))}
            for target in ('ordinary/state-data', path.relative_to(sdk.root).as_posix()):
                response = client.delete(f'{api}/{target}')
                assert response.status_code == response.json()['code'] == 404
            response = client.put(f'{api}/{path.relative_to(sdk.root).as_posix()}', json={
                'content': 'corrupt', 'expected_version': hashlib.sha256(b'1').hexdigest(),
            })
            assert response.status_code == response.json()['code'] == 404
            response = client.delete(f'{api}/ordinary')
            assert response.status_code == response.json()['code'] == 409
            skill_url = '/api/projects/skill-owner/workspace/files/.ms_agent/skills/demo/SKILL.md'
            for response in (client.delete(skill_url), client.put(skill_url, json={
                    'content': 'replacement', 'expected_version': hashlib.sha256(b'original').hexdigest()})):
                assert response.status_code == response.json()['code'] == 409
            assert {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                    for p in (physical, *physical.rglob('*'))} == before
            workspace.save_upload('state-owner', 'ordinary/unrelated.txt', b'allowed')
            assert path.read_bytes() == b'1'
            assert os.fstat(fd).st_ino == path.stat().st_ino
            assert state.is_symlink()
            assert (tree / 'demo/SKILL.md').read_text() == 'original'
        finally:
            proceed.set()
            release.set()
        reader.result(timeout=5)
        assert not path.exists()
        response = client.put(skill_url, json={
            'content': 'released', 'expected_version': hashlib.sha256(b'original').hexdigest(),
        })
        assert response.status_code == 200
        assert (tree / 'demo/SKILL.md').read_text() == 'released'


@pytest.fixture
def linked_skill_state_child(tmp_path, monkeypatch, container, child):
    from ms_agent.project.paths import global_home
    from ms_agent.project.workspace import Workspace

    # Keep the alias registry isolated even across parametrized HTTP cases.
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    sdk = Workspace(tmp_path / 'workspace')
    monkeypatch.setattr(workspace, '_project_path', lambda _pid: str(sdk.root))
    tree = sdk.root / container / 'skills'
    sdk.write_file((tree / 'demo/SKILL.md').relative_to(sdk.root).as_posix(), 'original')
    physical = sdk.root / 'ordinary' / (
        'reader-data' if child == 'readers' else 'alias-data')
    physical.mkdir(parents=True)
    state = tree.parent / 'skill-state'
    if child == 'active-aliases':
        # Force registration of a real, descriptor-owned alias record.
        state.rename(sdk.root / 'managed-state')
        state.symlink_to(sdk.root / 'managed-state', target_is_directory=True)
        state = global_home() / 'skill-state'
    state.mkdir(parents=True, exist_ok=True)
    (state / child).symlink_to(physical, target_is_directory=True)
    return sdk.root, tree, physical


# Representative HTTP envelope/status-code combinations; the full SDK-side
# expansion lives in tests/project/test_workspace.py.
@pytest.mark.parametrize('container,child,target_name', [
    ('.ms_agent', 'readers', 'file'),
    ('.ms-agent', 'active-aliases', 'directory'),
    ('outer/nested/.ms_agent', 'active-aliases', 'ancestor'),
])
def test_http_linked_skill_state_child_physical_mutations_preserve_lease(
        linked_skill_state_child, child, target_name):
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    root, tree, physical = linked_skill_state_child
    pid = 'child-state'
    relative_skill = (tree / 'demo/SKILL.md').relative_to(root).as_posix()
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with SkillUseLease([tree]) as lease, TestClient(application) as client:
        path, fd = lease.files[0]
        owned = lease.files if child == 'readers' else lease.aliases
        assert len(owned) == 1
        record, record_fd = owned[0]
        assert record.parent == physical
        before = {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                  for p in (physical, *physical.rglob('*'))}
        lease_before = (path.stat().st_ino, path.read_bytes())
        target = {'file': record, 'directory': physical,
                  'ancestor': physical.parent}[target_name]
        api = f'/api/projects/{pid}/workspace'
        relative = target.relative_to(root).as_posix()
        expected = 409 if target_name == 'ancestor' else 404
        response = client.delete(f'{api}/files/{relative}')
        assert response.status_code == response.json()['code'] == expected
        if target_name == 'file':
            response = client.put(f'{api}/files/{relative}', json={
                'content': 'replacement',
                'expected_version': hashlib.sha256(record.read_bytes()).hexdigest(),
            })
            assert response.status_code == response.json()['code'] == 404
            response = client.post(f'{api}/files/upload', data={'path': relative},
                                   files={'file': ('replacement.txt', b'replacement')})
            assert response.status_code == response.json()['code'] == 404
        after = {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                 for p in (physical, *physical.rglob('*'))}
        if target_name == 'ancestor':
            # Busy admission can create a gate sidecar without changing existing state.
            assert {p: after[p] for p in before} == before
        else:
            assert after == before
        assert (path.stat().st_ino, path.read_bytes()) == lease_before
        assert path.read_bytes() == b'1'
        assert os.fstat(fd).st_ino == path.stat().st_ino
        assert os.fstat(record_fd).st_ino == record.stat().st_ino
        response = client.put(f'{api}/files/{relative_skill}', json={
            'content': 'replacement', 'expected_version': hashlib.sha256(b'original').hexdigest(),
        })
        assert response.status_code == response.json()['code'] == 409
        response = client.delete(f'{api}/files/{relative_skill}')
        assert response.status_code == response.json()['code'] == 409
        workspace.save_upload(pid, 'ordinary/notes.txt', b'unrelated')
        assert workspace.get_file(pid, 'ordinary/notes.txt').content == 'unrelated'
        assert (root / relative_skill).read_text() == 'original'
    assert not path.exists()
    assert not record.exists()
    workspace.save_upload(pid, relative_skill, b'released')
    assert (root / relative_skill).read_bytes() == b'released'


def test_http_unmapped_skill_state_child_names_remain_writable(tmp_path, monkeypatch):
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    sdk = Workspace(tmp_path / 'workspace')
    monkeypatch.setattr(workspace, '_project_path', lambda _pid: str(sdk.root))
    relative_skill = '.ms_agent/skills/demo/SKILL.md'
    sdk.write_file(relative_skill, 'original')
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with SkillUseLease([sdk.root / '.ms_agent/skills']) as lease, TestClient(application) as client:
        path, fd = lease.files[0]
        api = '/api/projects/ordinary-child/workspace/files'
        ordinary = 'ordinary/readers'
        response = client.post(f'{api}/upload', data={'path': f'{ordinary}/notes.txt'},
                               files={'file': ('notes.txt', b'original notes')})
        assert response.status_code == 201
        response = client.put(f'{api}/{ordinary}/notes.txt', json={
            'content': 'edited', 'expected_version': hashlib.sha256(b'original notes').hexdigest(),
        })
        assert response.status_code == 200
        assert (sdk.root / ordinary / 'notes.txt').read_text() == 'edited'
        response = client.delete(f'{api}/{ordinary}')
        assert response.status_code == 200
        assert response.json()['code'] == 0
        assert not (sdk.root / ordinary).exists()
        assert path.read_bytes() == b'1'
        assert os.fstat(fd).st_ino == path.stat().st_ino
        response = client.delete(f'{api}/{relative_skill}')
        assert response.status_code == response.json()['code'] == 409


@pytest.mark.parametrize('internal,target_name', [
    ('.ms_agent', 'state'), ('.ms-agent', 'readers'),
    ('.ms_agent', 'lease'), ('.ms-agent', 'skill'),
])
def test_linked_internal_skill_state_preserves_active_lease(internal, target_name):
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-linked-internal-state')
    root = Path(workspace._project_path(pid))
    container = root / 'ordinary/container'
    container.parent.mkdir()
    if (root / internal).exists():
        (root / internal).rename(container)
    tree = container / 'skills'
    (tree / 'demo').mkdir(parents=True)
    skill = tree / 'demo/SKILL.md'
    skill.write_text('original')
    (root / internal).symlink_to(container, target_is_directory=True)
    physical = root / 'ordinary/state-data'
    physical.mkdir()
    (container / 'skill-state').symlink_to(physical, target_is_directory=True)
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with SkillUseLease([root / internal / 'skills']) as lease, TestClient(application) as client:
        path, fd = lease.files[0]
        assert path.resolve().parent == physical / 'readers'
        target = {'state': physical, 'readers': physical / 'readers',
                  'lease': path.resolve(), 'skill': skill}[target_name]
        before = {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                  for p in (physical, *physical.rglob('*'))}
        api = f'/api/projects/{pid}/workspace/files'
        response = client.delete(f'{api}/{target.relative_to(root).as_posix()}')
        assert response.status_code == response.json()['code']
        assert response.status_code in (404, 409)
        assert {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                for p in (physical, *physical.rglob('*'))} == before
        assert os.fstat(fd).st_ino == path.stat().st_ino
        assert path.read_bytes() == b'1'
        response = client.delete(f'{api}/{skill.relative_to(root).as_posix()}')
        assert response.status_code == response.json()['code'] == 409
        assert skill.read_text() == 'original'
    assert not path.exists()
    workspace.delete_file(pid, skill.relative_to(root).as_posix())


@pytest.mark.parametrize('canonical_internal,target_name', [
    ('.ms_agent', 'lease'), ('.ms-agent', 'state'),
])
def test_shared_layout_skill_state_roots_preserve_active_lease(canonical_internal, target_name):
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-shared-layout-state')
    root = Path(workspace._project_path(pid))
    tree = root / canonical_internal / 'skills'
    (tree / 'demo').mkdir(parents=True)
    skill = tree / 'demo/SKILL.md'
    skill.write_text('original')
    other_internal = '.ms-agent' if canonical_internal == '.ms_agent' else '.ms_agent'
    other = root / other_internal
    other.mkdir(exist_ok=True)
    (other / 'skills').symlink_to(tree, target_is_directory=True)
    states = {}
    for internal in (canonical_internal, other_internal):
        physical = root / 'ordinary' / internal.strip('.')
        physical.mkdir(parents=True)
        (root / internal / 'skill-state').symlink_to(physical, target_is_directory=True)
        states[internal] = physical
    canonical_state = tree.parent / 'skill-state'
    other_state = other / 'skill-state'
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with SkillUseLease([tree]) as first, TestClient(application) as client:
        first_path, first_fd = first.files[0]
        first_path = first_path.resolve()
        # Keep the first reader live while moving the state alias for a second real lease.
        canonical_state.unlink()
        canonical_state.symlink_to(states[other_internal], target_is_directory=True)
        other_state.unlink()
        other_state.symlink_to(states[canonical_internal], target_is_directory=True)
        try:
            with SkillUseLease([other / 'skills']) as second:
                second_path, second_fd = second.files[0]
                second_path = second_path.resolve()
                readers = {canonical_internal: (first_path, first_fd),
                           other_internal: (second_path, second_fd)}
                before = {internal: {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                                     for p in (state, *state.rglob('*'))}
                          for internal, state in states.items()}
                api = f'/api/projects/{pid}/workspace/files'
                for internal, state in states.items():
                    path, fd = readers[internal]
                    assert path.parent == state / 'readers'
                    assert path.read_bytes() == b'1'
                    target = {'state': state, 'readers': state / 'readers', 'lease': path}[target_name]
                    response = client.delete(f'{api}/{target.relative_to(root).as_posix()}')
                    assert response.status_code == response.json()['code']
                    assert response.status_code in (404, 409)
                    assert {name: {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                                   for p in (state_root, *state_root.rglob('*'))}
                            for name, state_root in states.items()} == before
                    assert os.fstat(fd).st_ino == path.stat().st_ino
                    response = client.delete(f'{api}/{skill.relative_to(root).as_posix()}')
                    assert response.status_code == response.json()['code'] == 409
                assert skill.read_text() == 'original'
            assert not second_path.exists()
            assert first_path.read_bytes() == b'1'
            assert os.fstat(first_fd).st_ino == first_path.stat().st_ino
            response = client.delete(f'{api}/{skill.relative_to(root).as_posix()}')
            assert response.status_code == response.json()['code'] == 409
            assert skill.read_text() == 'original'
        finally:
            canonical_state.unlink()
            canonical_state.symlink_to(states[canonical_internal], target_is_directory=True)
    assert not first_path.exists()
    assert not second_path.exists()
    workspace.delete_file(pid, skill.relative_to(root).as_posix())


def test_ordinary_skill_neighbor_does_not_reserve_documents():
    from ms_agent.skill.management.usage import SkillUseLease
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-ordinary-skill-neighbor')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, '.ms_agent/skills/demo/SKILL.md', b'original')
    workspace.save_upload(pid, 'documents/notes.txt', b'original notes')
    ordinary = root / 'ordinary'
    ordinary.mkdir()
    tree = root / '.ms_agent/skills'
    (ordinary / 'skills').symlink_to(tree, target_is_directory=True)
    (ordinary / 'skill-state').symlink_to(root / 'documents', target_is_directory=True)
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    with SkillUseLease([ordinary / 'skills']) as lease, TestClient(application) as client:
        path, fd = lease.files[0]
        assert path.parent == tree.parent / 'skill-state/readers'
        state = tree.parent / 'skill-state'
        before = {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                  for p in (state, *state.rglob('*'))}
        response = client.put(f'/api/projects/{pid}/workspace/files/documents/notes.txt', json={
            'content': 'edited', 'expected_version': hashlib.sha256(b'original notes').hexdigest()})
        assert response.status_code == 200
        assert workspace.get_file(pid, 'documents/notes.txt').content == 'edited'
        assert {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                for p in (state, *state.rglob('*'))} == before
        assert os.fstat(fd).st_ino == path.stat().st_ino
        with pytest.raises(Conflict):
            workspace.delete_file(pid, '.ms_agent/skills/demo')


@pytest.mark.parametrize('operation', ['update', 'upload'])
@pytest.mark.parametrize('change', ['content', 'mtime', 'restored-mtime'])
def test_atomic_commit_refuses_same_inode_changes(monkeypatch, operation, change):
    pid = _new_project('ws-inplace-race')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'a.txt', b'original')
    target = root / 'a.txt'
    before = target.stat()
    real_fsync = os.fsync

    def edit_destination(fd):
        real_fsync(fd)
        if change == 'mtime':
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
        else:
            target.write_text('external')  # same length, same inode
            if change == 'restored-mtime':
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert target.stat().st_ino == before.st_ino

    monkeypatch.setattr(workspace.os, 'fsync', edit_destination)
    with pytest.raises(Conflict) as error:
        if operation == 'update':
            workspace.update_file(pid, 'a.txt', WorkspaceFileUpdate(
                content='replacement', expected_version=hashlib.sha256(b'original').hexdigest()))
        else:
            workspace.save_upload(pid, 'a.txt', b'replacement')
    assert error.value.status_code == 409
    assert target.read_bytes() == (b'original' if change == 'mtime' else b'external')
    assert not list(root.glob(f'{workspace._WRITE_PREFIX}*'))


def test_large_text_edit_preserves_the_tail():
    from app.schemas.workspace import WorkspaceFileUpdate

    pid = _new_project("ws-large-text")
    original = "a" * (512 * 1024) + "\n保留尾部\n"
    workspace.save_upload(pid, "large.txt", original.encode("utf-8"))
    got = workspace.get_file(pid, "large.txt")
    assert got.content == original
    assert got.preview == original[:200]
    edited = "B" + got.content[1:]
    workspace.update_file(pid, "large.txt", WorkspaceFileUpdate(
        content=edited, expected_version=got.version))
    assert workspace.get_file(pid, "large.txt").content == edited
    with workspace.raw_file(pid, "large.txt")[0] as raw:
        assert raw.read().decode("utf-8") == edited


def test_upload_binary_is_not_corrupted_and_has_no_text_content():
    pid = _new_project("ws-binary")
    workspace.save_upload(pid, "logo.png", _PNG)

    got = workspace.get_file(pid, "logo.png")
    # Undecodable -> the editor must not try to render it as text.
    assert got.content is None
    assert got.content_type == "image/png"

    # Raw bytes survive the round-trip verbatim (no UTF-8 mangling).
    source, mime = workspace.raw_file(pid, "logo.png")
    assert mime == "image/png"
    with source:
        assert source.read() == _PNG


def test_binary_version_is_streamed_without_buffering_whole_file(monkeypatch):
    pid = _new_project("ws-binary-version")
    data = b"binary" * (128 * 1024)
    workspace.save_upload(pid, "large.mp4", data)
    original_open = workspace._open_file

    def open_without_read(*args, **kwargs):
        source = original_open(*args, **kwargs)

        def fail_read(*_args, **_kwargs):
            raise AssertionError("Binary metadata must not buffer the whole file")

        monkeypatch.setattr(source, "read", fail_read)
        return source

    monkeypatch.setattr(workspace, "_open_file", open_without_read)
    got = workspace.get_file(pid, "large.mp4")
    assert got.version == hashlib.sha256(data).hexdigest()
    assert got.size == len(data)
    assert got.content is None


def test_upload_overwrites_same_path():
    pid = _new_project("ws-overwrite")
    workspace.save_upload(pid, "a.txt", b"one")
    workspace.save_upload(pid, "a.txt", b"two")
    assert workspace.get_file(pid, "a.txt").content == "two"


def test_dedup_upload_keeps_first_name_timestamps_rest():
    pid = _new_project("ws-dedup")
    first = workspace.save_upload(pid, "user_files/a.txt", b"one", dedup=True)
    second = workspace.save_upload(pid, "user_files/a.txt", b"two", dedup=True)
    # First upload keeps the plain name; a later same-named upload with
    # DIFFERENT bytes is timestamped (<stem>-<ms>.ext) so it never clobbers it.
    assert first.path == "user_files/a.txt"
    assert re.fullmatch(r"user_files/a-\d+(?:-\d+)?\.txt", second.path)
    assert first.path != second.path
    assert workspace.get_file(pid, "user_files/a.txt").content == "one"
    assert workspace.get_file(pid, second.path).content == "two"


def test_dedup_upload_reuses_identical_bytes():
    pid = _new_project("ws-dedup-same")
    first = workspace.save_upload(pid, "user_files/a.txt", b"same", dedup=True)
    target = Path(workspace._project_path(pid)) / first.path
    before = target.stat()
    second = workspace.save_upload(pid, "user_files/a.txt", b"same", dedup=True)
    # Re-uploading the exact same file reuses the inode and timestamps, not just its path.
    assert first.path == second.path == "user_files/a.txt"
    after = target.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (
        before.st_ino, before.st_mtime_ns, before.st_ctime_ns)


@pytest.mark.parametrize('initial', [None, b'first', b'same'])
def test_dedup_upload_rejects_destination_changed_after_selection(monkeypatch, initial):
    pid = _new_project('ws-dedup-changed')
    if initial is not None:
        workspace.save_upload(pid, 'a.txt', initial)
    select = workspace._dedup_target
    selected = []

    def changed(*args):
        target, reuse = select(*args)
        target.write_bytes(b'external-content')
        selected.append(target)
        return target, reuse

    monkeypatch.setattr(workspace, '_dedup_target', changed)
    with pytest.raises(Conflict):
        workspace.save_upload(pid, 'a.txt', b'same', dedup=True)
    assert selected[0].read_bytes() == b'external-content'
    if initial == b'first':
        assert workspace.get_file(pid, 'a.txt').content == 'first'


def test_listing_carries_content_type():
    pid = _new_project("ws-list")
    workspace.save_upload(pid, "data.json", b"{}")
    files = {f.path: f for f in workspace.list_files(pid)}
    assert files["data.json"].content_type == "application/json"


def test_archive_is_never_inlined_as_text_even_if_decodable():
    # Regression: an archive whose bytes happen to be valid UTF-8 (e.g. one
    # corrupted into a lossy text blob by an older buggy upload) must still be
    # treated as binary, not poured into the editor.
    pid = _new_project("ws-archive")
    workspace.save_upload(pid, "archive.zip", b"PK totally decodable text")
    got = workspace.get_file(pid, "archive.zip")
    assert got.content is None
    assert got.content_type == "application/zip"


def test_typescript_is_text_not_video():
    # mimetypes maps `.ts` -> video/mp2t; the override keeps it text so the
    # frontend renders it in Monaco, not as a video element.
    pid = _new_project("ws-ts")
    workspace.save_upload(pid, "index.ts", b"export const x = 1\n")
    got = workspace.get_file(pid, "index.ts")
    assert got.content == "export const x = 1\n"
    assert got.content_type == "text/typescript"


def test_copy_streams_complete_binary_bytes(monkeypatch):
    pid = _new_project('ws-copy-binary')
    data = _PNG * 4000 + b'\x00\xffcomplete tail'
    workspace.save_upload(pid, 'source.png', data)
    real_open = workspace._open_file
    reads, opened = [], []

    def bounded_open(*args, **kwargs):
        stream = real_open(*args, **kwargs)
        opened.append(stream)
        read = stream.read

        def bounded_read(size=-1):
            assert 0 < size <= workspace._ARCHIVE_CHUNK
            reads.append(size)
            return read(size)

        monkeypatch.setattr(stream, 'read', bounded_read)
        return stream

    monkeypatch.setattr(workspace, '_open_file', bounded_open)
    copied = workspace.copy_file(pid, 'source.png', 'new/deep/result.png')
    root = Path(workspace._project_path(pid))
    assert copied.path == 'new/deep/result.png'
    assert copied.kind == 'file' and copied.size == len(data)
    assert copied.content_type == 'image/png' and copied.content is None
    assert (root / copied.path).read_bytes() == (root / 'source.png').read_bytes() == data
    assert len(reads) > 2 and all(stream.closed for stream in opened)


@pytest.mark.parametrize('name,first,second', [
    ('a.txt', 'a copy.txt', 'a copy 2.txt'),
    ('archive.tar.gz', 'archive.tar copy.gz', 'archive.tar copy 2.gz'),
    ('.env', '.env copy', '.env copy 2'),
])
def test_copy_same_directory_auto_names_without_overwriting(name, first, second):
    pid = _new_project('ws-copy-names')
    workspace.save_upload(pid, name, b'original')
    workspace.save_upload(pid, first, b'existing')
    root = Path(workspace._project_path(pid))
    before = (root / name).stat()
    copied = workspace.copy_file(pid, name, name)
    assert copied.path == second
    assert workspace.copy_file(pid, name, name).path == second.replace(' 2', ' 3')
    assert (root / first).read_bytes() == b'existing'
    assert (root / second).read_bytes() == (root / name).read_bytes() == b'original'
    assert (root / name).stat().st_ino == before.st_ino


def test_copy_folder_preserves_children_and_empty_directories():
    pid = _new_project('ws-copy-folder')
    workspace.save_upload(pid, 'tree.v1/sub/a.bin', _PNG)
    workspace.create_file(pid, WorkspaceFileCreate(path='tree.v1/empty/nested', kind='folder'))
    root = Path(workspace._project_path(pid))
    for expected in ('tree.v1 copy', 'tree.v1 copy 2'):
        copied = workspace.copy_file(pid, 'tree.v1', 'tree.v1')
        assert copied.path == expected and copied.kind == 'folder' and copied.size == len(_PNG)
        assert (root / expected / 'sub/a.bin').read_bytes() == _PNG
        assert (root / expected / 'empty/nested').is_dir()
    workspace.create_file(pid, WorkspaceFileCreate(path='empty', kind='folder'))
    copied = workspace.copy_file(pid, 'empty', 'elsewhere/empty')
    assert copied.size == 0 and (root / copied.path).is_dir()
    assert (root / 'tree.v1/sub/a.bin').read_bytes() == _PNG
    # Existing directories are collisions, not merge destinations.
    assert workspace.copy_file(pid, 'empty', 'tree.v1').path == 'tree.v1 copy 3'
    assert (root / 'tree.v1/sub/a.bin').read_bytes() == _PNG


def test_copy_to_existing_name_and_deep_empty_folder_destination():
    pid = _new_project('ws-copy-existing-dst')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/sub/a.bin', b'original')
    workspace.save_upload(pid, 'existing.bin', b'keep')
    copied = workspace.copy_file(pid, 'tree/sub/a.bin', 'existing.bin')
    assert copied.path == 'existing copy.bin'
    assert (root / 'existing.bin').read_bytes() == b'keep'
    assert (root / 'existing copy.bin').read_bytes() == b'original'
    workspace.create_file(pid, WorkspaceFileCreate(path='tree/empty/nested', kind='folder'))
    copied = workspace.copy_file(pid, 'tree/empty', 'new/deep/empty')
    assert copied.size == 0 and (root / copied.path / 'nested').is_dir()


@pytest.mark.parametrize('source', ['', '.', '././'])
def test_copy_rejects_workspace_root(source):
    pid = _new_project('ws-copy-root')
    workspace.save_upload(pid, 'keep.txt', b'keep')
    with pytest.raises(BadRequest, match='workspace root'):
        workspace.copy_file(pid, source, 'copied')
    assert workspace.get_file(pid, 'keep.txt').content == 'keep'
    assert not (Path(workspace._project_path(pid)) / 'copied').exists()


@pytest.mark.parametrize('destination', ['tree/child', 'tree/sub/deep', 'tree/./child'])
def test_copy_rejects_folder_self_nesting_before_creating_parents(destination):
    pid = _new_project('ws-copy-nesting')
    workspace.save_upload(pid, 'tree/a.txt', b'original')
    with pytest.raises(BadRequest, match='into itself'):
        workspace.copy_file(pid, 'tree', destination)
    root = Path(workspace._project_path(pid))
    assert {p.relative_to(root / 'tree').as_posix() for p in (root / 'tree').rglob('*')} == {'a.txt'}


def test_copy_rejects_case_alias_of_source_directory(tmp_path, monkeypatch):
    root = tmp_path.resolve() / 'workspace'
    (root / 'tree').mkdir(parents=True)
    (root / 'tree/a.bin').write_bytes(b'original')
    if not (root / 'TREE').exists():
        pytest.skip('requires a case-insensitive filesystem')
    monkeypatch.setattr(workspace, '_project_path', lambda _pid: str(root))
    with pytest.raises(BadRequest, match='into itself'):
        workspace.copy_file('p', 'tree', 'TREE/child')
    assert not (root / 'tree/child').exists()
    assert {p.name for p in (root / 'tree').iterdir()} == {'a.bin'}


@pytest.mark.parametrize('source,destination,error', [
    ('missing', 'new/deep/file', NotFound),
    ('a.txt', '../outside', BadRequest),
    ('../outside', 'copied', BadRequest),
    ('a.txt', '/outside', BadRequest),
    ('/outside', 'copied', BadRequest),
    ('a.txt', '.', BadRequest),
    ('.ms_agent/memory/secret.JSON', 'copied', NotFound),
    ('a.txt', '.ms_agent/memory/secret.yaml', NotFound),
    ('.ms_agent/snapshots', 'copied', NotFound),
    ('.ms-agent/skill-state', 'copied', NotFound),
])
def test_copy_validates_both_path_boundaries(source, destination, error):
    pid = _new_project('ws-copy-boundaries')
    workspace.save_upload(pid, 'a.txt', b'original')
    with pytest.raises(error):
        workspace.copy_file(pid, source, destination)
    root = Path(workspace._project_path(pid))
    assert not (root / 'copied').exists() and not (root / 'new').exists()
    assert (root / 'a.txt').read_bytes() == b'original'


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent', '.Ms_AgEnT'])
@pytest.mark.parametrize('source', ['container', 'memory', 'nested'])
def test_copy_filters_hidden_contents_before_relocating(internal, source):
    pid = _new_project('ws-copy-hidden')
    root = Path(workspace._project_path(pid))
    container = f'outer/{internal}'
    for relative, data in {
        'permissions.json': b'{}', 'memory/MEMORY.md': b'human memory',
        'memory/nested/notes.txt': b'notes', 'memory/secret.yaml': b'secret',
        'memory/nested/worker.JSON': b'secret', 'memory/nested/worker.yml': b'secret',
        'snapshots/objects/blob': b'secret', 'skill-state/readers/lease': b'secret',
        'locks/held.lock': b'secret', '.git/config': b'secret',
    }.items():
        target = root / container / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (root / container / 'memory/empty').mkdir()
    path = {'container': container, 'memory': f'{container}/memory',
            'nested': f'{container}/memory/nested'}[source]
    copied = workspace.copy_file(pid, path, 'exposed')
    files = {p.relative_to(root / copied.path).as_posix(): p.read_bytes()
             for p in (root / copied.path).rglob('*') if p.is_file()}
    expected = {'permissions.json': b'{}', 'memory/MEMORY.md': b'human memory',
                'memory/nested/notes.txt': b'notes'} if source == 'container' else (
                    {'MEMORY.md': b'human memory', 'nested/notes.txt': b'notes'} if source == 'memory'
                    else {'notes.txt': b'notes'})
    assert files == expected and copied.size == sum(map(len, expected.values()))
    assert not any(b'secret' in data for data in files.values())
    if source != 'nested':
        assert (root / copied.path / ('memory/empty' if source == 'container' else 'empty')).is_dir()
    assert (root / container / 'memory/secret.yaml').read_bytes() == b'secret'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX symlinks and FIFO')
def test_copy_ignores_recursive_links_and_special_files_and_rejects_direct_sources(tmp_path):
    pid = _new_project('ws-copy-no-links')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/keep.bin', _PNG)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.txt').write_bytes(b'secret')
    (root / 'tree/file-link').symlink_to(root / 'tree/keep.bin')
    (root / 'tree/directory-link').symlink_to(outside, target_is_directory=True)
    os.mkfifo(root / 'tree/fifo')
    copied = workspace.copy_file(pid, 'tree', 'copied')
    assert {p.name for p in (root / copied.path).iterdir()} == {'keep.bin'}
    for source in ('tree/file-link', 'tree/directory-link', 'tree/fifo'):
        with pytest.raises((BadRequest, NotFound)):
            workspace.copy_file(pid, source, 'direct')
    with pytest.raises(BadRequest):
        workspace.copy_file(pid, 'tree/keep.bin', 'tree/directory-link/new')
    assert (outside / 'secret.txt').read_bytes() == b'secret'
    assert not (outside / 'new').exists() and not (root / 'direct').exists()


@pytest.mark.parametrize('folder', [False, True])
@pytest.mark.parametrize('failure', ['read', 'partial', 'short', 'flush', 'close', 'fsync', 'fdopen', 'cancel'])
def test_failed_copy_rolls_back_only_new_files_and_parents(monkeypatch, folder, failure):
    pid = _new_project('ws-copy-failure')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/a.bin', b'original')
    workspace.save_upload(pid, 'tree/sub/b.bin', b'other')
    workspace.create_file(pid, WorkspaceFileCreate(path='tree/empty', kind='folder'))
    workspace.save_upload(pid, 'existing/keep.txt', b'keep')
    workspace.save_upload(pid, 'existing/new.bin', b'do not overwrite')
    real_fdopen = os.fdopen

    class FailingWrite:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.stream.close()
            if failure == 'close':
                raise OSError('close failure')

        def write(self, data):
            if failure in ('partial', 'short', 'cancel'):
                self.stream.write(data[:2])
                if failure == 'short':
                    return 2
                if failure == 'cancel':
                    raise KeyboardInterrupt()
                raise OSError('partial copy')
            return self.stream.write(data)

        def flush(self):
            if failure == 'flush':
                raise OSError('flush failure')
            return self.stream.flush()

        def fileno(self):
            return self.stream.fileno()

    with monkeypatch.context() as patch:
        def fdopen(fd, mode):
            if mode == 'wb' and failure == 'fdopen':
                raise OSError('fdopen failure')
            stream = real_fdopen(fd, mode)
            if mode == 'rb' and failure == 'read':
                patch.setattr(stream, 'read', lambda _size: (_ for _ in ()).throw(OSError('read failure')))
            return FailingWrite(stream) if mode == 'wb' else stream

        patch.setattr(workspace.os, 'fdopen', fdopen)
        if failure == 'fsync':
            patch.setattr(workspace.os, 'fsync', lambda _fd: (_ for _ in ()).throw(OSError('fsync failure')))
        for destination in ('missing/deep/new.bin', 'existing/new.bin'):
            with pytest.raises(KeyboardInterrupt if failure == 'cancel' else BadRequest):
                workspace.copy_file(pid, 'tree' if folder else 'tree/a.bin', destination)
    assert not (root / 'missing').exists()
    assert {p.name for p in (root / 'existing').iterdir()} == {'keep.txt', 'new.bin'}
    assert (root / 'existing/new.bin').read_bytes() == b'do not overwrite'
    assert (root / 'tree/a.bin').read_bytes() == b'original'
    assert (root / 'tree/sub/b.bin').read_bytes() == b'other'
    assert not list(root.rglob(f'{workspace._WRITE_PREFIX}*'))
    assert workspace.copy_file(pid, 'tree/a.bin', 'retry.bin').size == len(b'original')


@pytest.mark.skipif(os.name == 'nt', reason='POSIX uncooperative replacement')
def test_copy_cleanup_does_not_remove_replaced_inode(monkeypatch):
    pid = _new_project('ws-copy-replaced')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'a.bin', b'original')

    def replace_and_fail(_fd):
        (root / 'copied.bin').rename(root / 'displaced.bin')
        (root / 'copied.bin').write_bytes(b'external')
        raise OSError('failed copy')

    monkeypatch.setattr(workspace.os, 'fsync', replace_and_fail)
    with pytest.raises(Conflict, match='changed before cleanup'):
        workspace.copy_file(pid, 'a.bin', 'copied.bin')
    assert (root / 'copied.bin').read_bytes() == b'external'
    assert (root / 'displaced.bin').read_bytes() == b'original'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX exclusive creation and symlink swaps')
@pytest.mark.parametrize('folder', [False, True])
def test_copy_exclusive_creation_retries_a_concurrent_collision(monkeypatch, folder):
    pid = _new_project('ws-copy-exclusive')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/a.bin', b'original')
    create = workspace.os.mkdir if folder else workspace.os.open
    raced = []

    def collision(name, *args, **kwargs):
        if name == 'target.bin' and kwargs.get('dir_fd') is not None and not raced:
            raced.append(True)
            (root / name).write_bytes(b'external winner')
        return create(name, *args, **kwargs)

    monkeypatch.setattr(workspace.os, 'mkdir' if folder else 'open', collision)
    copied = workspace.copy_file(pid, 'tree' if folder else 'tree/a.bin', 'target.bin')
    assert copied.path == ('target.bin copy' if folder else 'target copy.bin')
    assert (root / 'target.bin').read_bytes() == b'external winner'
    assert (root / copied.path / 'a.bin' if folder else root / copied.path).read_bytes() == b'original'
    assert raced == [True]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX secure cleanup of a moved destination parent')
def test_copy_cleanup_uses_pinned_parent_after_symlink_swap(monkeypatch, tmp_path):
    pid = _new_project('ws-copy-cleanup-parent')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/a.bin', b'original')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'a.bin').write_bytes(b'secret')

    def swap_and_fail(_fd):
        (root / 'copied').rename(root / 'displaced')
        (root / 'copied').symlink_to(outside, target_is_directory=True)
        raise OSError('copy interrupted')

    monkeypatch.setattr(workspace.os, 'fsync', swap_and_fail)
    with pytest.raises(Conflict, match='changed before cleanup'):
        workspace.copy_file(pid, 'tree', 'copied')
    assert (root / 'copied').is_symlink()
    assert not (root / 'displaced/a.bin').exists()
    assert (outside / 'a.bin').read_bytes() == b'secret'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX no-follow descriptor traversal')
@pytest.mark.parametrize('parent_swap', [False, True])
def test_copy_revalidates_source_links_after_enumeration(monkeypatch, tmp_path, parent_swap):
    pid = _new_project('ws-copy-source-race')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/sub/a.bin', b'original')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'a.bin').write_bytes(b'secret')
    real_open = workspace._open_file
    swapped = []

    def swapped_open(root, target, *args, **kwargs):
        if target.name == 'a.bin' and not swapped:
            swapped.append(True)
            if parent_swap:
                (root / 'tree/sub').rename(root / 'displaced')
                (root / 'tree/sub').symlink_to(outside, target_is_directory=True)
            else:
                target.unlink()
                target.symlink_to(outside / 'a.bin')
        return real_open(root, target, *args, **kwargs)

    monkeypatch.setattr(workspace, '_open_file', swapped_open)
    with pytest.raises((BadRequest, NotFound)):
        workspace.copy_file(pid, 'tree', 'new/deep/copied')
    assert swapped and not (root / 'new').exists()
    assert (outside / 'a.bin').read_bytes() == b'secret'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX uncooperative directory contents')
def test_copy_rollback_preserves_foreign_children_in_new_directory(monkeypatch):
    pid = _new_project('ws-copy-foreign-child')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/a.bin', b'original')

    def add_foreign_and_fail(_fd):
        (root / 'copied/foreign.txt').write_bytes(b'foreign')
        raise OSError('copy failed')

    monkeypatch.setattr(workspace.os, 'fsync', add_foreign_and_fail)
    with pytest.raises(OSError):
        workspace.copy_file(pid, 'tree', 'copied')
    assert {p.name for p in (root / 'copied').iterdir()} == {'foreign.txt'}
    assert (root / 'copied/foreign.txt').read_bytes() == b'foreign'


def test_copy_rolls_back_when_visible_source_has_hidden_destination_child():
    pid = _new_project('ws-copy-hidden-destination')
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, 'tree/a.txt', b'visible')
    workspace.save_upload(pid, 'tree/b.json', b'also visible')
    with pytest.raises(NotFound):
        workspace.copy_file(pid, 'tree', '.ms_agent/memory/copied')
    assert not (root / '.ms_agent/memory/copied').exists()
    assert (root / 'tree/b.json').read_bytes() == b'also visible'


def test_concurrent_copies_share_sdk_lock_and_select_distinct_names(monkeypatch):
    from ms_agent.project.workspace import Workspace

    pid = _new_project('ws-copy-lock')
    workspace.save_upload(pid, 'a.bin', b'original')
    root = Path(workspace._project_path(pid))
    attempted, held, release = (threading.Event() for _ in range(3))
    real_lock = workspace._write_lock

    @contextmanager
    def observed_lock(ws, *paths):
        attempted.set()
        with real_lock(ws, *paths):
            yield

    def hold_sdk_lock():
        with Workspace(root).write_lock():
            held.set()
            assert release.wait(5)

    monkeypatch.setattr(workspace, '_write_lock', observed_lock)
    with ThreadPoolExecutor(max_workers=4) as pool:
        holder = pool.submit(hold_sdk_lock)
        assert held.wait(5)
        copies = [pool.submit(workspace.copy_file, pid, 'a.bin', 'a.bin') for _ in range(3)]
        try:
            assert attempted.wait(5) and all(not copy.done() for copy in copies)
        finally:
            release.set()
        holder.result(timeout=5)
        saved = [copy.result(timeout=5) for copy in copies]
    assert {entry.path for entry in saved} == {'a copy.bin', 'a copy 2.bin', 'a copy 3.bin'}
    assert all((root / entry.path).read_bytes() == b'original' for entry in saved)


def test_http_copy_returns_actual_entry_and_broadcasts_only_success(monkeypatch):
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers
    from app.core.events import event_bus

    pid = _new_project('ws-copy-http')
    workspace.save_upload(pid, 'a.png', _PNG)
    workspace.create_file(pid, WorkspaceFileCreate(path='empty', kind='folder'))
    events = []
    monkeypatch.setattr(event_bus, 'publish', events.append)
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    url = f'/api/projects/{pid}/workspace/files/copy'
    with TestClient(app) as client:
        for expected in ('a copy.png', 'a copy 2.png'):
            response = client.post(url, json={'src': 'a.png', 'dst': 'a.png'})
            assert response.status_code == 200 and response.json()['code'] == 0
            got = response.json()['data']
            assert got['path'] == expected and got['size'] == len(_PNG)
            assert client.get(f'/api/projects/{pid}/workspace/raw/{expected}').content == _PNG
        response = client.post(url, json={'src': 'empty', 'dst': 'empty'})
        assert response.json()['data']['kind'] == 'folder'
        assert len(events) == 3 and all(e == {'path': url, 'method': 'POST'} for e in events)
        for body, code in [
            ({'src': 'missing', 'dst': 'new'}, 404),
            ({'src': '.ms_agent/memory/worker.json', 'dst': 'new'}, 404),
            ({'src': '.', 'dst': 'new'}, 400),
            ({'src': 'empty', 'dst': 'empty/child'}, 400),
            ({'src': 'a.png', 'dst': '../outside'}, 400),
            ({'src': 'a.png'}, 422),
            ({'src': '', 'dst': 'new'}, 422),
        ]:
            response = client.post(url, json=body)
            assert response.status_code == response.json()['code'] == code
        assert len(events) == 3


def test_move_renames_file_in_place():
    pid = _new_project("ws-mv-rename")
    workspace.save_upload(pid, "a.txt", b"hi")
    moved = workspace.move_file(pid, "a.txt", "b.txt")
    assert moved.path == "b.txt"
    assert workspace.get_file(pid, "b.txt").content == "hi"
    paths = {f.path for f in workspace.list_files(pid)}
    assert "a.txt" not in paths and "b.txt" in paths


def test_move_into_folder_carries_children():
    pid = _new_project("ws-mv-folder")
    workspace.save_upload(pid, "src/one.txt", b"1")
    workspace.save_upload(pid, "src/sub/two.txt", b"2")
    workspace.move_file(pid, "src", "dst")
    paths = {f.path for f in workspace.list_files(pid)}
    assert "dst/one.txt" in paths and "dst/sub/two.txt" in paths
    assert not any(p.startswith("src") for p in paths)


def test_move_rejects_existing_target():
    import pytest
    from app.backends.errors import Conflict

    pid = _new_project("ws-mv-conflict")
    workspace.save_upload(pid, "a.txt", b"a")
    workspace.save_upload(pid, "b.txt", b"b")
    with pytest.raises(Conflict):
        workspace.move_file(pid, "a.txt", "b.txt")


def test_move_rejects_folder_into_own_subtree():
    import pytest
    from app.backends.errors import BadRequest

    pid = _new_project("ws-mv-self")
    workspace.save_upload(pid, "dir/f.txt", b"x")
    with pytest.raises(BadRequest):
        workspace.move_file(pid, "dir", "dir/child")


def test_listing_hides_framework_internal_dot_dirs():
    """Framework-internal dot dirs never surface in the listing — including the
    LEGACY workspace-root spots older SDK tools littered (.locks etc.); a
    user-facing dot dir like .github stays visible."""
    import pathlib

    pid = _new_project("ws-hidden")
    root = pathlib.Path(workspace._project_path(pid))
    for d in (".locks", ".ms_agent_artifacts", ".index", ".temp", ".fork-staging"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "x.lock").write_text("x")
    (root / ".github").mkdir(exist_ok=True)
    (root / ".github" / "ci.yml").write_text("on: push")
    (root / "kept.txt").write_text("k")

    paths = {f.path for f in workspace.list_files(pid)}
    assert "kept.txt" in paths
    assert ".github" in paths or ".github/ci.yml" in paths  # user dot-dir kept
    hidden = {".locks", ".ms_agent_artifacts", ".index", ".temp", ".fork-staging"}
    assert not any(p.split("/")[0] in hidden for p in paths)


def test_listing_shows_ms_agent_and_user_memory_but_hides_dumps():
    """`.ms_agent` is visible (future permission files stay hand-manageable);
    its pure-machinery subtrees (snapshots git store, transient locks) are
    hidden wholesale; and under the VISIBLE memory/ dir the user's own memory
    (MEMORY.md) shows while the SDK's <tag>.yaml/.json state dumps — the main
    Agent-default AND agent-tool workers, any tag — stay hidden."""
    import pathlib

    pid = _new_project("ws-msa")
    root = pathlib.Path(workspace._project_path(pid))
    # Visible: .ms_agent + a (future) permission json.
    (root / ".ms_agent").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "permissions.json").write_text("{}")
    # Machinery hidden wholesale.
    (root / ".ms_agent" / "snapshots" / "objects").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "snapshots" / "objects" / "ab12").write_text("blob")
    (root / ".ms_agent" / "locks").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "locks" / "plan.lock").write_text("x")
    # memory/: user memory VISIBLE, save_history dumps (any tag) HIDDEN.
    (root / ".ms_agent" / "memory").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "memory" / "MEMORY.md").write_text("- remembered")
    (root / ".ms_agent" / "memory" / "Agent-default.yaml").write_text("llm: {}")
    (root / ".ms_agent" / "memory" / "Agent-default.json").write_text("[]")
    (root / ".ms_agent" / "memory" / "worker-a1b2c3d4.yaml").write_text("llm: {}")
    (root / ".ms_agent" / "memory" / "worker-a1b2c3d4.json").write_text("[]")

    paths = {f.path for f in workspace.list_files(pid)}
    assert ".ms_agent" in paths  # the dir itself surfaces
    assert ".ms_agent/permissions.json" in paths  # manageable state visible
    assert ".ms_agent/memory/MEMORY.md" in paths  # user memory visible
    # Machinery hidden.
    assert not any(
        p.startswith(".ms_agent/snapshots") or p.startswith(".ms_agent/locks")
        for p in paths
    )
    # save_history dumps (any tag) hidden, but the memory dir itself is fine.
    assert not any(
        p.endswith(".yaml") or p.endswith(".json")
        for p in paths
        if p.startswith(".ms_agent/memory/")
    )


def test_by_path_read_of_hidden_file_is_404():
    """A listing-hidden file (e.g. an .ms_agent/memory state dump, which embeds
    API keys) must not be readable by direct path via get_file / raw_file —
    otherwise hiding it from the tree would be cosmetic."""
    import pathlib

    from app.backends.errors import NotFound

    pid = _new_project("ws-bypath")
    root = pathlib.Path(workspace._project_path(pid))
    (root / ".ms_agent" / "memory").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "memory" / "Agent-default.yaml").write_text(
        "llm:\n  deepseek_api_key: sk-secret\n"
    )
    (root / "shown.txt").write_text("ok")

    dump = ".ms_agent/memory/Agent-default.yaml"
    for fn in (workspace.get_file, workspace.raw_file):
        try:
            fn(pid, dump)
            assert False, f"{fn.__name__} leaked a hidden file"
        except NotFound:
            pass
    # A normal (visible) file still reads fine.
    assert workspace.get_file(pid, "shown.txt").content == "ok"


def _unzip(pid: str, path: str = "") -> tuple[str, dict[str, bytes]]:
    """Drain the streamed archive and read it back as {name-in-zip: bytes}."""
    import io
    import zipfile

    name, chunks = workspace.archive(pid, path)
    blob = b"".join(chunks)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        assert zf.testzip() is None
        return name, {n: zf.read(n) for n in zf.namelist()}


def test_archive_streams_a_readable_zip_of_the_whole_workspace():
    """The server-built archive replaced client-side zipping, so the bytes it
    streams have to be a valid zip on their own — it is written to an unseekable
    sink, which is the part that could silently produce a broken central
    directory."""
    pid = _new_project("ws-zip")
    workspace.save_upload(pid, "a.txt", b"one")
    workspace.save_upload(pid, "deep/nested/b.txt", b"two")
    workspace.save_upload(pid, "logo.png", _PNG)

    name, members = _unzip(pid)
    assert name.endswith(".zip")
    assert members["a.txt"] == b"one"
    assert members["deep/nested/b.txt"] == b"two"
    # Binary survives the compress/decompress round-trip byte for byte.
    assert members["logo.png"] == _PNG


def test_archive_streams_incrementally_rather_than_buffering():
    """The point of the endpoint is that neither side holds the whole archive, so
    a multi-file workspace must come out as several chunks. One chunk would mean
    the generator had buffered everything before yielding."""
    pid = _new_project("ws-zip-stream")
    # Incompressible-ish payloads, each well over the flush threshold.
    import os

    for i in range(3):
        workspace.save_upload(pid, f"big{i}.bin", os.urandom(300 * 1024))

    _, chunks = workspace.archive(pid)
    assert sum(1 for c in chunks if c) > 3


def test_archive_of_a_folder_is_rooted_at_that_folder():
    """Names are relative to the folder's PARENT, so it unpacks as itself instead
    of spilling its contents into the cwd — what the client-side zip did with its
    stripPrefix."""
    pid = _new_project("ws-zip-folder")
    workspace.save_upload(pid, "src/utils/a.ts", b"export {}")
    workspace.save_upload(pid, "src/main.ts", b"main")
    workspace.save_upload(pid, "outside.txt", b"no")

    name, members = _unzip(pid, "src/utils")
    assert name == "utils.zip"
    assert set(members) == {"utils/a.ts"}


def test_archive_never_ships_listing_hidden_files():
    """The security boundary: `.ms_agent/memory` dumps embed API keys and are
    hidden from the tree AND from by-path reads, so a bulk download must not be
    the one route that hands them out."""
    import pathlib

    pid = _new_project("ws-zip-hidden")
    root = pathlib.Path(workspace._project_path(pid))
    (root / ".ms_agent" / "memory").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "memory" / "Agent-default.yaml").write_text(
        "llm:\n  deepseek_api_key: sk-secret\n"
    )
    (root / ".ms_agent" / "memory" / "MEMORY.md").write_text("- remembered")
    (root / ".ms_agent" / "snapshots").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "snapshots" / "ab12").write_text("blob")
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "config").write_text("[core]")
    workspace.save_upload(pid, "shown.txt", b"ok")

    _, members = _unzip(pid)
    assert "shown.txt" in members
    assert ".ms_agent/memory/MEMORY.md" in members  # user memory is not hidden
    assert not any("snapshots" in n or n.startswith(".git/") for n in members)
    assert not any(n.endswith((".yaml", ".json")) for n in members
                   if n.startswith(".ms_agent/memory/"))
    assert not any(b"sk-secret" in b for b in members.values())


def test_archive_rejects_a_missing_hidden_or_file_target():
    """Validation happens before the response starts, so these surface as real
    status codes rather than a truncated download. A file target is refused
    outright: raw_file serves those, and zipping one instead would hand back an
    unexpected format."""
    import pathlib

    import pytest

    from app.backends.errors import BadRequest, NotFound

    pid = _new_project("ws-zip-reject")
    root = pathlib.Path(workspace._project_path(pid))
    (root / ".ms_agent" / "snapshots").mkdir(parents=True, exist_ok=True)
    (root / ".ms_agent" / "snapshots" / "ab12").write_text("blob")
    workspace.save_upload(pid, "a.txt", b"one")

    with pytest.raises(NotFound):
        workspace.archive(pid, "nope")
    with pytest.raises(NotFound):
        workspace.archive(pid, ".ms_agent/snapshots")
    with pytest.raises(BadRequest):
        workspace.archive(pid, "a.txt")
    with pytest.raises(BadRequest):
        workspace.archive(pid, "../escape")


def _client() -> TestClient:
    from app.api.workspace import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_version_matches_complete_original_bytes():
    pid = _new_project("ws-version-bytes")
    data = ("a\r\n" * 200_000 + "保留尾部\r\n").encode("utf-8")
    workspace.save_upload(pid, "full.txt", data)
    got = workspace.get_file(pid, "full.txt")
    assert got.content.encode("utf-8") == data
    assert got.version == hashlib.sha256(data).hexdigest()
    assert got.size == len(data)
    assert got.preview == got.content[:200]
    assert all(f.version is None for f in workspace.list_files(pid))


def test_http_update_requires_version_and_conflicts_without_changing_file():
    pid = _new_project("ws-version-http")
    workspace.save_upload(pid, "a.txt", b"original")
    url = f"/api/projects/{pid}/workspace/files/a.txt"
    with _client() as client:
        got = client.get(url).json()["data"]
        assert client.put(url, json={"content": "missing version"}).status_code == 422
        assert client.put(url, json={"content": "wrong type", "expected_version": 1}).status_code == 422
        saved = client.put(url, json={"content": "edited", "expected_version": got["version"]})
        assert saved.status_code == 200
        assert saved.json()["data"]["version"] == hashlib.sha256(b"edited").hexdigest()
        stale = client.put(url, json={"content": "lost update", "expected_version": got["version"]})
        assert stale.status_code == 409
    assert workspace.get_file(pid, "a.txt").content == "edited"


@pytest.mark.parametrize("failure", ["partial", "short", "flush", "close", "fsync", "replace", "cancel"])
def test_failed_atomic_save_preserves_original_and_can_retry(monkeypatch, failure):
    pid = _new_project(f"ws-atomic-{failure}")
    workspace.save_upload(pid, "folder/a.txt", b"original")
    root = Path(workspace._project_path(pid))
    target = root / "folder/a.txt"
    target.chmod(0o640)
    version = workspace.get_file(pid, "folder/a.txt").version
    real_fdopen = os.fdopen

    class FailingWrite:
        def __init__(self, source):
            self.source = source

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.source.close()
            if failure == "close":
                raise OSError("close failed")

        def write(self, data):
            if failure in ("partial", "short", "cancel"):
                self.source.write(data[:3])
                if failure == "short":
                    return 3
                if failure == "cancel":
                    raise KeyboardInterrupt()
                raise OSError("disk full after partial write")
            return self.source.write(data)

        def flush(self):
            if failure == "flush":
                raise OSError("disk full during flush")
            return self.source.flush()

    with monkeypatch.context() as patch:
        if failure in ("partial", "short", "flush", "close", "cancel"):
            patch.setattr(workspace.os, "fdopen", lambda fd, mode:
                          FailingWrite(real_fdopen(fd, mode)) if mode == "wb" else real_fdopen(fd, mode))
        elif failure == "fsync":
            patch.setattr(workspace.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("fsync failed")))
        else:
            patch.setattr(workspace.os, "replace", lambda *_args, **_kwargs:
                          (_ for _ in ()).throw(OSError("replace failed")))
        with pytest.raises(KeyboardInterrupt if failure == "cancel" else NotFound):
            workspace.update_file(pid, "folder/a.txt", WorkspaceFileUpdate(
                content="replacement", expected_version=version))
    assert target.read_bytes() == b"original"
    assert workspace.get_file(pid, "folder/a.txt").version == version
    assert not list(root.rglob(f"{workspace._WRITE_PREFIX}*"))
    saved = workspace.update_file(pid, "folder/a.txt", WorkspaceFileUpdate(
        content="replacement", expected_version=version))
    assert target.read_bytes() == b"replacement"
    assert saved.version == hashlib.sha256(b"replacement").hexdigest()
    assert target.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("relative", ["", ".", "././"])
def test_delete_workspace_root_is_rejected_without_touching_tree(relative):
    pid = _new_project("ws-no-root-delete")
    workspace.save_upload(pid, "nested/keep.txt", b"keep")
    root = Path(workspace._project_path(pid))
    hidden = root / ".ms_agent/memory/worker.json"
    hidden.parent.mkdir(parents=True, exist_ok=True)
    hidden.write_bytes(b"internal-state")

    def snapshot():
        return {path.relative_to(root).as_posix():
                path.read_bytes() if path.is_file() else None
                for path in root.rglob("*")}

    before = snapshot()
    inode = root.stat().st_ino
    with pytest.raises(BadRequest, match="workspace root"):
        workspace.delete_file(pid, relative)
    assert root.is_dir() and root.stat().st_ino == inode
    assert snapshot() == before


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["partial", "short", "flush", "close", "fsync", "replace", "fdopen", "cancel"])
def test_failed_atomic_upload_leaves_no_partial_file(monkeypatch, existing, failure):
    pid = _new_project(f"ws-upload-failure-{existing}-{failure}")
    root = Path(workspace._project_path(pid))
    target = root / "new/folder/a.bin"
    if existing:
        workspace.save_upload(pid, "new/folder/a.bin", b"original")
    before = target.stat() if existing else None
    real_fdopen = os.fdopen

    class FailingWrite:
        def __init__(self, source):
            self.source = source

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.source.close()
            if failure == "close":
                raise OSError("close failed")

        def write(self, data):
            if failure in ("partial", "short", "cancel"):
                self.source.write(data[:3])
                if failure == "short":
                    return 3
                if failure == "cancel":
                    raise KeyboardInterrupt()
                raise OSError("partial upload")
            return self.source.write(data)

        def flush(self):
            if failure == "flush":
                raise OSError("flush failed")
            self.source.flush()

    with monkeypatch.context() as patch:
        if failure in ("partial", "short", "flush", "close", "cancel", "fdopen"):
            def fdopen(fd, mode):
                if mode != "wb":
                    return real_fdopen(fd, mode)
                if failure == "fdopen":
                    raise OSError("fdopen failed")
                return FailingWrite(real_fdopen(fd, mode))

            patch.setattr(workspace.os, "fdopen", fdopen)
        else:
            def fail(*_args, **_kwargs):
                raise OSError(f"{failure} failed")

            patch.setattr(workspace.os, "fsync" if failure == "fsync" else "replace", fail)
        with pytest.raises(KeyboardInterrupt if failure == "cancel" else BadRequest):
            workspace.save_upload(pid, "new/folder/a.bin", b"replacement")
    if existing:
        assert target.read_bytes() == b"original"
        after = target.stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    else:
        assert not target.exists()
    assert not list(root.rglob(f"{workspace._WRITE_PREFIX}*"))
    saved = workspace.save_upload(pid, "new/folder/a.bin", b"replacement")
    assert saved.size == len(b"replacement")
    assert target.read_bytes() == b"replacement"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes and descriptor metadata")
@pytest.mark.parametrize("operation", ["update", "upload"])
def test_atomic_write_refuses_read_only_target(operation):
    if os.geteuid() == 0:
        pytest.skip("root can write mode-readonly files")
    pid = _new_project("ws-read-only")
    workspace.save_upload(pid, "a.txt", b"original")
    version = workspace.get_file(pid, "a.txt").version
    target = Path(workspace._project_path(pid)) / "a.txt"
    target.chmod(0o444)
    before = target.stat()
    try:
        with pytest.raises(NotFound if operation == "update" else BadRequest):
            if operation == "update":
                workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
                    content="replacement", expected_version=version))
            else:
                workspace.save_upload(pid, "a.txt", b"replacement")
        assert target.read_bytes() == b"original"
        after = target.stat()
        assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (
            before.st_ino, before.st_mode, before.st_mtime_ns)
        assert not list(target.parent.glob(f"{workspace._WRITE_PREFIX}*"))
    finally:
        target.chmod(0o644)


@pytest.mark.skipif(os.name == "nt", reason="POSIX writable descriptor check")
@pytest.mark.parametrize("operation", ["update", "upload"])
def test_atomic_write_checks_actual_write_access_without_truncation(monkeypatch, operation):
    pid = _new_project("ws-denied-write")
    workspace.save_upload(pid, "a.txt", b"original")
    version = workspace.get_file(pid, "a.txt").version
    root = Path(workspace._project_path(pid))
    real_open = os.open
    checked = False

    def denied_open(path, flags, *args, **kwargs):
        nonlocal checked
        if path == "a.txt" and flags & os.O_RDWR:
            checked = True
            assert flags & os.O_NOFOLLOW
            assert not flags & (os.O_TRUNC | os.O_CREAT)
            raise PermissionError("ACL denies writing despite mode 0644")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(workspace.os, "open", denied_open)
    with pytest.raises(NotFound if operation == "update" else BadRequest):
        if operation == "update":
            workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
                content="replacement", expected_version=version))
        else:
            workspace.save_upload(pid, "a.txt", b"replacement")
    assert checked
    assert (root / "a.txt").read_bytes() == b"original"
    assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX metadata preservation")
@pytest.mark.parametrize("operation", ["update", "upload"])
def test_atomic_write_preserves_mode_and_ownership(operation):
    pid = _new_project("ws-metadata")
    workspace.save_upload(pid, "a.txt", b"original")
    target = Path(workspace._project_path(pid)) / "a.txt"
    target.chmod(0o640)
    before = target.stat()
    if operation == "update":
        workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
            content="replacement", expected_version=hashlib.sha256(b"original").hexdigest()))
    else:
        workspace.save_upload(pid, "a.txt", b"replacement")
    after = target.stat()
    assert target.read_bytes() == b"replacement"
    assert after.st_ino != before.st_ino
    assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)


@pytest.mark.skipif(os.name == "nt", reason="POSIX metadata preservation")
@pytest.mark.parametrize("operation", ["update", "upload"])
def test_metadata_copy_failure_aborts_without_losing_original(monkeypatch, operation):
    pid = _new_project("ws-metadata-failure")
    workspace.save_upload(pid, "a.txt", b"original")
    root = Path(workspace._project_path(pid))
    target = root / "a.txt"
    before = target.stat()

    def fail_copy(source, destination):
        assert os.fstat(source).st_ino == before.st_ino
        assert os.fstat(destination).st_ino != before.st_ino
        os.fchmod(destination, 0o400)  # a partially applied metadata copy
        raise OSError("metadata preservation failed")

    monkeypatch.setattr(workspace, "_copy_file_metadata", fail_copy)
    with pytest.raises(NotFound if operation == "update" else BadRequest):
        if operation == "update":
            workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
                content="replacement", expected_version=hashlib.sha256(b"original").hexdigest()))
        else:
            workspace.save_upload(pid, "a.txt", b"replacement")
    assert target.read_bytes() == b"original"
    after = target.stat()
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (
        before.st_ino, before.st_mode, before.st_mtime_ns)
    assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX metadata syscalls")
@pytest.mark.parametrize("operation", ["update", "upload"])
def test_native_metadata_copy_error_is_not_ignored(monkeypatch, operation):
    pid = _new_project("ws-native-metadata-error")
    workspace.save_upload(pid, "a.txt", b"original")
    root = Path(workspace._project_path(pid))

    def denied_chmod(*_args):
        raise PermissionError("Cannot apply the preserved file mode")

    monkeypatch.setattr(workspace.os, "fchmod", denied_chmod)
    with pytest.raises(NotFound if operation == "update" else BadRequest):
        if operation == "update":
            workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
                content="replacement", expected_version=hashlib.sha256(b"original").hexdigest()))
        else:
            workspace.save_upload(pid, "a.txt", b"replacement")
    assert (root / "a.txt").read_bytes() == b"original"
    assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX noncooperating inode replacement")
@pytest.mark.parametrize("operation", ["update", "upload", "new-upload"])
def test_atomic_commit_refuses_changed_destination_without_retry(monkeypatch, operation):
    pid = _new_project("ws-commit-race")
    root = Path(workspace._project_path(pid))
    if operation != "new-upload":
        workspace.save_upload(pid, "a.txt", b"original")
    real_fsync = os.fsync
    calls = 0

    def replace_destination(fd):
        nonlocal calls
        calls += 1
        real_fsync(fd)
        other = root / "other.txt"
        other.write_bytes(b"concurrent-winner")
        os.replace(other, root / "a.txt")

    monkeypatch.setattr(workspace.os, "fsync", replace_destination)
    with pytest.raises(Conflict):
        if operation == "update":
            workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
                content="replacement", expected_version=hashlib.sha256(b"original").hexdigest()))
        else:
            workspace.save_upload(pid, "a.txt", b"replacement")
    assert calls == 1
    assert (root / "a.txt").read_bytes() == b"concurrent-winner"
    assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))


def test_concurrent_dedup_uploads_keep_every_distinct_file():
    pid = _new_project("ws-concurrent-uploads")
    ready = threading.Barrier(4)

    def upload(data):
        ready.wait(timeout=5)
        return workspace.save_upload(pid, "uploads/a.bin", data, dedup=True)

    contents = [b"first", b"second", b"third", b"fourth"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        saved = list(pool.map(upload, contents))
    assert len({entry.path for entry in saved}) == 4
    root = Path(workspace._project_path(pid))
    for entry, data in zip(saved, contents):
        assert (root / entry.path).read_bytes() == data
    assert not list(root.rglob(f"{workspace._WRITE_PREFIX}*"))


def test_atomic_staging_is_hidden_from_read_download_and_archive(monkeypatch):
    pid = _new_project("ws-atomic-hidden")
    workspace.save_upload(pid, "a.txt", b"original")
    root = Path(workspace._project_path(pid))
    version = workspace.get_file(pid, "a.txt").version
    real_fsync = os.fsync
    observed = False

    def inspect_stage(fd):
        nonlocal observed
        staged, = root.glob(f"{workspace._WRITE_PREFIX}*")
        observed = True
        assert staged.read_bytes() == b"replacement"
        assert staged.name not in {entry.path for entry in workspace.list_files(pid)}
        for read in (workspace.get_file, workspace.raw_file):
            with pytest.raises(NotFound):
                read(pid, staged.name)
        with pytest.raises(NotFound):
            workspace.archive(pid, staged.name)
        with zipfile.ZipFile(io.BytesIO(b"".join(workspace.archive(pid)[1]))) as archive:
            assert staged.name not in archive.namelist()
            assert archive.read("a.txt") == b"original"
        real_fsync(fd)

    monkeypatch.setattr(workspace.os, "fsync", inspect_stage)
    workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
        content="replacement", expected_version=version))
    assert observed
    assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))


@pytest.mark.parametrize("relative", [
    ".GiT/config", "SeSsIoNs/log.json", ".Ms_AgEnT/SnApShOtS/history.txt",
    ".ms_agent/MeMoRy/worker.JSON", "nested/.GIT/config",
])
def test_hidden_names_are_case_insensitive_on_every_platform(relative):
    pid = _new_project("ws-hidden-case")
    root = Path(workspace._project_path(pid))
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"synthetic-hidden-state")
    for read in (workspace.get_file, workspace.raw_file, workspace.archive):
        with pytest.raises(NotFound):
            read(pid, relative)
    with pytest.raises(NotFound):
        workspace.move_file(pid, relative, "visible.txt")
    assert relative not in {entry.path for entry in workspace.list_files(pid)}
    with zipfile.ZipFile(io.BytesIO(b"".join(workspace.archive(pid)[1]))) as archive:
        assert all(archive.read(name) != b"synthetic-hidden-state" for name in archive.namelist()
                   if not name.endswith("/"))


@pytest.mark.parametrize("source, hidden", [
    (".ms_agent", ".ms_agent/snapshots/secret.txt"),
    (".ms_agent/memory", ".ms_agent/memory/worker.json"),
    (".ms_agent/memory/nested", ".ms_agent/memory/nested/worker.json"),
    ("outer/.ms_agent", "outer/.ms_agent/locks/secret.txt"),
    (".ms_agent", ".ms_agent/skill-state/readers/state.txt"),
    (".ms-agent", ".ms-agent/skill-state/readers/state.txt"),
    ("outer/.ms-agent", "outer/.ms-agent/skill-state/readers/state.txt"),
    ("outer/.Ms-AgEnT", "outer/.Ms-AgEnT/SkIlL-StAtE/readers/state.txt"),
])
def test_moving_internal_containers_cannot_reveal_hidden_children(source, hidden):
    pid = _new_project("ws-protected-move")
    root = Path(workspace._project_path(pid))
    target = root / hidden
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"synthetic-hidden-state")
    with pytest.raises(BadRequest):
        workspace.move_file(pid, source, "relocated")
    assert target.read_bytes() == b"synthetic-hidden-state"
    assert not (root / "relocated").exists()
    with zipfile.ZipFile(io.BytesIO(b"".join(workspace.archive(pid)[1]))) as archive:
        assert all(archive.read(name) != b"synthetic-hidden-state" for name in archive.namelist()
                   if not name.endswith("/"))


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent', '.Ms_AgEnT', '.Ms-AgEnT'])
def test_ancestor_move_keeps_skill_state_reserved(internal):
    pid = _new_project('ws-skill-state-ancestor')
    root = Path(workspace._project_path(pid))
    relative = f'outer/nested/{internal}/skill-state/readers/state.bin'
    target = root / relative
    target.parent.mkdir(parents=True)
    target.write_bytes(b'reserved state')
    workspace.save_upload(pid, 'outer/notes.txt', b'visible')
    workspace.move_file(pid, 'outer', 'relocated')
    moved = relative.replace('outer/', 'relocated/', 1)
    for action in (
        lambda: workspace.get_file(pid, moved),
        lambda: workspace.delete_file(pid, moved),
        lambda: workspace.save_upload(pid, moved, b'replacement'),
        lambda: workspace.move_file(pid, moved, 'exposed.lease'),
    ):
        with pytest.raises(NotFound):
            action()
    assert (root / moved).read_bytes() == b'reserved state'
    assert workspace.get_file(pid, 'relocated/notes.txt').content == 'visible'
    assert moved not in {entry.path for entry in workspace.list_files(pid)}
    _, members = _unzip(pid)
    assert moved not in members


def test_protected_moves_preserve_hidden_ancestry_and_visible_memory():
    pid = _new_project("ws-preserve-move")
    root = Path(workspace._project_path(pid))
    memory = root / ".ms_agent/memory/nested"
    memory.mkdir(parents=True, exist_ok=True)
    (memory / "worker.json").write_bytes(b"synthetic-hidden-state")
    (memory / "MEMORY.md").write_text("human memory")
    workspace.move_file(pid, ".ms_agent/memory/nested", ".ms_agent/memory/renamed")
    with pytest.raises(BadRequest):
        workspace.move_file(pid, ".ms_agent", "outer/.ms_agent")
    assert workspace.get_file(pid, ".ms_agent/memory/renamed/MEMORY.md").content == "human memory"
    with pytest.raises(NotFound):
        workspace.raw_file(pid, ".ms_agent/memory/renamed/worker.json")
    workspace.move_file(pid, ".ms_agent/memory/renamed/MEMORY.md", "MEMORY.md")
    assert workspace.get_file(pid, "MEMORY.md").content == "human memory"


def test_two_concurrent_precondition_writes_only_one_succeeds():
    pid = _new_project("ws-version-concurrent")
    workspace.save_upload(pid, "a.txt", b"original")
    version = workspace.get_file(pid, "a.txt").version
    ready = threading.Barrier(2)

    def save(content):
        ready.wait(timeout=5)
        try:
            workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
                content=content, expected_version=version))
            return content, 200
        except Conflict as exc:
            return content, exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["first", "second"]))
    assert sorted(status for _, status in results) == [200, 409]
    winner = next(content for content, status in results if status == 200)
    assert workspace.get_file(pid, "a.txt").content == winner


@pytest.mark.parametrize("writer", ["write_file", "write_bytes", "save_upload"])
def test_sdk_writes_share_api_critical_section(monkeypatch, writer):
    from ms_agent.project import Workspace

    pid = _new_project(f"ws-sdk-lock-{writer}")
    workspace.save_upload(pid, "a.txt", b"original")
    version = workspace.get_file(pid, "a.txt").version
    sdk = Workspace(workspace._project_path(pid))
    comparing = threading.Event()
    resume = threading.Event()
    sdk_started = threading.Event()
    sdk_finished = threading.Event()
    real_open = workspace._open_file

    def paused_open(root, target, mode="rb", **kwargs):
        source = real_open(root, target, mode, **kwargs)
        if mode == "rb":
            comparing.set()
            assert resume.wait(timeout=5)
        return source

    monkeypatch.setattr(workspace, "_open_file", paused_open)

    def sdk_write():
        sdk_started.set()
        if writer == "write_file":
            sdk.write_file("a.txt", "SDK")
        elif writer == "write_bytes":
            sdk.write_bytes("a.txt", b"SDK")
        else:
            sdk.save_upload("a.txt", io.BytesIO(b"SDK"))
        sdk_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        api = pool.submit(workspace.update_file, pid, "a.txt", WorkspaceFileUpdate(
            content="API", expected_version=version))
        assert comparing.wait(timeout=5)
        other = pool.submit(sdk_write)
        try:
            assert sdk_started.wait(timeout=5)
            assert not sdk_finished.wait(timeout=0.05)
        finally:
            resume.set()
        assert api.result(timeout=5).version == hashlib.sha256(b"API").hexdigest()
        other.result(timeout=5)
    got = workspace.get_file(pid, "a.txt")
    assert got.content == "SDK"
    with pytest.raises(Conflict):
        workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
            content="stale", expected_version=version))


@pytest.mark.parametrize("alias_kind", [
    "hidden-file", "external-file", "visible-file", "dangling",
    "hidden-directory", "external-directory", "visible-directory",
])
def test_symlink_aliases_are_rejected_everywhere(tmp_path, alias_kind):
    pid = _new_project(f"ws-link-{alias_kind}")
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, "visible/file.txt", b"visible")
    version = workspace.get_file(pid, "visible/file.txt").version
    hidden = root / ".ms_agent" / "memory"
    hidden.mkdir(parents=True, exist_ok=True)
    (hidden / "file.yaml").write_bytes(b"synthetic-hidden-secret")
    external = tmp_path / "external"
    external.mkdir()
    (external / "file.txt").write_bytes(b"synthetic-external-secret")
    targets = {
        "hidden-file": hidden / "file.yaml",
        "external-file": external / "file.txt",
        "visible-file": root / "visible/file.txt",
        "dangling": tmp_path / "missing",
        "hidden-directory": hidden,
        "external-directory": external,
        "visible-directory": root / "visible",
    }
    directory = alias_kind.endswith("directory")
    alias = root / ("linked" if directory else "alias.txt")
    alias.symlink_to(targets[alias_kind], target_is_directory=directory)
    rel = ("linked/file.yaml" if alias_kind == "hidden-directory" else
           "linked/file.txt" if directory else "alias.txt")
    actions = [
        lambda: workspace.get_file(pid, rel),
        lambda: workspace.raw_file(pid, rel),
        lambda: workspace.save_upload(pid, rel, b"overwrite", dedup=True),
        lambda: workspace.update_file(pid, rel, WorkspaceFileUpdate(
            content="overwrite", expected_version=version)),
        lambda: workspace.create_file(pid, WorkspaceFileCreate(path=rel)),
        lambda: workspace.delete_file(pid, rel),
        lambda: workspace.move_file(pid, rel, "moved.txt"),
        lambda: workspace.move_file(pid, "visible/file.txt", rel),
        lambda: workspace.archive(pid, alias.name),
    ]
    for action in actions:
        with pytest.raises((BadRequest, NotFound)):
            action()
    paths = {f.path for f in workspace.list_files(pid)}
    assert not any(p == alias.name or p.startswith(alias.name + "/") for p in paths)
    _, members = _unzip(pid)
    assert not any(p == alias.name or p.startswith(alias.name + "/") for p in members)
    assert not any(b"synthetic-hidden-secret" in value or b"synthetic-external-secret" in value
                   for value in members.values())
    assert (hidden / "file.yaml").read_bytes() == b"synthetic-hidden-secret"
    assert (external / "file.txt").read_bytes() == b"synthetic-external-secret"
    assert workspace.get_file(pid, "visible/file.txt").content == "visible"
    # Folder totals use exactly the same no-link, no-hidden boundary.
    assert workspace.get_file(pid, ".ms_agent/memory").size == 0
    with _client() as client:
        prefix = f"/api/projects/{pid}/workspace"
        assert client.get(f"{prefix}/raw/{rel}").status_code in (400, 404)
        assert client.get(f"{prefix}/archive", params={"path": alias.name}).status_code in (400, 404)


@pytest.mark.parametrize("hidden_target", [False, True])
@pytest.mark.parametrize("parent_swap", [False, True])
@pytest.mark.parametrize("operation", ["get", "raw", "update", "upload", "archive"])
def test_swapped_link_at_actual_open_is_not_followed(
        monkeypatch, tmp_path, parent_swap, operation, hidden_target):
    """Swap AFTER prechecks, inside os.open, so an is_symlink check cannot win."""
    pid = _new_project(f"ws-open-swap-{operation}-{parent_swap}")
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, "folder/victim.txt", b"original")
    version = workspace.get_file(pid, "folder/victim.txt").version
    external = (root / ".ms_agent" / "snapshots" if hidden_target
                else tmp_path / "external")
    external.mkdir(parents=True, exist_ok=True)
    secret = external / "victim.txt"
    if hidden_target and not parent_swap:
        memory = root / ".ms_agent" / "memory"
        memory.mkdir(parents=True, exist_ok=True)
        secret = memory / "victim.yaml"
    secret.write_bytes(b"synthetic-external-secret")
    real_open = os.open
    swapped = False
    # Enumerate before the injected swap; secure open must defend the snapshot.
    chunks = workspace.archive(pid)[1] if operation == "archive" else None

    def swapping_open(path, flags, *args, **kwargs):
        nonlocal swapped
        expected_name = "folder" if parent_swap else "victim.txt"
        if path == expected_name and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            assert flags & os.O_NOFOLLOW
            if parent_swap:
                (root / "folder").rename(root / "old-folder")
                (root / "folder").symlink_to(external, target_is_directory=True)
            else:
                (root / "folder/victim.txt").unlink()
                (root / "folder/victim.txt").symlink_to(secret)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(workspace.os, "open", swapping_open)
    if operation == "archive":
        with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as zf:
            assert "folder/victim.txt" not in zf.namelist()
            assert all(b"synthetic-external-secret" not in zf.read(n) for n in zf.namelist())
    else:
        with pytest.raises((BadRequest, NotFound)):
            if operation == "get":
                workspace.get_file(pid, "folder/victim.txt")
            elif operation == "raw":
                workspace.raw_file(pid, "folder/victim.txt")
            elif operation == "update":
                workspace.update_file(pid, "folder/victim.txt", WorkspaceFileUpdate(
                    content="overwrite", expected_version=version))
            else:
                workspace.save_upload(pid, "folder/victim.txt", b"overwrite")
    assert swapped
    assert secret.read_bytes() == b"synthetic-external-secret"


def test_raw_response_keeps_validated_inode_and_closes_it(monkeypatch, tmp_path):
    from app.api.workspace import raw_file

    pid = _new_project("ws-raw-pinned")
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, "a.txt", b"original")
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"synthetic-secret")
    response = raw_file(pid, "a.txt")
    (root / "a.txt").unlink()
    (root / "a.txt").symlink_to(secret)
    app = FastAPI()

    @app.get("/pinned")
    def pinned():
        return response

    with TestClient(app) as client:
        got = client.get("/pinned")
    assert got.status_code == 200
    assert got.content == b"original"
    assert response.source.closed


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["http.response.start", "http.response.body"])
async def test_raw_response_closes_on_interrupted_send(tmp_path, stage):
    from app.api.workspace import _RawFileResponse

    path = tmp_path / "raw.txt"
    path.write_bytes(b"original")
    source = path.open("rb")
    response = _RawFileResponse(source, "text/plain")

    async def send(message):
        if message["type"] == stage:
            raise RuntimeError("synthetic disconnect")

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(RuntimeError, match="synthetic disconnect"):
        await response({"type": "http", "method": "GET", "headers": [],
                        "asgi": {"spec_version": "2.4"}}, receive, send)
    assert source.closed


@pytest.mark.parametrize("method,headers,status,body", [
    ("GET", {}, 200, b"0123456789"),
    ("GET", {"Range": "bytes=2-5"}, 206, b"2345"),
    ("GET", {"Range": "bytes=-3"}, 206, b"789"),
    ("GET", {"Range": "bytes=10-"}, 416, b""),
    ("GET", {"Range": "bytes=2-5", "If-Range": "stale"}, 200, b"0123456789"),
    ("HEAD", {}, 200, b""),
    ("HEAD", {"Range": "bytes=2-5"}, 206, b""),
])
def test_raw_response_preserves_file_response_semantics(method, headers, status, body):
    from app.api.workspace import raw_file

    pid = _new_project("ws-raw-range")
    workspace.save_upload(pid, "media.mp4", b"0123456789")
    sources = []
    app = FastAPI()

    @app.api_route("/media", methods=["GET", "HEAD"])
    def media():
        response = raw_file(pid, "media.mp4")
        sources.append(response.source)
        return response

    with TestClient(app) as client:
        got = client.request(method, "/media", headers=headers)
    assert got.status_code == status
    assert got.content == body
    if status != 416:
        assert got.headers["accept-ranges"] == "bytes"
        size = len(body) if method == "GET" else 4 if status == 206 else 10
        assert got.headers["content-length"] == str(size)
    if headers.get("Range") == "bytes=2-5" and status == 206:
        assert got.headers["content-range"] == "bytes 2-5/10"
    assert sources[0].closed


@pytest.mark.anyio
async def test_raw_response_disables_deferred_pathsend(tmp_path):
    from app.api.workspace import _RawFileResponse

    path = tmp_path / "raw.txt"
    path.write_bytes(b"original")
    source = path.open("rb")
    response = _RawFileResponse(source, "text/plain")
    messages = []

    async def send(message):
        messages.append(message)

    async def receive():
        return {"type": "http.disconnect"}

    await response({"type": "http", "method": "GET", "headers": [],
                    "extensions": {"http.response.pathsend": {}},
                    "asgi": {"spec_version": "2.4"}}, receive, send)
    assert all(message["type"] != "http.response.pathsend" for message in messages)
    assert b"".join(message.get("body", b"") for message in messages) == b"original"
    assert source.closed


@pytest.mark.parametrize("data,headers", [
    (b"", {}),
    (b"0123456789", {"Range": "bytes=0-1,8-9"}),
    (b"0123456789", {"Range": "bytes=2-5"}),
])
def test_raw_response_never_reopens_a_path(monkeypatch, tmp_path, data, headers):
    import anyio
    from app.api.workspace import _RawFileResponse

    path = tmp_path / "raw.bin"
    path.write_bytes(data)
    source = path.open("rb")

    async def forbidden_open(*args, **kwargs):
        raise AssertionError("Raw responses must read the secured descriptor")

    monkeypatch.setattr(anyio, "open_file", forbidden_open)
    app = FastAPI()

    @app.get("/raw")
    def raw():
        return _RawFileResponse(source, "application/octet-stream")

    with TestClient(app) as client:
        got = client.get("/raw", headers=headers)
    if headers.get("Range") == "bytes=2-5":
        assert got.status_code == 206
        assert got.content == b"2345"
    else:
        assert got.status_code == 200
        assert got.content == data
    assert int(got.headers["content-length"]) == len(got.content)
    assert source.closed


def test_replaced_workspace_root_is_rejected(monkeypatch, tmp_path):
    pid = _new_project("ws-root-link")
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, "a.txt", b"original")
    version = workspace.get_file(pid, "a.txt").version
    external = tmp_path / "external"
    external.mkdir()
    (external / "a.txt").write_bytes(b"synthetic-secret")
    old_root = root.with_name(root.name + "-original")
    root.rename(old_root)
    root.symlink_to(external, target_is_directory=True)
    # Keep the original project metadata available independently of its moved
    # directory, as with a cached/project-external metadata provider.
    monkeypatch.setattr(workspace, "_project_path", lambda _pid: str(root))
    try:
        for action in (
            lambda: workspace.get_file(pid, "a.txt"),
            lambda: workspace.raw_file(pid, "a.txt"),
            lambda: workspace.list_files(pid),
            lambda: workspace.archive(pid),
            lambda: workspace.update_file(pid, "a.txt", WorkspaceFileUpdate(
                content="overwrite", expected_version=version)),
            lambda: workspace.save_upload(pid, "a.txt", b"overwrite"),
        ):
            with pytest.raises(BadRequest):
                action()
        assert (external / "a.txt").read_bytes() == b"synthetic-secret"
    finally:
        root.unlink()
        old_root.rename(root)


def test_get_version_and_metadata_describe_actual_read(monkeypatch):
    pid = _new_project("ws-read-snapshot")
    workspace.save_upload(pid, "a.txt", b"old")
    real_open = workspace._open_file
    data = "new\r\n保留尾部".encode("utf-8")

    def replaced_open(root, target, mode="rb", **kwargs):
        target.write_bytes(data)  # Synthetic noncooperating writer after stat.
        return real_open(root, target, mode, **kwargs)

    monkeypatch.setattr(workspace, "_open_file", replaced_open)
    got = workspace.get_file(pid, "a.txt")
    assert got.content.encode("utf-8") == data
    assert got.version == hashlib.sha256(data).hexdigest()
    assert got.size == len(data)


def test_archive_closes_open_file_when_stream_is_cancelled(monkeypatch):
    pid = _new_project("ws-zip-cancel")
    workspace.save_upload(pid, "large.bin", os.urandom(300 * 1024))
    real_open = workspace._open_file
    opened = []

    def tracked_open(*args, **kwargs):
        source = real_open(*args, **kwargs)
        opened.append(source)
        return source

    monkeypatch.setattr(workspace, "_open_file", tracked_open)
    _, chunks = workspace.archive(pid)
    for chunk in chunks:
        assert chunk
        if any(not source.closed for source in opened):
            break
    assert any(not source.closed for source in opened)
    chunks.close()
    assert all(source.closed for source in opened)
