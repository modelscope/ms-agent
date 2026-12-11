"""Workspace adapter — SDK Workspace(project.path) with a flat recursive listing.

The frontend renders a tree from a flat list of relative paths, so we walk the
project dir (== output_dir) recursively. Framework internals are hidden, but
``.ms_agent`` itself is SHOWN so users can see and manage the project-scoped
state it holds (e.g. finer-grained permission files) — only its pure-machinery
subtrees (the ``snapshots`` git store, transient ``locks``, Skill lease state)
stay hidden, along with the top-level ``sessions`` dir (session logs)."""
from __future__ import annotations

import errno
import hashlib
import io
import os
import shutil
import stat
import sys
import time
import zipfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO
from uuid import uuid4

from app.backends.errors import BadRequest, Conflict, NotFound
from app.backends.ms_agent.common import pm
from app.core.filetypes import guess_type, is_binary_ext
from app.schemas.workspace import WorkspaceFile, WorkspaceFileCreate, WorkspaceFileUpdate

_HIDDEN_TOP = {"sessions", ".fork-staging"}

# Dot-directories that are framework internals and should never appear in the
# workspace listing. User-facing dot-dirs (like .github) are kept visible.
# NOTE: ``.ms_agent`` is intentionally NOT here — the project-scoped state it
# holds (user memory, and future finer-grained permission files) must be visible
# and hand-manageable, else such files could only ever be auto-added, never
# deleted. Its pure-machinery subtrees (``_HIDDEN_MSA_SUBDIRS``) and its
# machine-format memory dumps (``_HIDDEN_MSA_MEMORY_SUFFIXES``) are hidden
# separately.
# The bare-root ``.locks/.ms_agent_artifacts/.index/.temp`` are the SDK's LEGACY
# spots (see ms_agent/project/paths.py — all relocated under .ms_agent/) — kept
# here as a safety net for workspaces written by older SDKs / tools that still
# litter the workspace root.
_HIDDEN_DOT = {
    ".git", ".ms_agent_webui", ".venv", "__pycache__",
    ".locks", ".ms_agent_artifacts", ".index", ".temp",
}

# Subtrees directly under the (now visible) ``.ms_agent`` dir that are pure
# machinery and don't belong in the raw file tree at all:
#   - ``snapshots``: the git object store for workspace diffing (per-file
#     browsing/deletion would corrupt the snapshot history);
#   - ``locks``: transient file locks (deleting a live lock disrupts writes);
#   - ``skill-state``: removing reader leases bypasses live-Skill protection.
# (``memory`` is NOT here — it's shown, but its machine-format dumps are hidden
# by suffix; see ``_HIDDEN_MSA_MEMORY_SUFFIXES``.)
_MSA_DIRS = {".ms_agent", ".ms-agent"}
_HIDDEN_MSA_SUBDIRS = {"snapshots", "locks", "skill-state"}

# ``.ms_agent/memory/`` holds BOTH the user's memory (visible, hand-editable,
# reloaded by the SDK in-project — ``MEMORY.md``, mem0 store subdirs) AND the
# SDK's machine-format state dumps. The dumps are ``<tag>.yaml`` + ``<tag>.json``
# PAIRS written by utils.save_history for the main agent (``Agent-default``) and
# for EVERY agent-tool sub-agent (``worker-<uuid>``, … — the tag/prefix is
# arbitrary and grows as more agent tools run). They serialize message history +
# the resolved agent config (which INCLUDES secrets like API keys) and are
# rewritten each turn — SDK state, not user content. So keep memory/ visible but
# hide any ``.yaml``/``.json`` under it (matches every tag, current and future),
# leaving ``MEMORY.md`` and other human-readable memory files in view.
_HIDDEN_MSA_MEMORY_SUFFIXES = {".yaml", ".yml", ".json"}
_WRITE_PREFIX = ".ms_agent_write-"

# Read/flush granularity for the streamed archive. Small enough that neither
# side ever holds a whole file, big enough that a large workspace isn't paced by
# per-chunk overhead.
_ARCHIVE_CHUNK = 64 * 1024

# Deflate level for server-side archives. Deliberately NOT the 6 the browser
# used when it zipped client-side: compression is now the server's CPU, shared
# by every request, whereas the client's was its own. Level 1 keeps most of the
# ratio on the text/code a workspace is mostly made of for a fraction of the
# work.
_ARCHIVE_LEVEL = 1

_SECURE_DIR_FD = (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
                  and os.open in os.supports_dir_fd)
_WINDOWS = os.name == "nt"
_REPARSE_POINT = 0x400
_WIN_DIRECTORY = 0x10


