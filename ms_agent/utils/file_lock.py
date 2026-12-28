"""Reentrant locks for cooperating threads and local processes."""
from __future__ import annotations

import errno
import hashlib
import os
import threading
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

_guard = threading.Lock()
_locks = {}
_held = threading.local()
_open_fds = set()


def _after_fork():
    global _guard, _locks, _held, _open_fds
    for fd in _open_fds:
        os.close(fd)
    _open_fds = set()
    _guard = threading.Lock()
    _locks = {}
    _held = threading.local()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork)


@contextmanager
def file_lock(resource: str | Path, timeout: float = 10, *,
              directory: bool = False):
    """Lock stable roots by identity or replaceable resources by pathname."""
    path = Path(resource).expanduser().resolve()
    if directory:
        if not path.is_dir():
            raise NotADirectoryError(f'Not a directory: {path}')
        info = path.stat()
        key = f'directory:{info.st_dev}:{info.st_ino}'
        # POSIX can lock the directory itself, even on a read-only mount.
        # Windows byte-range locking requires a separate writable file.
        lock_dir = (Path.home() / '.cache' / 'ms-agent' / 'workspace-locks'
                    if os.name == 'nt' else None)
    else:
        key = os.path.normcase(str(path))
        lock_dir = path.parent / '.locks'
    with _guard:
        lock = _locks.setdefault(key, threading.RLock())
    deadline = time.monotonic() + timeout
    if not lock.acquire(timeout=max(0, timeout)):
        raise TimeoutError(f'Timed out locking {path.name}')
    held = getattr(_held, 'resources', None)
    if held is None:
        held = _held.resources = set()
    try:
        if key in held:
            yield
            return
        if lock_dir is None:
            lock_path = path
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        else:
            lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = lock_dir / (hashlib.sha256(key.encode()).hexdigest() + '.lock')
            flags = os.O_RDWR | os.O_CREAT
        with _guard:
            fd = os.open(lock_path, flags, 0o600)
            _open_fds.add(fd)
        try:
            if lock_dir is None and not os.path.samestat(info, os.fstat(fd)):
                raise NotADirectoryError(f'Directory changed: {path}')
            if os.name == 'nt':
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b'\0')
                os.lseek(fd, 0, os.SEEK_SET)
                acquire = lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                release = lambda: msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                acquire = lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release = lambda: fcntl.flock(fd, fcntl.LOCK_UN)
            while True:
                try:
                    acquire()
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f'Timed out locking {path.name}') from None
                    time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            held.add(key)
            try:
                yield
            finally:
                held.remove(key)
                release()
        finally:
            with _guard:
                _open_fds.remove(fd)
                os.close(fd)
    finally:
        lock.release()


def locked(resource):
    """Protect a complete synchronous operation; resolve its resource per call."""
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with file_lock(resource(*args, **kwargs)):
                return function(*args, **kwargs)
        return wrapped
    return decorate
