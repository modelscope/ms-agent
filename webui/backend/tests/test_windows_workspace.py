"""Portable ownership mocks are distinct from native Windows security tests."""
import ctypes
import hashlib
import io
import os
import stat
import subprocess
import sys
import types
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from threading import Event

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ms_agent.project.workspace import Workspace

from app.api.workspace import _RawFileResponse
from app.backends.errors import BadRequest, Conflict, NotFound
from app.backends.ms_agent import workspace
from app.schemas.workspace import WorkspaceFileCreate, WorkspaceFileUpdate


class MockWindowsIO:
    """Model Win32 ownership without pretending POSIX implements share locks."""

    def __init__(self):
        self.handles = {}
        self.events = []
        self.reparse = set()
        self.aliases = {}
        self.fail_open = None
        self.fail_transfer = False
        self.next_handle = 10000

    def open(self, path, *, directory=None, read=False, writable=False,
             create=False, exclusive=False):
        path = Path(path)
        self.events.append(("open", path, directory, create, exclusive))
        if path == self.fail_open:
            raise PermissionError("mock open failure")
        if create:
            flags = os.O_RDWR | os.O_CREAT | (os.O_EXCL if exclusive else 0)
            fd = os.open(path, flags, 0o666)  # test model only, no O_TRUNC
            os.close(fd)
        metadata = os.lstat(path)
        handle = self.next_handle
        self.next_handle += 1
        self.handles[handle] = path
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
        path = self.handles[handle]
        metadata = os.lstat(path)
        if path in self.reparse or stat.S_ISLNK(metadata.st_mode):
            raise BadRequest("Reparse point paths are not allowed.")
        return metadata

    def final_path(self, handle):
        path = self.handles[handle]
        return self.aliases.get(path, path)

    def close(self, handle):
        self.events.append(("close", self.handles.pop(handle)))

    def replace(self, source, destination):
        assert source not in self.handles.values()
        assert destination not in self.handles.values()
        assert source.parent in self.handles.values()
        assert destination.parent in self.handles.values()
        self.events.append(("replace", source, destination))
        os.replace(source, destination)

    def to_fd(self, handle, *, writable):
        if self.fail_transfer:
            raise OSError("mock CRT conversion failure")
        path = self.handles[handle]
        fd = os.open(path, os.O_RDWR if writable else os.O_RDONLY)
        self.handles.pop(handle)
        self.events.append(("transfer", path, fd))
        return fd


@pytest.fixture(params=["mock", "native"])
def environment(request, tmp_path, monkeypatch):
    if request.param == "native" and os.name != "nt":
        pytest.skip("requires native Windows (not a POSIX/mock security test)")
    root = tmp_path.resolve() / "workspace"
    root.mkdir()
    api = None
    if request.param == "mock":
        api = MockWindowsIO()
        monkeypatch.setattr(workspace, "_WINDOWS", True)
        monkeypatch.setattr(workspace, "_SECURE_DIR_FD", False)
        monkeypatch.setattr(workspace, "_windows_io", lambda: api)
        original_rename = os.rename

        def non_overwriting_rename(source, destination):
            assert source not in api.handles.values()
            assert destination not in api.handles.values()
            assert source.parent in api.handles.values()
            assert destination.parent in api.handles.values()
            if os.path.lexists(destination):
                raise FileExistsError(str(destination))
            return original_rename(source, destination)

        monkeypatch.setattr(workspace.os, "rename", non_overwriting_rename)
    monkeypatch.setattr(workspace, "_project_path", lambda _pid: str(root))
    # Use the real SDK Workspace, including the Windows-safe _ws construction.
    yield root, api
    if api is not None:
        assert api.handles == {}, "all mock Win32 handles must be released"


