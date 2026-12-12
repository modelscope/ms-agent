import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import watchfiles.main as watchfiles_main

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


def _wait_for_scope_generation(
    tracker, scope: str, previous: int, timeout: float = 3.0, *, received=None
):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = tracker.snapshot(scope)
        if snapshot.generation > previous and (received is None or received()):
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
    home_dir = tmp_path / 'home'
    tree = home_dir / 'skills'
    alpha = _make_skill(tree / 'group', 'alpha')
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    monkeypatch.setattr('ms_agent.config.skills_manager.global_standard_skills_tree',
                        lambda: tmp_path / 'missing-standard')

    def unavailable_watch(*_args, **kwargs):
        if failed:
            raise OSError('watch unavailable')
        yield set()
        kwargs['stop_event'].wait()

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


@pytest.mark.parametrize('native', [False, True])
def test_deleted_external_project_releases_project_and_runtime_watchers(
        tmp_path, monkeypatch, native):
    from app.backends.ms_agent import projects
    from app.backends.ms_agent.bootstrap import bootstrap
    from app.schemas.project import ProjectCreate

    home_dir = tmp_path / 'home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    monkeypatch.setattr('ms_agent.config.skills_manager.global_standard_skills_tree',
                        lambda: tmp_path / 'missing-standard')
    monkeypatch.setattr('ms_agent.skill.catalog.BUILTIN_SKILLS_DIR', tmp_path / 'missing-builtins')
    monkeypatch.setattr('ms_agent.skill.catalog.USER_SKILLS_DIR', tmp_path / 'missing-user')
    bootstrap()

    def idle_watch(*_args, **kwargs):
        yield set()
        kwargs['stop_event'].wait()

    tracker = SkillChangeTracker() if native else SkillChangeTracker(watch_fn=idle_watch)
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
            assert scope not in index._snapshots
            assert not any(key[0] == scope for key in index._loaders)
            assert tracker._states['global'] is global_state
        assert set(tracker._states) == {'global'}
    finally:
        index.stop()


@pytest.mark.parametrize('entry', ['scope', 'runtime'])
@pytest.mark.parametrize('warm', [False, True])
@pytest.mark.parametrize('release', [False, True])
def test_started_snapshot_cannot_recreate_deleted_project(
        tmp_path, monkeypatch, entry, warm, release):
    from app.backends.ms_agent import projects
    from ms_agent.skill.management.models import SkillManagementError

    home_dir = tmp_path / 'home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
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

    def read():
        if entry == 'scope':
            return index.snapshot(scope, project.path)
        return index.runtime_snapshot(project.id, project.path)

    try:
        if warm:
            index.runtime_snapshot(project.id, project.path)
        monkeypatch.setattr(index, '_read_snapshot', paused_read)
        with ThreadPoolExecutor(max_workers=1) as pool:
            reading = pool.submit(read)
            try:
                assert started.wait(5)
                acquired = index._lock.acquire(blocking=False)
                if acquired:
                    index._lock.release()
                assert acquired, 'snapshot waited with the index lock held'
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
        if release:
            assert scope not in index._snapshots
            assert scope not in index._tracker._roots
            assert f'runtime:{project.id}' not in index._tracker._roots
    finally:
        resume.set()
        index.stop()


