# Copyright (c) ModelScope Contributors. All rights reserved.
"""Interrupt / teardown hazards around the ingest ledger and the store lock.

All four guard the same property from different sides: a memory that the
conversation produced is either written or still owed — never quietly dropped,
and never written into a store whose owner has let go of it.

* an interrupt must not advance the ledger past a write that is still running
  (the write then finds an empty delta, or fails and is denied its retry);
* the per-store lock must survive a process that runs more than one event loop;
* retrieval takes that lock too, so it cannot read a store mid-write;
* a closed orchestrator must not be reopened by a straggling ingest.
"""
import asyncio
from threading import Event

import pytest

from ms_agent.llm.utils import Message
from ms_agent.memory.unified.config import MemoryConfig
from ms_agent.memory.unified.orchestrator import (MemoryOrchestrator,
                                                  _store_lock)


class SlowBackend:
    """Records what it was actually asked to write, slowly enough to overlap."""

    def __init__(self, delay: float = 0.05):
        self.delay = delay
        self.batches = []
        self.searches = []
        self.starts = 0
        self.closes = 0
        self.wrote_after_close = False

    async def start(self, **kwargs):
        self.starts += 1

    async def on_messages(self, messages, **kwargs):
        await asyncio.sleep(self.delay)
        if self.closes:
            self.wrote_after_close = True
        self.batches.append([m['content'] for m in messages])
        return len(messages)

    async def inject(self, messages):
        return messages

    async def search(self, query, limit=10):
        # Recorded on ENTRY: the question is whether retrieval reaches the
        # store while a write holds it, not when it finishes.
        self.searches.append(query)
        await asyncio.sleep(self.delay)
        return []

    async def on_pre_compress(self, messages):
        pass

    async def close(self):
        self.closes += 1

    def invalidate(self):
        pass


def _orch(tmp_path, backend, **cfg):
    orch = MemoryOrchestrator(
        MemoryConfig(base_dir=str(tmp_path), storage_backend='file', **cfg))
    orch._backend = backend
    orch._started = True
    return orch


def _round(user, assistant):
    return [
        Message(role='user', content=user),
        Message(role='assistant', content=assistant)
    ]


def test_interrupt_does_not_swallow_an_ingest_in_flight(tmp_path):
    """The reported data loss.

    A round is being written in the background (extraction takes seconds) when
    the user hits stop. The interrupt advanced the ledger over that round too,
    so the write found an empty delta — the memory was neither stored nor still
    owed. Reproduced here by handing ``mark_ingested`` the WHOLE history, which
    is what the interrupt path used to pass: whatever a caller hands over, a
    write already in flight owns its own messages until it finishes.
    """
    backend = SlowBackend()
    orch = _orch(tmp_path, backend)
    history = _round('u1', 'a1')

    async def main():
        lock = _store_lock(str(tmp_path))
        await lock.acquire()  # the scheduled ingest cannot reach its delta yet
        try:
            task = orch.schedule_add(history)
            await asyncio.sleep(0)
            orch.mark_ingested(history + _round('u2', 'half an answ'))
        finally:
            lock.release()
        await task

    asyncio.run(main())
    assert backend.batches == [['u1', 'a1']]  # the round still got written


def test_interrupt_marks_only_its_own_round(tmp_path):
    """`mark_ingested` is fed one round, not the whole history: an earlier
    round that was never ingested (a failed write, an interval skip) must stay
    owed, not be written off by an unrelated interrupt."""
    backend = SlowBackend(delay=0)
    orch = _orch(tmp_path, backend)
    earlier = _round('u1', 'a1')

    async def main():
        orch.mark_ingested(_round('u2', 'half an answ'))
        await orch.add(earlier)

    asyncio.run(main())
    assert backend.batches == [['u1', 'a1']]


def test_interrupt_still_seals_its_own_partial_round(tmp_path):
    """...while the partial answer itself never reaches the store."""
    backend = SlowBackend(delay=0)
    orch = _orch(tmp_path, backend)
    partial = _round('u1', 'half an answ')

    async def main():
        orch.mark_ingested(partial)
        await orch.add(partial)

    asyncio.run(main())
    assert backend.batches == []


