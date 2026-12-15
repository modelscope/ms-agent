"""Workspace adapter: binary-safe upload + type-aware read (ms_agent backend).

Guards the upload regression where files were persisted empty and binary
content was corrupted by UTF-8 coercion. Uses the real on-disk SDK workspace
(conftest isolates MS_AGENT_HOME), no LLM/network needed.
"""
import hashlib
import io
import os
import re
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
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


@pytest.mark.asyncio
async def test_cancelled_upload_waits_for_the_write_to_finish(monkeypatch):
    import asyncio
    from io import BytesIO

    from fastapi import UploadFile

    from app.api.workspace import upload_file

    pid = _new_project('ws-cancel-upload')
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    save = workspace.save_upload

    def blocked_write(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return save(*args, **kwargs)

    monkeypatch.setattr(workspace, 'save_upload', blocked_write)
    file = UploadFile(BytesIO(_PNG), filename='a.png')
    task = asyncio.create_task(upload_file(pid, file, path=None, dedup=False))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await file.close()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert (Path(workspace._project_path(pid)) / 'a.png').read_bytes() == _PNG


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
def test_http_lease_cannot_be_unlinked_to_bypass_busy_skill(internal):
    from ms_agent.skill.management.usage import SkillUseLease

    pid = _new_project('ws-http-lease')
    root = Path(workspace._project_path(pid))
    tree = root / internal / 'skills'
    relative = f'{internal}/skills/demo'
    workspace.save_upload(pid, f'{relative}/SKILL.md', b'original')
    api = f'/api/projects/{pid}/workspace/files'
    with _client() as client:
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            assert client.delete(f'{api}/{path.relative_to(root)}').status_code == 404
            assert client.delete(f'{api}/{relative}').status_code == 409
            response = client.post(f'{api}/move', json={'src': internal, 'dst': 'relocated'})
            assert response.status_code == 409
            assert (tree / 'demo/SKILL.md').read_bytes() == b'original'
        assert client.delete(f'{api}/{relative}').status_code == 200
    assert not (root / relative).exists()


@pytest.mark.parametrize('operation,change', [
    ('update', 'content'), ('update', 'restored-mtime'), ('upload', 'mtime'),
])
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


def test_upload_overwrites_same_path():
    pid = _new_project("ws-overwrite")
    workspace.save_upload(pid, "a.txt", b"one")
    workspace.save_upload(pid, "a.txt", b"two")
    assert workspace.get_file(pid, "a.txt").content == "two"


@pytest.mark.parametrize('name,pattern', [
    ('a.txt', r'a-\d{13}\.txt'),
    ('archive.tar.gz', r'archive\.tar-\d{13}\.gz'),
    ('notes', r'notes-\d{13}'),
    ('.env', r'\.env-\d{13}'),
])
def test_dedup_upload_keeps_first_name_and_timestamp_suffix(name, pattern):
    pid = _new_project("ws-dedup")
    path = f"user_files/{name}"
    first = workspace.save_upload(pid, path, b"one", dedup=True)
    second = workspace.save_upload(pid, path, b"two", dedup=True)
    assert first.path == path
    assert re.fullmatch(f"user_files/{pattern}", second.path)
    assert first.path != second.path
    root = Path(workspace._project_path(pid))
    assert (root / path).read_bytes() == b"one"
    assert (root / second.path).read_bytes() == b"two"


@pytest.mark.parametrize('data', [b'same', b'', _PNG])
def test_dedup_upload_reuses_identical_bytes(data):
    pid = _new_project("ws-dedup-same")
    first = workspace.save_upload(pid, "user_files/a.txt", data, dedup=True)
    target = Path(workspace._project_path(pid)) / first.path
    before = target.stat()
    second = workspace.save_upload(pid, "user_files/a.txt", data, dedup=True)
    # Re-uploading the exact same file reuses the inode and timestamps, not just its path.
    assert first.path == second.path == "user_files/a.txt"
    after = target.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (
        before.st_ino, before.st_mtime_ns, before.st_ctime_ns)


@pytest.mark.parametrize('dedup', [False, True])
def test_upload_rejects_existing_directory(dedup):
    pid = _new_project('ws-upload-directory-conflict')
    path = 'user_files/a.txt'
    workspace.save_upload(pid, f'{path}/keep.bin', b'keep')
    root = Path(workspace._project_path(pid))
    before = (root / path).stat()
    with pytest.raises(Conflict) as error:
        workspace.save_upload(pid, path, b'uploaded', dedup=dedup)
    assert error.value.status_code == 409
    assert (root / path).stat().st_ino == before.st_ino
    assert (root / path / 'keep.bin').read_bytes() == b'keep'
    assert {p.name for p in (root / 'user_files').iterdir()} == {'a.txt'}


@pytest.mark.parametrize('collision_kind', ['file', 'folder'])
def test_dedup_upload_retries_timestamp_collisions(monkeypatch, collision_kind):
    pid = _new_project('ws-dedup-timestamp-collision')
    workspace.save_upload(pid, 'user_files/a.txt', b'original')
    collision = 'user_files/a-1700000000000.txt'
    if collision_kind == 'file':
        workspace.save_upload(pid, collision, b'uploaded')
    else:
        workspace.create_file(pid, WorkspaceFileCreate(path=collision, kind='folder'))
    root = Path(workspace._project_path(pid))
    before = (root / collision).stat()
    monkeypatch.setattr(workspace.time, 'time', lambda: 1700000000)

    uploaded = workspace.save_upload(pid, 'user_files/a.txt', b'uploaded', dedup=True)
    assert uploaded.path == 'user_files/a-1700000000000-1.txt'
    assert (root / uploaded.path).read_bytes() == b'uploaded'
    assert (root / 'user_files/a.txt').read_bytes() == b'original'
    assert (root / collision).stat().st_ino == before.st_ino
    if collision_kind == 'file':
        assert (root / collision).read_bytes() == b'uploaded'
    else:
        assert (root / collision).is_dir() and not list((root / collision).iterdir())
    assert not list(root.rglob(f'{workspace._WRITE_PREFIX}*'))


@pytest.mark.parametrize('collision_kind', ['file', 'folder'])
def test_create_directory_api_dedup_uses_original_naming(monkeypatch, collision_kind):
    from app.api.workspace import router
    from app.core.envelope import register_exception_handlers

    pid = _new_project('ws-create-directory-conflict')
    path = 'user_files/tree.v1'
    if collision_kind == 'folder':
        workspace.save_upload(pid, f'{path}/keep.bin', _PNG)
    else:
        workspace.save_upload(pid, path, _PNG)
    root = Path(workspace._project_path(pid))
    before = (root / path).stat()
    monkeypatch.setattr(workspace.time, 'time', lambda: 1700000000)
    application = FastAPI()
    application.include_router(router)
    register_exception_handlers(application)
    url = f'/api/projects/{pid}/workspace/files'
    with TestClient(application) as client:
        response = client.post(url, json={'path': path, 'kind': 'folder'})
        assert response.status_code == response.json()['code'] == 409
        for expected in [f'{path}-1700000000000', f'{path}-1700000000000-1', 'user_files/new']:
            requested = path if expected.startswith(path) else expected
            response = client.post(url, json={'path': requested, 'kind': 'folder', 'dedup': True})
            assert response.status_code == 201
            assert response.json()['data']['path'] == expected
            assert (root / expected).is_dir()
    assert (root / path).stat().st_ino == before.st_ino
    if collision_kind == 'folder':
        assert (root / path / 'keep.bin').read_bytes() == _PNG
        assert {p.name for p in (root / path).iterdir()} == {'keep.bin'}
    else:
        assert (root / path).read_bytes() == _PNG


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


@pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent', '.Ms_AgEnT'])
def test_copy_filters_hidden_contents_before_relocating(internal):
    pid = _new_project('ws-copy-hidden')
    root = Path(workspace._project_path(pid))
    container = f'outer/{internal}'
    for relative in ('memory/MEMORY.md', 'memory/secret.yaml', 'skill-state/readers/lease',
                     'snapshots/objects/blob', '.git/config'):
        path = root / container / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('contents')
    copied = root / workspace.copy_file(pid, container, 'exposed').path
    assert [p.relative_to(copied).as_posix() for p in copied.rglob('*')
            if p.is_file()] == ['memory/MEMORY.md']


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


@pytest.mark.parametrize("folder", [False, True])
def test_failed_copy_removes_only_new_paths(monkeypatch, folder):
    pid = _new_project("ws-copy-rollback")
    root = Path(workspace._project_path(pid))
    workspace.save_upload(pid, "tree/a.bin", _PNG)
    workspace.save_upload(pid, "existing/file", b"keep")

    def fail(_fd):
        raise OSError("disk full")

    source = "tree" if folder else "tree/a.bin"
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        for dest in ("new/deep/file", "existing/file"):
            with pytest.raises(BadRequest):
                workspace.copy_file(pid, source, dest)
    assert not (root / "new").exists()
    assert list((root / "existing").iterdir()) == [root / "existing/file"]
    assert (root / "existing/file").read_bytes() == b"keep"
    assert (root / "tree/a.bin").read_bytes() == _PNG
    assert workspace.copy_file(pid, "tree/a.bin", "retry.bin").size == len(_PNG)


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


def test_http_copy_returns_actual_entry_and_broadcasts_only_success(monkeypatch):
    from app.core.events import event_bus

    pid = _new_project('ws-copy-http')
    workspace.save_upload(pid, 'a.png', _PNG)
    workspace.create_file(pid, WorkspaceFileCreate(path='empty', kind='folder'))
    events = []
    monkeypatch.setattr(event_bus, 'publish', events.append)
    url = f'/api/projects/{pid}/workspace/files/copy'
    with _client() as client:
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
            ({'src': '../outside', 'dst': 'new'}, 400),
            ({'src': 'a.png', 'dst': '.ms_agent/memory/secret.yaml'}, 404),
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
    from app.core.envelope import register_exception_handlers

    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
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


@pytest.mark.parametrize("operation,failure", [
    ("edit", "replace"), ("upload", "fsync"), ("create", "replace"),
])
def test_write_failure_is_atomic_and_retryable(monkeypatch, operation, failure):
    pid = _new_project("ws-atomic")
    root = Path(workspace._project_path(pid))
    target = root / "a.txt"
    if operation != "create":
        workspace.save_upload(pid, target.name, b"original")

    def save():
        if operation == "edit":
            body = WorkspaceFileUpdate(content="replacement",
                                       expected_version=hashlib.sha256(b"original").hexdigest())
            return workspace.update_file(pid, target.name, body)
        return workspace.save_upload(pid, target.name, b"replacement")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, failure, fail)
        with pytest.raises(NotFound if operation == "edit" else BadRequest):
            save()
    if operation == "create":
        assert not target.exists()
    else:
        assert target.read_bytes() == b"original"
    assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))
    save()
    assert target.read_bytes() == b"replacement"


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


@pytest.mark.parametrize("parent_link", [False, True])
def test_workspace_never_follows_external_links(tmp_path, parent_link):
    pid = _new_project("ws-link")
    root = Path(workspace._project_path(pid))
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"private")
    (root / "alias").symlink_to(tmp_path if parent_link else secret,
                               target_is_directory=parent_link)
    rel = "alias/secret.txt" if parent_link else "alias"
    with _client() as client:
        prefix = f"/api/projects/{pid}/workspace"
        assert client.get(f"{prefix}/raw/{rel}").status_code in (400, 404)
        assert client.get(f"{prefix}/files/{rel}").status_code in (400, 404)
        assert client.delete(f"{prefix}/files/{rel}").status_code in (400, 404)
    with pytest.raises((BadRequest, NotFound)):
        workspace.save_upload(pid, rel, b"overwrite")
    assert not any(f.path.startswith("alias") for f in workspace.list_files(pid))
    _, members = _unzip(pid)
    assert not any(name.startswith("alias") for name in members)
    assert secret.read_bytes() == b"private"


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
