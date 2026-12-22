import subprocess
import sys
import threading
from pathlib import Path

import pytest
from ms_agent.project.manager import ProjectManager
from ms_agent.project.types import DEFAULT_PROJECT_ID, Project


class TestProjectManager:
    @pytest.fixture
    def pm(self, tmp_path):
        return ProjectManager(base_dir=str(tmp_path))

    def test_default_project_exists_on_init(self, pm):
        default = pm.get_default_project()
        assert default is not None
        assert default.id == DEFAULT_PROJECT_ID
        assert default.name == 'Default'

    def test_concurrent_managers_can_create_the_default_project(
            self, tmp_path):
        # A first visit does this from several requests at once: the WebUI
        # builds a manager per request and construction creates the default
        # project when missing.
        home = tmp_path / 'home'
        callers = 6
        failures: list[BaseException] = []
        names: list[str] = []
        start = threading.Barrier(callers)

        def visit() -> None:
            start.wait()
            try:
                names.append(
                    ProjectManager(
                        base_dir=str(home)).get_default_project().name)
            except BaseException as exc:  # noqa: B902 - reported verbatim
                failures.append(exc)

        threads = [threading.Thread(target=visit) for _ in range(callers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not failures, f'{len(failures)} failed: {failures[:3]}'
        assert names == ['Default'] * callers

    def test_create_and_get(self, pm):
        project = pm.create(name='Test Project')
        retrieved = pm.get(project.id)
        assert retrieved is not None
        assert retrieved.name == 'Test Project'
        assert retrieved.id == project.id

    def test_create_generates_unique_ids(self, pm):
        p1 = pm.create(name='A')
        p2 = pm.create(name='B')
        assert p1.id != p2.id

    def test_create_with_custom_path(self, pm, tmp_path):
        custom = tmp_path / 'custom_workspace'
        project = pm.create(name='Custom', path=str(custom))
        assert project.path == str(custom.resolve())

    def test_list_includes_default(self, pm):
        projects = pm.list()
        ids = [p.id for p in projects]
        assert DEFAULT_PROJECT_ID in ids

    def test_list_includes_created(self, pm):
        pm.create(name='Alpha')
        pm.create(name='Beta')
        projects = pm.list()
        names = [p.name for p in projects]
        assert 'Alpha' in names
        assert 'Beta' in names

    def test_update_returns_new_instance(self, pm):
        project = pm.create(name='Original')
        updated = pm.update(project.id, name='Updated')
        assert updated.name == 'Updated'
        assert updated.id == project.id
        assert project.name == 'Original'

    def test_update_nonexistent_raises(self, pm):
        with pytest.raises(ValueError, match='not found'):
            pm.update('nonexistent', name='X')

    def test_delete_removes_project(self, pm):
        project = pm.create(name='ToDelete')
        pm.delete(project.id)
        assert pm.get(project.id) is None

    @pytest.mark.parametrize('reopen', [False, True])
    def test_restart_recovers_uncommitted_delete(self, pm, reopen):
        folder = str(pm.base_dir / 'mounted') if reopen else None
        project = pm.create(name='Interrupted', path=folder)
        note = Path(project.path) / 'note.txt'
        note.write_text('keep')
        child = subprocess.run([sys.executable, '-c', """
import os, sys
from ms_agent.project.manager import ProjectManager
with ProjectManager(sys.argv[1]).staged_delete(sys.argv[2]):
    os._exit(91)
""", str(pm.base_dir), project.id], timeout=30)
        assert child.returncode == 91
        if reopen:
            assert pm.open_folder(folder) == project
        restarted = ProjectManager(str(pm.base_dir))
        assert restarted.get(project.id) == project
        assert note.read_text() == 'keep'
        restarted.delete(project.id)
        assert ProjectManager(str(pm.base_dir)).get(project.id) is None

    def test_restart_finishes_committed_delete_without_removing_other_files(self, pm, monkeypatch):
        project = pm.create(name='Committed')
        note = Path(project.path) / 'note.txt'
        note.write_text('remove')
        unrelated = pm.base_dir / 'projects' / '.deleting-ms-agent-other' / 'committed'
        unrelated.mkdir(parents=True)
        with monkeypatch.context() as patch:
            def busy(*args, **kwargs):
                raise PermissionError('busy')
            patch.setattr('shutil.rmtree', busy)
            pm.delete(project.id)
        assert list(pm.base_dir.rglob('note.txt'))
        assert ProjectManager(str(pm.base_dir)).get(project.id) is None
        assert not list(pm.base_dir.rglob('note.txt'))
        assert unrelated.is_dir()

    def test_delete_default_raises(self, pm):
        with pytest.raises(ValueError, match='Cannot delete'):
            pm.delete(DEFAULT_PROJECT_ID)

    def test_delete_nonexistent_is_noop(self, pm):
        pm.delete('nonexistent')

    def test_list_excludes_deleted(self, pm):
        project = pm.create(name='Gone')
        pm.delete(project.id)
        ids = [p.id for p in pm.list()]
        assert project.id not in ids

    def test_workspace_dir_created(self, pm):
        project = pm.create(name='WithWorkspace')
        from pathlib import Path
        assert (Path(project.path) / 'workspace').is_dir()

    def test_sessions_dir_created(self, pm):
        project = pm.create(name='WithSessions')
        from pathlib import Path
        assert (pm._projects_root / project.id / 'sessions').is_dir()

    def test_project_is_frozen(self, pm):
        project = pm.create(name='Frozen')
        with pytest.raises(AttributeError):
            project.name = 'Mutated'

    def test_create_init_workspace_false_skips_workspace(self, pm, tmp_path):
        from pathlib import Path
        custom = tmp_path / 'no_ws'
        project = pm.create(
            name='NoWs', path=str(custom), init_workspace=False)
        assert not (Path(project.path) / 'workspace').exists()

    # -- open_folder (Codex "use an existing folder") --

    def test_open_folder_id_is_path_key(self, pm, tmp_path):
        from ms_agent.project.paths import project_key
        folder = tmp_path / 'my-repo'
        folder.mkdir()
        project = pm.open_folder(str(folder))
        assert project.id == project_key(str(folder))
        assert project.path == str(folder.resolve())
        assert project.name == 'my-repo'  # defaults to the folder basename

    def test_open_folder_does_not_create_workspace(self, pm, tmp_path):
        from pathlib import Path
        folder = tmp_path / 'existing-repo'
        folder.mkdir()
        pm.open_folder(str(folder))
        # The existing folder must stay clean — no injected workspace/.
        assert not (Path(folder) / 'workspace').exists()

    def test_open_folder_dedups_same_path(self, pm, tmp_path):
        folder = tmp_path / 'repo'
        folder.mkdir()
        p1 = pm.open_folder(str(folder), name='First')
        p2 = pm.open_folder(str(folder), name='Second')
        assert p1.id == p2.id
        # Reopening returns the existing project, not a duplicate.
        assert p2.name == 'First'
        matching = [p for p in pm.list() if p.path == str(folder.resolve())]
        assert len(matching) == 1

    def test_open_folder_appears_in_list(self, pm, tmp_path):
        folder = tmp_path / 'listed-repo'
        folder.mkdir()
        project = pm.open_folder(str(folder))
        assert project.id in [p.id for p in pm.list()]

    def test_open_folder_roundtrips_via_get(self, pm, tmp_path):
        folder = tmp_path / 'gettable'
        folder.mkdir()
        project = pm.open_folder(str(folder), instruction='be terse')
        again = pm.get(project.id)
        assert again is not None
        assert again.path == project.path
        assert again.instruction == 'be terse'

    def test_find_by_path_returns_create_project(self, pm, tmp_path):
        folder = tmp_path / 'webui-created'
        folder.mkdir()
        created = pm.create(name='From WebUI', path=str(folder),
                            init_workspace=False)
        found = pm.find_by_path(str(folder))
        assert found is not None
        assert found.id == created.id

    def test_open_folder_reuses_create_project_id(self, pm, tmp_path):
        """TUI --work-dir on a WebUI-created project must not mint a path-key."""
        from ms_agent.project.paths import project_key
        folder = tmp_path / 'shared-workspace'
        folder.mkdir()
        created = pm.create(
            name='WebUI', path=str(folder), init_workspace=False)
        opened = pm.open_folder(str(folder))
        assert opened.id == created.id
        assert opened.id != project_key(str(folder))
        matching = [p for p in pm.list() if p.path == str(folder.resolve())]
        assert len(matching) == 1

    def test_open_folder_on_default_project_path_keeps_default(self, pm):
        default = pm.get_default_project()
        opened = pm.open_folder(default.path)
        assert opened.id == DEFAULT_PROJECT_ID


@pytest.mark.parametrize('layout', ['.ms_agent', '.ms-agent'])
def test_sdk_delete_checks_alias_reader_before_project_metadata(
        tmp_path, monkeypatch, layout):
    from contextlib import contextmanager
    from pathlib import Path
    import ms_agent.project.manager as module
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management import SkillManagementError, SkillUseLease

    manager = ProjectManager(str(tmp_path / 'home'))
    owner = manager.create('owner', init_workspace=False)
    tree = Path(owner.path) / layout / 'skills'
    skill = tree / 'sample'
    skill.mkdir(parents=True)
    marker = skill / 'SKILL.md'
    marker.write_text('---\nname: sample\ndescription: Fixture\n---\nBody')
    alias = tmp_path / 'alias'
    alias.symlink_to(owner.path, target_is_directory=True)
    reader = manager.create('alias', path=str(alias), init_workspace=False)
    config = SkillsConfigManager(str(manager.base_dir))
    locking_metadata = []
    lock = module.file_lock

    @contextmanager
    def observed(resource, *args, **kwargs):
        if Path(resource) == manager._projects_root:
            locking_metadata.append(True)
        with lock(resource, *args, **kwargs):
            yield

    with SkillUseLease(manager=config, project_path=reader.path):
        monkeypatch.setattr(module, 'file_lock', observed)
        with pytest.raises(SkillManagementError) as error:
            manager.delete(owner.id)
        assert error.value.code == 'SKILL_BUSY'
        # No project metadata lock is entered before content admission succeeds.
        assert locking_metadata == []
        assert manager.get(owner.id) is not None
        assert marker.read_text().endswith('Body')
    manager.delete(owner.id)
    assert manager.get(owner.id) is None
    assert not Path(owner.path).exists()
    assert manager.get(reader.id) is not None
    assert locking_metadata == [True]


def test_sdk_delete_also_protects_skills_in_the_removed_storage_directory(tmp_path):
    from pathlib import Path
    from ms_agent.skill.management import SkillManagementError, SkillUseLease

    manager = ProjectManager(str(tmp_path / 'home'))
    owner = manager.create('managed', init_workspace=False)
    tree = Path(owner.path) / '.ms_agent/skills'
    skill = tree / 'sample'
    skill.mkdir(parents=True)
    marker = skill / 'SKILL.md'
    marker.write_text('---\nname: sample\ndescription: Fixture\n---\nBody')
    # Updating the SDK path field does not move the original managed storage.
    manager.update(owner.id, path=str(tmp_path / 'mounted'))
    with SkillUseLease([tree]):
        with pytest.raises(SkillManagementError) as error:
            manager.delete(owner.id)
        assert error.value.code == 'SKILL_BUSY'
        assert marker.exists()
        assert manager.get(owner.id) is not None
    manager.delete(owner.id)
    assert not marker.exists()
