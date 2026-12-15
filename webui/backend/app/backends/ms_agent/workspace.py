"""Workspace adapter — SDK Workspace(project.path) with a flat recursive listing.

The frontend renders a tree from a flat list of relative paths, so we walk the
project dir (== output_dir) recursively. Framework internals are hidden, but
``.ms_agent`` itself is SHOWN so users can see and manage the project-scoped
state it holds (e.g. finer-grained permission files) — only its pure-machinery
subtrees (the ``snapshots`` git store, transient ``locks``, Skill lease state)
stay hidden, along with the top-level ``sessions`` dir (session logs)."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import time
import zipfile
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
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
    ws = Workspace(root)
    if ws.root != root:
        raise BadRequest("Workspace path changed during access.")
    return ws


def _safe_path(root: Path, rel: str) -> Path:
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
        for path in paths:
            _safe(ws, path)
        try:
            with (Workspace.mutation_lock(ws, *paths) if paths else ws.write_lock()):
                yield
        except PermissionError as error:
            raise NotFound("File not found.") from error
    except SkillManagementError as error:
        if error.code == "SKILL_BUSY":
            raise Conflict(str(error)) from error
        raise


def _dir_flags() -> int:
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
    with _parent_fd(root, target) as parent:
        result = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISLNK(result.st_mode):
        raise BadRequest("Symbolic link paths are not allowed.")
    return result


def _walk(root: Path, start: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Enumerate only visible, non-link entries through pinned directories."""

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


def _copy_file_metadata(source: int, destination: int) -> None:
    """Copy mode and ownership on pinned inodes."""
    original = os.fstat(source)
    current = os.fstat(destination)
    if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
        os.fchown(destination, original.st_uid, original.st_gid)
    # A content edit must not transfer set-id privileges to a new inode.
    os.fchmod(destination, stat.S_IMODE(original.st_mode) & 0o777)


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
    with _parent_fd(root, target, create=original is None) as parent, ExitStack() as resources:
        if original is not None:
            expected_digest = _check_original(root, target, original, expected_digest)
            original_fd = os.open(target.name, os.O_RDWR | os.O_NOFOLLOW
                                  | os.O_NONBLOCK, dir_fd=parent)
            resources.callback(os.close, original_fd)
            current = os.fstat(original_fd)
            if not stat.S_ISREG(current.st_mode):
                raise NotFound("File not found.")
            if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                raise Conflict("File changed since it was read. Reload before saving.")
        created = False
        try:
            fd = os.open(temporary.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | os.O_NOFOLLOW, 0o600 if original is not None else 0o666, dir_fd=parent)
            created = True
            try:
                source = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with source:
                if source.write(data) != len(data):
                    raise OSError("Incomplete file write.")
                source.flush()
                if original is not None:
                    _copy_file_metadata(original_fd, fd)
                os.fsync(fd)
                metadata = os.fstat(fd)
            if original is not None:
                # Recheck bytes and timestamps after staging/fsync, including
                # same-inode writes. An uncooperative writer can still race the
                # final check and rename; this is not an OS-level CAS.
                _check_original(root, target, original, expected_digest)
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
                try:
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
        try:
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


def _cleanup_copy_target(target: Path, parent, identity: os.stat_result) -> None:
    """Remove only our inode; rmtree could erase another writer's children."""
    try:
        current = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
            raise Conflict("Copy destination changed before cleanup.")
    except FileNotFoundError:
        return
    remove = os.rmdir if stat.S_ISDIR(identity.st_mode) else os.unlink
    remove(target.name, dir_fd=parent)


