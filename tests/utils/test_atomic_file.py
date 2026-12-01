# Copyright (c) ModelScope Contributors. All rights reserved.
"""Atomic whole-file writes: no torn content, no lost rename, no leftovers."""
import json
import errno
import os
import threading
import traceback

import pytest
from ms_agent.utils.atomic_file import atomic_write_json, atomic_write_text
from ms_agent.utils import atomic_file


def test_replaces_existing_content(tmp_path):
    path = tmp_path / 'a.txt'
    path.write_text('old', encoding='utf-8')
    atomic_write_text(path, 'new')
    assert path.read_text(encoding='utf-8') == 'new'
    assert [p.name for p in tmp_path.iterdir()] == ['a.txt']


@pytest.mark.parametrize('writer,data',
                         [(atomic_write_text, 'new'),
                          (atomic_file.atomic_write_bytes, b'new')])
def test_windows_transient_replace_is_retried(tmp_path, monkeypatch, writer,
                                              data):
    path = tmp_path / 'a.txt'
    path.write_text('old')
    replace = atomic_file.os.replace
    calls = []

    def flaky(source, destination):
        calls.append(source)
        if len(calls) < 3:
            exc = PermissionError('sharing violation')
            exc.winerror = 32
            raise exc
        replace(source, destination)

    monkeypatch.setattr(atomic_file.os, 'replace', flaky)
    monkeypatch.setattr(atomic_file.time, 'sleep', lambda _: None)
    monkeypatch.setattr(atomic_file, '_IS_WINDOWS', True)
    writer(path, data)
    assert path.read_bytes() == b'new'
    assert len(calls) == 3
    assert list(tmp_path.iterdir()) == [path]


def test_permanent_replace_failure_preserves_old_file(tmp_path, monkeypatch):
    path = tmp_path / 'a.txt'
    path.write_text('old')
    calls = []

    def denied(*_):
        calls.append(1)
        exc = PermissionError('access denied')
        exc.winerror = 5
        raise exc

    monkeypatch.setattr(atomic_file.os, 'replace', denied)
    monkeypatch.setattr(atomic_file.time, 'sleep', lambda _: None)
    monkeypatch.setattr(atomic_file, '_IS_WINDOWS', True)
    with pytest.raises(PermissionError):
        atomic_write_text(path, 'new')
    assert len(calls) == 7
    assert path.read_text() == 'old'
    assert list(tmp_path.iterdir()) == [path]


def test_posix_replace_failure_is_not_retried(tmp_path, monkeypatch):
    path = tmp_path / 'a.txt'
    path.write_text('old')
    calls = []

    def denied(*_):
        calls.append(1)
        exc = PermissionError('access denied')
        exc.winerror = 5  # Even a Windows-shaped error must not enable retries.
        raise exc

    monkeypatch.setattr(atomic_file.os, 'replace', denied)
    monkeypatch.setattr(atomic_file, '_IS_WINDOWS', False)
    monkeypatch.setattr(atomic_file.time, 'sleep',
                        lambda _: pytest.fail('POSIX must not retry'))
    with pytest.raises(PermissionError):
        atomic_write_text(path, 'new')
    assert len(calls) == 1
    assert path.read_text() == 'old'
    assert list(tmp_path.iterdir()) == [path]


def test_creates_missing_parents(tmp_path):
    path = tmp_path / 'deep' / 'nested' / 'a.json'
    atomic_write_json(path, {'a': 1})
    assert json.loads(path.read_text(encoding='utf-8')) == {'a': 1}


def test_fsync_writes_the_same_bytes(tmp_path):
    path = tmp_path / 'durable.json'
    atomic_write_json(path, {'a': 1}, fsync=True)
    assert json.loads(path.read_text(encoding='utf-8')) == {'a': 1}
    assert [p.name for p in tmp_path.iterdir()] == ['durable.json']


def test_a_failed_write_leaves_neither_a_temp_file_nor_damage(tmp_path):
    path = tmp_path / 'a.json'
    atomic_write_json(path, {'good': True})

    class Unserializable:
        pass

    with pytest.raises(TypeError):
        atomic_write_json(path, {'bad': Unserializable()})

    assert json.loads(path.read_text(encoding='utf-8')) == {'good': True}
    assert [p.name for p in tmp_path.iterdir()] == ['a.json']


def test_concurrent_writers_neither_fail_nor_corrupt(tmp_path):
    # Payloads are large so a torn write would span many buffer writes.
    path = tmp_path / 'shared.json'
    writers = 6
    payloads = {
        i: {
            'id': f'w{i}',
            'pad': str(i) * 100000
        }
        for i in range(writers)
    }
    failures: list[BaseException] = []
    reads = 0
    lock = threading.Lock()
    start = threading.Barrier(writers)

    def hammer(i: int) -> None:
        nonlocal reads
        start.wait()
        for _ in range(20):
            try:
                atomic_write_json(path, payloads[i])
                # Windows rename can briefly deny *new* opens while the old
                # destination is delete-pending. Retry opens, still asserting
                # that every successful read is one complete writer payload.
                for attempt in range(7):
                    try:
                        got = json.loads(path.read_text(encoding='utf-8'))
                        break
                    except OSError as exc:
                        if (os.name != 'nt' or
                            (getattr(exc, 'winerror', None) not in (5, 32, 33)
                             and exc.errno != errno.EACCES) or attempt == 6):
                            raise
                        atomic_file.time.sleep(0.01 * 2**attempt)
                assert got in payloads.values(), 'mixed content'
                with lock:
                    reads += 1
            except BaseException as exc:  # noqa: B902 - reported verbatim
                failures.append((exc, traceback.format_exc()))

    threads = [
        threading.Thread(target=hammer, args=(i, )) for i in range(writers)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not failures, f'{len(failures)} failed: {failures[:3]}'
    assert reads == writers * 20
    assert [p.name for p in tmp_path.iterdir()] == ['shared.json']