@pytest.fixture
def mock_environment(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "workspace"
    root.mkdir()
    api = MockWindowsIO()
    monkeypatch.setattr(workspace, "_WINDOWS", True)
    monkeypatch.setattr(workspace, "_SECURE_DIR_FD", False)
    monkeypatch.setattr(workspace, "_windows_io", lambda: api)
    ws = Workspace(root)
    monkeypatch.setattr(workspace, "_ws", lambda _pid: ws)
    yield root, api
    assert not api.handles, "failure paths must release all mock handles"


def _zip(pid="p", path=""):
    name, chunks = workspace.archive(pid, path)
    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as archive:
        return name, {name: archive.read(name) for name in archive.namelist()}


def test_windows_crud_nested_binary_version_and_conflicts(environment):
    root, _ = environment
    workspace.create_file("p", WorkspaceFileCreate(path="nested/empty", kind="folder"))
    created = workspace.create_file("p", WorkspaceFileCreate(
        path="nested/deep/a.txt", content="hello\r\n"))
    assert created.path == "nested/deep/a.txt"
    with pytest.raises(Conflict):
        workspace.create_file("p", WorkspaceFileCreate(path="nested/deep/a.txt"))
    got = workspace.get_file("p", "nested/deep/a.txt")
    assert got.content == "hello\r\n"
    assert got.version == hashlib.sha256(b"hello\r\n").hexdigest()
    with pytest.raises(Conflict):
        workspace.update_file("p", got.path, WorkspaceFileUpdate(
            content="wrong", expected_version="0" * 64))
    workspace.update_file("p", got.path, WorkspaceFileUpdate(
        content="short", expected_version=got.version))
    assert (root / got.path).read_bytes() == b"short"
    workspace.save_upload("p", "nested/image.png", b"\x89PNG\x00\xff")
    with workspace.raw_file("p", "nested/image.png")[0] as source:
        assert source.read() == b"\x89PNG\x00\xff"
    binary = workspace.get_file("p", "nested/image.png")
    assert binary.content is None
    assert binary.version == hashlib.sha256(b"\x89PNG\x00\xff").hexdigest()
    paths = {entry.path: entry for entry in workspace.list_files("p")}
    assert paths["nested/deep"].size == 5
    assert paths["nested"].size == 11
    workspace.delete_file("p", "nested/deep/a.txt")
    with pytest.raises(NotFound):
        workspace.get_file("p", "nested/deep/a.txt")
    workspace.delete_file("p", "nested")
    assert not (root / "nested").exists()


@pytest.mark.parametrize("failure", ["fsync", "replace", "transfer"])
def test_windows_atomic_save_failure_keeps_original_and_releases_handles(environment, monkeypatch, failure):
    root, api = environment
    workspace.save_upload("p", "nested/a.txt", b"original")
    version = workspace.get_file("p", "nested/a.txt").version
    winio = workspace._windows_io()
    real_transfer = winio.to_fd

    def fail_transfer(handle, *, writable):
        if writable:
            raise OSError("CRT transfer failed")
        return real_transfer(handle, writable=writable)

    with monkeypatch.context() as patch:
        if failure == "transfer":
            patch.setattr(winio, "to_fd", fail_transfer)
        elif failure == "replace":
            patch.setattr(winio, "replace", lambda *_args:
                          (_ for _ in ()).throw(OSError("replace failed")))
        else:
            patch.setattr(workspace.os, "fsync", lambda _fd:
                          (_ for _ in ()).throw(OSError("fsync failed")))
        with pytest.raises(NotFound):
            workspace.update_file("p", "nested/a.txt", WorkspaceFileUpdate(
                content="replacement", expected_version=version))
    assert (root / "nested/a.txt").read_bytes() == b"original"
    assert workspace.get_file("p", "nested/a.txt").version == version
    assert not list(root.rglob(f"{workspace._WRITE_PREFIX}*"))
    if api is not None:
        assert api.handles == {}
    saved = workspace.update_file("p", "nested/a.txt", WorkspaceFileUpdate(
        content="replacement", expected_version=version))
    assert saved.version == hashlib.sha256(b"replacement").hexdigest()
    assert (root / "nested/a.txt").read_bytes() == b"replacement"


@pytest.mark.parametrize("relative", ["", ".", "././"])
def test_windows_root_delete_preserves_entire_workspace(environment, relative):
    root, _ = environment
    workspace.save_upload("p", "nested/keep.txt", b"keep")
    hidden = root / ".ms_agent/memory/worker.json"
    hidden.parent.mkdir(parents=True, exist_ok=True)
    hidden.write_bytes(b"internal")
    before = {path.relative_to(root): path.read_bytes() if path.is_file() else None
              for path in root.rglob("*")}
    with pytest.raises(BadRequest, match="workspace root"):
        workspace.delete_file("p", relative)
    assert root.is_dir()
    assert {path.relative_to(root): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")} == before


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["fsync", "commit", "transfer"])
def test_windows_failed_upload_is_atomic_and_releases_handles(environment, monkeypatch, existing, failure):
    root, api = environment
    if existing:
        workspace.save_upload("p", "nested/a.bin", b"original")
    winio = workspace._windows_io()
    real_transfer = winio.to_fd

    def fail(*_args, **_kwargs):
        raise OSError("upload failure")

    def fail_transfer(handle, *, writable):
        if writable:
            raise OSError("CRT conversion failure")
        return real_transfer(handle, writable=writable)

    with monkeypatch.context() as patch:
        if failure == "transfer":
            patch.setattr(winio, "to_fd", fail_transfer)
        elif failure == "fsync":
            patch.setattr(workspace.os, "fsync", fail)
        elif existing:
            patch.setattr(winio, "replace", fail)
        else:
            patch.setattr(workspace.os, "rename", fail)
        with pytest.raises(BadRequest):
            workspace.save_upload("p", "nested/a.bin", b"replacement")
    target = root / "nested/a.bin"
    if existing:
        assert target.read_bytes() == b"original"
    else:
        assert not target.exists()
    assert not list(root.rglob(f"{workspace._WRITE_PREFIX}*"))
    if api is not None:
        assert not api.handles
    workspace.save_upload("p", "nested/a.bin", b"replacement")
    assert target.read_bytes() == b"replacement"
    if api is not None and existing:
        assert any(event[0] == "replace" and event[2] == target for event in api.events)


def test_windows_internal_container_moves_keep_hidden_boundaries(environment):
    root, _ = environment
    hidden = root / ".MS_AGENT/MeMoRy/nested/worker.JSON"
    hidden.parent.mkdir(parents=True, exist_ok=True)
    hidden.write_bytes(b"synthetic-hidden-state")
    for source in (".MS_AGENT", ".MS_AGENT/MeMoRy", ".MS_AGENT/MeMoRy/nested"):
        with pytest.raises(BadRequest):
            workspace.move_file("p", source, "exposed")
        assert hidden.read_bytes() == b"synthetic-hidden-state"
        assert not (root / "exposed").exists()
    _, members = _zip()
    assert b"synthetic-hidden-state" not in members.values()


def test_windows_move_non_overwrite_and_subtree(environment):
    root, _ = environment
    workspace.save_upload("p", "src/sub/file.txt", b"contents")
    workspace.save_upload("p", "existing.txt", b"keep")
    with pytest.raises(Conflict):
        workspace.move_file("p", "src/sub/file.txt", "existing.txt")
    assert (root / "existing.txt").read_bytes() == b"keep"
    with pytest.raises(BadRequest):
        workspace.move_file("p", "src", "src/child")
    assert workspace.move_file("p", "src", "new/deep/dst").path == "new/deep/dst"
    assert workspace.move_file("p", "new/deep/dst/sub/file.txt", "renamed.txt").path == "renamed.txt"
    assert (root / "renamed.txt").read_bytes() == b"contents"
    workspace.delete_file("p", "new")
    workspace.delete_file("p", "renamed.txt")


def test_windows_upload_overwrite_and_dedup(environment):
    root, _ = environment
    workspace.save_upload("p", "a.txt", b"old-long-value")
    workspace.save_upload("p", "a.txt", b"new")
    assert (root / "a.txt").read_bytes() == b"new"
    first = workspace.save_upload("p", "uploads/a.txt", b"one", dedup=True)
    before = (root / first.path).stat()
    same = workspace.save_upload("p", "uploads/a.txt", b"one", dedup=True)
    after = (root / first.path).stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (
        before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
    different = workspace.save_upload("p", "uploads/a.txt", b"two", dedup=True)
    assert first.path == same.path == "uploads/a.txt"
    assert different.path != first.path
    assert workspace.get_file("p", first.path).content == "one"
    assert workspace.get_file("p", different.path).content == "two"
    with pytest.raises(Conflict):
        workspace.save_upload("p", "uploads", b"not a directory")


def test_windows_listing_archive_hidden_case_and_directory_delete(environment):
    root, _ = environment
    for path, data in {
        "visible/keep.txt": b"yes", ".github/ci.yml": b"ci",
        "SeSsIoNs/secret.txt": b"no", ".GIT/config": b"no",
        ".MS_AGENT/SnApShOtS/secret.txt": b"no",
        ".MS_AGENT/MeMoRy/worker.JSON": b"no",
        ".MS_AGENT/MeMoRy/MEMORY.md": b"memory",
        "visible/.git/internal": b"delete as part of a whole folder",
    }.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    files = {entry.path for entry in workspace.list_files("p") if entry.kind == "file"}
    expected = {"visible/keep.txt", ".github/ci.yml", ".MS_AGENT/MeMoRy/MEMORY.md"}
    assert files == expected
    _, members = _zip()
    assert set(members) == expected
    name, members = _zip(path="visible")
    assert name == "visible.zip"
    assert members == {"visible/keep.txt": b"yes"}
    for path in ("SeSsIoNs/secret.txt", ".GIT/config", ".MS_AGENT/MeMoRy/worker.JSON"):
        with pytest.raises(NotFound):
            workspace.raw_file("p", path)
        with pytest.raises(NotFound):
            workspace.save_upload("p", path, b"overwrite")
    workspace.delete_file("p", "visible")
    assert not (root / "visible").exists()


@pytest.mark.parametrize("operation", ["update", "upload"])
def test_windows_commit_rechecks_same_inode_content(environment, monkeypatch, operation):
    root, _ = environment
    workspace.save_upload("p", "a.txt", b"original")
    version = workspace.get_file("p", "a.txt").version
    target = root / "a.txt"
    inode = target.stat().st_ino
    real_fsync = os.fsync

    def change(fd):
        real_fsync(fd)
        target.write_text("external")
        assert target.stat().st_ino == inode

    monkeypatch.setattr(workspace.os, "fsync", change)
    with pytest.raises(Conflict):
        if operation == "update":
            workspace.update_file("p", "a.txt", WorkspaceFileUpdate(
                content="replacement", expected_version=version))
        else:
            workspace.save_upload("p", "a.txt", b"replacement")
    assert target.read_bytes() == b"external"
    assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))