@pytest.mark.parametrize('warm', [False, True])
@pytest.mark.parametrize('release_prefix', ['project', 'runtime'])
@pytest.mark.parametrize('phase', [
    'scope-read', 'runtime-global-read', 'runtime-project-read', 'runtime-source',
])
def test_release_rejects_inflight_project_and_runtime_snapshots(
        tmp_path, monkeypatch, phase, release_prefix, warm):
    from ms_agent.project import ProjectManager

    home_dir = tmp_path / 'home'
    _make_skill(home_dir / 'skills', 'global-skill')
    external = tmp_path / 'external'
    _make_skill(external / '.ms_agent/skills', 'alpha')
    other_dir = tmp_path / 'other'
    _make_skill(other_dir / '.ms_agent/skills', 'other-skill')
    source = _make_skill(tmp_path / 'yaml-skills', 'beta')
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    monkeypatch.setattr('ms_agent.skill.catalog.BUILTIN_SKILLS_DIR',
                        tmp_path / 'missing-builtins')
    monkeypatch.setattr('ms_agent.skill.catalog.USER_SKILLS_DIR',
                        tmp_path / 'missing-user')
    manager = ProjectManager(str(home_dir), auto_initialize=False)
    project = manager.open_folder(str(external))
    other = manager.open_folder(str(other_dir))
    config = SimpleNamespace(sources=[SimpleNamespace(
        type='local', path=str(source.parent), enabled=True)], auto_discover=False)

    def idle_watch(*_args, **kwargs):
        yield set()
        kwargs['stop_event'].wait()

    tracker = SkillChangeTracker(watch_fn=idle_watch)
    index = SkillIndex(tracker)
    scope, runtime_scope = f'project:{project.id}', f'runtime:{project.id}'
    waiting, proceed, released = (threading.Event() for _ in range(3))
    worker_id = []
    late_registrations = []
    original_read = index.read_scope
    original_sources = index._runtime_source_state
    original_register = tracker.register

    @contextmanager
    def paused_read(value, project_path=None):
        pause_scope = 'global' if phase == 'runtime-global-read' else scope
        if (phase != 'runtime-source' and value == pause_scope and worker_id
                and threading.get_ident() == worker_id[0]):
            waiting.set()
            assert proceed.wait(5)
        with original_read(value, project_path) as inputs:
            yield inputs

    def paused_sources(*args):
        if phase == 'runtime-source' and worker_id:
            waiting.set()
            assert proceed.wait(5)
        return original_sources(*args)

    def observed_register(value, roots):
        if released.is_set():
            late_registrations.append(value)
        return original_register(value, roots)

    def read():
        worker_id.append(threading.get_ident())
        if phase == 'scope-read':
            return index.snapshot(scope, str(external))
        return index.runtime_snapshot(project.id, str(external), config)

    try:
        index.runtime_snapshot(other.id, str(other_dir), config)
        other_snapshot = index._snapshots[f'project:{other.id}']
        preserved = dict(tracker._states)
        old_states = []
        if warm:
            index.runtime_snapshot(project.id, str(external), config)
            old_states = [tracker._states[scope], tracker._states[runtime_scope]]
        monkeypatch.setattr(index, 'read_scope', paused_read)
        monkeypatch.setattr(index, '_runtime_source_state', paused_sources)
        monkeypatch.setattr(tracker, 'register', observed_register)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(read)
            try:
                assert waiting.wait(2)
                acquired = index._lock.acquire(blocking=False)
                if acquired:
                    index._lock.release()
                assert acquired, 'snapshot held index while waiting outside SDK gates'
                manager.delete(project.id)
                # Resume before the second delete release: either scope alone
                # must invalidate the shared identity and clean both watchers.
                index.release(f'{release_prefix}:{project.id}')
                released.set()
                assert external.is_dir(), 'deletion must leave external skills intact'
                assert scope not in tracker._states and runtime_scope not in tracker._states
                assert scope not in index._snapshots
                assert not any(key[0] in {scope, runtime_scope} for key in index._loaders)
                assert all(not state.thread.is_alive() for state in old_states)
                # Calls beginning after release cannot treat a surviving
                # external directory as a live project, for either entry point.
                with pytest.raises(RuntimeError, match='no matching live project'):
                    index.snapshot(scope, str(external))
                with pytest.raises(RuntimeError, match='no matching live project'):
                    index.runtime_snapshot(project.id, str(external), config)
            finally:
                proceed.set()
            with pytest.raises(RuntimeError, match='released during snapshot'):
                future.result(timeout=4)

        assert not set(late_registrations) & {scope, runtime_scope}
        assert scope not in tracker._states and runtime_scope not in tracker._states
        assert scope not in index._snapshots
        assert not any(key[0] in {scope, runtime_scope} for key in index._loaders)
        assert all(tracker._states[value] is state for value, state in preserved.items())
        assert index._snapshots[f'project:{other.id}'] is other_snapshot
        assert [row[0] for row in index.snapshot('global').rows] == ['global-skill']
        assert index.runtime_snapshot(other.id, str(other_dir), config).token
        index.release(f'{"runtime" if release_prefix == "project" else "project"}:{project.id}')
    finally:
        proceed.set()
        index.stop()


