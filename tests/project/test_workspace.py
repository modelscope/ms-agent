import io
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event, get_ident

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
    def test_delete_workspace_root_is_rejected(self, ws, relative, monkeypatch):
        ws.write_file('retained.txt', 'original')

        def rejected(*paths):
            pytest.fail('Root deletion must not enter mutation admission')

        monkeypatch.setattr(ws, 'mutation_lock', rejected)
        with pytest.raises(PermissionError, match='workspace root'):
            ws.delete(relative)
        assert ws.read_file('retained.txt') == 'original'

    @pytest.mark.parametrize('directory', [False, True])
    def test_delete_waits_for_workspace_write_lock(self, ws, monkeypatch, directory):
        target = 'folder' if directory else 'file.txt'
        ws.write_file('folder/file.txt' if directory else target, 'original')
        attempted = Event()
        original_lock = ws.mutation_lock

        def observed_lock(*paths):
            attempted.set()
            return original_lock(*paths)

        monkeypatch.setattr(ws, 'mutation_lock', observed_lock)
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
        original_lock = ws.mutation_lock
        copy_name = 'copytree' if directory else 'copy2'
        original_copy = getattr(shutil, copy_name)

        def observed_lock(*paths):
            attempted.set()
            return original_lock(*paths)

        def observed_copy(*args, **kwargs):
            copied.set()
            return original_copy(*args, **kwargs)

        monkeypatch.setattr(ws, 'mutation_lock', observed_lock)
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

    @pytest.fixture(params=[
        'canonical', 'legacy', 'nested-canonical', 'nested-legacy',
        'canonical-root', 'legacy-root', 'global', 'marked',
    ])
    def managed_workspace(self, tmp_path, monkeypatch, request):
        layout = request.param
        internal = '.ms-agent' if 'legacy' in layout else '.ms_agent'
        root = tmp_path / 'workspace'
        if layout.endswith('-root'):
            root /= internal
        workspace = Workspace(root)
        if layout == 'global':
            monkeypatch.setenv('MS_AGENT_HOME', str(root))
        elif layout == 'marked':
            (root / 'skill-installs.json').write_text('{}')
        container = (root if layout in ('global', 'marked') or layout.endswith('-root')
                     else root / ('outer/nested' if layout.startswith('nested-') else '.')
                     / internal)
        return workspace, container / 'skills'

    @staticmethod
    def state_snapshot(state):
        return {path: (path.stat().st_ino,
                       path.read_bytes() if path.is_file() else None)
                for path in (state, *state.rglob('*'))}

    @staticmethod
    def mutate(workspace, relative, operation, tmp_path):
        if operation == 'write_file':
            workspace.write_file(relative, 'replacement')
        elif operation == 'write_bytes':
            workspace.write_bytes(relative, b'replacement')
        elif operation.startswith('upload_'):
            stream = (io.BytesIO(b'replacement')
                      if operation == 'upload_stream' else b'replacement')
            try:
                workspace.save_upload(os.path.basename(relative), stream,
                                      os.path.dirname(relative))
            except PermissionError:
                if operation == 'upload_stream':
                    assert stream.tell() == 0
                raise
        elif operation == 'import':
            target = workspace.root / relative
            source = tmp_path / 'incoming'
            if target.is_dir():
                source.mkdir()
                (source / 'new.txt').write_text('replacement')
            else:
                source.write_text('replacement')
            (workspace.root / source.name).symlink_to(
                target, target_is_directory=target.is_dir())
            workspace.import_path(str(source))
        else:
            workspace.delete(relative)

    @pytest.mark.parametrize('target_name', [
        'state', 'readers', 'content-gate', 'lease', 'gate-lock',
    ])
    @pytest.mark.parametrize('operation', [
        'delete', 'write_file', 'write_bytes', 'upload_stream', 'upload_bytes', 'import',
    ])
    def test_skill_state_mutations_preserve_active_lease(
            self, managed_workspace, tmp_path, target_name, operation):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        workspace, tree = managed_workspace
        relative_skill = str((tree / 'demo/SKILL.md').relative_to(workspace.root))
        workspace.write_file(relative_skill, 'original')
        state = tree.parent / 'skill-state'
        with SkillUseLease([tree]) as lease:
            lease_path, fd = lease.files[0]
            # The gate resource is backed by a real lock sidecar in .locks.
            (state / 'content-gate').write_bytes(b'gate')
            target = {
                'state': state,
                'readers': state / 'readers',
                'content-gate': state / 'content-gate',
                'lease': lease_path,
                'gate-lock': next((state / '.locks').glob('*.lock')),
            }[target_name]
            snapshot = self.state_snapshot(state)
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                self.mutate(workspace, str(target.relative_to(workspace.root)),
                            operation, tmp_path)
            assert self.state_snapshot(state) == snapshot
            assert os.fstat(fd).st_ino == lease_path.stat().st_ino
            assert workspace.read_file(str(lease_path.relative_to(workspace.root))) == '1'
            with pytest.raises(SkillManagementError) as error:
                workspace.delete(str(tree.relative_to(workspace.root)))
            assert error.value.code == 'SKILL_BUSY'
        assert not lease_path.exists()
        workspace.write_file(relative_skill, 'released')
        assert workspace.read_file(relative_skill) == 'released'

    @pytest.mark.parametrize('target_name', ['state', 'readers', 'lease', 'gate-lock'])
    @pytest.mark.parametrize('operation', [
        'delete', 'write_file', 'write_bytes', 'upload_stream', 'upload_bytes', 'import',
    ])
    def test_symlinked_skill_state_physical_paths_are_reserved(
            self, managed_workspace, tmp_path, target_name, operation):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        workspace, tree = managed_workspace
        relative_skill = str((tree / 'demo/SKILL.md').relative_to(workspace.root))
        workspace.write_file(relative_skill, 'original')
        physical = workspace.root / 'ordinary/state-data'
        physical.parent.mkdir()
        state = tree.parent / 'skill-state'
        if state.exists():
            state.rename(physical)
        else:
            physical.mkdir()
        state.symlink_to(physical, target_is_directory=True)
        with SkillUseLease([tree]) as lease:
            path, fd = lease.files[0]
            target = {
                'state': physical,
                'readers': physical / 'readers',
                'lease': path.resolve(),
                'gate-lock': next((physical / '.locks').glob('*.lock')),
            }[target_name]
            before = self.state_snapshot(physical)
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                self.mutate(workspace, str(target.relative_to(workspace.root)),
                            operation, tmp_path)
            assert self.state_snapshot(physical) == before
            assert os.fstat(fd).st_ino == path.stat().st_ino
            with pytest.raises(SkillManagementError) as error:
                workspace.delete(str(tree.relative_to(workspace.root)))
            assert error.value.code == 'SKILL_BUSY'
            workspace.write_file('ordinary/notes.txt', 'unrelated')
        assert not path.exists()
        workspace.write_file(relative_skill, 'released')
        assert workspace.read_file(relative_skill) == 'released'

    @pytest.fixture
    def cross_project_state_commit(self, ws, tmp_path, monkeypatch):
        from ms_agent.skill.management import usage

        tree = tmp_path / 'other-project/.ms_agent/skills'
        (tree / 'demo').mkdir(parents=True)
        (tree / 'demo/SKILL.md').write_text('original')
        physical = ws.root / 'ordinary/state-data'
        physical.mkdir(parents=True)
        (physical / 'notes.txt').write_text('ordinary data')
        state = tree.parent / 'skill-state'
        state.symlink_to(physical, target_is_directory=True)
        assert not tree.is_relative_to(ws.root)
        assert usage.managed_skill_state_aliases(ws.root) == set()
        assert not usage._alias_directory().exists()
        started, proceed, committed = (Event() for _ in range(3))
        identity = (physical.parent.stat().st_dev, physical.parent.stat().st_ino)
        real_scandir, real_rmtree = os.scandir, shutil.rmtree

        def scandir(path):
            # An FD scan happens inside real rmtree, never during rglob preflight.
            if isinstance(path, int):
                metadata = os.fstat(path)
                if (metadata.st_dev, metadata.st_ino) == identity:
                    started.set()
                    assert proceed.wait(5), 'Deletion was not unblocked'
            return real_scandir(path)

        def rmtree(path, *args, **kwargs):
            result = real_rmtree(path, *args, **kwargs)
            if Path(path) == physical.parent:
                committed.set()  # Still inside Workspace.mutation_lock.
            return result

        monkeypatch.setattr(os, 'scandir', scandir)
        monkeypatch.setattr(shutil, 'rmtree', rmtree)
        return ws, tree, physical, started, proceed, committed

    @pytest.mark.skipif(os.name != 'posix', reason='Real rmtree descriptor commit')
    def test_cross_project_lease_admission_waits_for_delete_commit(
            self, cross_project_state_commit, monkeypatch):
        from ms_agent.skill.management import usage
        from ms_agent.skill.management.models import SkillManagementError

        workspace, tree, physical, started, proceed, committed = cross_project_state_commit
        attempted, contended, admitted, release = (Event() for _ in range(4))
        reader_thread, leases, admitted_after_commit = [], [], []
        real_lock = usage.file_lock

        @contextmanager
        def observed_lock(resource, *args, **kwargs):
            if (reader_thread and get_ident() == reader_thread[0]
                    and not attempted.is_set()):
                # Observe the first real admission lock without assuming its location.
                with ExitStack() as probe:
                    try:
                        probe.enter_context(real_lock(resource, timeout=0))
                    except TimeoutError:
                        contended.set()
                    attempted.set()
                    if not contended.is_set():
                        yield
                        return
            with real_lock(resource, *args, **kwargs):
                yield

        def use_skill():
            reader_thread.append(get_ident())
            with usage.SkillUseLease([tree]) as lease:
                leases.append(lease)
                admitted_after_commit.append(committed.is_set())
                admitted.set()
                assert release.wait(5), 'Lease was not released'

        monkeypatch.setattr(usage, 'file_lock', observed_lock)
        with ThreadPoolExecutor(max_workers=2) as pool:
            delete = pool.submit(workspace.delete, 'ordinary')
            try:
                assert started.wait(5), 'Real rmtree did not reach its commit window'
                reader = pool.submit(use_skill)
                try:
                    assert attempted.wait(5), 'Lease never attempted admission'
                    assert contended.is_set(), 'Lease admission bypassed the in-flight delete commit'
                    assert not admitted.is_set()
                finally:
                    # Admission must NOT finish before allowing the commit to finish.
                    proceed.set()
                delete.result(timeout=5)
                assert admitted.wait(5)
                assert admitted_after_commit == [True]
                lease = leases[0]
                path, fd = lease.files[0]
                assert path.parent == physical / 'readers'
                assert path.read_bytes() == b'1'
                assert os.fstat(fd).st_ino == path.stat().st_ino
                assert os.fstat(fd).st_nlink == 1
                before = self.state_snapshot(physical)
                with pytest.raises(PermissionError, match='Reserved Skill state'):
                    workspace.delete('ordinary/state-data')
                with pytest.raises(PermissionError, match='Reserved Skill state'):
                    workspace.write_bytes(str(path.relative_to(workspace.root)), b'corrupt')
                with pytest.raises(SkillManagementError) as error:
                    workspace.delete('ordinary')
                assert error.value.code == 'SKILL_BUSY'
                with pytest.raises(SkillManagementError) as error:
                    Workspace(tree.parent.parent).write_file(
                        '.ms_agent/skills/demo/SKILL.md', 'replacement')
                assert error.value.code == 'SKILL_BUSY'
                assert self.state_snapshot(physical) == before
                workspace.write_file('ordinary/unrelated.txt', 'allowed')
                assert path.read_bytes() == b'1'
                assert os.fstat(fd).st_ino == path.stat().st_ino
                assert (tree.parent / 'skill-state').is_symlink()
            finally:
                proceed.set()
                release.set()
            reader.result(timeout=5)
        assert not path.exists()
        Workspace(tree.parent.parent).write_file('.ms_agent/skills/demo/SKILL.md', 'released')

    @pytest.mark.skipif(os.name != 'posix', reason='Real rmtree descriptor commit and process locks')
    def test_cross_process_lease_admission_waits_for_delete_commit(
            self, cross_project_state_commit):
        from ms_agent.skill.management.models import SkillManagementError

        workspace, tree, physical, started, proceed, committed = cross_project_state_commit
        script = '''
import json
import os
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from ms_agent.skill.management import usage
real_lock = usage.file_lock
observed = False
@contextmanager
def observed_lock(resource, *args, **kwargs):
    global observed
    if not observed:
        observed = True
        blocked = False
        with ExitStack() as probe:
            try:
                probe.enter_context(real_lock(resource, timeout=0))
            except TimeoutError:
                blocked = True
            print('blocked' if blocked else 'unblocked', flush=True)
            if not blocked:
                yield
                return
    with real_lock(resource, *args, **kwargs):
        yield
usage.file_lock = observed_lock
with usage.SkillUseLease([Path(sys.argv[1])]) as lease:
    path, fd = lease.files[0]
    print(json.dumps({'path': str(path), 'inode': os.fstat(fd).st_ino}), flush=True)
    if sys.stdin.readline().strip() == 'verify':
        assert path.read_bytes() == b'1'
        assert os.fstat(fd).st_ino == path.stat().st_ino
        assert os.fstat(fd).st_nlink == 1
        print('verified', flush=True)
        sys.stdin.readline()
'''
        process = None
        with ThreadPoolExecutor(max_workers=2) as pool:
            delete = pool.submit(workspace.delete, 'ordinary')
            try:
                assert started.wait(5)
                process = subprocess.Popen(
                    [sys.executable, '-u', '-c', script, str(tree)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True)
                try:
                    observation = pool.submit(process.stdout.readline).result(timeout=5).strip()
                    assert observation == 'blocked', 'Cross-process admission bypassed the delete commit'
                    assert not list(physical.rglob('*.lease'))
                finally:
                    proceed.set()
                delete.result(timeout=5)
                record = json.loads(pool.submit(process.stdout.readline).result(timeout=5))
                assert committed.is_set()
                path = Path(record['path'])
                assert path.parent == physical / 'readers'
                assert path.read_bytes() == b'1'
                assert path.stat().st_ino == record['inode']
                before = self.state_snapshot(physical)
                with pytest.raises(PermissionError, match='Reserved Skill state'):
                    workspace.delete('ordinary/state-data')
                with pytest.raises(SkillManagementError) as error:
                    workspace.delete('ordinary')
                assert error.value.code == 'SKILL_BUSY'
                with pytest.raises(SkillManagementError) as error:
                    Workspace(tree.parent.parent).delete('.ms_agent/skills/demo')
                assert error.value.code == 'SKILL_BUSY'
                assert self.state_snapshot(physical) == before
                workspace.write_file('ordinary/unrelated.txt', 'allowed')
                process.stdin.write('verify\n')
                process.stdin.flush()
                assert pool.submit(process.stdout.readline).result(timeout=5).strip() == 'verified'
            finally:
                proceed.set()
                if process is not None:
                    try:
                        process.stdin.write('release\n')
                        process.stdin.flush()
                        process.wait(timeout=5)
                    except (BrokenPipeError, subprocess.TimeoutExpired):
                        process.kill()
                        process.wait(timeout=5)
                    finally:
                        process.stdin.close()
                        process.stdout.close()
                        stderr = process.stderr.read()
                        process.stderr.close()
            assert process.returncode == 0, stderr
        assert not path.exists()
        Workspace(tree.parent.parent).write_file('.ms_agent/skills/demo/SKILL.md', 'released')

    @pytest.fixture
    def linked_skill_state_child(self, ws, container, child):
        from ms_agent.project.paths import global_home

        tree = ws.root / container / 'skills'
        ws.write_file(str((tree / 'demo/SKILL.md').relative_to(ws.root)), 'original')
        physical = ws.root / 'ordinary' / (
            'reader-data' if child == 'readers' else 'alias-data')
        physical.mkdir(parents=True)
        state = tree.parent / 'skill-state'
        if child == 'active-aliases':
            # A state alias makes the real lease register a locked alias record.
            state.rename(ws.root / 'managed-state')
            state.symlink_to(ws.root / 'managed-state', target_is_directory=True)
            state = global_home() / 'skill-state'
        state.mkdir(parents=True, exist_ok=True)
        (state / child).symlink_to(physical, target_is_directory=True)
        return ws, tree, physical

    @pytest.mark.parametrize('container', [
        '.ms_agent', '.ms-agent', 'outer/nested/.ms_agent',
    ])
    @pytest.mark.parametrize('child', ['readers', 'active-aliases'])
    @pytest.mark.parametrize('target_name,operation', [
        ('file', 'delete'), ('file', 'write_file'), ('file', 'write_bytes'),
        ('directory', 'delete'), ('ancestor', 'delete'),
    ])
    def test_linked_skill_state_child_physical_mutations_preserve_lease(
            self, linked_skill_state_child, tmp_path, child, target_name, operation):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        workspace, tree, physical = linked_skill_state_child
        relative_skill = str((tree / 'demo/SKILL.md').relative_to(workspace.root))
        with SkillUseLease([tree]) as lease:
            path, fd = lease.files[0]
            owned = lease.files if child == 'readers' else lease.aliases
            assert len(owned) == 1
            record, record_fd = owned[0]
            assert record.parent == physical
            before = self.state_snapshot(physical)
            lease_before = (path.stat().st_ino, path.read_bytes())
            target = {'file': record, 'directory': physical,
                      'ancestor': physical.parent}[target_name]
            expected = SkillManagementError if target_name == 'ancestor' else PermissionError
            with pytest.raises(expected) as error:
                self.mutate(workspace, str(target.relative_to(workspace.root)),
                            operation, tmp_path)
            if target_name == 'ancestor':
                assert error.value.code == 'SKILL_BUSY'
            else:
                assert 'Reserved Skill state' in str(error.value)
            after = self.state_snapshot(physical)
            if target_name == 'ancestor':
                # Admission may add a gate sidecar, but cannot replace existing state.
                assert {p: after[p] for p in before} == before
            else:
                assert after == before
            assert (path.stat().st_ino, path.read_bytes()) == lease_before
            assert os.fstat(fd).st_ino == path.stat().st_ino
            assert os.fstat(record_fd).st_ino == record.stat().st_ino
            assert path.read_bytes() == b'1'
            with pytest.raises(SkillManagementError) as error:
                workspace.write_file(relative_skill, 'replacement')
            assert error.value.code == 'SKILL_BUSY'
            workspace.write_file('ordinary/notes.txt', 'unrelated')
            assert workspace.read_file('ordinary/notes.txt') == 'unrelated'
            assert workspace.read_file(relative_skill) == 'original'
        assert not path.exists()
        assert not record.exists()
        workspace.write_file(relative_skill, 'released')
        assert workspace.read_file(relative_skill) == 'released'

    @pytest.mark.parametrize('child', ['readers', 'active-aliases'])
    def test_unmapped_skill_state_child_names_remain_writable(self, ws, child):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        relative_skill = '.ms_agent/skills/demo/SKILL.md'
        ws.write_file(relative_skill, 'original')
        ordinary = f'ordinary/{child}'
        with SkillUseLease([ws.root / '.ms_agent/skills']) as lease:
            path, fd = lease.files[0]
            ws.write_file(f'{ordinary}/notes.txt', 'text')
            ws.write_bytes(f'{ordinary}/notes.txt', b'edited')
            assert ws.read_file(f'{ordinary}/notes.txt') == 'edited'
            ws.delete(ordinary)
            assert not (ws.root / ordinary).exists()
            assert path.read_bytes() == b'1'
            assert os.fstat(fd).st_ino == path.stat().st_ino
            with pytest.raises(SkillManagementError) as error:
                ws.write_file(relative_skill, 'replacement')
            assert error.value.code == 'SKILL_BUSY'

    @pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
    @pytest.mark.parametrize('target_name', ['state', 'readers', 'lease', 'skill'])
    def test_linked_internal_skill_state_preserves_active_lease(
            self, ws, internal, target_name):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        container = ws.root / 'ordinary/container'
        tree = container / 'skills'
        (tree / 'demo').mkdir(parents=True)
        skill = tree / 'demo/SKILL.md'
        skill.write_text('original')
        (ws.root / internal).symlink_to(container, target_is_directory=True)
        physical = ws.root / 'ordinary/state-data'
        physical.mkdir()
        (container / 'skill-state').symlink_to(physical, target_is_directory=True)
        with SkillUseLease([ws.root / internal / 'skills']) as lease:
            path, fd = lease.files[0]
            assert path.resolve().parent == physical / 'readers'
            target = {'state': physical, 'readers': physical / 'readers',
                      'lease': path.resolve(), 'skill': skill}[target_name]
            before = self.state_snapshot(physical)
            with pytest.raises((PermissionError, SkillManagementError)) as error:
                ws.delete(str(target.relative_to(ws.root)))
            if isinstance(error.value, SkillManagementError):
                assert error.value.code == 'SKILL_BUSY'
            assert self.state_snapshot(physical) == before
            assert os.fstat(fd).st_ino == path.stat().st_ino
            assert path.read_bytes() == b'1'
            with pytest.raises(SkillManagementError) as error:
                ws.delete(str(skill.relative_to(ws.root)))
            assert error.value.code == 'SKILL_BUSY'
            assert skill.read_text() == 'original'
        assert not path.exists()
        ws.delete(str(skill.relative_to(ws.root)))

    @pytest.mark.parametrize('canonical_internal', ['.ms_agent', '.ms-agent'])
    @pytest.mark.parametrize('target_name', ['state', 'readers', 'lease'])
    def test_shared_layout_skill_state_roots_preserve_active_lease(
            self, ws, canonical_internal, target_name):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        tree = ws.root / canonical_internal / 'skills'
        (tree / 'demo').mkdir(parents=True)
        skill = tree / 'demo/SKILL.md'
        skill.write_text('original')
        other_internal = '.ms-agent' if canonical_internal == '.ms_agent' else '.ms_agent'
        other = ws.root / other_internal
        other.mkdir()
        (other / 'skills').symlink_to(tree, target_is_directory=True)
        states = {}
        for internal in (canonical_internal, other_internal):
            physical = ws.root / 'ordinary' / internal.strip('.')
            physical.mkdir(parents=True)
            (ws.root / internal / 'skill-state').symlink_to(
                physical, target_is_directory=True)
            states[internal] = physical
        canonical_state = tree.parent / 'skill-state'
        other_state = other / 'skill-state'
        with SkillUseLease([tree]) as first:
            first_path, first_fd = first.files[0]
            first_path = first_path.resolve()
            # Move the state alias between turns while the first real reader remains active.
            canonical_state.unlink()
            canonical_state.symlink_to(states[other_internal], target_is_directory=True)
            other_state.unlink()
            other_state.symlink_to(states[canonical_internal], target_is_directory=True)
            try:
                with SkillUseLease([other / 'skills']) as second:
                    second_path, second_fd = second.files[0]
                    second_path = second_path.resolve()
                    readers = {canonical_internal: (first_path, first_fd),
                               other_internal: (second_path, second_fd)}
                    before = {internal: self.state_snapshot(state)
                              for internal, state in states.items()}
                    for internal, state in states.items():
                        path, fd = readers[internal]
                        assert path.parent == state / 'readers'
                        assert path.read_bytes() == b'1'
                        target = {'state': state, 'readers': state / 'readers',
                                  'lease': path}[target_name]
                        with pytest.raises((PermissionError, SkillManagementError)) as error:
                            ws.delete(str(target.relative_to(ws.root)))
                        if isinstance(error.value, SkillManagementError):
                            assert error.value.code == 'SKILL_BUSY'
                        assert {name: self.state_snapshot(root)
                                for name, root in states.items()} == before
                        assert os.fstat(fd).st_ino == path.stat().st_ino
                        with pytest.raises(SkillManagementError) as error:
                            ws.delete(str(skill.relative_to(ws.root)))
                        assert error.value.code == 'SKILL_BUSY'
                    assert skill.read_text() == 'original'
                assert not second_path.exists()
                assert first_path.read_bytes() == b'1'
                assert os.fstat(first_fd).st_ino == first_path.stat().st_ino
                with pytest.raises(SkillManagementError) as error:
                    ws.delete(str(skill.relative_to(ws.root)))
                assert error.value.code == 'SKILL_BUSY'
                assert skill.read_text() == 'original'
            finally:
                canonical_state.unlink()
                canonical_state.symlink_to(states[canonical_internal], target_is_directory=True)
        assert not first_path.exists()
        assert not second_path.exists()
        ws.delete(str(skill.relative_to(ws.root)))

    @pytest.mark.parametrize('operation', [
        'write_file', 'write_bytes', 'upload_stream', 'upload_bytes',
    ])
    def test_ordinary_skill_neighbor_does_not_reserve_documents(
            self, ws, tmp_path, operation):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        ws.write_file('.ms_agent/skills/demo/SKILL.md', 'original')
        ws.write_file('documents/notes.txt', 'original notes')
        ordinary = ws.root / 'ordinary'
        ordinary.mkdir()
        tree = ws.root / '.ms_agent/skills'
        (ordinary / 'skills').symlink_to(tree, target_is_directory=True)
        (ordinary / 'skill-state').symlink_to(
            ws.root / 'documents', target_is_directory=True)
        with SkillUseLease([ordinary / 'skills']) as lease:
            path, fd = lease.files[0]
            assert path.parent == tree.parent / 'skill-state/readers'
            before = self.state_snapshot(tree.parent / 'skill-state')
            self.mutate(ws, 'documents/notes.txt', operation, tmp_path)
            assert ws.read_file('documents/notes.txt') == 'replacement'
            assert self.state_snapshot(tree.parent / 'skill-state') == before
            assert os.fstat(fd).st_ino == path.stat().st_ino
            with pytest.raises(SkillManagementError) as error:
                ws.delete('.ms_agent/skills/demo')
            assert error.value.code == 'SKILL_BUSY'

    @pytest.mark.parametrize('operation', ['delete', 'import'])
    def test_physical_state_ancestor_preserves_active_lease(
            self, managed_workspace, tmp_path, operation):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        workspace, tree = managed_workspace
        tree.parent.mkdir(parents=True, exist_ok=True)
        physical = workspace.root / 'ordinary/state-data'
        physical.parent.mkdir()
        state = tree.parent / 'skill-state'
        if state.exists():
            state.rename(physical)
        else:
            physical.mkdir()
        state.symlink_to(physical, target_is_directory=True)
        source = tmp_path / 'ordinary'
        source.mkdir()
        (source / 'new.txt').write_text('new')
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            with pytest.raises(SkillManagementError) as error:
                if operation == 'delete':
                    workspace.delete('ordinary')
                else:
                    workspace.import_path(str(source))
            assert error.value.code == 'SKILL_BUSY'
            assert path.read_bytes() == b'1'
            assert not (workspace.root / 'ordinary/new.txt').exists()
        workspace.delete('ordinary')

    def test_import_refreshes_state_aliases_only_at_lock_boundaries(self, ws, tmp_path, monkeypatch):
        from ms_agent.skill.management import usage

        source = tmp_path / 'incoming'
        source.mkdir()
        for index in range(12):
            (source / f'{index}.txt').write_text('imported')
        original = usage.managed_skill_state_aliases
        discoveries = []

        def discover(root):
            discoveries.append(root)
            return original(root)

        monkeypatch.setattr(usage, 'managed_skill_state_aliases', discover)
        ws.import_path(str(source))
        assert discoveries == [ws.root, ws.root]
        assert len(list((ws.root / 'incoming').iterdir())) == 12

    @pytest.mark.parametrize('directory', [False, True])
    def test_import_cannot_create_reserved_state_before_first_install(
            self, managed_workspace, tmp_path, directory):
        workspace, tree = managed_workspace
        workspace = Workspace(tree.parent)
        source = tmp_path / 'skill-state'
        if directory:
            source.mkdir()
            (source / 'new.txt').write_bytes(b'replacement')
        else:
            source.write_bytes(b'replacement')
        with pytest.raises(PermissionError, match='Reserved Skill state'):
            workspace.import_path(str(source))
        assert not (tree.parent / 'skill-state').exists()
        assert not tree.exists()

    @pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
    @pytest.mark.parametrize('operation', [
        'delete', 'write_file', 'write_bytes', 'upload_stream', 'upload_bytes', 'import',
    ])
    def test_skill_mutations_succeed_after_lease_release(
            self, ws, tmp_path, internal, operation):
        from ms_agent.skill.management.usage import SkillUseLease

        tree = ws.root / internal / 'skills'
        relative = f'{internal}/skills/demo/SKILL.md'
        ws.write_file(relative, 'original')
        with SkillUseLease([tree]):
            pass
        self.mutate(ws, relative, operation, tmp_path)
        if operation == 'delete':
            assert not (ws.root / relative).exists()
        else:
            assert ws.read_file(relative) == 'replacement'

    @pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
    @pytest.mark.parametrize('alias', ['case', 'inbound', 'outbound', 'parent'])
    @pytest.mark.parametrize('operation', [
        'delete', 'write_file', 'write_bytes', 'upload_stream', 'upload_bytes',
    ])
    def test_skill_state_aliases_are_reserved(self, ws, internal, alias, operation, tmp_path):
        from ms_agent.skill.management.usage import SkillUseLease

        tree = ws.root / internal / 'skills'
        state = tree.parent / 'skill-state'
        tree.parent.mkdir()
        if alias == 'outbound':
            destination = ws.root / 'ordinary-state'
            destination.mkdir()
            state.symlink_to(destination, target_is_directory=True)
        with SkillUseLease([tree]) as lease:
            lease_path, _ = lease.files[0]
            if alias == 'case':
                relative = f'{internal.upper()}/SKILL-STATE/READERS/{lease_path.name}'
            elif alias == 'inbound':
                (ws.root / 'alias').symlink_to(state, target_is_directory=True)
                relative = f'alias/readers/{lease_path.name}'
            elif alias == 'parent':
                (ws.root / 'alias').symlink_to(tree.parent, target_is_directory=True)
                relative = f'alias/skill-state/readers/{lease_path.name}'
            else:
                relative = str(lease_path.relative_to(ws.root))
            snapshot = self.state_snapshot(state)
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                self.mutate(ws, relative, operation, tmp_path)
            assert self.state_snapshot(state) == snapshot

    @pytest.mark.parametrize('internal', ['.ms_agent', '.ms-agent'])
    @pytest.mark.parametrize('nested', [False, True])
    @pytest.mark.parametrize('active', [False, True])
    def test_import_state_ancestor_validates_before_any_copy(
            self, ws, tmp_path, monkeypatch, internal, nested, active):
        from contextlib import nullcontext
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        source = tmp_path / 'imports' / ('outer' if nested else internal)
        source.mkdir(parents=True)
        (source / 'safe.txt').write_text('replacement')
        (source / 'new.txt').write_text('new')
        container = source / 'nested' / internal if nested else source
        readers = container / 'skill-state/readers'
        readers.mkdir(parents=True)
        (readers / 'injected.lease').write_bytes(b'replacement')
        (readers.parent / 'content-gate').write_bytes(b'replacement')
        relative = f'{source.name}/safe.txt'
        ws.write_file(relative, 'original')
        target_container = (ws.root / source.name / 'nested' / internal
                            if nested else ws.root / internal)
        tree = target_container / 'skills'
        copies = []

        def unexpected_copy(*args, **kwargs):
            copies.append(True)
            pytest.fail('Import copied before validating all targets')

        monkeypatch.setattr(shutil, 'copytree', unexpected_copy)
        monkeypatch.setattr(shutil, 'copy2', unexpected_copy)
        with SkillUseLease([tree]) if active else nullcontext():
            snapshot = self.state_snapshot(tree.parent / 'skill-state') if active else None
            expected = SkillManagementError if active else PermissionError
            with pytest.raises(expected) as error:
                ws.import_path(str(source))
            if active:
                assert error.value.code == 'SKILL_BUSY'
                assert self.state_snapshot(tree.parent / 'skill-state') == snapshot
        assert copies == []
        assert ws.read_file(relative) == 'original'
        assert not (ws.root / source.name / 'new.txt').exists()
        assert not (target_container / 'skill-state/readers/injected.lease').exists()

    @pytest.mark.parametrize('directory_import', [False, True])
    def test_import_checks_appended_filename_for_reserved_state(
            self, ws, tmp_path, monkeypatch, directory_import):
        from ms_agent.skill.management.usage import SkillUseLease

        tree = ws.root / '.ms_agent/skills'
        with SkillUseLease([tree]) as lease:
            lease_path, _ = lease.files[0]
            source = tmp_path / ('source' if directory_import else 'file.txt')
            if directory_import:
                source.mkdir()
                (source / 'safe.txt').write_text('replacement')
                leaf = source / 'file.txt'
                ws.write_file('source/safe.txt', 'original')
            else:
                leaf = source
            leaf.write_text('replacement')
            destination = ws.root / ('source/file.txt' if directory_import else 'file.txt')
            destination.mkdir()
            (destination / 'file.txt').symlink_to(lease_path)
            snapshot = self.state_snapshot(tree.parent / 'skill-state')

            def unexpected_copy(*args, **kwargs):
                pytest.fail('Import copied before validating the appended filename')

            monkeypatch.setattr(shutil, 'copytree', unexpected_copy)
            monkeypatch.setattr(shutil, 'copy2', unexpected_copy)
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                ws.import_path(str(source))
            assert self.state_snapshot(tree.parent / 'skill-state') == snapshot
            if directory_import:
                assert ws.read_file('source/safe.txt') == 'original'

    def test_every_mutation_lock_argument_is_validated_before_locking(self, ws, monkeypatch):
        def unexpected_lock():
            pytest.fail('Reserved state must be rejected before acquiring a workspace lock')

        monkeypatch.setattr(ws, 'write_lock', unexpected_lock)
        with pytest.raises(PermissionError, match='Reserved Skill state'):
            with ws.mutation_lock('ordinary.txt', '.ms_agent/skill-state/readers/new.lease'):
                pytest.fail('Reserved state was admitted')
        assert not (ws.root / '.ms_agent').exists()

    @pytest.mark.parametrize('operation', [
        'delete', 'write_file', 'write_bytes', 'upload_stream', 'upload_bytes',
    ])
    def test_final_mutation_path_is_revalidated(self, ws, tmp_path, monkeypatch, operation):
        from contextlib import contextmanager
        from ms_agent.skill.management.usage import SkillUseLease

        tree = ws.root / '.ms_agent/skills'
        ws.write_file('alias', 'ordinary')
        with SkillUseLease([tree]) as lease:
            lease_path, _ = lease.files[0]
            snapshot = self.state_snapshot(tree.parent / 'skill-state')

            @contextmanager
            def changed_target(*paths):
                assert ws._resolve_mutation_safe(paths[0]) == ws.root / 'alias'
                (ws.root / 'alias').unlink()
                (ws.root / 'alias').symlink_to(lease_path)
                yield

            monkeypatch.setattr(ws, 'mutation_lock', changed_target)
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                self.mutate(ws, 'alias', operation, tmp_path)
            assert self.state_snapshot(tree.parent / 'skill-state') == snapshot

    def test_managed_state_is_reserved_after_release_without_restricting_reads(
            self, managed_workspace):
        from ms_agent.skill.management.usage import SkillUseLease

        workspace, tree = managed_workspace
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            relative = str(path.relative_to(workspace.root))
            assert workspace.read_file(relative) == '1'
            assert workspace.read_bytes(relative) == b'1'
            assert path.name in {entry.name for entry in workspace.list_dir(
                str(path.parent.relative_to(workspace.root)))}
            with zipfile.ZipFile(io.BytesIO(workspace.zip_download(relative))) as archive:
                assert archive.read(path.name) == b'1'
        state = str((tree.parent / 'skill-state').relative_to(workspace.root))
        with pytest.raises(PermissionError, match='Reserved Skill state'):
            workspace.delete(state)
        with pytest.raises(PermissionError, match='Reserved Skill state'):
            workspace.write_file(f'{state}/readers/new.lease', 'replacement')
        workspace.write_file(str((tree / 'demo/SKILL.md').relative_to(workspace.root)), 'released')
        workspace.delete(str(tree.relative_to(workspace.root)))

    @pytest.mark.parametrize('layout', ['global', 'marked'])
    @pytest.mark.parametrize('nested', [False, True])
    @pytest.mark.parametrize('operation', ['delete', 'import'])
    def test_managed_root_ancestor_busy_before_first_install(
            self, ws, tmp_path, monkeypatch, layout, nested, operation):
        from ms_agent.skill.management.models import SkillManagementError
        from ms_agent.skill.management.usage import SkillUseLease

        relative = 'outer' if nested else 'managed'
        container = ws.root / ('outer/nested/managed' if nested else relative)
        container.mkdir(parents=True)
        if layout == 'global':
            monkeypatch.setenv('MS_AGENT_HOME', str(container))
        else:
            (container / 'skill-installs.json').write_text('{}')
        source = tmp_path / relative
        source.mkdir()
        (source / 'new.txt').write_text('imported')
        tree = container / 'skills'
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            assert not tree.exists()
            with pytest.raises(SkillManagementError) as error:
                if operation == 'delete':
                    ws.delete(relative)
                else:
                    ws.import_path(str(source))
            assert error.value.code == 'SKILL_BUSY'
            assert path.read_bytes() == b'1'
            assert not (ws.root / relative / 'new.txt').exists()
        if operation == 'import':
            ws.import_path(str(source))
            assert ws.read_file(f'{relative}/new.txt') == 'imported'
        ws.delete(relative)
        assert not container.exists()

    @pytest.mark.parametrize('relative', [
        'skill-state', 'ordinary/skill-state', 'skills/skill-state',
        '.ms_agent/skills/demo/skill-state',
    ])
    def test_ordinary_state_named_directories_remain_writable(self, ws, tmp_path, relative):
        ws.write_file(f'{relative}/file.txt', 'text')
        ws.write_bytes(f'{relative}/file.txt', b'bytes')
        ws.save_upload('file.txt', io.BytesIO(b'stream'), relative)
        ws.save_upload('file.txt', b'upload', relative)
        assert ws.read_file(f'{relative}/file.txt') == 'upload'
        source = tmp_path / 'source'
        source.mkdir()
        (source / 'file.txt').write_text('imported')
        (ws.root / 'source').symlink_to(ws.root / relative, target_is_directory=True)
        ws.import_path(str(source))
        assert ws.read_file(f'{relative}/file.txt') == 'imported'
        ws.delete(relative)
        assert not (ws.root / relative).exists()