def test_windows_get_waits_for_sdk_upload(environment, monkeypatch):
    root, _ = environment
    paused, proceed, attempted = (Event() for _ in range(3))
    data = b"A" * (128 * 1024) + b"\r\ncomplete tail"

    class Stream:
        calls = 0

        def read(self, _size):
            self.calls += 1
            if self.calls == 1:
                return data[:-15]
            if self.calls == 2:
                paused.set()
                assert proceed.wait(5)
                return data[-15:]
            return b""

    original_lock = Workspace.write_lock

    def observed_lock(self):
        attempted.set()
        return original_lock(self)

    with ThreadPoolExecutor(max_workers=2) as pool:
        upload = pool.submit(Workspace(root).save_upload, "a.txt", Stream())
        assert paused.wait(5)
        monkeypatch.setattr(Workspace, "write_lock", observed_lock)
        read = pool.submit(workspace.get_file, "p", "a.txt")
        try:
            assert attempted.wait(5)
            assert not read.done()
        finally:
            proceed.set()
        upload.result(timeout=5)
        got = read.result(timeout=5)
    assert got.content == data.decode()
    assert got.version == hashlib.sha256(data).hexdigest()


def test_windows_managed_tree_mutations_reject_lease(environment):
    from ms_agent.skill.management.usage import SkillUseLease

    root, _ = environment
    relative = ".ms_agent/skills/demo/SKILL.md"
    workspace.save_upload("p", relative, b"original")
    with SkillUseLease([root / ".ms_agent/skills"]):
        for operation in (
            lambda: workspace.save_upload("p", relative, b"replacement"),
            lambda: workspace.delete_file("p", ".ms_agent"),
            lambda: workspace.move_file("p", ".ms_agent/skills", "relocated"),
        ):
            with pytest.raises(Conflict) as error:
                operation()
            assert error.value.status_code == 409
    assert (root / relative).read_bytes() == b"original"