@pytest.mark.parametrize('release_prefix', ['project', 'runtime'])
@pytest.mark.parametrize('reopen', [False, True])
def test_released_scope_can_reactivate_only_a_matching_live_project(
        tmp_path, monkeypatch, release_prefix, reopen):
    from ms_agent.project import ProjectManager

    home_dir = tmp_path / 'home'
    _make_skill(home_dir / 'skills', 'global-skill')
    external = tmp_path / 'external'
    _make_skill(external / '.ms_agent/skills', 'alpha')
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    manager = ProjectManager(str(home_dir), auto_initialize=False)
    project = manager.open_folder(str(external))
    tracker = _StaticTracker()
    index = SkillIndex(tracker)
    scope, runtime_scope = f'project:{project.id}', f'runtime:{project.id}'
    try:
        before = index.runtime_snapshot(project.id, str(external))
        cached = index._snapshots[scope]
        global_snapshot = index.snapshot('global')
        if reopen:
            manager.delete(project.id)
        index.release(f'{release_prefix}:{project.id}')
        assert scope not in tracker._roots and runtime_scope not in tracker._roots
        assert index.snapshot('global') is global_snapshot
        if reopen:
            with pytest.raises(RuntimeError, match='no matching live project'):
                index.runtime_snapshot(project.id, str(external))
            assert manager.open_folder(str(external)).id == project.id
        with pytest.raises(RuntimeError, match='no matching live project'):
            index.snapshot(scope, str(tmp_path / 'wrong-project'))
        after = index.runtime_snapshot(project.id, str(external))
        fresh = index.snapshot(scope, str(external))
        assert fresh.trusted and after.trusted
        assert fresh is not cached and fresh.token != cached.token
        assert after.token != before.token
        assert fresh.find('alpha') is not None
        assert scope in tracker._roots and runtime_scope in tracker._roots
        assert index.snapshot('global') is global_snapshot
    finally:
        index.stop()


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
    home_dir = tmp_path / "home"
    project_dir = tmp_path / "project"
    source = _make_skill(tmp_path / "yaml-skills", "alpha")
    project_dir.mkdir()
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    project = skill_index_module.pm().open_folder(str(project_dir))
    monkeypatch.setattr(skill_index_module, "home", lambda: str(home_dir))

    from ms_agent.skill import catalog as catalog_module

    monkeypatch.setattr(
        catalog_module, "BUILTIN_SKILLS_DIR", tmp_path / "missing-builtins"
    )
    monkeypatch.setattr(
        catalog_module, "USER_SKILLS_DIR", tmp_path / "missing-user-skills"
    )
    config = SimpleNamespace(
        sources=[
            SimpleNamespace(
                type="local",
                path=str(source.parent),
                enabled=True,
            )
        ],
        auto_discover=False,
    )
    backends = []
    paths = set()
    original_notify = watchfiles_main.RustNotify
    original_prepare = watchfiles_main._prep_changes

    def _observe_notify(*args, **kwargs):
        watcher = original_notify(*args, **kwargs)
        backends.append(repr(watcher))
        return watcher

    def _observe_changes(*args, **kwargs):
        changes = original_prepare(*args, **kwargs)
        paths.update(path for _change, path in changes)
        return changes

    monkeypatch.setattr(watchfiles_main, "RustNotify", _observe_notify)
    monkeypatch.setattr(watchfiles_main, "_prep_changes", _observe_changes)
    tracker = SkillChangeTracker()
    index = SkillIndex(tracker)
    try:
        first = index.runtime_snapshot(project.id, str(project_dir), config)
        initial = tracker.snapshot(f"runtime:{project.id}")
        assert initial.ready
        assert not first.trusted or not initial.fail_safe
        backend = (
            "Poll(" if watchfiles_main._default_force_polling(None) else "Recommended("
        )
        assert backends and all(backend in value for value in backends)

        reference = source / "reference.md"
        reference.write_text("changed", encoding="utf-8")
        changed = _wait_for_scope_generation(
            tracker, f"runtime:{project.id}", initial.generation,
            received=lambda: str(reference.resolve()) in paths,
        )
        second = index.runtime_snapshot(project.id, str(project_dir), config)

        assert not changed.fail_safe
        assert second.trusted
        assert second.token != first.token
    finally:
        index.stop()