def test_store_lock_survives_a_second_event_loop(tmp_path):
    """asyncio.Lock binds to the loop that first waits on it and refuses every
    other one afterwards. The lock is per (loop, store) so a process that runs
    several loops — the inline `asyncio.run` ingest path, a test suite — does
    not wedge on a lock belonging to a loop that is already closed."""

    async def contend():
        lock = _store_lock(str(tmp_path))
        await lock.acquire()
        waiter = asyncio.create_task(_take(lock))
        await asyncio.sleep(0)  # let it queue: this is what binds the loop
        lock.release()
        await waiter

    async def _take(lock):
        async with lock:
            pass

    asyncio.run(contend())
    asyncio.run(contend())  # RuntimeError: bound to a different event loop


def test_search_waits_for_a_write_to_finish(tmp_path):
    """Retrieval used to be the one store access outside the lock."""
    backend = SlowBackend(delay=0.05)
    orch = _orch(tmp_path, backend)

    async def main():
        lock = _store_lock(str(tmp_path))
        await lock.acquire()
        task = asyncio.create_task(orch.search('who am i'))
        await asyncio.sleep(0.02)
        held = list(backend.searches)  # must not have run yet
        lock.release()
        await task
        return held, backend.searches

    during, after = asyncio.run(main())
    assert during == [] and after == ['who am i']


def test_a_closed_orchestrator_never_reopens_the_store(tmp_path):
    """`close()` releases an embedded store's file lock, so anything that
    reopens it afterwards takes that lock behind the owner's back."""
    backend = SlowBackend(delay=0)
    orch = _orch(tmp_path, backend)

    async def main():
        await orch.close()
        await orch.add(_round('u1', 'a1'))
        await orch.run(_round('u2', 'a2'))
        return await orch.search('anything')

    found = asyncio.run(main())
    assert backend.starts == 0 and backend.closes == 1
    assert backend.batches == [] and found == []


def test_close_still_drains_what_was_already_scheduled(tmp_path):
    """Retiring must not cost the writes close() promised to persist — the
    order is drain, then retire."""
    backend = SlowBackend(delay=0.02)
    orch = _orch(tmp_path, backend)

    async def main():
        orch.schedule_add(_round('u1', 'a1'))
        await orch.close()

    asyncio.run(main())
    assert backend.batches == [['u1', 'a1']]
    assert backend.wrote_after_close is False


def test_reconfigure_keeps_the_instance_usable(tmp_path):
    """The teardown a config change performs is not a retirement: every agent
    sharing this instance must keep working, now on the new configuration."""
    backend = SlowBackend(delay=0)
    orch = _orch(tmp_path, backend)

    async def main():
        await orch.reconfigure(
            MemoryConfig(
                base_dir=str(tmp_path),
                storage_backend='file',
                memory_path='OTHER.md'))
        assert orch._closed is False
        # A fresh backend is built on demand from the new config.
        orch._backend, orch._started = backend, True
        await orch.add(_round('u1', 'a1'))

    asyncio.run(main())
    assert backend.closes == 1  # old backend released
    assert backend.batches == [['u1', 'a1']]  # instance still writes