@pytest.mark.parametrize("internal,separator", [(".ms_agent", "/"), (".ms-agent", "\\")])
def test_windows_skill_state_paths_cannot_remove_live_lease(environment, internal, separator):
    from ms_agent.skill.management.usage import SkillUseLease

    root, _ = environment
    container = f"outer/{internal}"
    relative = f"{container}/skills/demo/SKILL.md"
    workspace.save_upload("p", relative, b"original")
    workspace.save_upload("p", "incoming.txt", b"incoming")
    with SkillUseLease([root / container / "skills"]) as lease:
        path, _ = lease.files[0]
        for target in (path, path.parent, path.parent.parent, path.parent / "new.lease"):
            rel = target.relative_to(root).as_posix().replace("/", separator)
            for action in (
                lambda: workspace.get_file("p", rel),
                lambda: workspace.raw_file("p", rel),
                lambda: workspace.archive("p", rel),
                lambda: workspace.delete_file("p", rel),
                lambda: workspace.save_upload("p", rel, b"replacement", dedup=True),
                lambda: workspace.update_file("p", rel, WorkspaceFileUpdate(
                    content="replacement", expected_version=hashlib.sha256(b"1").hexdigest())),
                lambda: workspace.create_file("p", WorkspaceFileCreate(path=rel)),
                lambda: workspace.create_file("p", WorkspaceFileCreate(path=rel, kind="folder")),
                lambda: workspace.move_file("p", rel, "relocated"),
                lambda: workspace.move_file("p", "incoming.txt", rel),
            ):
                with pytest.raises(NotFound):
                    action()
            assert path.read_bytes() == b"1"
        # Win32 case aliases must be checked before opening any target.
        upper = path.relative_to(root).as_posix().replace("/", separator).upper()
        for action in (
            lambda: workspace.delete_file("p", upper),
            lambda: workspace.save_upload("p", upper, b"replacement", dedup=True),
            lambda: workspace.move_file("p", upper, "relocated"),
        ):
            with pytest.raises(NotFound):
                action()
        # Negative control: busy ancestors surface Conflict, not NotFound.
        for action in (
            lambda: workspace.delete_file("p", relative),
            lambda: workspace.delete_file("p", container),
            lambda: workspace.delete_file("p", "outer"),
            lambda: workspace.move_file("p", container, "relocated"),
            lambda: workspace.move_file("p", "outer", "relocated"),
        ):
            with pytest.raises(Conflict):
                action()
    workspace.save_upload("p", relative, b"released")
    assert (root / relative).read_bytes() == b"released"
    assert (root / "incoming.txt").read_bytes() == b"incoming"


