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
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(ws.write_file, 'after.txt', 'released').result(timeout=5)

    @pytest.mark.parametrize('relative', ['.', '..' + '/workspace'])
    def test_delete_workspace_root_is_rejected(self, ws, relative):
        ws.write_file('retained.txt', 'original')
        with pytest.raises(PermissionError, match='workspace root'):
            ws.delete(relative)
        assert ws.read_file('retained.txt') == 'original'

    @pytest.mark.parametrize('directory', [False, True])
    def test_delete_waits_for_workspace_write_lock(self, ws, monkeypatch, directory):
        target = 'folder' if directory else 'file.txt'
        ws.write_file('folder/file.txt' if directory else target, 'original')
        attempted = Event()
        original_lock = ws.write_lock

        def observed_lock():
            attempted.set()
            return original_lock()

        monkeypatch.setattr(ws, 'write_lock', observed_lock)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with Workspace(ws.root).write_lock():
                future = pool.submit(ws.delete, target)
                assert attempted.wait(5)
                assert not future.done()
                assert (ws.root / target).exists()
            future.result(timeout=5)
        assert not (ws.root / target).exists()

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
    def test_import_rejects_external_destination_symlink(
            self, ws, tmp_path, directory):
        source = tmp_path / 'source'
        outside = tmp_path / 'outside'
        if directory:
            source.mkdir()
            (source / 'file.txt').write_text('imported')
            outside.mkdir()
            (outside / 'file.txt').write_text('original')
        else:
            source.write_text('imported')
            outside.write_text('original')
        (ws.root / source.name).symlink_to(outside, target_is_directory=directory)
        with pytest.raises(PermissionError, match='traversal'):
            ws.import_path(str(source))
        assert (outside / 'file.txt' if directory else outside).read_text() == 'original'
        assert (ws.root / source.name).is_symlink()

    @pytest.mark.parametrize('directory', [False, True])
    @pytest.mark.parametrize('source_link', [False, True])
    def test_import_rejects_nested_external_destination_before_copy(
            self, ws, tmp_path, directory, source_link):
        source = tmp_path / 'source'
        source.mkdir()
        (source / 'safe.txt').write_text('imported')
        branch = tmp_path / 'branch' if source_link else source / 'branch'
        branch.mkdir()
        if source_link:
            (source / 'branch').symlink_to(branch, target_is_directory=True)
        if directory:
            (branch / 'escape').mkdir()
            (branch / 'escape' / 'file.txt').write_text('imported')
        else:
            (branch / 'escape').write_text('imported')
        outside = tmp_path / 'outside'
        if directory:
            outside.mkdir()
            (outside / 'file.txt').write_text('original')
        else:
            outside.write_text('original')
        ws.write_file('source/safe.txt', 'original')
        (ws.root / 'source/branch').mkdir()
        (ws.root / 'source/branch/escape').symlink_to(
            outside, target_is_directory=directory)
        with pytest.raises(PermissionError, match='traversal'):
            ws.import_path(str(source))
        assert ws.read_file('source/safe.txt') == 'original'
        assert (outside / 'file.txt' if directory else outside).read_text() == 'original'

    @pytest.mark.parametrize('directory_alias', [False, True])
    @pytest.mark.parametrize('outside_exists', [False, True])
    def test_import_file_rejects_external_symlink_inside_same_name_directory(
            self, ws, tmp_path, directory_alias, outside_exists):
        source = tmp_path / 'file.txt'
        source.write_text('imported')
        destination = ws.root / ('target' if directory_alias else source.name)
        destination.mkdir()
        if directory_alias:
            (ws.root / source.name).symlink_to(
                destination, target_is_directory=True)
        outside = tmp_path / 'outside.txt'
        if outside_exists:
            outside.write_text('original')
        nested = destination / source.name
        nested.symlink_to(outside)

        with pytest.raises(PermissionError, match='traversal'):
            ws.import_path(str(source))
        assert nested.is_symlink()
        if outside_exists:
            assert outside.read_text() == 'original'
        else:
            assert not outside.exists()

    @pytest.mark.parametrize('directory_alias', [False, True])
    @pytest.mark.parametrize('source_link', [False, True])
    def test_import_directory_checks_leaf_directory_collision_before_copy(
            self, ws, tmp_path, monkeypatch, directory_alias, source_link):
        source = tmp_path / 'source'
        source.mkdir()
        (source / 'safe.txt').write_text('imported')
        (source / 'new.txt').write_text('new')
        branch = tmp_path / 'branch' if source_link else source / 'branch'
        branch.mkdir()
        (branch / 'file.txt').write_text('imported')
        if source_link:
            (source / 'branch').symlink_to(branch, target_is_directory=True)
        ws.write_file('source/safe.txt', 'original')
        (ws.root / 'source/branch').mkdir()
        destination = ws.root / (
            'target' if directory_alias else 'source/branch/file.txt')
        destination.mkdir()
        if directory_alias:
            (ws.root / 'source/branch/file.txt').symlink_to(
                destination, target_is_directory=True)
        outside = tmp_path / 'outside.txt'
        outside.write_text('original')
        nested = destination / 'file.txt'
        nested.symlink_to(outside)
        copies = []
        original_copytree = shutil.copytree

        def observed_copytree(*args, **kwargs):
            copies.append(True)
            return original_copytree(*args, **kwargs)

        monkeypatch.setattr(shutil, 'copytree', observed_copytree)
        with pytest.raises(PermissionError, match='traversal'):
            ws.import_path(str(source))
        assert copies == []
        assert ws.read_file('source/safe.txt') == 'original'
        assert not (ws.root / 'source/new.txt').exists()
        assert outside.read_text() == 'original'
        assert nested.is_symlink()

    @pytest.mark.parametrize('directory', [False, True])
    @pytest.mark.parametrize('nested_alias', [False, True])
    def test_import_rejects_nested_target_that_is_still_directory(
            self, ws, tmp_path, monkeypatch, directory, nested_alias):
        source = tmp_path / ('source' if directory else 'file.txt')
        if directory:
            source.mkdir()
            (source / 'safe.txt').write_text('imported')
            leaf = source / 'file.txt'
            ws.write_file('source/safe.txt', 'original')
        else:
            leaf = source
        leaf.write_text('imported')
        destination = ws.root / (
            'source/file.txt' if directory else 'file.txt')
        destination.mkdir()
        nested = destination / leaf.name
        if nested_alias:
            target = ws.root / 'target'
            target.mkdir()
            nested.symlink_to(target, target_is_directory=True)
        else:
            nested.mkdir()
        copies = []
        copy_name = 'copytree' if directory else 'copy2'
        original_copy = getattr(shutil, copy_name)

        def observed_copy(*args, **kwargs):
            copies.append(True)
            return original_copy(*args, **kwargs)

        monkeypatch.setattr(shutil, copy_name, observed_copy)
        with pytest.raises(IsADirectoryError, match='Import target'):
            ws.import_path(str(source))
        assert copies == []
        assert list(nested.iterdir()) == []
        if directory:
            assert ws.read_file('source/safe.txt') == 'original'

    @pytest.mark.parametrize('directory', [False, True])
    @pytest.mark.parametrize('file_alias', [False, True])
    def test_import_into_same_name_directory_preserves_metadata(
            self, ws, tmp_path, directory, file_alias):
        source = tmp_path / ('source' if directory else 'file.txt')
        if directory:
            source.mkdir()
            leaf = source / 'file.txt'
        else:
            leaf = source
        leaf.write_text('imported')
        leaf.chmod(0o640)
        timestamp = 1_600_000_000_123_456_789
        os.utime(leaf, ns=(timestamp, timestamp))
        if directory:
            source.chmod(0o750)
            os.utime(source, ns=(timestamp, timestamp))
        destination = ws.root / (
            'source/file.txt' if directory else 'file.txt')
        destination.mkdir(parents=True)
        nested = destination / leaf.name
        if file_alias:
            target = ws.root / 'target.txt'
            target.write_text('original')
            nested.symlink_to(target)

        ws.import_path(str(source))
        assert nested.read_text() == 'imported'
        assert stat.S_IMODE(nested.stat().st_mode) == 0o640
        assert nested.stat().st_mtime_ns == leaf.stat().st_mtime_ns
        if file_alias:
            assert nested.is_symlink()
            assert target.read_text() == 'imported'
        if directory:
            imported = ws.root / source.name
            assert stat.S_IMODE(imported.stat().st_mode) == 0o750
            assert imported.stat().st_mtime_ns == source.stat().st_mtime_ns

    def test_import_allows_destination_alias_inside_workspace(self, ws, tmp_path):
        source = tmp_path / 'source'
        source.mkdir()
        (source / 'file.txt').write_text('imported')
        (ws.root / 'target').mkdir()
        (ws.root / 'source').symlink_to(ws.root / 'target', target_is_directory=True)
        ws.import_path(str(source))
        assert ws.read_file('target/file.txt') == 'imported'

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

    @pytest.mark.parametrize('reader', ['read_file', 'read_bytes'])
    def test_reads_wait_for_complete_stream_upload(self, ws, monkeypatch, reader):
        paused, proceed, attempted = (Event() for _ in range(3))
        payload = b'A' * (128 * 1024) + b'complete tail'

        class Stream:
            calls = 0

            def read(self, _size):
                self.calls += 1
                if self.calls == 1:
                    return payload[:-13]
                if self.calls == 2:
                    paused.set()
                    assert proceed.wait(5)
                    return payload[-13:]
                return b''

        other = Workspace(ws.root)
        original_lock = other.write_lock

        def observed_lock():
            attempted.set()
            return original_lock()

        monkeypatch.setattr(other, 'write_lock', observed_lock)
        with ThreadPoolExecutor(max_workers=2) as pool:
            upload = pool.submit(ws.save_upload, 'a.txt', Stream())
            assert paused.wait(5)
            read = pool.submit(getattr(other, reader), 'a.txt')
            try:
                assert attempted.wait(5)
                assert not read.done()
            finally:
                proceed.set()
            assert upload.result(timeout=5) == 'a.txt'
            result = read.result(timeout=5)
        assert result == (payload.decode() if reader == 'read_file' else payload)

    @pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
    @pytest.mark.parametrize('operation', ['write_file', 'write_bytes', 'upload',
                                           'delete_file', 'delete_tree', 'delete_parent'])
    def test_managed_skill_mutations_reject_active_lease(self, ws, internal, operation):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        tree = ws.root / internal / 'skills'
        relative = f'{internal}/skills/demo/SKILL.md'
        ws.write_file(relative, 'original')
        with SkillUseLease([tree]):
            with pytest.raises(SkillManagementError) as error:
                if operation == 'write_file':
                    ws.write_file(relative, 'replacement')
                elif operation == 'write_bytes':
                    ws.write_bytes(relative, b'replacement')
                elif operation == 'upload':
                    ws.save_upload('SKILL.md', b'replacement', f'{internal}/skills/demo')
                else:
                    ws.delete(relative if operation == 'delete_file' else (
                        f'{internal}/skills' if operation == 'delete_tree' else internal))
            assert error.value.code == 'SKILL_BUSY'
        assert ws.read_file(relative) == 'original'
        ws.write_file(relative, 'released')
        assert ws.read_file(relative) == 'released'

    @pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
    def test_ancestor_delete_preserves_lease_before_first_skill_install(self, ws, internal):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        tree = ws.root / 'outer/nested' / internal / 'skills'
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            assert not tree.exists()
            with pytest.raises(SkillManagementError) as error:
                ws.delete('outer')
            assert error.value.code == 'SKILL_BUSY'
            assert path.read_bytes() == b'1'
        ws.delete('outer')
        assert not (ws.root / 'outer').exists()

    def test_skill_gate_precedes_workspace_lock(self, ws, monkeypatch):
        from contextlib import contextmanager
        from ms_agent.skill.management import usage

        original_gate = usage.skill_mutation
        observed = []

        def probe():
            with file_lock(ws.root, timeout=0, directory=True):
                observed.append(True)

        with ThreadPoolExecutor(max_workers=1) as pool:
            @contextmanager
            def gate(tree):
                with original_gate(tree):
                    pool.submit(probe).result(timeout=5)
                    yield

            monkeypatch.setattr(usage, 'skill_mutation', gate)
            ws.write_file('.ms_agent/skills/demo/SKILL.md', 'original')
        assert observed == [True]

    @pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
    def test_delete_missing_internal_parent_does_not_create_skill_state(self, ws, internal):
        with pytest.raises(FileNotFoundError):
            ws.delete(internal)
        assert not (ws.root / internal).exists()

    def test_ordinary_mutations_do_not_create_skill_state(self, ws):
        ws.write_file('ordinary/file.txt', 'original')
        ws.save_upload('file.txt', b'replacement', 'ordinary')
        ws.delete('ordinary')
        assert not list(ws.root.rglob('skill-state'))
        assert not (ws.root / '.ms_agent').exists()
