import json
import pytest
from ms_agent.config.skills_manager import SkillsConfigManager


class TestSkillsConfigManager:
    @pytest.fixture
    def mgr(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            'ms_agent.config.skills_manager.global_standard_skills_tree',
            lambda: tmp_path / 'missing-standard-skills',
        )
        return SkillsConfigManager(global_dir=str(tmp_path))

    def test_load_global_empty(self, mgr):
        assert mgr.load_global() == {}

    def test_set_skill_disabled_persists(self, mgr):
        mgr.set_skill_enabled('skill-a', False)
        data = mgr.load_global()
        assert 'skill-a' in data['disabled']

    def test_set_skill_enabled_removes_from_disabled(self, mgr):
        mgr.set_skill_enabled('skill-a', False)
        mgr.set_skill_enabled('skill-a', True)
        data = mgr.load_global()
        assert 'skill-a' not in data.get('disabled', [])

    def test_disabled_list_sorted(self, mgr):
        mgr.set_skill_enabled('zzz', False)
        mgr.set_skill_enabled('aaa', False)
        data = mgr.load_global()
        assert data['disabled'] == ['aaa', 'zzz']

    def test_disable_idempotent(self, mgr):
        mgr.set_skill_enabled('x', False)
        mgr.set_skill_enabled('x', False)
        data = mgr.load_global()
        assert data['disabled'].count('x') == 1

    def test_add_source(self, mgr):
        mgr.add_source('/path/to/skills')
        assert mgr.list_sources() == ['/path/to/skills']

    def test_add_source_dedup(self, mgr):
        mgr.add_source('/p')
        mgr.add_source('/p')
        assert mgr.list_sources() == ['/p']

    def test_remove_source(self, mgr):
        mgr.add_source('/a')
        mgr.add_source('/b')
        mgr.remove_source('/a')
        assert mgr.list_sources() == ['/b']

    def test_remove_nonexistent_source_noop(self, mgr):
        mgr.remove_source('/ghost')
        assert mgr.list_sources() == []

    def test_project_scope(self, mgr, tmp_path):
        proj = tmp_path / 'myproject'
        proj.mkdir()
        mgr.set_skill_enabled('s1', False, scope='project', project_path=str(proj))
        mgr.add_source('/proj/skills', scope='project', project_path=str(proj))

        proj_data = mgr.load_project(str(proj))
        assert 's1' in proj_data['disabled']
        assert '/proj/skills' in proj_data['sources']

        global_data = mgr.load_global()
        assert global_data == {}

    def test_project_scope_requires_path(self, mgr):
        with pytest.raises(ValueError, match='project_path'):
            mgr.set_skill_enabled('x', False, scope='project')

    def test_load_merged(self, mgr, tmp_path):
        mgr.set_skill_enabled('g1', False)
        mgr.add_source('/global/skills')

        proj = tmp_path / 'proj'
        proj.mkdir()
        mgr.set_skill_enabled('p1', False, scope='project', project_path=str(proj))
        mgr.add_source('/proj/skills', scope='project', project_path=str(proj))

        merged = mgr.load_merged(project_path=str(proj))
        assert 'g1' in merged['disabled']
        assert 'p1' in merged['disabled']
        assert '/global/skills' in merged['sources']
        assert '/proj/skills' in merged['sources']

    def test_load_merged_global_only(self, mgr):
        mgr.add_source('/src')
        merged = mgr.load_merged()
        assert '/src' in merged['sources']

    def test_corrupt_file_is_preserved(self, mgr, tmp_path):
        path = tmp_path / 'skills.json'
        path.write_text('not json{{{')
        with pytest.raises(ValueError, match='valid JSON'):
            mgr.load_global()
        with pytest.raises(ValueError, match='valid JSON'):
            mgr.add_source('new-source')
        assert path.read_text() == 'not json{{{'

    def test_import_from_path_copies_skill_dir(self, mgr, tmp_path):
        src = tmp_path / 'pack' / 'demo-skill'
        src.mkdir(parents=True)
        (src / 'SKILL.md').write_text('# Demo\n')
        names = mgr.import_from_path(str(src), scope='global')
        assert names == ['demo-skill']
        dest = mgr.global_skills_tree() / 'demo-skill' / 'SKILL.md'
        assert dest.is_file()
        assert dest.read_text() == '# Demo\n'

    def test_import_from_path_project_scope(self, mgr, tmp_path):
        proj = tmp_path / 'repo'
        proj.mkdir()
        src = tmp_path / 'local-skill'
        src.mkdir()
        (src / 'SKILL.md').write_text('# Local\n')
        names = mgr.import_from_path(
            str(src), scope='project', project_path=str(proj))
        assert names == ['local-skill']
        dest = mgr.project_skills_tree(str(proj)) / 'local-skill' / 'SKILL.md'
        assert dest.is_file()

    def test_remove_imported_deletes_live_tree_dir(self, mgr, tmp_path):
        src = tmp_path / 'pack' / 'demo-skill'
        src.mkdir(parents=True)
        (src / 'SKILL.md').write_text('# Demo\n')
        mgr.import_from_path(str(src), scope='global')
        mgr.set_skill_enabled('demo-skill', False)
        dest = mgr.remove_imported('demo-skill', scope='global')
        assert not dest.exists()
        assert 'demo-skill' not in mgr.load_global().get('disabled', [])

    def test_remove_imported_rejects_non_managed(self, mgr):
        with pytest.raises(FileNotFoundError, match='not a managed skill'):
            mgr.remove_imported('ghost')

    @pytest.mark.parametrize('layout', ['global', 'project', 'legacy'])
    @pytest.mark.parametrize('operation', ['import', 'remove'])
    @pytest.mark.parametrize('alias_kind', ['state', 'readers'])
    def test_mutations_preserve_lease_after_bookkeeping_retarget(
            self, mgr, tmp_path, layout, operation, alias_kind):
        import os
        from ms_agent.skill.management import SkillManagementError, SkillUseLease

        project = tmp_path / 'project'
        project.mkdir()
        scope = 'global' if layout == 'global' else 'project'
        options = {'scope': scope, 'project_path': str(project)}
        if layout == 'legacy':
            (project / '.ms-agent/skills').mkdir(parents=True)
        source = tmp_path / 'pack/demo'
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text('original')
        mgr.import_from_path(str(source), **options)
        tree = (mgr.global_skills_tree() if scope == 'global' else
                mgr.project_skills_tree(str(project)))
        target = tree / 'demo/SKILL.md'
        state = tree.parent / 'skill-state'
        alias = state if alias_kind == 'state' else state / 'readers'
        first = tmp_path / 'first-state'
        second = tmp_path / 'second-state'
        if alias.exists():
            alias.rename(first)
        else:
            first.mkdir()
        second.mkdir()
        alias.symlink_to(first, target_is_directory=True)
        with SkillUseLease([tree]) as lease:
            path, fd = lease.files[0]
            alias.unlink()
            alias.symlink_to(second, target_is_directory=True)
            (source / 'SKILL.md').write_text('replacement')
            with pytest.raises(SkillManagementError) as error:
                if operation == 'import':
                    mgr.import_from_path(str(source), **options)
                else:
                    mgr.remove_imported('demo', **options)
            assert error.value.code == 'SKILL_BUSY'
            assert target.read_text() == 'original'
            assert path.read_bytes() == b'1'
            assert os.fstat(fd).st_ino == path.stat().st_ino
        assert not path.exists()
        if operation == 'import':
            mgr.import_from_path(str(source), **options)
            assert target.read_text() == 'replacement'
        else:
            mgr.remove_imported('demo', **options)
            assert not target.exists()

    @pytest.mark.parametrize('operation', ['import', 'remove'])
    def test_mutations_check_retargeted_lease_across_processes(self, mgr, tmp_path, operation):
        import subprocess
        import sys
        from ms_agent.skill.management import SkillUseLease

        source = tmp_path / 'pack/demo'
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text('original')
        mgr.import_from_path(str(source))
        tree = mgr.global_skills_tree()
        state = tree.parent / 'skill-state'
        first = tmp_path / 'first-state'
        second = tmp_path / 'second-state'
        state.rename(first)
        second.mkdir()
        state.symlink_to(first, target_is_directory=True)
        script = '''
import sys
from ms_agent.config.skills_manager import SkillsConfigManager
from ms_agent.skill.management import SkillManagementError
manager = SkillsConfigManager(sys.argv[1])
try:
    if sys.argv[3] == 'import':
        manager.import_from_path(sys.argv[2])
    else:
        manager.remove_imported('demo')
except SkillManagementError as error:
    print(error.code)
else:
    print('changed')
'''
        with SkillUseLease([tree]) as lease:
            path, _ = lease.files[0]
            state.unlink()
            state.symlink_to(second, target_is_directory=True)
            (source / 'SKILL.md').write_text('replacement')
            result = subprocess.run(
                [sys.executable, '-c', script, str(tree.parent), str(source), operation],
                capture_output=True, text=True, timeout=15)
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == 'SKILL_BUSY'
            assert (tree / 'demo/SKILL.md').read_text() == 'original'
            assert path.read_bytes() == b'1'
        assert not path.exists()

    def test_import_from_path_missing_raises(self, mgr, tmp_path):
        with pytest.raises(FileNotFoundError):
            mgr.import_from_path(str(tmp_path / 'missing'))