@pytest.mark.parametrize("relative", [
    "C:relative.txt", "C:\\absolute.txt", "\\rooted", "//server/share/file",
    "\\\\?\\C:\\file", "\\\\.\\NUL", "a.txt:secret", "folder:stream/file",
    "../outside", "folder\\..\\outside", "sessions./secret", ".git /config",
    "a<file", "a\x00file", "CON", "nul.txt", "COM1.log", "LPT9", "COM¹.txt",
    "conin$", "folder/aux.md", "a?file", "a*file", "a|file", 'a"file',
])
def test_windows_user_input_boundary_on_any_host(relative):
    with pytest.raises(BadRequest):
        workspace._windows_rel(relative)


@pytest.mark.parametrize("method,headers,expected", [
    ("GET", {}, b"0123456789"),
    ("GET", {"Range": "bytes=2-5"}, b"2345"),
    ("GET", {"Range": "bytes=10-"}, b""),
    ("HEAD", {"Range": "bytes=2-5"}, b""),
])
def test_mock_windows_stream_http_ranges_release_ancestors(
        mock_environment, method, headers, expected):
    root, api = mock_environment
    (root / "file.txt").write_bytes(b"0123456789")
    source, ctype = workspace.raw_file("p", "file.txt")
    app = FastAPI()

    @app.api_route("/file", methods=["GET", "HEAD"])
    def serve():
        return _RawFileResponse(source, ctype)

    with TestClient(app) as client:
        result = client.request(method, "/file", headers=headers)
    if headers.get("Range") == "bytes=10-":
        assert result.status_code == 416
    else:
        assert result.content == expected
        assert result.status_code == (206 if headers else 200)
    assert source.closed and not api.handles


@pytest.mark.parametrize("stage", ["http.response.start", "http.response.body"])
@pytest.mark.asyncio
async def test_mock_windows_http_interruption_closes_file_and_ancestors(mock_environment, stage):
    root, api = mock_environment
    (root / "file.txt").write_bytes(b"content")
    source, ctype = workspace.raw_file("p", "file.txt")
    fd = source.fileno()

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == stage:
            raise OSError("interrupted HTTP send")

    with pytest.raises(OSError, match="interrupted HTTP send"):
        await _RawFileResponse(source, ctype)({"type": "http", "method": "GET", "headers": []},
                                            receive, send)
    assert source.closed and not api.handles
    with pytest.raises(OSError):
        os.fstat(fd)


def test_mock_ancestors_remain_pinned_until_binary_stream_closes(mock_environment):
    root, api = mock_environment
    target = root / "nested" / "file.txt"
    target.parent.mkdir()
    target.write_bytes(b"hello")
    source = workspace._open_file(root, target)
    fd = source.fileno()
    assert set(api.handles.values()) == {target.parent, *target.parent.parents}
    assert target not in api.handles.values()  # owned by CRT now, not CloseHandle
    assert source.read() == b"hello"
    source.close()
    source.close()
    assert source.closed and not api.handles
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.parametrize("failure", ["ancestor", "reparse", "alias", "transfer", "fdopen", "truncate"])
def test_mock_open_errors_close_every_handle_without_early_truncate(
        mock_environment, monkeypatch, failure):
    root, api = mock_environment
    target = root / "nested" / "file.txt"
    target.parent.mkdir()
    target.write_bytes(b"must survive")
    if failure == "ancestor":
        api.fail_open = target.parent
    elif failure == "reparse":
        api.reparse.add(target)
    elif failure == "alias":
        api.aliases[target] = root / ".git" / "secret"
    elif failure == "transfer":
        api.fail_transfer = True
    elif failure == "fdopen":
        monkeypatch.setattr(workspace.os, "fdopen", lambda *_: (_ for _ in ()).throw(OSError("fdopen")))
    else:
        monkeypatch.setattr(workspace.os, "ftruncate", lambda *_: (_ for _ in ()).throw(OSError("truncate")))
    # fdopen failure happens after a valid wb truncation; use r+b for that case.
    mode = "r+b" if failure == "fdopen" else "wb"
    with pytest.raises((OSError, BadRequest, NotFound)):
        workspace._open_file(root, target, mode)
    assert target.read_bytes() == b"must survive"
    assert not api.handles
    for event in api.events:
        if event[0] == "transfer":
            with pytest.raises(OSError):
                os.fstat(event[2])


def test_mock_junction_filter_read_revalidation_and_archive_cleanup(mock_environment):
    root, api = mock_environment
    (root / "visible").mkdir()
    (root / "visible" / "file.txt").write_bytes(b"safe")
    (root / "junction").mkdir()
    (root / "junction" / "secret.txt").write_bytes(b"secret")
    api.reparse.add(root / "junction")
    assert {entry.path for entry in workspace.list_files("p")} == {"visible", "visible/file.txt"}
    assert _zip()[1] == {"visible/file.txt": b"safe"}
    with pytest.raises(BadRequest):
        workspace.raw_file("p", "junction/secret.txt")
    with pytest.raises(BadRequest):
        workspace.save_upload("p", "junction/new.txt", b"bad")
    with pytest.raises(BadRequest):
        workspace.delete_file("p", "junction")
    with pytest.raises(BadRequest):
        workspace.move_file("p", "junction", "new")
    _, chunks = workspace.archive("p")
    api.reparse.add(root / "visible")  # changed AFTER archive membership snapshot
    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as archive:
        assert archive.namelist() == []
    api.reparse.remove(root / "visible")
    # Force a mid-file yield, not the post-close flush for a tiny member.
    (root / "visible" / "file.txt").write_bytes(os.urandom(256 * 1024))
    _, chunks = workspace.archive("p")
    next(chunks)
    assert api.handles  # stream's open source pins ancestors across yield
    chunks.close()
    assert not api.handles