def copy_file(pid: str, src: str, dst: str) -> WorkspaceFile:
    """Binary-safe copy of a file or the visible tree, with exclusive naming."""
    ws = _ws(pid)
    if _safe(ws, src) == ws.root:
        raise BadRequest("The workspace root cannot be copied.")
    with _write_lock(ws, src, dst), ExitStack() as resources:
        source, base = _safe(ws, src), _safe(ws, dst)
        if base == ws.root:
            raise BadRequest("The workspace root cannot be a copy destination.")
        try:
            metadata = _stat(ws.root, source)
        except OSError:
            raise NotFound("File not found.") from None
        directory = stat.S_ISDIR(metadata.st_mode)
        if not directory and not stat.S_ISREG(metadata.st_mode):
            raise NotFound("File not found.")
        if directory and source in base.parents:
            raise BadRequest("A folder cannot be copied into itself.")
        completed = False

        def remember(target, parent, identity, stack):
            def cleanup():
                if not completed:
                    _cleanup_copy_target(target, parent, identity)
            stack.callback(cleanup)

        def pin_directory(target, parent, stack):
            fd = os.open(target.name, _dir_flags(), dir_fd=parent)
            stack.callback(os.close, fd)
            return os.fstat(fd)

        def create(target, is_dir):
            _safe(ws, target.relative_to(ws.root).as_posix())
            context = _parent_fd(ws.root, target)
            # Failed name attempts must not retain ancestor handles.
            with ExitStack() as attempt:
                parent = attempt.enter_context(context)
                if is_dir:
                    os.mkdir(target.name, dir_fd=parent)
                    identity = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
                    remember(target, parent, identity, attempt)
                    current = pin_directory(target, parent, attempt)
                    if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                        raise Conflict("Copy destination changed during creation.")
                    resources.enter_context(attempt.pop_all())
                    return current
                fd = os.open(target.name, os.O_RDWR | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666, dir_fd=parent)
                remember(target, parent, os.fstat(fd), attempt)
                try:
                    output = os.fdopen(fd, "wb")
                except BaseException:
                    os.close(fd)
                    raise
                resources.enter_context(attempt.pop_all())
                return output

        def copy_bytes(target, incoming, output):
            with output:
                while chunk := incoming.read(_ARCHIVE_CHUNK):
                    if output.write(chunk) != len(chunk):
                        raise OSError("Incomplete file copy.")
                output.flush()
                os.fsync(output.fileno())
                return _entry(pid, ws.root, target, os.fstat(output.fileno()))

        try:
            # Create missing parents explicitly so rollback also owns those,
            # unlike the implicit mkdirs in _open_file(..., 'wb').
            for ancestor in reversed(base.parents):
                if ancestor == ws.root or ws.root not in ancestor.parents:
                    continue
                try:
                    current = _stat(ws.root, ancestor)
                except FileNotFoundError:
                    create(ancestor, True)
                else:
                    if not stat.S_ISDIR(current.st_mode):
                        raise BadRequest("Not a folder.")
                    # POSIX Path equality is case-sensitive even on a
                    # case-insensitive macOS volume. Reject ancestor aliases too.
                    if directory and (current.st_dev, current.st_ino) == (
                            metadata.st_dev, metadata.st_ino):
                        raise BadRequest("A folder cannot be copied into itself.")
            with ExitStack() as input_resources:
                if directory:
                    parent = input_resources.enter_context(_parent_fd(ws.root, source))
                    # Pin/revalidate the starting folder: _walk intentionally
                    # suppresses inaccessible children, but not a missing source.
                    fd = os.open(source.name, _dir_flags(), dir_fd=parent)
                    input_resources.callback(os.close, fd)
                else:
                    incoming = input_resources.enter_context(_open_file(ws.root, source))
                stem, suffix = (base.name, "") if directory else (base.stem, base.suffix)
                target, index = base, 1
                while True:
                    try:
                        output = create(target, directory)
                        break
                    except FileExistsError:
                        label = " copy" if index == 1 else f" copy {index}"
                        target = base.with_name(f"{stem}{label}{suffix}")
                        index += 1
                if directory:
                    size = 0
                    with closing(_walk(ws.root, source)) as entries:
                        for child, info in entries:
                            destination = target / child.relative_to(source)
                            if stat.S_ISDIR(info.st_mode):
                                create(destination, True)
                            elif stat.S_ISREG(info.st_mode):
                                with _open_file(ws.root, child) as incoming:
                                    size += copy_bytes(destination, incoming,
                                                       create(destination, False)).size
                    current = _stat(ws.root, target)
                    if (current.st_dev, current.st_ino) != (output.st_dev, output.st_ino):
                        raise Conflict("Copy destination changed during access.")
                    result = _entry(pid, ws.root, target, current)
                    result.size = size
                else:
                    result = copy_bytes(target, incoming, output)
            completed = True
            return result
        except FileNotFoundError:
            raise NotFound("File not found.") from None
        except FileExistsError:
            raise Conflict("Copy destination changed during creation.") from None
        except OSError:
            raise BadRequest("Unable to copy file safely.") from None


def _dedup_target(root: Path, base: Path, data: bytes) -> tuple[Path, bool]:
    """Non-clobbering destination for a chat upload under ``user_files/``.

    The FIRST upload of a given browser file name keeps that name as-is. A
    LATER upload of the same name is compared byte-for-byte against that first
    file: identical bytes (re-upload of the same file) REUSE it (no new file);
    different bytes are stored timestamped (``<stem>-<epoch_ms><ext>``) so they
    never overwrite the first. A same-millisecond collision falls back to a
    counter.
    """
    if not base.exists():
        return base, False
    try:
        with _open_file(root, base) as src:
            if src.read() == data:
                return base, True  # identical re-upload of the first file → reuse
    except OSError:
        pass
    ts = int(time.time() * 1000)
    stem, suffix, parent = base.stem, base.suffix, base.parent
    cand = parent / f"{stem}-{ts}{suffix}"
    i = 1
    while cand.exists():
        cand = parent / f"{stem}-{ts}-{i}{suffix}"
        i += 1
    return cand, False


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
        is_dir = base.is_dir()
        if is_dir:
            raise Conflict("A folder already exists at this path.")
        target, reuse = _dedup_target(ws.root, base, data) if dedup else (base, False)
        try:
            if reuse:
                with _open_file(ws.root, target) as source:
                    if source.read() != data:
                        raise Conflict("Upload destination changed during access.")
                    return _entry(pid, ws.root, target, os.fstat(source.fileno()))
            original = None
            if not dedup:
                try:
                    original = _stat(ws.root, target)
                except FileNotFoundError:
                    pass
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