def test_unverified_runtime_watch_keeps_full_sync_for_unchanged_tokens(tmp_path, monkeypatch):
    from app.backends.ms_agent import chat
    from ms_agent.skill import catalog
    from ms_agent.tui import managed_config

    home_dir = tmp_path / "home"
    project_dir = tmp_path / "project"
    source = _make_skill(tmp_path / "yaml-skills", "alpha")
    project_dir.mkdir()
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    project = skill_index_module.pm().open_folder(str(project_dir))
    monkeypatch.setattr(skill_index_module, "home", lambda: str(home_dir))
    monkeypatch.setattr(catalog, "BUILTIN_SKILLS_DIR", tmp_path / "missing-builtins")
    monkeypatch.setattr(catalog, "USER_SKILLS_DIR", tmp_path / "missing-user-skills")
    monkeypatch.setattr(managed_config, "merge_skills_into_config", lambda *_args: None)
    config = SimpleNamespace(sources=[SimpleNamespace(type="local", path=str(source.parent),
                                                      enabled=True)], auto_discover=False)

    def idle_watch(*_args, **kwargs):
        yield set()
        kwargs["stop_event"].wait()

    tracker = SkillChangeTracker(watch_fn=idle_watch)
    index = SkillIndex(tracker)
    monkeypatch.setattr(skill_index_module, "skill_index", index)
    forced = []
    runtime = SimpleNamespace(agent=SimpleNamespace(
        config=SimpleNamespace(skills=config),
        _skill_runtime=SimpleNamespace(sync_with_config=lambda _config, force:
                                       forced.append(force))))
    try:
        chat._sync_runtime_skills(runtime, project)
        first = runtime.agent._webui_skill_sync_token
        (source / "reference.md").write_text("changed", encoding="utf-8")
        chat._sync_runtime_skills(runtime, project)
        assert runtime.agent._webui_skill_sync_token == first
        assert tracker.snapshot(f"runtime:{project.id}").fail_safe
        assert forced == [True, True]
    finally:
        index.stop()


def test_remote_runtime_source_keeps_legacy_full_sync_mode(tmp_path, monkeypatch):
    home_dir = tmp_path / "home"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    project = skill_index_module.pm().open_folder(str(project_dir))
    monkeypatch.setattr(skill_index_module, "home", lambda: str(home_dir))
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


