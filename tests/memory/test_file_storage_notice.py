"""Memory tool results the user can act on."""
import asyncio
import errno
from threading import Event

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