def test_mock_recursive_delete_releases_target_but_pins_parent(mock_environment, monkeypatch):
    root, api = mock_environment
    folder = root / "tree"
    (folder / "deep").mkdir(parents=True)
    (folder / "deep" / "file.txt").write_text("delete")
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    try:
        (folder / "link").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt":
            raise
        pytest.skip(f"symlink fixture needs Windows privilege/Developer Mode: {exc}")
    original_unlink, original_rmdir = os.unlink, os.rmdir

    def unlink(target, *args, **kwargs):
        if not args and not kwargs:
            assert target not in api.handles.values()
            assert Path(target).parent in api.handles.values()
        return original_unlink(target, *args, **kwargs)

    def rmdir(target, *args, **kwargs):
        if not args and not kwargs:
            assert target not in api.handles.values()
            assert Path(target).parent in api.handles.values()
        return original_rmdir(target, *args, **kwargs)

    monkeypatch.setattr(workspace.os, "unlink", unlink)
    monkeypatch.setattr(workspace.os, "rmdir", rmdir)
    workspace.delete_file("p", "tree")
    assert not folder.exists()
    assert (outside / "keep.txt").read_text() == "keep"


def test_mock_recursive_delete_failure_unpins_all(mock_environment, monkeypatch):
    root, api = mock_environment
    (root / "tree" / "deep").mkdir(parents=True)
    (root / "tree" / "deep" / "file.txt").write_text("keep")
    monkeypatch.setattr(workspace.os, "unlink", lambda *_: (_ for _ in ()).throw(PermissionError("unlink")))
    with pytest.raises(PermissionError):
        workspace.delete_file("p", "tree")
    assert not api.handles
    assert (root / "tree" / "deep" / "file.txt").read_text() == "keep"


def test_mock_stream_close_failure_still_releases_pins(mock_environment):
    root, api = mock_environment
    (root / "a.txt").write_text("a")
    stream = workspace._open_file(root, root / "a.txt")
    original_source = stream._source

    class FailingSource:
        closed = False

        def flush(self):
            raise OSError("flush")

        def close(self):
            original_source.close()
            raise OSError("close")

    stream._source = FailingSource()
    with pytest.raises(OSError):
        stream.close()
    assert original_source.closed
    assert not api.handles


class MockFunction:
    def __init__(self, function):
        self.function = function

    def __call__(self, *args):
        return self.function(*args)


@pytest.mark.parametrize("attributes, file_type, directory, error", [
    (0, 1, False, None), (workspace._WIN_DIRECTORY, 1, True, None),
    (workspace._REPARSE_POINT, 1, False, BadRequest),
    (workspace._WIN_DIRECTORY, 1, False, NotFound),
])
def test_mock_win32_binding_metadata_and_reparse_cleanup(
        monkeypatch, attributes, file_type, directory, error):
    """Execute the actual lazy binding against a fake kernel32 on any host."""
    calls, closed = [], []
    binding = None
    handle_value = 2**32 + 456  # a 64-bit HANDLE must survive untruncated

    def create(*args):
        calls.append(args)
        return handle_value

    def information(handle, pointer):
        info = ctypes.cast(pointer, ctypes.POINTER(binding.FileInfo)).contents
        info.attributes = attributes
        info.links = 1
        info.size_low = 123
        ticks = 116444736000000000 + 1700000000 * 10000000
        for value in (info.creation, info.access, info.write):
            value.dwHighDateTime, value.dwLowDateTime = ticks >> 32, ticks & 0xffffffff
        return 1

    kernel = types.SimpleNamespace(
        CreateFileW=MockFunction(create),
        CloseHandle=MockFunction(lambda handle: closed.append(handle) or 1),
        GetFileInformationByHandle=MockFunction(information),
        GetFileType=MockFunction(lambda _: file_type),
        GetFinalPathNameByHandleW=MockFunction(lambda *_: 0),
        ReplaceFileW=MockFunction(lambda *_: 1),
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(open_osfhandle=lambda *_: 7))
    binding = workspace._WindowsIO()
    if error:
        with pytest.raises(error):
            binding.open(PureWindowsPath("C:/workspace/file"), directory=directory,
                         writable=True, create=True)
        assert closed == [handle_value]
    else:
        handle = binding.open(PureWindowsPath("C:/workspace/file"), directory=directory,
                              writable=True, create=True)
        assert handle == handle_value
        metadata = binding.stat(handle)
        assert metadata.st_size == 123
        assert metadata.st_mtime == 1700000000
        binding.close(handle)
        assert closed == [handle_value]
    _, access, share, _, disposition, flags, _ = calls[0]
    assert access == 0x80000000 | 0x40000000
    assert share == (0x1 | 0x2 if directory is False else 0x1)
    assert not share & 0x4  # never SHARE_DELETE
    assert disposition == 4  # OPEN_ALWAYS, not CREATE_ALWAYS/TRUNCATE_EXISTING
    assert flags == 0x00200000 | 0x02000000


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows readonly attribute")
@pytest.mark.parametrize("operation", ["update", "upload"])
def test_native_windows_atomic_write_rejects_readonly_file(tmp_path, monkeypatch, operation):
    root = tmp_path.resolve() / "workspace"
    root.mkdir()
    monkeypatch.setattr(workspace, "_project_path", lambda _pid: str(root))
    workspace.save_upload("p", "a.txt", b"original")
    target = root / "a.txt"
    target.chmod(stat.S_IREAD)
    try:
        with pytest.raises(NotFound if operation == "update" else BadRequest):
            if operation == "update":
                workspace.update_file("p", "a.txt", WorkspaceFileUpdate(
                    content="replacement", expected_version=hashlib.sha256(b"original").hexdigest()))
            else:
                workspace.save_upload("p", "a.txt", b"replacement")
        assert target.read_bytes() == b"original"
        assert not list(root.glob(f"{workspace._WRITE_PREFIX}*"))
    finally:
        target.chmod(stat.S_IWRITE | stat.S_IREAD)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows security descriptor preservation")