@pytest.mark.parametrize('layout', ['global', 'project-new', 'project-legacy'])
@pytest.mark.parametrize('initially_present', [False, True])
def test_snapshot_waits_for_content_without_holding_index(
        tmp_path, monkeypatch, layout, initially_present):
    from ms_agent.project import manager as project_manager_module
    from ms_agent.skill.management import usage

    home_dir = tmp_path / 'home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    project_path = None if layout == 'global' else str(tmp_path / 'project')
    project = (skill_index_module.pm().open_folder(project_path)
               if project_path is not None else None)
    scope = 'global' if project is None else f'project:{project.id}'
    tree = (home_dir / 'skills' if project_path is None else
            Path(project_path) / ('.ms-agent' if layout == 'project-legacy'
                                  else '.ms_agent') / 'skills')
    # Legacy selection requires an existing legacy tree. The missing/new case
    # uses the modern destination, as the SDK does before its first install.
    if layout == 'project-legacy' and not initially_present:
        tree.mkdir(parents=True)
    if initially_present:
        _make_skill(tree, 'old')
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    index = SkillIndex(_StaticTracker())
    index.snapshot(scope, project_path)
    holding, waiting, proceed = (threading.Event() for _ in range(3))
    reader_id = []
    original_lock = usage.file_lock

    @contextmanager
    def observed_lock(resource):
        # skill_read sorts both possible project-layout gates; the reader
        # can block on the other layout before reaching the active tree.
        if (reader_id and threading.get_ident() == reader_id[0]
                and Path(resource).name in ('content-gate', 'project-skill-lifecycle')):
            waiting.set()
        with original_lock(resource, timeout=5):
            yield

    monkeypatch.setattr(usage, 'file_lock', observed_lock)
    monkeypatch.setattr(project_manager_module, 'file_lock', observed_lock)

    def mutate():
        # Mirrors coordinated_mutation: all source gates precede the target
        # mutation gate, then inner legacy invalidation/discovery takes index.
        with index.read_scope(scope, project_path):
            with usage.skill_mutation(tree):
                if tree.exists():
                    tree.rename(tree.with_name('old-tree'))
                holding.set()
                assert proceed.wait(5)
                _make_skill(tree, 'new')
                index.invalidate(scope)
                inner = index.snapshot(scope, project_path)
                assert [row[0] for row in inner.rows] == ['new']
                return inner

    def read():
        reader_id.append(threading.get_ident())
        return index.snapshot(scope, project_path)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            mutation = pool.submit(mutate)
            assert holding.wait(2)
            snapshot = pool.submit(read)
            try:
                assert waiting.wait(2), 'snapshot skipped a missing live-tree gate'
                acquired = index._lock.acquire(blocking=False)
                if acquired:
                    index._lock.release()
                assert acquired, 'snapshot held index while waiting for content'
                assert not snapshot.done()
            finally:
                proceed.set()
            inner = mutation.result(timeout=4)
            assert snapshot.result(timeout=4) is inner
    finally:
        proceed.set()
        index.stop()


