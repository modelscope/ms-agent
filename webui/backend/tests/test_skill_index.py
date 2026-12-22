import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.backends.ms_agent import skill_index as skill_index_module
from app.backends.ms_agent.skill_change_tracker import (
    ChangeSnapshot,
    SkillChangeTracker,
)
from app.backends.ms_agent.skill_index import SkillIndex


def _make_skill(root: Path, skill_id: str):
    skill = root / skill_id
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {skill_id}\ndescription: test skill\n---\nbody\n",
        encoding="utf-8",
    )
    return skill


def _home(tmp_path, monkeypatch):
    home_dir = tmp_path / 'home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    return home_dir


def _idle_watch(*_args, **kwargs):
    yield set()
    kwargs['stop_event'].wait()


def _wait_for_scope_generation(tracker, scope: str, previous: int, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = tracker.snapshot(scope)
        if snapshot.generation > previous:
            return snapshot
        time.sleep(0.02)
    raise AssertionError("skill watcher did not publish the change")


class _StaticTracker:
    """Trusted tracker that never emits an event.

    This isolates the synchronous source/SKILL.md marker safety net from the
    normal watchfiles path.
    """

    def __init__(self):
        self._roots: dict[str, tuple[str, ...]] = {}

    def register(self, scope, roots):
        normalised = tuple(sorted(str(Path(root).resolve()) for root in roots))
        self._roots[scope] = normalised
        return ChangeSnapshot(0, True, False, normalised, 0, 0)

    def snapshot(self, scope):
        return ChangeSnapshot(0, True, False, self._roots.get(scope, ()), 0, 0)

    def mark_dirty(self, _scope):
        return 0

    def stop(self, scope):
        self._roots.pop(scope, None)

    def stop_all(self):
        return None


def test_scope_index_uses_metadata_only_and_sees_direct_new_skill_immediately(
    tmp_path, monkeypatch
):
    home_dir = tmp_path / "home"
    tree = home_dir / "skills"
    _make_skill(tree, "alpha")
    monkeypatch.setattr(skill_index_module, "home", lambda: str(home_dir))
    tracker = SkillChangeTracker()
    index = SkillIndex(tracker)
    try:

        def _unexpected_rglob(*args, **kwargs):
            raise AssertionError("scope index must not walk skill support files")

        monkeypatch.setattr(Path, "rglob", _unexpected_rglob)
        first = index.snapshot("global")
        assert [row[0] for row in first.rows] == ["alpha"]
        assert first.find("alpha") is not None

        _make_skill(tree, "beta")
        second = index.snapshot("global")
        assert [row[0] for row in second.rows] == ["alpha", "beta"]
        assert second.token != first.token
    finally:
        index.stop()


def test_skill_marker_sees_edit_and_delete_without_watcher_event(tmp_path, monkeypatch):
    home_dir = tmp_path / "home"
    skill = _make_skill(home_dir / "skills", "alpha")
    monkeypatch.setattr(skill_index_module, "home", lambda: str(home_dir))
    index = SkillIndex(_StaticTracker())
    try:
        first = index.snapshot("global")
        assert first.find("alpha")[0].description == "test skill"

        (skill / "SKILL.md").write_text(
            "---\nname: alpha\ndescription: changed immediately\n---\nbody\n",
            encoding="utf-8",
        )
        second = index.snapshot("global")
        assert second.find("alpha")[0].description == "changed immediately"
        assert second.token != first.token

        (skill / "SKILL.md").unlink()
        third = index.snapshot("global")
        assert third.find("alpha") is None
        assert third.token != second.token
    finally:
        index.stop()


@pytest.mark.parametrize('failed', [False, True])
def test_untrusted_scope_rediscovers_nested_additions_and_removals(
        tmp_path, monkeypatch, failed):
    home_dir = _home(tmp_path, monkeypatch)
    tree = home_dir / 'skills'
    alpha = _make_skill(tree / 'group', 'alpha')
    monkeypatch.setattr('ms_agent.config.skills_manager.global_standard_skills_tree',
                        lambda: tmp_path / 'missing-standard')

    def unavailable_watch(*args, **kwargs):
        if failed:
            raise OSError('watch unavailable')
        yield from _idle_watch(*args, **kwargs)

    tracker = SkillChangeTracker(watch_fn=unavailable_watch)
    index = SkillIndex(tracker)
    try:
        first = index.snapshot('global')
        assert [row[0] for row in first.rows] == ['alpha']
        assert not first.trusted
        root_marker = index._path_marker(tree)
        beta = _make_skill(tree / 'group', 'beta')
        second = index.snapshot('global')
        assert index._path_marker(tree) == root_marker
        assert [row[0] for row in second.rows] == ['alpha', 'beta']
        assert second.token != first.token
        (beta / 'SKILL.md').unlink()
        third = index.snapshot('global')
        assert [row[0] for row in third.rows] == ['alpha']
        assert third.token != second.token
        assert alpha.exists()
    finally:
        index.stop()


def test_deleted_external_project_releases_project_and_runtime_watchers(
        tmp_path, monkeypatch):
    from app.backends.ms_agent import projects
    from app.backends.ms_agent.bootstrap import bootstrap
    from app.schemas.project import ProjectCreate

    _home(tmp_path, monkeypatch)
    monkeypatch.setattr('ms_agent.config.skills_manager.global_standard_skills_tree',
                        lambda: tmp_path / 'missing-standard')
    monkeypatch.setattr('ms_agent.skill.catalog.BUILTIN_SKILLS_DIR', tmp_path / 'missing-builtins')
    monkeypatch.setattr('ms_agent.skill.catalog.USER_SKILLS_DIR', tmp_path / 'missing-user')
    bootstrap()

    tracker = SkillChangeTracker(watch_fn=_idle_watch)
    index = SkillIndex(tracker)
    monkeypatch.setattr(skill_index_module, 'skill_index', index)
    try:
        for number in range(3):
            external = tmp_path / f'external-{number}'
            _make_skill(external / '.ms_agent/skills', 'alpha')
            project = projects.create_project(ProjectCreate(
                name='external', local_path=str(external), memory_enabled=False))
            source = _make_skill(tmp_path / f'source-{number}', 'beta')
            config = SimpleNamespace(sources=[SimpleNamespace(
                type='local', path=str(source.parent), enabled=True)], auto_discover=False)
            index.runtime_snapshot(project.id, str(external), config)
            scope = f'project:{project.id}'
            runtime_scope = f'runtime:{project.id}'
            states = [tracker._states[scope], tracker._states[runtime_scope]]
            global_state = tracker._states['global']
            assert all(state.thread.is_alive() for state in states)
            projects.delete_project(project.id)
            assert external.is_dir()
            assert all(not state.thread.is_alive() for state in states)
            assert scope not in tracker._states and runtime_scope not in tracker._states
            assert tracker._states['global'] is global_state
        assert set(tracker._states) == {'global'}
    finally:
        index.stop()


@pytest.mark.parametrize('release', [False, True])
def test_started_snapshot_cannot_recreate_deleted_project(tmp_path, monkeypatch, release):
    from app.backends.ms_agent import projects
    from ms_agent.skill.management.models import SkillManagementError

    _home(tmp_path, monkeypatch)
    manager = skill_index_module.pm()
    project = manager.create('snapshot-delete', init_workspace=False)
    project_dir = Path(project.path)
    _make_skill(project_dir / '.ms_agent/skills', 'alpha')
    scope = f'project:{project.id}'
    index = SkillIndex(_StaticTracker())
    monkeypatch.setattr(skill_index_module, 'skill_index', index)
    started, resume = threading.Event(), threading.Event()
    original_read = index._read_snapshot

    def paused_read(value, project_path, generation):
        if value == scope:
            # _begin_snapshot has completed, but no project gates are held yet.
            started.set()
            assert resume.wait(5)
        return original_read(value, project_path, generation)

    monkeypatch.setattr(index, '_read_snapshot', paused_read)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            reading = pool.submit(index.runtime_snapshot, project.id, project.path)
            try:
                assert started.wait(5)
                if release:
                    projects.delete_project(project.id)
                else:
                    # SDK deletion alone must guard the filesystem even before
                    # the WebUI index has received its release notification.
                    manager.delete(project.id)
                assert manager.get(project.id) is None
                assert not project_dir.exists()
            finally:
                resume.set()
            if release:
                with pytest.raises(RuntimeError, match='released during snapshot'):
                    reading.result(5)
            else:
                with pytest.raises(SkillManagementError) as exc:
                    reading.result(5)
                assert exc.value.code == 'PROJECT_NOT_FOUND'
        assert not project_dir.exists(), 'read gates resurrected the deleted project'
    finally:
        resume.set()
        index.stop()


def test_list_skills_skips_project_deleted_after_enumeration(tmp_path, monkeypatch):
    from app.backends.ms_agent import projects, skills

    _home(tmp_path, monkeypatch)
    project = skill_index_module.pm().create('list-delete')
    scope = f'project:{project.id}'
    scopes = skills._scopes_to_scan(scope)
    projects.delete_project(project.id)
    monkeypatch.setattr(skills, '_scopes_to_scan', lambda _: scopes)
    assert skills.list_skills(scope) == []
    assert not Path(project.path).exists()


def test_unchanged_scope_has_one_builder_for_concurrent_reads(tmp_path, monkeypatch):
    home_dir = tmp_path / "home"
    _make_skill(home_dir / "skills", "alpha")
    monkeypatch.setattr(skill_index_module, "home", lambda: str(home_dir))

    from ms_agent.skill.loader import SkillLoader

    original = SkillLoader.discover_skills
    call_count = 0
    count_lock = threading.Lock()

    def _counted(self, paths):
        nonlocal call_count
        with count_lock:
            call_count += 1
        time.sleep(0.02)
        return original(self, paths)

    monkeypatch.setattr(SkillLoader, "discover_skills", _counted)
    index = SkillIndex(_StaticTracker())
    try:
        with ThreadPoolExecutor(max_workers=20) as pool:
            snapshots = list(pool.map(lambda _: index.snapshot("global"), range(20)))

        assert call_count == 1
        assert len({id(snapshot) for snapshot in snapshots}) == 1
        assert [row[0] for row in snapshots[0].rows] == ["alpha"]
    finally:
        index.stop()


def test_runtime_tracks_local_sources_outside_managed_scope(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    project_dir = tmp_path / "project"
    source = _make_skill(tmp_path / "yaml-skills", "alpha")
    project_dir.mkdir()
    # Deterministic event delivery without observing watchfiles internals.
    monkeypatch.setenv('WATCHFILES_FORCE_POLLING', 'true')
    project = skill_index_module.pm().open_folder(str(project_dir))
    monkeypatch.setattr('ms_agent.skill.catalog.BUILTIN_SKILLS_DIR',
                        tmp_path / 'missing-builtins')
    monkeypatch.setattr('ms_agent.skill.catalog.USER_SKILLS_DIR',
                        tmp_path / 'missing-user-skills')
    config = SimpleNamespace(sources=[SimpleNamespace(
        type='local', path=str(source.parent), enabled=True)], auto_discover=False)
    tracker = SkillChangeTracker()
    index = SkillIndex(tracker)
    try:
        first = index.runtime_snapshot(project.id, str(project_dir), config)
        initial = tracker.snapshot(f"runtime:{project.id}")
        assert initial.ready
        # Until an event verifies delivery the snapshot stays untrusted, so
        # consumers keep the full-sync fail-safe instead of trusting the cache.
        assert not first.trusted or not initial.fail_safe

        (source / "reference.md").write_text("changed", encoding="utf-8")
        changed = _wait_for_scope_generation(
            tracker, f"runtime:{project.id}", initial.generation)
        second = index.runtime_snapshot(project.id, str(project_dir), config)

        assert changed.events >= 1
        assert not changed.fail_safe
        assert second.trusted
        assert second.token != first.token
    finally:
        index.stop()


def test_remote_runtime_source_keeps_legacy_full_sync_mode(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    project = skill_index_module.pm().open_folder(str(project_dir))
    config = SimpleNamespace(
        sources=[
            SimpleNamespace(
                type="modelscope",
                repo_id="owner/skill",
                enabled=True,
            )
        ],
        auto_discover=False,
    )
    tracker = SkillChangeTracker()
    index = SkillIndex(tracker)
    try:
        snapshot = index.runtime_snapshot(project.id, str(project_dir), config)
        assert not snapshot.trusted
    finally:
        index.stop()


def test_resource_generation_changes_runtime_token(tmp_path, monkeypatch):
    home_dir = tmp_path / "home"
    skill = _make_skill(home_dir / "skills", "alpha")
    monkeypatch.setattr(skill_index_module, "home", lambda: str(home_dir))
    tracker = SkillChangeTracker()
    index = SkillIndex(tracker)
    try:
        first = index.snapshot("global")
        (skill / "reference.md").write_text("new resource", encoding="utf-8")
        tracker.mark_dirty("global")
        second = index.snapshot("global")

        assert second.token != first.token
        assert second.generation > first.generation
    finally:
        index.stop()


@pytest.mark.parametrize('parent_name', ['.agents', 'ordinary'])
def test_index_reads_ordinary_readonly_skills_without_creating_state(
        tmp_path, monkeypatch, parent_name):
    from ms_agent.config.skills_manager import SkillsConfigManager

    home_dir = _home(tmp_path, monkeypatch)
    parent = tmp_path / parent_name
    tree = parent / 'skills'
    _make_skill(tree, 'ordinary')
    monkeypatch.setattr(
        'ms_agent.config.skills_manager.global_standard_skills_tree',
        lambda: tree if parent_name == '.agents' else tmp_path / 'missing')
    if parent_name != '.agents':
        SkillsConfigManager(str(home_dir)).add_source(str(tree))
    before = set(parent.rglob('*'))
    index = SkillIndex(_StaticTracker())
    parent.chmod(0o555)
    try:
        snapshot = index.snapshot('global')
        assert [row[0] for row in snapshot.rows] == ['ordinary']
        assert set(parent.rglob('*')) == before
        assert not (parent / 'skill-state').exists()
    finally:
        parent.chmod(0o755)
        index.stop()