@pytest.mark.parametrize("operation", ["update", "upload"])
def test_native_windows_replace_preserves_destination_acl(tmp_path, monkeypatch, operation):
    root = tmp_path.resolve() / "workspace"
    root.mkdir()
    monkeypatch.setattr(workspace, "_project_path", lambda _pid: str(root))
    workspace.save_upload("p", "a.txt", b"original")
    target = root / "a.txt"
    subprocess.run(["icacls", str(target), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)

    def acl(name):
        output = tmp_path / name
        subprocess.run(["icacls", str(target), "/save", str(output)], check=True, capture_output=True)
        return output.read_bytes()

    before = acl("before.acl")
    if operation == "update":
        workspace.update_file("p", "a.txt", WorkspaceFileUpdate(
            content="replacement", expected_version=hashlib.sha256(b"original").hexdigest()))
    else:
        workspace.save_upload("p", "a.txt", b"replacement")
    assert target.read_bytes() == b"replacement"
    assert acl("after.acl") == before


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows share-lock semantics")
def test_native_windows_raw_stream_denies_ancestor_and_file_replacement(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "workspace"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "file.txt").write_bytes(b"safe")
    monkeypatch.setattr(workspace, "_project_path", lambda _pid: str(root))
    source, _ = workspace.raw_file("p", "nested/file.txt")
    with source:
        with pytest.raises(OSError):
            os.rename(root, root.parent / "replacement")
        with pytest.raises(OSError):
            os.rename(root / "nested", root / "replaced")
        with pytest.raises(OSError):
            os.unlink(root / "nested" / "file.txt")
        api = workspace._windows_io()
        with pytest.raises(OSError):
            api.open(root / "nested", directory=True, writable=True)
        assert source.read() == b"safe"
    os.rename(root / "nested", root / "released")
    assert (root / "released" / "file.txt").read_bytes() == b"safe"


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows junctions")
def test_native_windows_junction_filter_and_safe_recursive_delete(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "workspace"
    (root / "tree").mkdir(parents=True)
    outside = tmp_path.resolve() / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"never read or delete")
    link = root / "tree" / "junction"
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    monkeypatch.setattr(workspace, "_project_path", lambda _pid: str(root))
    (root / "tree" / "keep.txt").write_bytes(b"yes")
    assert {entry.path for entry in workspace.list_files("p")} == {"tree", "tree/keep.txt"}
    assert _zip()[1] == {"tree/keep.txt": b"yes"}
    for operation in (
        lambda: workspace.raw_file("p", "tree/junction/secret.txt"),
        lambda: workspace.save_upload("p", "tree/junction/secret.txt", b"bad"),
        lambda: workspace.delete_file("p", "tree/junction"),
        lambda: workspace.move_file("p", "tree/junction", "moved"),
    ):
        with pytest.raises((BadRequest, NotFound)):
            operation()
    workspace.delete_file("p", "tree")
    assert not (root / "tree").exists()
    assert (outside / "secret.txt").read_bytes() == b"never read or delete"


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows symlinks")
def test_native_windows_symlink_and_hidden_alias_filter(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "workspace"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "secret.txt").write_bytes(b"hidden")
    (root / "keep.txt").write_bytes(b"yes")
    try:
        (root / "alias").symlink_to(root / ".git", target_is_directory=True)
        (root / "file-link.txt").symlink_to(root / "keep.txt")
    except OSError as exc:
        pytest.skip(f"Windows symlink privilege/Developer Mode unavailable: {exc}")
    monkeypatch.setattr(workspace, "_project_path", lambda _pid: str(root))
    assert {entry.path for entry in workspace.list_files("p")} == {"keep.txt"}
    assert _zip()[1] == {"keep.txt": b"yes"}
    with pytest.raises((BadRequest, NotFound)):
        workspace.raw_file("p", "alias/secret.txt")
    with pytest.raises((BadRequest, NotFound)):
        workspace.raw_file("p", "file-link.txt")


@pytest.mark.parametrize("relative", [
    "SeSsIoNs\\secret.txt", "folder\\.GIT\\config",
    ".MS_AGENT\\LOCKS\\lock", ".MS_AGENT\\memory\\worker.json",
])
def test_mock_hidden_windows_separators_are_checked_before_resolution(mock_environment, relative):
    root, api = mock_environment
    with pytest.raises(NotFound):
        workspace._safe_path(root, relative)
    assert not api.events


def test_mock_nested_junction_delete_uses_rmdir_without_open_or_traversal(mock_environment, monkeypatch):
    root, api = mock_environment
    junction = root / "tree" / "junction"
    junction.mkdir(parents=True)
    api.reparse.add(junction)
    original_lstat, original_rmdir = os.lstat, os.rmdir
    removed = []

    def lstat(target, *args, **kwargs):
        if Path(target) == junction:
            return types.SimpleNamespace(st_mode=stat.S_IFDIR,
                                         st_file_attributes=workspace._REPARSE_POINT | workspace._WIN_DIRECTORY)
        return original_lstat(target, *args, **kwargs)

    def rmdir(target, *args, **kwargs):
        assert Path(target) not in api.handles.values()
        assert Path(target).parent in api.handles.values()
        removed.append(Path(target))
        return original_rmdir(target, *args, **kwargs)

    monkeypatch.setattr(workspace.os, "lstat", lstat)
    monkeypatch.setattr(workspace.os, "rmdir", rmdir)
    workspace.delete_file("p", "tree")
    assert removed == [junction, root / "tree"]
    assert not any(event[0] == "open" and event[1] == junction for event in api.events)


@pytest.mark.parametrize("failure", ["create", "information", "final_path"])
def test_mock_win32_os_failures_and_cleanup(monkeypatch, failure):
    closed = []
    invalid = ctypes.c_void_p(-1).value
    kernel = types.SimpleNamespace(
        CreateFileW=MockFunction(lambda *_: invalid if failure == "create" else 456),
        CloseHandle=MockFunction(lambda handle: closed.append(handle) or 1),
        GetFileInformationByHandle=MockFunction(lambda *_: 0),
        GetFileType=MockFunction(lambda *_: 1),
        GetFinalPathNameByHandleW=MockFunction(lambda *_: 0),
        ReplaceFileW=MockFunction(lambda *_: 1),
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda *_: PermissionError("mock Win32 error"), raising=False)
    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace())
    binding = workspace._WindowsIO()
    with pytest.raises(PermissionError):
        if failure == "final_path":
            binding.final_path(456)
        else:
            binding.open(PureWindowsPath("C:/workspace/file"))
    assert closed == ([456] if failure == "information" else [])


