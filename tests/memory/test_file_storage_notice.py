"""Memory tool results the user can act on."""
import asyncio
import errno
from threading import Event, Thread

import pytest

from ms_agent.utils import file_lock as lock_mod

from ms_agent.memory.unified.backends.file_based import FileBasedBackend
from ms_agent.memory.unified.config import MemoryConfig
from ms_agent.memory.unified.protocols import MemoryEntry
from ms_agent.memory.unified.storage import file_storage as storage_mod
from ms_agent.memory.unified.user_notice import (
    CHAR_LIMIT_NOTICE,
    DISK_NOTICE,
    MISSING_DIR_NOTICE,
    NO_SPACE_NOTICE,
    PERMISSION_NOTICE,
)


def test_document_compare_and_replace_serializes_entry_updates(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    editor = storage_mod.FileMemoryStorage(MemoryConfig(base_dir=str(tmp_path)))
    agent = storage_mod.FileMemoryStorage(MemoryConfig(base_dir=str(tmp_path)))
    editor.full_replace('original\n')
    compared, release, entered = Event(), Event(), Event()
    original_read = editor._read

    def paused_read():
        value = original_read()
        compared.set()
        assert release.wait(2)
        return value

    def add():
        entered.set()
        return agent._add_entry('agent note')

    monkeypatch.setattr(editor, '_read', paused_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(editor.full_replace, 'editor\n', expected_content='original\n')
        try:
            assert compared.wait(2)
            addition = pool.submit(add)
            assert entered.wait(2)
            assert not addition.done()
        finally:
            release.set()
        assert write.result(timeout=2)
        assert addition.result(timeout=2)
    assert agent.get_content() == 'editor\nagent note\n'
    with pytest.raises(storage_mod.MemoryContentConflict):
        agent.full_replace('stale', expected_content='original\n')
    assert agent.get_content() == 'editor\nagent note\n'


def test_memory_mutations_exclude_workspace_writes(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from pathlib import Path
    from threading import Event, get_ident

    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(usage, '_admission_directory',
                        lambda: tmp_path / 'admission')
    workspace = Workspace(tmp_path / 'workspace')
    workspace.write_file('MEMORY.md', 'original\n')
    storage = storage_mod.FileMemoryStorage(
        MemoryConfig(base_dir=str(workspace.root)))
    read, release, attempted, excluded, committed = (Event() for _ in range(5))
    writer_thread = []
    original_read = storage._read
    original_lock = usage.file_lock
    original_write = storage_mod.atomic_write_text

    def paused_read():
        value = original_read()
        if not read.is_set():
            read.set()
            assert release.wait(5)
        return value

    def observed_write(*args, **kwargs):
        original_write(*args, **kwargs)
        committed.set()

    @contextmanager
    def observed_lock(resource, **kwargs):
        is_writer = (writer_thread and get_ident() == writer_thread[0]
                     and Path(resource).parent == usage._admission_directory())
        if is_writer:
            # A real nonblocking attempt proves exclusion, without a sleep or
            # assuming a submitted worker has reached the lock yet.
            try:
                with original_lock(resource, timeout=0):
                    pass
            except TimeoutError:
                excluded.set()
            attempted.set()
        with original_lock(resource, **kwargs):
            if is_writer:
                assert committed.is_set()
            yield

    def mutate():
        writer_thread.append(get_ident())
        workspace.write_file('MEMORY.md', 'external\n')

    monkeypatch.setattr(storage, '_read', paused_read)
    monkeypatch.setattr(storage_mod, 'atomic_write_text', observed_write)
    monkeypatch.setattr(usage, 'file_lock', observed_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        saving = pool.submit(storage.full_replace, 'draft\n',
                             expected_content='original\n')
        try:
            assert read.wait(5)
            external = pool.submit(mutate)
            assert attempted.wait(5)
            assert excluded.is_set()
            assert not external.done()
            assert storage.memory_path.read_text() == 'original\n'
        finally:
            release.set()
        assert saving.result(timeout=5)
        assert committed.is_set()
        external.result(timeout=5)

    assert storage.get_content() == 'external\n'
    for stale in ('original\n', 'draft\n'):
        with pytest.raises(storage_mod.MemoryContentConflict):
            storage.full_replace('retry\n', expected_content=stale)
        assert storage.get_content() == 'external\n'
    assert storage.full_replace('retry\n', expected_content='external\n')


@pytest.mark.asyncio
async def test_char_limit_is_the_tool_result_and_does_not_stick(tmp_path):
    backend = FileBasedBackend(
        MemoryConfig(base_dir=str(tmp_path), char_limit=20))
    over = await backend.handle_tool_call('memory', {
        'action': 'add',
        'content': 'x' * 40,
    })
    assert over == CHAR_LIMIT_NOTICE
    assert not (tmp_path / 'MEMORY.md').exists()

    missed = await backend.handle_tool_call('memory', {
        'action': 'replace',
        'content': 'missing',
        'new_content': 'y',
    })
    assert missed == '更新失败'
    assert CHAR_LIMIT_NOTICE not in missed


@pytest.mark.asyncio
async def test_char_limit_is_logged_as_a_warning(tmp_path, monkeypatch):
    seen = []

    def _warning(msg, *args, **kwargs):
        seen.append(msg % args if args else msg)

    monkeypatch.setattr(storage_mod.logger, 'warning', _warning)
    backend = FileBasedBackend(
        MemoryConfig(base_dir=str(tmp_path), char_limit=20))
    await backend.handle_tool_call('memory', {
        'action': 'add',
        'content': 'x' * 40,
    })
    assert any('char limit' in msg for msg in seen)


@pytest.mark.asyncio
@pytest.mark.parametrize('exc,notice', [
    (FileNotFoundError(errno.ENOENT, 'gone', 'MEMORY.md'), MISSING_DIR_NOTICE),
    (PermissionError(errno.EACCES, 'denied', 'MEMORY.md'), PERMISSION_NOTICE),
    (OSError(errno.ENOSPC, 'full', 'MEMORY.md'), NO_SPACE_NOTICE),
    (OSError(errno.EIO, 'io', 'MEMORY.md'), DISK_NOTICE),
])
async def test_disk_error_sentence_matches_the_cause(tmp_path, monkeypatch,
                                                     exc, notice):

    def boom(*_args, **_kwargs):
        raise exc

    monkeypatch.setattr(storage_mod, 'atomic_write_text', boom)
    backend = FileBasedBackend(MemoryConfig(base_dir=str(tmp_path)))
    added = await backend.handle_tool_call('memory', {
        'action': 'add',
        'content': 'remember this',
    })
    assert added == notice

    removed = await backend.handle_tool_call('memory', {
        'action': 'remove',
        'content': 'remember this',
    })
    assert removed == notice


@pytest.mark.asyncio
async def test_storage_save_only_returns_ids_for_persisted_entries(tmp_path):
    storage = storage_mod.FileMemoryStorage(MemoryConfig(
        base_dir=str(tmp_path), char_limit=20))
    entries = [
        MemoryEntry(id='over', content='x' * 40),
        MemoryEntry(id='saved', content='agent note'),
        MemoryEntry(id='later', content='y' * 40),
    ]
    assert await storage.save(entries) == ['saved']
    assert storage.get_content() == 'agent note\n'
    assert storage.user_notice == CHAR_LIMIT_NOTICE


ASYNC_MUTATIONS = ('add', 'clear')
EXPECTED_CONTENT = {
    'add': 'original\nagent note\n',
    'clear': '',
}


@pytest.fixture
def async_file_backend(tmp_path, monkeypatch):
    from ms_agent.skill.management import usage

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(usage, '_admission_directory',
                        lambda: tmp_path / 'admission')
    backend = FileBasedBackend(MemoryConfig(
        base_dir=str(tmp_path / 'workspace'), char_limit=20))
    backend._file_storage.full_replace('original\n')
    return backend


async def _mutate_memory(backend, operation):
    if operation == 'add':
        return await backend.handle_tool_call('memory', {
            'action': 'add', 'content': 'agent note'})
    return await backend._file_storage.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ASYNC_MUTATIONS)
async def test_async_memory_mutations_do_not_block_lock_owner_progress(
        async_file_backend, monkeypatch, operation):
    from ms_agent.skill.management import usage

    backend = async_file_backend
    storage = backend._file_storage
    locked, attempted, tick = Event(), Event(), Event()
    progressed, before = [], []
    loop = asyncio.get_running_loop()
    method = {'add': '_add_entry', 'clear': 'full_replace'}[operation]
    original = getattr(storage, method)

    def observed(*args, **kwargs):
        attempted.set()
        loop.call_soon_threadsafe(tick.set)
        return original(*args, **kwargs)

    def hold():
        with usage.skill_admission():
            locked.set()
            assert attempted.wait(5)
            progressed.append(tick.wait(1))
            before.append(storage.memory_path.read_text())

    monkeypatch.setattr(storage, method, observed)
    owner = Thread(target=hold)
    owner.start()
    try:
        assert await asyncio.to_thread(locked.wait, 5)
        await _mutate_memory(backend, operation)
    finally:
        await asyncio.to_thread(owner.join, 5)
        await backend.close()
    assert not owner.is_alive()
    assert progressed == [True]
    assert before == ['original\n']
    assert storage.get_content() == EXPECTED_CONTENT[operation]


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ASYNC_MUTATIONS)
async def test_cancelled_memory_mutations_join_their_filesystem_transaction(
        async_file_backend, monkeypatch, operation):
    from ms_agent.skill.management import usage

    backend = async_file_backend
    storage = backend._file_storage
    entered, release, finished = Event(), Event(), Event()
    original = storage_mod.atomic_write_text
    backend._get_or_build_snapshot()

    def write(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        original(*args, **kwargs)
        finished.set()

    monkeypatch.setattr(storage_mod, 'atomic_write_text', write)
    task = asyncio.create_task(_mutate_memory(backend, operation))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        assert storage.memory_path.read_text() == 'original\n'
    finally:
        release.set()
        result, = await asyncio.gather(task, return_exceptions=True)
        await backend.close()
    assert isinstance(result, asyncio.CancelledError)
    assert finished.is_set()
    expected = EXPECTED_CONTENT[operation]
    assert storage.get_content() == expected
    snapshot = backend._get_or_build_snapshot()
    if expected:
        assert expected.strip() in snapshot
    else:
        assert not snapshot
    with usage.skill_admission(), lock_mod.file_lock(
            storage.memory_path, timeout=0):
        pass