class _WindowsIO:
    """Deny ancestor replacement and validate reparse points before truncation."""

    def __init__(self):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class FileInfo(ctypes.Structure):
            _fields_ = [
                ("attributes", wintypes.DWORD),
                ("creation", wintypes.FILETIME),
                ("access", wintypes.FILETIME),
                ("write", wintypes.FILETIME),
                ("volume", wintypes.DWORD),
                ("size_high", wintypes.DWORD),
                ("size_low", wintypes.DWORD),
                ("links", wintypes.DWORD),
                ("index_high", wintypes.DWORD),
                ("index_low", wintypes.DWORD),
            ]

        self.ctypes, self.msvcrt, self.FileInfo = ctypes, msvcrt, FileInfo
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateFileW": ([wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                             wintypes.HANDLE], wintypes.HANDLE),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
            "GetFileInformationByHandle": ([wintypes.HANDLE,
                                             ctypes.POINTER(FileInfo)], wintypes.BOOL),
            "GetFileType": ([wintypes.HANDLE], wintypes.DWORD),
            "GetFinalPathNameByHandleW": ([wintypes.HANDLE, wintypes.LPWSTR,
                                           wintypes.DWORD, wintypes.DWORD], wintypes.DWORD),
            "ReplaceFileW": ([wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                              wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result

    def close(self, handle):
        if not self.kernel.CloseHandle(handle):
            raise self.ctypes.WinError(self.ctypes.get_last_error())

    def open(self, path, *, directory=None, read=False, writable=False,
             create=False, exclusive=False):
        access = 0x80000000 if read or writable else 0x80  # READ / READ_ATTRIBUTES
        if writable:
            access |= 0x40000000  # GENERIC_WRITE
        disposition = 1 if exclusive else (4 if create else 3)
        # Directory pins must also block in-place reparse-point changes.
        share = 0x1 | 0x2 if directory is False else 0x1
        handle = self.kernel.CreateFileW(
            str(path), access, share, None, disposition,
            0x00200000 | 0x02000000, None)  # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
        if handle == self.ctypes.c_void_p(-1).value:
            raise self.ctypes.WinError(self.ctypes.get_last_error())
        try:
            metadata = self.stat(handle)
            if directory is True and not stat.S_ISDIR(metadata.st_mode):
                raise BadRequest("Not a folder.")
            if directory is False and not stat.S_ISREG(metadata.st_mode):
                raise NotFound("File not found.")
            return handle
        except BaseException:
            self.close(handle)
            raise

    def stat(self, handle):
        info = self.FileInfo()
        if not self.kernel.GetFileInformationByHandle(handle, self.ctypes.byref(info)):
            raise self.ctypes.WinError(self.ctypes.get_last_error())
        if info.attributes & _REPARSE_POINT:
            raise BadRequest("Reparse point paths are not allowed.")
        if self.kernel.GetFileType(handle) != 1:  # FILE_TYPE_DISK
            raise NotFound("File not found.")

        def nanoseconds(value):
            ticks = (value.dwHighDateTime << 32) | value.dwLowDateTime
            return (ticks - 11644473600 * 10**7) * 100

        access, write, creation = (nanoseconds(value) for value in
                                   (info.access, info.write, info.creation))
        mode = stat.S_IFDIR if info.attributes & _WIN_DIRECTORY else stat.S_IFREG
        return os.stat_result((mode | 0o666,
                               (info.index_high << 32) | info.index_low,
                               info.volume, info.links, 0, 0,
                               (info.size_high << 32) | info.size_low,
                               access / 10**9, write / 10**9, creation / 10**9),
                              {"st_atime_ns": access, "st_mtime_ns": write,
                               "st_ctime_ns": creation})

    def final_path(self, handle):
        length = self.kernel.GetFinalPathNameByHandleW(handle, None, 0, 0)
        if not length:
            raise self.ctypes.WinError(self.ctypes.get_last_error())
        buffer = self.ctypes.create_unicode_buffer(length + 1)
        size = self.kernel.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not size or size >= len(buffer):
            raise self.ctypes.WinError(self.ctypes.get_last_error())
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return Path(value)

    def replace(self, source, destination):
        # Unlike MoveFileExW, ReplaceFileW preserves the destination's security descriptor.
        if not self.kernel.ReplaceFileW(str(destination), str(source), None, 0, None, None):
            raise self.ctypes.WinError(self.ctypes.get_last_error())

    def to_fd(self, handle, *, writable):
        # Success transfers ownership to the CRT; failure leaves it with us.
        return self.msvcrt.open_osfhandle(
            handle, os.O_BINARY | (os.O_RDWR if writable else os.O_RDONLY))


@lru_cache(maxsize=1)
def _windows_io():
    return _WindowsIO()


def _windows_rel(rel: str) -> None:
    """Reject Win32 aliases, ADS, device names and non-relative namespaces."""
    path = PureWindowsPath(rel)
    if path.anchor or ".." in path.parts:
        raise BadRequest("Invalid file path.")
    devices = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    devices.update(f"{prefix}{digit}" for prefix in ("COM", "LPT")
                   for digit in "123456789¹²³")
    for part in rel.replace("\\", "/").split("/"):
        if (part not in ("", ".") and (part.endswith((".", " "))
                or any(ord(c) < 32 or c in '<>:"|?*' for c in part)
                or part.split(".")[0].rstrip(" ").upper() in devices)):
            raise BadRequest("Invalid file path.")


def _win_check_path(api, root: Path, target: Path, handle, *, hidden=True):
    # Reject 8.3 aliases that could expose hidden framework state.
    actual = api.final_path(handle)
    if actual != target:
        raise BadRequest("Workspace path changed during access.")
    if hidden:
        try:
            relative = actual.relative_to(root)
        except ValueError:
            return  # An ancestor above the workspace, still held and validated.
        if _hidden(relative):
            raise NotFound("File not found.")


@contextmanager
def _win_handle(api, root: Path, target: Path, *, directory=None, hidden=True):
    handle = api.open(target, directory=directory)
    try:
        _win_check_path(api, root, target, handle, hidden=hidden)
        yield handle, api.stat(handle)
    finally:
        api.close(handle)


@contextmanager
def _win_parent(root: Path, target: Path, *, create=False):
    """Pin the drive/share root through target.parent; keep EVERY handle."""
    _safe_path(root, str(target.relative_to(root)))
    api = _windows_io()
    with ExitStack() as pins:
        current = Path(target.anchor)
        pins.enter_context(_win_handle(api, root, current, directory=True))
        for part in target.parent.parts[1:]:
            current /= part
            if create and root in current.parents:
                try:
                    os.mkdir(current)
                except FileExistsError:
                    pass
            pins.enter_context(_win_handle(api, root, current, directory=True))
        yield api


@contextmanager
def _win_directory(root: Path, target: Path):
    with _win_parent(root, target) as api:
        with _win_handle(api, root, target, directory=True):
            yield api


class _WindowsFile(io.BufferedIOBase):
    """A binary stream owns both the CRT fd and its pinned ancestor chain."""

    def __init__(self, source, pins):
        self._source, self._pins = source, pins

    def read(self, size=-1):
        return self._source.read(size)

    def read1(self, size=-1):
        return self._source.read1(size)

    def readinto(self, buffer):
        return self._source.readinto(buffer)

    def write(self, data):
        return self._source.write(data)

    def seek(self, offset, whence=0):
        return self._source.seek(offset, whence)

    def tell(self):
        return self._source.tell()

    def truncate(self, size=None):
        return self._source.truncate(size)

    def fileno(self):
        return self._source.fileno()

    def readable(self):
        return self._source.readable()

    def writable(self):
        return self._source.writable()

    def seekable(self):
        return self._source.seekable()

    def flush(self):
        if not self._source.closed:
            self._source.flush()

    def close(self):
        if self.closed:
            return
        try:
            super().close()
        finally:
            try:
                self._source.close()
            finally:
                self._pins.close()


def _win_open_file(root: Path, target: Path, mode: str, *, exclusive: bool):
    pins = ExitStack()
    try:
        api = pins.enter_context(_win_parent(root, target, create=mode == "wb"))
        handle = api.open(target, directory=False, read=True,
                          writable=mode != "rb", create=mode == "wb",
                          exclusive=exclusive)
        try:
            _win_check_path(api, root, target, handle)
            fd = api.to_fd(handle, writable=mode != "rb")
        except BaseException:
            api.close(handle)
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise NotFound("File not found.")
            if mode == "wb":
                os.ftruncate(fd, 0)
            source = os.fdopen(fd, mode)
        except BaseException:
            os.close(fd)
            raise
        return _WindowsFile(source, pins)
    except BaseException:
        pins.close()
        raise


def _win_walk(root: Path, start: Path):
    def walk(api, directory):
        with os.scandir(directory) as scan:
            names = sorted(entry.name for entry in scan)
        for name in names:
            target = directory / name
            try:
                _safe_path(root, str(target.relative_to(root)))
                with _win_handle(api, root, target) as (_, metadata):
                    yield target, metadata
                    if stat.S_ISDIR(metadata.st_mode):
                        yield from walk(api, target)
            except (OSError, BadRequest, NotFound):
                continue

    try:
        with _win_directory(root, start) as api:
            yield from walk(api, start)
    except (OSError, BadRequest, NotFound):
        return


def _win_remove(api, root: Path, target: Path, *, child=False):
    if child:
        # Unlink/rmdir remove nested links themselves without following them.
        metadata = os.lstat(target)
        attributes = getattr(metadata, "st_file_attributes", 0)
        if attributes & _REPARSE_POINT or stat.S_ISLNK(metadata.st_mode):
            if attributes & _WIN_DIRECTORY:
                os.rmdir(target)
            else:
                os.unlink(target)
            return
    with _win_handle(api, root, target, hidden=not child) as (_, metadata):
        directory = stat.S_ISDIR(metadata.st_mode)
        if directory:
            with os.scandir(target) as scan:
                names = [entry.name for entry in scan]
            for name in names:
                _win_remove(api, root, target / name, child=True)
    # Release the target's deny-delete handle while its ancestors remain pinned.
    if directory:
        os.rmdir(target)
    else:
        os.unlink(target)


def _project_path(pid: str) -> str:
    proj = pm().get(pid)
    if proj is None:
        raise NotFound("Project not found.")
    return proj.path


def _ws(pid: str):
    from ms_agent.project import Workspace

    root = Path(_project_path(pid))
    # ProjectManager stores canonical paths. Do not let SDK construction resolve
    # a workspace root/ancestor that has since been replaced with a link.
    if root != root.resolve():
        raise BadRequest("Symbolic link workspace paths are not allowed.")
    if _WINDOWS:
        # SDK initialization resolves and creates its root, so pin it first.
        with _win_directory(root, root):
            ws = Workspace(root)
    else:
        ws = Workspace(root)
    if ws.root != root:
        raise BadRequest("Workspace path changed during access.")
    return ws


def _safe_path(root: Path, rel: str) -> Path:
    if _WINDOWS:
        _windows_rel(rel)
        if _hidden(PureWindowsPath(rel)):
            raise NotFound("File not found.")
    original = Path(rel)
    if original.is_absolute() or ".." in original.parts:
        raise BadRequest("Invalid file path.")
    target = root / original
    try:
        resolved = target.resolve()
        resolved_rel = resolved.relative_to(root)
    except (ValueError, OSError, RuntimeError):
        raise BadRequest("Invalid file path.") from None
    # Check both spellings: a visible alias must not expose hidden state.
    if _hidden(original) or _hidden(resolved_rel):
        raise NotFound("File not found.")
    for candidate in (root, *[root.joinpath(*original.parts[:i])
                             for i in range(1, len(original.parts) + 1)]):
        if candidate.is_symlink():
            raise BadRequest("Symbolic link paths are not allowed.")
    return target


def _safe(ws, rel: str) -> Path:
    return _safe_path(ws.root, rel)


@contextmanager
def _write_lock(ws, *paths):
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management.models import SkillManagementError

    try:
        with ExitStack() as stack:
            if _WINDOWS:
                # Pin the canonical resource before the SDK resolves its lock key.
                stack.enter_context(_win_directory(ws.root, ws.root))
            for path in paths:
                _safe(ws, path)
            try:
                stack.enter_context(Workspace.mutation_lock(ws, *paths) if paths else ws.write_lock())
            except PermissionError as error:
                raise NotFound("File not found.") from error
            yield
    except SkillManagementError as error:
        if error.code == "SKILL_BUSY":
            raise Conflict(str(error)) from error
        raise


def _dir_flags() -> int:
    # Fail closed where the OS cannot guarantee no-follow descriptor traversal.
    if not _SECURE_DIR_FD:
        raise BadRequest("Secure workspace access is unsupported on this platform.")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _parent_fd(root: Path, target: Path, *, create: bool = False) -> Iterator[int]:
    """Pin every ancestor, including the workspace root, without following links."""
    _safe_path(root, str(target.relative_to(root)))
    flags = _dir_flags()
    fd = os.open(target.anchor, flags)
    try:
        for part in target.parent.parts[1:]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _open_file(root: Path, target: Path, mode: str = "rb", *,
               exclusive: bool = False) -> BinaryIO:
    """Open the actual inode securely, not a path later reopened by a response."""
    if _WINDOWS:
        return _win_open_file(root, target, mode, exclusive=exclusive)
    with _parent_fd(root, target, create=mode == "wb") as parent:
        flags = os.O_RDONLY if mode == "rb" else os.O_RDWR
        if mode == "wb":
            flags |= os.O_CREAT
        if exclusive:
            flags |= os.O_EXCL
        fd = os.open(target.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o666, dir_fd=parent)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotFound("File not found.")
        if mode == "wb":
            os.ftruncate(fd, 0)
        return os.fdopen(fd, mode)
    except BaseException:
        os.close(fd)
        raise


def _stat(root: Path, target: Path) -> os.stat_result:
    if _WINDOWS:
        with _win_parent(root, target) as api:
            with _win_handle(api, root, target) as (_, metadata):
                return metadata
    with _parent_fd(root, target) as parent:
        result = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISLNK(result.st_mode):
        raise BadRequest("Symbolic link paths are not allowed.")
    return result


def _walk(root: Path, start: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Enumerate only visible, non-link entries through pinned directories."""
    if _WINDOWS:
        yield from _win_walk(root, start)
        return
    _dir_flags()

    def walk(directory: Path, fd: int):
        with os.scandir(fd) as scan:
            entries = sorted(scan, key=lambda e: e.name)
        for entry in entries:
            target = directory / entry.name
            try:
                _safe_path(root, str(target.relative_to(root)))
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(metadata.st_mode):
                    continue
                if stat.S_ISDIR(metadata.st_mode):
                    child = os.open(entry.name, _dir_flags(), dir_fd=fd)
                    try:
                        yield target, os.fstat(child)
                        yield from walk(target, child)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(metadata.st_mode):
                    yield target, metadata
            except (OSError, BadRequest, NotFound):
                continue

    try:
        with _parent_fd(root, start) as parent:
            fd = os.open(start.name, _dir_flags(), dir_fd=parent)
        try:
            yield from walk(start, fd)
        finally:
            os.close(fd)
    except (OSError, BadRequest, NotFound):
        return


def _hidden(rel: Path) -> bool:
    parts = tuple(p.casefold() for p in rel.parts)
    if parts and parts[0] in _HIDDEN_TOP:
        return True
    # Only hide specific internal dot-dirs, not all dot-prefixed paths
    # (user-facing dirs like .github, .vscode, .env files are kept visible).
    if any(p in _HIDDEN_DOT or p.startswith(_WRITE_PREFIX) for p in parts):
        return True
    # Keep machinery and memory state dumps private in both container layouts.
    for i in range(len(parts) - 1):
        if parts[i] not in _MSA_DIRS:
            continue
        if parts[i + 1] in _HIDDEN_MSA_SUBDIRS:
            return True
        if (parts[i + 1] == "memory"
                and rel.suffix.lower() in _HIDDEN_MSA_MEMORY_SUFFIXES):
            return True
    return False


def _entry(pid: str, root: Path, target: Path,
           metadata: os.stat_result | None = None) -> WorkspaceFile:
    metadata = metadata if metadata is not None else _stat(root, target)
    is_dir = stat.S_ISDIR(metadata.st_mode)
    return WorkspaceFile(
        project_id=pid,
        path=target.relative_to(root).as_posix(),
        kind="folder" if is_dir else "file",
        # A directory's own inode size is meaningless to a user, so it reports
        # the RECURSIVE total of the files it contains (see `_fill_dir_sizes` /
        # `_dir_size`); the raw stat size is only used for files.
        size=0 if is_dir else metadata.st_size,
        updated_at=datetime.fromtimestamp(metadata.st_mtime, tz=timezone.utc),
        preview=None,
        content_type=None if is_dir else guess_type(target.name),
    )


def _fill_dir_sizes(entries: list[WorkspaceFile]) -> None:
    """Roll each file's size up into every ancestor folder entry, in place.

    Single pass over the already-collected listing (no extra disk walk): a
    folder ends up reporting the total bytes of its whole subtree instead of a
    bare 0, which reads as "empty" next to its non-empty children.
    """
    folders = {e.path: e for e in entries if e.kind == "folder"}
    if not folders:
        return
    for e in entries:
        if e.kind == "folder":
            continue
        parent = PurePosixPath(e.path.replace("\\", "/")).parent
        while str(parent) not in (".", "/", ""):
            folder = folders.get(str(parent))
            if folder is not None:
                folder.size += e.size
            parent = parent.parent


def _dir_size(root: Path, target: Path) -> int:
    """Total bytes of visible regular files, matching the listing boundary."""
    return sum(metadata.st_size for _, metadata in _walk(root, target)
               if stat.S_ISREG(metadata.st_mode))


def list_files(pid: str) -> list[WorkspaceFile]:
    ws = _ws(pid)
    root = ws.root
    out: list[WorkspaceFile] = []
    for target, metadata in _walk(root, root):
        out.append(_entry(pid, root, target, metadata))
    _fill_dir_sizes(out)
    out.sort(key=lambda f: f.path)
    return out


def create_file(pid: str, body: WorkspaceFileCreate) -> WorkspaceFile:
    ws = _ws(pid)
    with _write_lock(ws, body.path):
        target = _safe(ws, body.path)
        try:
            if body.kind == "folder":
                if _WINDOWS:
                    with _win_parent(ws.root, target, create=True):
                        os.mkdir(target)
                else:
                    with _parent_fd(ws.root, target, create=True) as parent:
                        os.mkdir(target.name, dir_fd=parent)
            else:
                with _open_file(ws.root, target, "wb", exclusive=True) as dst:
                    dst.write(body.content.encode("utf-8"))
        except FileExistsError:
            raise Conflict("A file with this name already exists.") from None
        return _entry(pid, ws.root, target)


def get_file(pid: str, path: str) -> WorkspaceFile:
    ws = _ws(pid)
    with _write_lock(ws):
        return _get_file_locked(ws, pid, path)


def _get_file_locked(ws, pid: str, path: str) -> WorkspaceFile:
    target = _safe(ws, path)
    try:
        metadata = _stat(ws.root, target)
        if stat.S_ISDIR(metadata.st_mode):
            entry = _entry(pid, ws.root, target, metadata)
            entry.size = _dir_size(ws.root, target)
            return entry
        with _open_file(ws.root, target) as src:
            if is_binary_ext(path):
                version = hashlib.file_digest(src, "sha256").hexdigest()
                data = None
            else:
                data = src.read()
                version = hashlib.sha256(data).hexdigest()
            entry = _entry(pid, ws.root, target, os.fstat(src.fileno()))
    except OSError:
        raise NotFound("File not found.") from None
    entry.version = version
    # Digest and complete text come from the SAME bytes, including CRLFs.
    if data is not None:
        entry.size = len(data)
        try:
            entry.content = data.decode("utf-8")
            entry.preview = entry.content[:200]
        except UnicodeDecodeError:
            pass
    return entry


class _MacOSCleanup:
    """Apply cleanup-only delete rights and capture names without overwriting."""

    def __init__(self):
        import ctypes

        self.ctypes = ctypes
        self.libc = ctypes.CDLL(None, use_errno=True)
        pointer = ctypes.c_void_p
        signatures = {
            "acl_get_fd": ([ctypes.c_int], pointer),
            "acl_init": ([ctypes.c_int], pointer),
            "acl_create_entry_np": ([ctypes.POINTER(pointer), ctypes.POINTER(pointer),
                                     ctypes.c_int], ctypes.c_int),
            "acl_set_tag_type": ([pointer, ctypes.c_int], ctypes.c_int),
            "acl_set_qualifier": ([pointer, pointer], ctypes.c_int),
            "acl_set_permset_mask_np": ([pointer, ctypes.c_uint64], ctypes.c_int),
            "acl_set_fd": ([ctypes.c_int, pointer], ctypes.c_int),
            "acl_free": ([pointer], ctypes.c_int),
            "mbr_uid_to_uuid": ([ctypes.c_uint, pointer], ctypes.c_int),
            "mbr_gid_to_uuid": ([ctypes.c_uint, pointer], ctypes.c_int),
            "renameatx_np": ([ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                              ctypes.c_char_p, ctypes.c_uint], ctypes.c_int),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.libc, name)
            function.argtypes, function.restype = args, result

    def check(self, result):
        if result:
            error = self.ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    def allow_delete(self, fd: int) -> None:
        import grp

        if os.fstat(fd).st_uid != os.geteuid():
            raise BadRequest("Temporary file ownership changed before cleanup.")
        ctypes, libc = self.ctypes, self.libc
        qualifier = ctypes.create_string_buffer(16)
        error = libc.mbr_uid_to_uuid(os.geteuid(), qualifier)
        if error:
            raise OSError(error, os.strerror(error))
        acl = ctypes.c_void_p(libc.acl_get_fd(fd))
        if not acl.value and ctypes.get_errno() == errno.ENOENT:
            acl = ctypes.c_void_p(libc.acl_init(1))
        if not acl.value:
            self.check(-1)
        try:
            everyone = ctypes.create_string_buffer(16)
            error = libc.mbr_gid_to_uuid(grp.getgrnam("everyone").gr_gid, everyone)
            if error:
                raise OSError(error, os.strerror(error))
            entry = ctypes.c_void_p()
            self.check(libc.acl_create_entry_np(ctypes.byref(acl), ctypes.byref(entry), 0))
            self.check(libc.acl_set_tag_type(entry, 2))
            self.check(libc.acl_set_qualifier(entry, everyone))
            self.check(libc.acl_set_permset_mask_np(entry, 1 << 4))
            self.check(libc.acl_create_entry_np(ctypes.byref(acl), ctypes.byref(entry), 0))
            self.check(libc.acl_set_tag_type(entry, 1))
            self.check(libc.acl_set_qualifier(entry, qualifier))
            self.check(libc.acl_set_permset_mask_np(entry, 1 << 4))
            # Keep same-directory captures deletable only by their owner.
            self.check(libc.acl_set_fd(fd, acl))
        finally:
            self.check(libc.acl_free(acl))

    def rename(self, source_parent: int, source: str,
               destination_parent: int, destination: str) -> None:
        self.check(self.libc.renameatx_np(source_parent, os.fsencode(source),
                                        destination_parent, os.fsencode(destination), 4))


def _cleanup_macos_temporary(parent: int, name: str, fd: int,
                             identity: os.stat_result) -> None:
    try:
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    metadata = os.fstat(fd)
    expected = identity.st_dev, identity.st_ino
    if ((metadata.st_dev, metadata.st_ino) != expected or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid() or metadata.st_nlink != 1):
        raise BadRequest("Temporary file identity or ownership changed before cleanup.")
    if (current.st_dev, current.st_ino) != expected:
        raise Conflict("Temporary file changed before cleanup.")
    api = _MacOSCleanup()
    api.allow_delete(fd)
    captured_name = f"{_WRITE_PREFIX}{uuid4().hex}.cleanup"
    captured = False
    try:
        api.rename(parent, name, parent, captured_name)
        captured = True
        current = os.stat(captured_name, dir_fd=parent, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != expected:
            raise Conflict("Temporary file changed before cleanup.")
        os.unlink(captured_name, dir_fd=parent)
        captured = False
    finally:
        if captured:
            api.rename(parent, captured_name, parent, name)


def _copy_file_metadata(source: int, destination: int) -> None:
    """Copy access metadata on pinned inodes, never silently drop ACLs/xattrs."""
    original = os.fstat(source)
    if getattr(original, "st_flags", 0):
        # Immutable/append-only flags can prevent staging-file cleanup.
        raise BadRequest("File flags cannot be preserved safely.")
    current = os.fstat(destination)
    if sys.platform == "darwin" and original.st_uid != os.geteuid():
        raise BadRequest("File ownership cannot be preserved with safe temporary cleanup.")
    if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
        os.fchown(destination, original.st_uid, original.st_gid)
    # A content edit must not transfer set-id privileges to a new inode.
    os.fchmod(destination, stat.S_IMODE(original.st_mode) & 0o777)
    if sys.platform == "darwin":
        # macOS ACLs require fcopyfile rather than Python's Linux-only xattr API.
        import ctypes

        copy = ctypes.CDLL(None, use_errno=True).fcopyfile
        copy.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        copy.restype = ctypes.c_int
        if copy(source, destination, None, 1 | 4):  # COPYFILE_ACL | COPYFILE_XATTR
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    else:
        if not all(hasattr(os, name) for name in
                   ("listxattr", "getxattr", "setxattr", "removexattr")):
            raise BadRequest("Secure file metadata preservation is unsupported on this platform.")
        attributes = {name: os.getxattr(source, name) for name in os.listxattr(source)}
        if "security.capability" in attributes:
            raise BadRequest("File capabilities cannot be preserved safely.")
        # Inherited default ACLs must not replace the original access rules.
        for name in set(os.listxattr(destination)) - attributes.keys():
            os.removexattr(destination, name)
        for name, value in attributes.items():
            os.setxattr(destination, name, value)


def _file_snapshot(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns)


def _check_original(root, target, original, expected_digest=None):
    try:
        with _open_file(root, target) as source:
            before = os.fstat(source.fileno())
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            after = os.fstat(source.fileno())
    except (FileNotFoundError, NotFound):
        raise Conflict("File changed since it was read. Reload before saving.") from None
    if (_file_snapshot(before) != _file_snapshot(original)
            or _file_snapshot(after) != _file_snapshot(original)
            or expected_digest is not None and digest != expected_digest):
        raise Conflict("File changed since it was read. Reload before saving.")
    return digest


def _atomic_write(root: Path, target: Path, data: bytes,
                  original: os.stat_result | None, *,
                  expected_digest: str | None = None) -> os.stat_result:
    temporary = target.with_name(f"{_WRITE_PREFIX}{uuid4().hex}.tmp")
    context = (_win_parent(root, target, create=original is None) if _WINDOWS
               else _parent_fd(root, target, create=original is None))
    with context as parent, ExitStack() as resources:
        if original is not None:
            expected_digest = _check_original(root, target, original, expected_digest)
            if _WINDOWS:
                handle = parent.open(target, directory=False, read=True, writable=True)
                try:
                    _win_check_path(parent, root, target, handle)
                    current = parent.stat(handle)
                finally:
                    parent.close(handle)  # ReplaceFileW needs the target released.
            else:
                original_fd = os.open(target.name, os.O_RDWR | os.O_NOFOLLOW
                                      | os.O_NONBLOCK, dir_fd=parent)
                resources.callback(os.close, original_fd)
                current = os.fstat(original_fd)
                if not stat.S_ISREG(current.st_mode):
                    raise NotFound("File not found.")
            if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                raise Conflict("File changed since it was read. Reload before saving.")
        created = False
        cleanup_fd = None
        temporary_identity = None
        try:
            if _WINDOWS:
                handle = parent.open(temporary, directory=False, read=True,
                                     writable=True, create=True, exclusive=True)
                created = True
                try:
                    _win_check_path(parent, root, temporary, handle, hidden=False)
                    fd = parent.to_fd(handle, writable=True)
                except BaseException:
                    parent.close(handle)
                    raise
            else:
                fd = os.open(temporary.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o600 if original is not None else 0o666, dir_fd=parent)
                created = True
                if sys.platform == "darwin":
                    cleanup_fd = fd
                    resources.callback(os.close, cleanup_fd)
                    temporary_identity = os.fstat(cleanup_fd)
                    fd = os.dup(cleanup_fd)
            try:
                source = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with source:
                if source.write(data) != len(data):
                    raise OSError("Incomplete file write.")
                source.flush()
                if not _WINDOWS and original is not None:
                    _copy_file_metadata(original_fd, fd)
                os.fsync(fd)
                metadata = os.fstat(fd)
            if original is not None:
                # Recheck bytes and timestamps after staging/fsync, including
                # same-inode writes. An uncooperative writer can still race the
                # final check and rename; this is not an OS-level CAS.
                _check_original(root, target, original, expected_digest)
            if _WINDOWS:
                if original is None:
                    os.rename(temporary, target)  # Win32 rename never overwrites.
                else:
                    with _win_handle(parent, root, target, directory=False) as (_, current):
                        if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                            raise Conflict("File changed since it was read. Reload before saving.")
                    parent.replace(temporary, target)
            else:
                try:
                    current = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    if original is not None:
                        raise Conflict("File changed since it was read. Reload before saving.") from None
                else:
                    if stat.S_ISLNK(current.st_mode):
                        raise BadRequest("Symbolic link paths are not allowed.")
                    if original is None or (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                        raise Conflict("File changed since it was read. Reload before saving.")
                os.replace(temporary.name, target.name, src_dir_fd=parent, dst_dir_fd=parent)
            created = False
            return metadata
        finally:
            if created:
                if cleanup_fd is not None:
                    _cleanup_macos_temporary(parent, temporary.name, cleanup_fd, temporary_identity)
                else:
                    try:
                        if _WINDOWS:
                            os.unlink(temporary)
                        else:
                            os.unlink(temporary.name, dir_fd=parent)
                    except FileNotFoundError:
                        pass


def update_file(pid: str, path: str, body: WorkspaceFileUpdate) -> WorkspaceFile:
    ws = _ws(pid)
    # SDK write_file/write_bytes/save_upload use this canonical workspace lock.
    # No unlock between compare and write; noncooperating writers are not covered.
    with _write_lock(ws, path):
        target = _safe(ws, path)
        try:
            with _open_file(ws.root, target) as source:
                current = source.read()
                if hashlib.sha256(current).hexdigest() != body.expected_version:
                    raise Conflict("File changed since it was read. Reload before saving.")
                original = os.fstat(source.fileno())
            data = body.content.encode("utf-8")
            metadata = _atomic_write(ws.root, target, data, original,
                                     expected_digest=body.expected_version)
            entry = _entry(pid, ws.root, target, metadata)
        except OSError:
            raise NotFound("File not found.") from None
        entry.version = hashlib.sha256(data).hexdigest()
        return entry


def delete_file(pid: str, path: str) -> None:
    ws = _ws(pid)
    if _safe(ws, path) == ws.root:
        raise BadRequest("The workspace root cannot be deleted.")
    with _write_lock(ws, path):
        target = _safe(ws, path)
        if target == ws.root:
            raise BadRequest("The workspace root cannot be deleted.")
        try:
            if _WINDOWS:
                with _win_parent(ws.root, target) as api:
                    _win_remove(api, ws.root, target)
                return
            with _parent_fd(ws.root, target) as parent:
                metadata = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISLNK(metadata.st_mode):
                    raise BadRequest("Symbolic link paths are not allowed.")
                if stat.S_ISDIR(metadata.st_mode):
                    if not shutil.rmtree.avoids_symlink_attacks:
                        raise BadRequest("Secure directory deletion is unsupported.")
                    shutil.rmtree(target.name, dir_fd=parent)
                else:
                    os.unlink(target.name, dir_fd=parent)
        except FileNotFoundError:
            raise NotFound("File not found.") from None


def move_file(pid: str, src: str, dst: str) -> WorkspaceFile:
    """Rename/move ``src`` to ``dst`` (both workspace-relative). Works for files
    and folders (children move along). Refuses to clobber an existing target or
    to move a folder into its own subtree."""
    ws = _ws(pid)
    if _safe(ws, src) == ws.root:
        raise BadRequest("The workspace root cannot be moved.")
    with _write_lock(ws, src, dst):
        s = _safe(ws, src)
        d = _safe(ws, dst)
        try:
            metadata = _stat(ws.root, s)
        except FileNotFoundError:
            raise NotFound("File not found.") from None
        if d == s:
            return _entry(pid, ws.root, s, metadata)
        if stat.S_ISDIR(metadata.st_mode):
            if s in d.parents:
                raise BadRequest("A folder cannot be moved into itself.")
            source_parts = tuple(p.casefold() for p in s.relative_to(ws.root).parts)
            destination_parts = tuple(p.casefold() for p in d.relative_to(ws.root).parts)
            source_memory = any(
                source_parts[i] in _MSA_DIRS and source_parts[i + 1] == "memory"
                for i in range(len(source_parts) - 1))
            destination_memory = any(
                destination_parts[i] in _MSA_DIRS and destination_parts[i + 1] == "memory"
                for i in range(len(destination_parts) - 1))
            # Renaming a container exposes its reserved children under an ordinary path.
            if s.name.casefold() in _MSA_DIRS or source_memory and not destination_memory:
                raise BadRequest("Internal workspace folders must keep their protected paths.")
        if _WINDOWS:
            if s == ws.root:
                raise BadRequest("The workspace root cannot be moved.")
            with _win_parent(ws.root, s) as api, _win_parent(ws.root, d, create=True):
                # Rename is non-overwriting and requires releasing the source's deny-delete handle.
                with _win_handle(api, ws.root, s):
                    pass
                try:
                    os.rename(s, d)
                except FileExistsError:
                    raise Conflict("A file with this name already exists at the destination.") from None
                except FileNotFoundError:
                    raise NotFound("File not found.") from None
            return _entry(pid, ws.root, d)
        with _parent_fd(ws.root, s) as source, _parent_fd(
                ws.root, d, create=True) as destination:
            try:
                os.stat(d.name, dir_fd=destination, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise Conflict("A file with this name already exists at the destination.")
            os.rename(s.name, d.name, src_dir_fd=source, dst_dir_fd=destination)
        return _entry(pid, ws.root, d)


def _exists(root: Path, target: Path) -> bool:
    if not _WINDOWS:
        return target.exists()
    try:
        _stat(root, target)
        return True
    except FileNotFoundError:
        return False


def _dedup_target(root: Path, base: Path, data: bytes) -> Path:
    """Non-clobbering destination for a chat upload under ``user_files/``.

    The FIRST upload of a given browser file name keeps that name as-is. A
    LATER upload of the same name is compared byte-for-byte against that first
    file: identical bytes (re-upload of the same file) REUSE it (no new file);
    different bytes are stored timestamped (``<stem>-<epoch_ms><ext>``) so they
    never overwrite the first. A same-millisecond collision falls back to a
    counter.
    """
    if not _exists(root, base):
        return base
    try:
        with _open_file(root, base) as src:
            if src.read() == data:
                return base  # identical re-upload of the first file → reuse
    except OSError:
        pass
    ts = int(time.time() * 1000)
    stem, suffix, parent = base.stem, base.suffix, base.parent
    cand = parent / f"{stem}-{ts}{suffix}"
    i = 1
    while _exists(root, cand):
        cand = parent / f"{stem}-{ts}-{i}{suffix}"
        i += 1
    return cand


def save_upload(pid: str, rel: str, data: bytes, dedup: bool = False) -> WorkspaceFile:
    """Persist a raw uploaded file (binary-safe) under the workspace.

    Uploads write bytes directly instead of going through the text-only
    ``write_file`` so images/archives/etc. aren't corrupted by UTF-8 coercion.
    By default a same-path file is overwritten (explicit-path uploads / import).
    With ``dedup`` (chat attachments landing flat in ``user_files/``) the first
    upload of a name keeps it; a later same-named upload reuses that first file
    when the bytes are identical, else is timestamped
    (``<stem>-<epoch_ms><ext>``), so the returned ``path`` is the real location
    the caller must use for links + agent references.
    """
    ws = _ws(pid)
    if not rel:
        raise BadRequest("A file path is required.")
    with _write_lock(ws, rel):
        base = _safe(ws, rel)
        if _WINDOWS:
            try:
                is_dir = stat.S_ISDIR(_stat(ws.root, base).st_mode)
            except FileNotFoundError:
                is_dir = False
        else:
            is_dir = base.is_dir()
        if is_dir:
            raise Conflict("A folder already exists at this path.")
        target = _dedup_target(ws.root, base, data) if dedup else base
        try:
            try:
                original = _stat(ws.root, target)
            except FileNotFoundError:
                original = None
            if dedup and original is not None:
                with _open_file(ws.root, target) as source:
                    if source.read() == data:
                        return _entry(pid, ws.root, target, os.fstat(source.fileno()))
                raise Conflict("Upload destination changed during access.")
            metadata = _atomic_write(ws.root, target, data, original)
            return _entry(pid, ws.root, target, metadata)
        except OSError:
            raise BadRequest("Unable to write file safely.") from None


def raw_file(pid: str, path: str) -> tuple[BinaryIO, str]:
    """Return an open descriptor so later streaming cannot follow swapped links."""
    ws = _ws(pid)
    target = _safe(ws, path)
    try:
        src = _open_file(ws.root, target)
    except OSError:
        raise NotFound("File not found.") from None
    return src, guess_type(target.name) or "application/octet-stream"


class _ZipSink(io.RawIOBase):
    """Write-only, unseekable sink that hands finished bytes to a generator.

    ``zipfile`` streams into this instead of a file or a BytesIO so the archive
    is never held whole on either side. It needs no ``seek``, only a truthful
    ``tell`` (offsets go into the central directory), and answers unseekable so
    it emits data descriptors rather than rewriting local headers.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._pos = 0

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def write(self, b) -> int:  # noqa: ANN001 - buffer protocol, like RawIOBase
        self._buf += b
        self._pos += len(b)
        return len(b)

    def tell(self) -> int:
        return self._pos

    def pending(self) -> int:
        """Bytes buffered but not yet drained.

        Deliberately a named method rather than ``__len__``: ``zipfile`` tests its
        output stream with ``if not self.fp`` (truthiness, not ``is None``), so a
        sink whose length is its buffer size reads as CLOSED the moment it is
        drained empty.
        """
        return len(self._buf)

    def drain(self) -> bytes:
        """Take everything buffered so far, leaving the position untouched."""
        out = bytes(self._buf)
        self._buf.clear()
        return out


def _archive_members(root: Path, base: Path,
                     start: Path) -> list[tuple[Path, str]]:
    """(file, name-in-zip) pairs for everything under ``start``.

    Membership is decided by the same ``_hidden`` rule the listing uses, so an
    archive holds exactly what the file tree showed. That is a security
    boundary, not just consistency: ``.ms_agent/memory``'s state dumps embed API
    keys, and a bulk download must not be the one path that ships them.

    ``base`` is what names are relative to, which is how a folder download
    unpacks as that folder rather than spilling its contents (matching what the
    client-side zip did with its ``stripPrefix``).
    """
    members: list[tuple[Path, str]] = []
    for target, metadata in _walk(root, start):
        if stat.S_ISREG(metadata.st_mode):
            members.append((target, target.relative_to(base).as_posix()))
    return members


def _stream_zip(root: Path, members: list[tuple[Path, str]]) -> Iterator[bytes]:
    """Deflate ``members`` into a zip, yielding it as it is produced."""
    sink = _ZipSink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=_ARCHIVE_LEVEL) as zf:
        for target, arcname in members:
            try:
                src = _open_file(root, target)
            except (OSError, BadRequest, NotFound):
                # Revalidate AND no-follow open at consumption time: enumeration
                # is only a snapshot, and a file or parent may now be a link.
                continue
            try:
                with src:
                    metadata = os.fstat(src.fileno())
                    # Build metadata from the opened inode; from_file would
                    # stat the path again and could follow a newly planted link.
                    date = time.localtime(metadata.st_mtime)[:6]
                    info = zipfile.ZipInfo(arcname, date if date[0] >= 1980
                                           else (1980, 1, 1, 0, 0, 0))
                    info.file_size = metadata.st_size
                    info.external_attr = metadata.st_mode << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info._compresslevel = _ARCHIVE_LEVEL
                    with zf.open(info, "w") as dst:
                        while chunk := src.read(_ARCHIVE_CHUNK):
                            dst.write(chunk)
                            if sink.pending() >= _ARCHIVE_CHUNK:
                                yield sink.drain()
            except OSError:
                continue
            if out := sink.drain():
                yield out
    # The central directory, written by ZipFile.close on exiting the block.
    if out := sink.drain():
        yield out


def archive(pid: str, path: str = "") -> tuple[str, Iterator[bytes]]:
    """Stream a zip of the workspace, or of one folder in it.

    Returns ``(suggested_filename, chunks)``. Replaces the browser fetching every
    file and zipping them itself: that cost one request per file and held the
    whole workspace plus the finished archive in tab memory at once.

    Raises NotFound for a missing/hidden path and BadRequest when the target is
    a file (``raw_file`` serves those, and silently zipping one instead would
    hand back an unexpected format).
    """
    ws = _ws(pid)
    root = ws.root
    if not path:
        return f"{root.name or 'workspace'}.zip", _stream_zip(
            root, _archive_members(root, root, root))
    target = _safe(ws, path)
    try:
        metadata = _stat(root, target)
    except OSError:
        raise NotFound("Folder not found.") from None
    if not stat.S_ISDIR(metadata.st_mode):
        raise BadRequest("Not a folder.")
    # Names stay relative to the PARENT so the folder is the archive's root.
    return f"{target.name}.zip", _stream_zip(
        root, _archive_members(root, target.parent, target))