@pytest.mark.parametrize("raw, normalized", [
    ("\\\\?\\C:\\workspace\\file", "C:\\workspace\\file"),
    ("\\\\?\\UNC\\server\\share\\file", "\\\\server\\share\\file"),
])
def test_mock_final_handle_path_normalizes_drive_and_unc_prefix(raw, normalized):
    def final_path(handle, buffer, length, flags):
        if buffer is None:
            return len(raw)
        buffer.value = raw
        return len(raw)

    binding = workspace._WindowsIO.__new__(workspace._WindowsIO)
    binding.ctypes = ctypes
    binding.kernel = types.SimpleNamespace(GetFinalPathNameByHandleW=MockFunction(final_path))
    assert str(binding.final_path(456)) == normalized


@pytest.mark.parametrize("writable", [False, True])
def test_mock_crt_fd_conversion_is_binary_and_never_truncates(monkeypatch, writable):
    calls = []
    monkeypatch.setattr(workspace.os, "O_BINARY", 0x8000, raising=False)
    binding = workspace._WindowsIO.__new__(workspace._WindowsIO)
    binding.msvcrt = types.SimpleNamespace(open_osfhandle=lambda *args: calls.append(args) or 7)
    assert binding.to_fd(456, writable=writable) == 7
    assert calls == [(456, 0x8000 | (os.O_RDWR if writable else os.O_RDONLY))]
    assert not calls[0][1] & os.O_TRUNC