@pytest.mark.parametrize('layout', ['global', 'modern', 'legacy'])
def test_install_and_index_share_real_multisource_gate_order(
        tmp_path, monkeypatch, layout):
    import asyncio
    import shutil
    from ms_agent.skill.management import (ManagedSource,
                                           SkillManagementService, SkillScope)
    from ms_agent.skill.management import usage

    home_dir = tmp_path / 'm-home'
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    project_path = None if layout == 'global' else str(tmp_path / 'm-project')
    project = (skill_index_module.pm().open_folder(project_path)
               if project_path is not None else None)
    scope = SkillScope(project_path)
    scope_id = 'global' if project is None else f'project:{project.id}'
    if layout == 'legacy':
        (Path(project_path) / '.ms-agent/skills').mkdir(parents=True)
    source_a = tmp_path / 'a/.ms_agent/skills'
    source_z = tmp_path / 'z/.ms-agent/skills'
    _make_skill(source_a / 'group', 'alpha')
    _make_skill(source_z, 'zeta')
    upstream = tmp_path / 'upstream'
    _make_skill(upstream, 'installed')
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    monkeypatch.setattr(
        'ms_agent.config.skills_manager.global_standard_skills_tree',
        lambda: tmp_path / 'missing-standard')

    class Provider:
        async def resolve(self, _source):
            return ManagedSource('github', 'owner/skills', 'main', 'a' * 40)

        async def materialize(self, _source, destination):
            shutil.copytree(upstream, destination)
            return destination

    service = SkillManagementService(str(home_dir), Provider())
    for source in (source_a / 'group', source_z):
        service.config.add_source(str(source),
                                  scope='global' if project_path is None else 'project',
                                  project_path=project_path)

    async def prepare():
        preview = await service.inspect_source(scope, 'source')
        return await service.prepare_install(scope, preview.id,
                                             [preview.candidates[0].id])

    plan = asyncio.run(prepare())
    index = SkillIndex(_StaticTracker())
    waiting = threading.Event()
    writer_id = []
    original_lock = usage.file_lock

    @contextmanager
    def observed_lock(resource):
        if (writer_id and threading.get_ident() == writer_id[0]
                and Path(resource) == usage._gate(source_a)):
            waiting.set()
        with original_lock(resource, timeout=2):
            yield

    def apply():
        writer_id.append(threading.get_ident())
        return service._apply_item(plan.id, plan.items[0].id, 'abort',
                                   'install', False)

    monkeypatch.setattr(usage, 'file_lock', observed_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            # A reader owning A must still be able to acquire B while the
            # installer waits for A, never holding B and waiting backwards.
            with original_lock(usage._gate(source_a)):
                future = pool.submit(apply)
                assert waiting.wait(2)
                before = index.snapshot(scope_id, project_path)
                assert [row[0] for row in before.rows] == ['alpha', 'zeta']
                assert not future.done()
            result = future.result(5)
        assert result.status == 'succeeded', result
        after = index.snapshot(scope_id, project_path)
        assert [row[0] for row in after.rows] == ['installed', 'alpha', 'zeta']
    finally:
        index.stop()


@pytest.mark.parametrize('parent_name', ['.agents', 'ordinary'])
def test_index_reads_ordinary_readonly_skills_without_creating_state(
        tmp_path, monkeypatch, parent_name):
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management import usage

    home_dir = tmp_path / 'home'
    parent = tmp_path / parent_name
    tree = parent / 'skills'
    _make_skill(tree, 'ordinary')
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    monkeypatch.setattr(
        'ms_agent.config.skills_manager.global_standard_skills_tree',
        lambda: tree if parent_name == '.agents' else tmp_path / 'missing')
    if parent_name != '.agents':
        SkillsConfigManager(str(home_dir)).add_source(str(tree))
    before = set(parent.rglob('*'))
    original_lock = usage.file_lock

    @contextmanager
    def readonly_lock(resource):
        assert parent not in Path(resource).parents, 'ordinary source was gated'
        with original_lock(resource):
            yield

    monkeypatch.setattr(usage, 'file_lock', readonly_lock)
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


def test_snapshot_rechecks_new_configured_source_before_index(tmp_path, monkeypatch):
    from ms_agent.config.skills_manager import SkillsConfigManager
    from ms_agent.skill.management import usage

    home_dir = tmp_path / 'home'
    extra = tmp_path / 'extra/.ms_agent/skills'
    _make_skill(extra, 'extra')
    monkeypatch.setenv('MS_AGENT_HOME', str(home_dir))
    monkeypatch.setattr(skill_index_module, 'home', lambda: str(home_dir))
    index = SkillIndex(_StaticTracker())
    original_read = usage.skill_read
    calls = []

    @contextmanager
    def add_source_while_acquiring(trees):
        calls.append(set(trees))
        with original_read(trees):
            if len(calls) == 1:
                SkillsConfigManager(str(home_dir)).add_source(str(extra))
            yield

    monkeypatch.setattr(usage, 'skill_read', add_source_while_acquiring)
    try:
        snapshot = index.snapshot('global')
        assert [row[0] for row in snapshot.rows] == ['extra']
        assert extra.resolve() not in calls[0]
        assert extra.resolve() in calls[1]
        # The SDK loader's own skill_read is nested, never a new gate under
        # index. Its exact managed ancestor must be included in our outer set.
        assert calls[-1] <= calls[1]
    finally:
        index.stop()
