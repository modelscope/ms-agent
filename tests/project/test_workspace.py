from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from ms_agent.project.workspace import Workspace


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
        assert '.locks' not in names
        assert '.hidden' not in names
        assert '.ms-agent' not in names
        assert 'visible.txt' in names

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

    def test_delete_workspace_root_is_rejected(self, ws):
        ws.write_file('retained.txt', 'original')
        with pytest.raises(PermissionError, match='workspace root'):
            ws.delete('.')
        assert ws.read_file('retained.txt') == 'original'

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

    def test_import_rejects_nested_external_destination_before_copy(self, ws, tmp_path):
        source = tmp_path / 'source'
        source.mkdir()
        (source / 'safe.txt').write_text('replacement')
        (source / 'escape').write_text('replacement')
        outside = tmp_path / 'outside'
        outside.write_text('original')
        ws.write_file('source/safe.txt', 'original')
        (ws.root / 'source/escape').symlink_to(outside)
        with pytest.raises(PermissionError, match='traversal'):
            ws.import_path(str(source))
        assert ws.read_file('source/safe.txt') == 'original'
        assert outside.read_text() == 'original'

    @pytest.mark.parametrize('reserved', [False, True])
    def test_import_checks_filename_appended_to_directory(self, ws, tmp_path, reserved):
        source = tmp_path / 'file.txt'
        source.write_text('replacement')
        target = ws.root / source.name
        target.mkdir()
        protected = ws.root / '.ms_agent/skill-state/lease' if reserved else tmp_path / 'outside'
        protected.parent.mkdir(parents=True, exist_ok=True)
        protected.write_text('original')
        (target / source.name).symlink_to(protected)
        with pytest.raises(PermissionError):
            ws.import_path(str(source))
        assert protected.read_text() == 'original'

    def test_import_allows_destination_alias_inside_workspace(self, ws, tmp_path):
        source = tmp_path / 'source'
        source.mkdir()
        (source / 'file.txt').write_text('imported')
        (ws.root / 'target').mkdir()
        (ws.root / 'source').symlink_to(ws.root / 'target', target_is_directory=True)
        ws.import_path(str(source))
        assert ws.read_file('target/file.txt') == 'imported'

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
    def test_lease_protects_skill_and_its_ancestors(self, ws, internal):
        from ms_agent.skill.management import SkillManagementError, SkillUseLease

        tree = ws.root / internal / 'skills'
        skill = f'{internal}/skills/demo/SKILL.md'
        ws.write_file(skill, 'original')
        with SkillUseLease([tree]):
            with pytest.raises(SkillManagementError) as write:
                ws.write_file(skill, 'replacement')
            with pytest.raises(SkillManagementError) as delete:
                ws.delete(internal)
            assert write.value.code == delete.value.code == 'SKILL_BUSY'
            assert ws.read_file(skill) == 'original'
        ws.write_file(skill, 'released')
        assert ws.read_file(skill) == 'released'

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

    def test_ordinary_mutations_do_not_create_skill_state(self, ws):
        ws.write_file('ordinary/file.txt', 'original')
        ws.save_upload('file.txt', b'replacement', 'ordinary')
        ws.delete('ordinary')
        assert not list(ws.root.rglob('skill-state'))
        assert not (ws.root / '.ms_agent').exists()

    @pytest.mark.parametrize('layout', ['direct', 'linked-state', 'linked-readers'])
    def test_lease_cannot_be_mutated_through_physical_path(self, ws, layout):
        from ms_agent.skill.management import SkillUseLease

        tree = ws.root / '.ms_agent/skills'
        tree.mkdir(parents=True)
        state = tree.parent / 'skill-state'
        if layout != 'direct':
            link = state if layout == 'linked-state' else state / 'readers'
            link.parent.mkdir(exist_ok=True)
            target = ws.root / 'data'
            target.mkdir()
            link.symlink_to(target, target_is_directory=True)
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            rel = path.resolve().relative_to(ws.root)
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                ws.delete(str(rel.parent))
            with pytest.raises(PermissionError, match='Reserved Skill state'):
                ws.save_upload(rel.name, b'changed', str(rel.parent))
            assert path.read_bytes() == b'1'
            ws.write_file('notes.txt', 'unrelated')
        assert not path.exists()

    def test_import_rejects_reserved_state_before_copying_siblings(self, ws, tmp_path):
        source = tmp_path / 'outer'
        state = source / '.ms_agent/skill-state'
        state.mkdir(parents=True)
        (source / 'safe.txt').write_text('replacement')
        (state / 'record').write_text('invalid')
        ws.write_file('outer/safe.txt', 'original')
        with pytest.raises(PermissionError, match='Reserved Skill state'):
            ws.import_path(str(source))
        assert ws.read_file('outer/safe.txt') == 'original'
        assert not (ws.root / 'outer/.ms_agent/skill-state').exists()

    def test_ordinary_state_named_directories_remain_writable(self, ws):
        ws.write_file('ordinary/skill-state/file.txt', 'text')
        assert ws.read_file('ordinary/skill-state/file.txt') == 'text'
        ws.delete('ordinary/skill-state')