@pytest.mark.parametrize('retire', [False, True], ids=['reconfigure', 'close'])
@pytest.mark.parametrize('cancelled', [False, True], ids=['complete', 'cancel'])
def test_shutdown_waits_for_the_memory_tools_filesystem_transaction(
        tmp_path, monkeypatch, retire, cancelled):
    from ms_agent.memory.unified.backends.file_based import FileBasedBackend
    from ms_agent.memory.unified.storage import file_storage
    from ms_agent.skill.management import usage

    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(usage, '_admission_directory',
                        lambda: tmp_path / 'admission')
    backend = FileBasedBackend(MemoryConfig(base_dir=str(tmp_path)))
    backend._file_storage.full_replace('original\n')
    orch = _orch(tmp_path, backend)
    entered, release, finished = Event(), Event(), Event()
    original_write = file_storage.atomic_write_text

    def write(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        original_write(*args, **kwargs)
        finished.set()

    monkeypatch.setattr(file_storage, 'atomic_write_text', write)

    async def run():
        tool = asyncio.create_task(orch.handle_tool_call('memory', {
            'action': 'add', 'content': 'agent note'}))
        changing = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            changing = asyncio.create_task(
                orch.close() if retire else orch.reconfigure(MemoryConfig(
                    base_dir=str(tmp_path), memory_path='OTHER.md')))
            for _ in range(3):
                if cancelled:
                    tool.cancel()
                await asyncio.sleep(0)
            assert not tool.done()
            assert not changing.done()
            assert not finished.is_set()
            assert orch._started
            assert orch.mem_config.memory_path == 'MEMORY.md'
        finally:
            release.set()
            results = await asyncio.gather(
                tool, *([changing] if changing else []), return_exceptions=True)
        assert finished.is_set()
        assert (tmp_path / 'MEMORY.md').read_text() == 'original\nagent note\n'
        if cancelled:
            assert isinstance(results[0], asyncio.CancelledError)
        else:
            assert results[0] == '已记住'
        assert results[1] is (None if retire else True)
        assert not orch._started
        if not retire:
            assert await orch.handle_tool_call('memory', {
                'action': 'add', 'content': 'new store'}) == '已记住'
            assert (tmp_path / 'OTHER.md').read_text() == 'new store\n'
            assert (tmp_path / 'MEMORY.md').read_text() == 'original\nagent note\n'
            await orch.close()

    asyncio.run(run())


def test_retirement_rejects_a_memory_tool_waiting_for_the_store(tmp_path):
    from ms_agent.memory.unified.backends.file_based import FileBasedBackend

    backend = FileBasedBackend(MemoryConfig(base_dir=str(tmp_path)))
    orch = _orch(tmp_path, backend)

    async def run():
        async with _store_lock(str(tmp_path)):
            tool = asyncio.create_task(orch.handle_tool_call('memory', {
                'action': 'add', 'content': 'queued memory'}))
            await asyncio.sleep(0)
            closing = asyncio.create_task(orch.close())
            await asyncio.sleep(0)
            assert orch._closed
            assert not tool.done() and not closing.done()
        assert await tool == 'Memory is closed.'
        await closing
        assert not orch._started
        assert not (tmp_path / 'MEMORY.md').exists()

    asyncio.run(run())


@pytest.mark.parametrize('operation', ['run', 'recall', 'add', 'search', 'flush'])
def test_retirement_rejects_all_store_access_waiting_for_the_lock(tmp_path, operation):
    from unittest.mock import AsyncMock

    backend = SlowBackend(delay=0)
    backend.inject = AsyncMock(return_value=[])
    backend.recall_block = AsyncMock(return_value='retired recall')
    backend.on_messages = AsyncMock(return_value=1)
    backend.search = AsyncMock(return_value=['retired search'])
    backend.on_pre_compress = AsyncMock(return_value='updated')
    orch = _orch(tmp_path, backend)
    messages = _round('u1', 'a1')

    async def run():
        calls = {
            'run': lambda: orch.run(messages),
            'recall': lambda: orch.recall_block('query'),
            'add': lambda: orch.add(messages),
            'search': lambda: orch.search('query'),
            'flush': lambda: orch.flush(messages),
        }
        async with _store_lock(str(tmp_path)):
            access = asyncio.create_task(calls[operation]())
            await asyncio.sleep(0)
            closing = asyncio.create_task(orch.close())
            await asyncio.sleep(0)
            assert orch._closed and not access.done() and not closing.done()
        result, _ = await asyncio.gather(access, closing)
        assert result == {
            'run': messages, 'recall': '', 'add': None,
            'search': [], 'flush': 'skipped',
        }[operation]
        for method in (backend.inject, backend.recall_block, backend.on_messages,
                       backend.search, backend.on_pre_compress):
            method.assert_not_awaited()
        assert backend.starts == 0 and backend.closes == 1
        assert not orch._started and not (tmp_path / 'ingest_state.json').exists()

    asyncio.run(run())


@pytest.mark.parametrize('transition', ['close', 'reconfigure', 'close-twice'])
def test_shutdown_joins_a_backend_still_starting(tmp_path, transition):
    backend = SlowBackend(delay=0)
    orch = _orch(tmp_path, backend)
    orch._started = False

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def start(**kwargs):
            backend.starts += 1
            entered.set()
            await release.wait()

        backend.start = start
        access = asyncio.create_task(orch.run(_round('u1', 'a1')))
        closers = []
        try:
            await asyncio.wait_for(entered.wait(), 5)
            closers.append(asyncio.create_task(
                orch.reconfigure(MemoryConfig(
                    base_dir=str(tmp_path), memory_path='OTHER.md'))
                if transition == 'reconfigure' else orch.close()))
            if transition == 'close-twice':
                closers.append(asyncio.create_task(orch.close()))
            for _ in range(3):
                await asyncio.sleep(0)
            assert not access.done() and all(not task.done() for task in closers)
            assert backend.closes == 0
        finally:
            release.set()
            await asyncio.gather(access, *closers)
            await orch.close()
        assert backend.starts == 1 and backend.closes == 1
        assert not orch._started

    asyncio.run(run())


@pytest.mark.parametrize('operation', ['add', 'search', 'recall'])
@pytest.mark.parametrize('retire', [False, True], ids=['reconfigure', 'close'])
@pytest.mark.parametrize('cancellations', [1, 3])
def test_mem0_cancellation_joins_real_io_before_store_teardown(
        tmp_path, operation, retire, cancellations):
    import os
    from types import SimpleNamespace

    from ms_agent.memory.unified.backends.mem0_adapter import Mem0Backend

    config = MemoryConfig(base_dir=str(tmp_path), storage_backend='mem0')
    backend = Mem0Backend(config)
    orch = MemoryOrchestrator(config)
    orch._backend, orch._started = backend, True
    backend._turn_cache_key = 'previous'
    backend._turn_cache_results = [{'memory': 'old memory'}]
    content = tmp_path / 'vector-data'
    content.write_text('owned', encoding='utf-8')
    fd = os.open(content, os.O_RDONLY)
    entered, release, finished = Event(), Event(), Event()
    closed, errors = [], []

    def transaction(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            assert os.read(fd, 1) == b'o'
            return {'results': [{'id': 'saved', 'memory': 'agent note'}]}
        except BaseException as exc:
            errors.append(exc)
            raise
        finally:
            finished.set()

    def close_client():
        closed.append(True)
        os.close(fd)

    backend._mem0 = SimpleNamespace(
        add=transaction, search=transaction,
        vector_store=SimpleNamespace(client=SimpleNamespace(close=close_client)))

    async def run():
        calls = {
            'add': lambda: orch.add(_round('u1', 'a1')),
            'search': lambda: orch.search('query'),
            'recall': lambda: orch.recall_block('query'),
        }
        task = asyncio.create_task(calls[operation]())
        changing = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            for _ in range(cancellations):
                task.cancel()
                await asyncio.sleep(0)
            changing = asyncio.create_task(
                orch.close() if retire else orch.reconfigure(MemoryConfig(
                    base_dir=str(tmp_path), storage_backend='mem0',
                    memory_path='OTHER.md')))
            for _ in range(5):
                await asyncio.sleep(0)
            assert not task.done() and not changing.done()
            assert not closed and not finished.is_set()
            assert os.fstat(fd).st_size == 5
        finally:
            release.set()
            results = await asyncio.gather(
                task, *([changing] if changing else []), return_exceptions=True)
            assert await asyncio.to_thread(finished.wait, 5)
            await orch.close()
        assert isinstance(results[0], asyncio.CancelledError), results
        assert results[1] is (None if retire else True)
        assert closed == [True] and not errors and not orch._started
        if operation == 'add':
            assert backend._turn_cache_key is None
            assert backend._turn_cache_results is None
        with pytest.raises(OSError):
            os.fstat(fd)

    asyncio.run(run())


@pytest.mark.parametrize('tool_name', ['memory', 'memory_read'])
def test_retired_memory_tool_cannot_restart_its_backend(tmp_path, tool_name):
    from ms_agent.memory.unified.backends.file_based import FileBasedBackend

    backend = FileBasedBackend(MemoryConfig(base_dir=str(tmp_path)))
    orch = _orch(tmp_path, backend)

    async def run():
        await orch.close()
        result = await orch.handle_tool_call(tool_name, {
            'action': 'add', 'content': 'late memory'})
        assert result == 'Memory is closed.'
        assert not orch._started
        assert not (tmp_path / 'MEMORY.md').exists()

    asyncio.run(run())
