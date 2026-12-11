import io
import os
import shutil
import stat
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from ms_agent.project.workspace import FileEntry, Workspace
from ms_agent.utils.file_lock import file_lock


class TestWorkspace:
    @pytest.fixture
    def ws(self, tmp_path):
        root = tmp_path / 'workspace'
        root.mkdir()
        return Workspace(str(root))

    def test_list_empty_dir(self, ws):
        entries = ws.list_dir()
        assert entries == []

    def test_write_and_read_roundtrip(self, ws):
        ws.write_file('hello.txt', 'world')
        assert ws.read_file('hello.txt') == 'world'

    def test_write_creates_parent_dirs(self, ws):
        ws.write_file('sub/deep/file.txt', 'content')
        assert ws.read_file('sub/deep/file.txt') == 'content'

    def test_list_dir_shows_files_and_dirs(self, ws):
        ws.write_file('file.txt', 'data')
        (ws.root / 'subdir').mkdir()
        (ws.root / 'subdir' / 'child.txt').write_text('x')
        entries = ws.list_dir()
        names = {e.name for e in entries}
        assert names == {'file.txt', 'subdir'}
        file_entry = next(e for e in entries if e.name == 'file.txt')
        assert file_entry.type == 'file'
        assert file_entry.size > 0
        dir_entry = next(e for e in entries if e.name == 'subdir')
        assert dir_entry.type == 'dir'
        assert dir_entry.children_count == 1

    def test_list_hides_dotfiles(self, ws):
        ws.write_file('.hidden', 'secret')
        (ws.root / '.ms-agent').mkdir()
        ws.write_file('visible.txt', 'data')
        entries = ws.list_dir()
        names = {e.name for e in entries}
        assert '.hidden' not in names
        assert '.ms-agent' not in names
        assert 'visible.txt' in names

    def test_directory_lock_sidecars_stay_hidden(self, ws):
        ws.write_file('visible.txt', 'data')
        assert list((ws.root / '.locks').glob('*.lock'))
        assert {entry.name for entry in ws.list_dir()} == {'visible.txt'}
        with zipfile.ZipFile(io.BytesIO(ws.zip_download())) as archive:
            assert archive.namelist() == ['visible.txt']

    def test_delete_file(self, ws):
        ws.write_file('to_delete.txt', 'bye')
        ws.delete('to_delete.txt')
        with pytest.raises(FileNotFoundError):
            ws.read_file('to_delete.txt')

    def test_delete_directory(self, ws):
        ws.write_file('dir/file.txt', 'content')
        ws.delete('dir')
        assert not (ws.root / 'dir').exists()

    def test_delete_nonexistent_raises(self, ws):
        with pytest.raises(FileNotFoundError):
            ws.delete('ghost.txt')

    def test_path_traversal_blocked(self, ws):
        with pytest.raises(PermissionError, match='traversal'):
            ws.read_file('../../etc/passwd')

    def test_path_traversal_via_dotdot(self, ws):
        with pytest.raises(PermissionError, match='traversal'):
            ws.write_file('../outside.txt', 'escape')

    def test_import_file(self, ws, tmp_path):
        source = tmp_path / 'external.txt'
        source.write_text('imported')
        ws.import_path(str(source))
        assert ws.read_file('external.txt') == 'imported'

    def test_import_directory(self, ws, tmp_path):
        source_dir = tmp_path / 'source_pkg'
        source_dir.mkdir()
        (source_dir / 'a.txt').write_text('aaa')
        (source_dir / 'b.txt').write_text('bbb')
        ws.import_path(str(source_dir))
        assert ws.read_file('source_pkg/a.txt') == 'aaa'
        assert ws.read_file('source_pkg/b.txt') == 'bbb'

    @pytest.mark.parametrize('directory', [False, True])
    def test_import_waits_for_workspace_write_lock(
            self, ws, tmp_path, monkeypatch, directory):
        source = tmp_path / 'external'
        if directory:
            source.mkdir()
            (source / 'file.txt').write_text('imported')
            ws.write_file('external/file.txt', 'original')
            ws.write_file('external/retained.txt', 'keep')
            target = 'external/file.txt'
        else:
            source.write_text('imported')
            ws.write_file('external', 'original')
            target = 'external'
        attempted = Event()
        copied = Event()
        original_lock = ws.write_lock
        copy_name = 'copytree' if directory else 'copy2'
        original_copy = getattr(shutil, copy_name)

        def observed_lock():
            attempted.set()
            return original_lock()

        def observed_copy(*args, **kwargs):
            copied.set()
            return original_copy(*args, **kwargs)

        monkeypatch.setattr(ws, 'write_lock', observed_lock)
        monkeypatch.setattr(shutil, copy_name, observed_copy)
        with ThreadPoolExecutor(max_workers=1) as pool:
            # A distinct Workspace must hold the same root lock as import.
            with Workspace(ws.root).write_lock():
                future = pool.submit(ws.import_path, str(source))
                assert attempted.wait(5)
                assert not copied.is_set()
                assert not future.done()
                assert ws.read_file(target) == 'original'
            future.result(timeout=5)
        assert copied.is_set()
        assert ws.read_file(target) == 'imported'
        if directory:
            assert ws.read_file('external/retained.txt') == 'keep'

    @pytest.mark.parametrize('directory', [False, True])
    def test_import_holds_write_lock_for_entire_copy(
            self, ws, tmp_path, monkeypatch, directory):
        source = tmp_path / 'external'
        if directory:
            source.mkdir()
            (source / 'file.txt').write_text('imported')
        else:
            source.write_text('imported')
        copy_name = 'copytree' if directory else 'copy2'
        original_copy = getattr(shutil, copy_name)
        probes = []

        def probe():
            with pytest.raises(TimeoutError):
                with file_lock(ws.root, timeout=0, directory=True):
                    pass
            probes.append(True)

        with ThreadPoolExecutor(max_workers=1) as pool:
            def guarded_copy(*args, **kwargs):
                pool.submit(probe).result(timeout=5)
                result = original_copy(*args, **kwargs)
                pool.submit(probe).result(timeout=5)
                return result

            monkeypatch.setattr(shutil, copy_name, guarded_copy)
            ws.import_path(str(source))
            # Also exercise reentry under an API-style version-check lock.
            with ws.write_lock():
                ws.import_path(str(source))
        assert probes == [True] * 4
        assert ws.read_file(
            'external/file.txt' if directory else 'external') == 'imported'

    @pytest.mark.parametrize('directory', [False, True])
    def test_failed_import_releases_write_lock(
            self, ws, tmp_path, monkeypatch, directory):
        source = tmp_path / 'external'
        if directory:
            source.mkdir()
        else:
            source.write_text('imported')

        def failed_copy(*args, **kwargs):
            raise OSError('injected copy failure')

        with monkeypatch.context() as patch:
            patch.setattr(shutil, 'copytree' if directory else 'copy2',
                          failed_copy)
            with pytest.raises(OSError, match='injected copy failure'):
                ws.import_path(str(source))
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(ws.write_file, 'after.txt', 'released').result(timeout=5)
        assert ws.read_file('after.txt') == 'released'

    @pytest.mark.parametrize('operation', [
        'write_file', 'write_bytes', 'upload_bytes', 'upload_stream', 'import',
    ])
    def test_writable_workspace_with_readonly_parent(
            self, tmp_path, operation):
        if os.name != 'posix' or os.geteuid() == 0:
            pytest.skip('Requires POSIX permissions and a non-root user')
        parent = tmp_path / 'readonly-parent'
        root = parent / 'workspace'
        root.mkdir(parents=True)
        source = tmp_path / 'source.txt'
        source.write_bytes(b'data')
        original_mode = stat.S_IMODE(parent.stat().st_mode)
        assert not (parent / '.locks').exists()
        try:
            parent.chmod(0o555)
            if os.access(parent, os.W_OK):
                pytest.skip('Filesystem or ACL does not enforce chmod')
            # The root already exists: construction must not need parent writes.
            workspace = Workspace(root)
            if operation == 'write_file':
                workspace.write_file('sub/file.txt', 'data')
            elif operation == 'write_bytes':
                workspace.write_bytes('sub/file.txt', b'data')
            elif operation.startswith('upload_'):
                stream = (io.BytesIO(b'data')
                          if operation == 'upload_stream' else b'data')
                assert workspace.save_upload(
                    '../file.txt', stream, 'sub') == 'sub/file.txt'
            else:
                workspace.import_path(str(source))
                assert workspace.read_bytes('source.txt') == b'data'
            if operation != 'import':
                assert workspace.read_bytes('sub/file.txt') == b'data'
            assert (root / '.locks').is_dir()
            assert not (parent / '.locks').exists()
            assert '.locks' not in {entry.name for entry in workspace.list_dir()}
        finally:
            parent.chmod(original_mode)

    def test_import_nonexistent_raises(self, ws):
        with pytest.raises(FileNotFoundError):
            ws.import_path('/nonexistent/path')

    def test_read_nonexistent_file_raises(self, ws):
        with pytest.raises(FileNotFoundError):
            ws.read_file('no_such_file.txt')

    def test_list_nonexistent_dir_raises(self, ws):
        with pytest.raises(FileNotFoundError):
            ws.list_dir('no_such_dir')
