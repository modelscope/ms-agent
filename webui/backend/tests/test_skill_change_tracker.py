import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.backends.ms_agent.skill_change_tracker import SkillChangeTracker


def _wait_for_generation(tracker, scope: str, previous: int, timeout: float = 3.0,
                         *, until=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = tracker.snapshot(scope)
        if snapshot.generation > previous and (until is None or until(snapshot)):
            return snapshot
        time.sleep(0.02)
    raise AssertionError("skill watcher did not publish the filesystem change")


def _idle_watch(*_args, **kwargs):
    yield set()
    kwargs["stop_event"].wait()


def test_visible_filter_ignores_only_hidden_paths_inside_the_root(tmp_path):
    root = (tmp_path / ".agents" / "skills").resolve()
    visible = SkillChangeTracker._visible_filter((root,))
    assert visible(1, str(root / "alpha" / "reference.md"))
    assert visible(3, str(root / "alpha" / "deleted.md"))
    assert not visible(1, str(root / "alpha" / ".cache" / "reference.md"))
    assert not visible(1, str(root / ".draft" / "reference.md"))
    assert not visible(1, str(root.parent / "elsewhere" / "reference.md"))


def test_visible_file_change_advances_scope_generation(tmp_path):
    tracker = SkillChangeTracker()
    try:
        initial = tracker.register("global", [tmp_path])
        assert initial.ready
        assert initial.fail_safe == (initial.events == 0)

        (tmp_path / "reference.md").write_text("changed", encoding="utf-8")
        changed = _wait_for_generation(tracker, "global", initial.generation)

        assert changed.events >= 1
        assert changed.batches >= 1
        assert not changed.fail_safe
        assert changed.error is None
    finally:
        tracker.stop_all()


def test_many_events_are_coalesced_into_bounded_dirty_state(tmp_path):
    tracker = SkillChangeTracker()
    try:
        initial = tracker.register("project:p", [tmp_path])
        for index in range(30):
            (tmp_path / f"file-{index}.txt").write_text(str(index), encoding="utf-8")

        # Wait until every write has been observed, not for a fixed window.
        settled = _wait_for_generation(
            tracker, "project:p", initial.generation, timeout=10,
            until=lambda snapshot: snapshot.events >= 30,
        )

        assert settled.batches >= 1
        # Dirty state advances once per coalesced batch, never per raw event.
        assert settled.generation - initial.generation == settled.batches - initial.batches
        # Relaxed bound: rapid writes must merge well below one batch per file.
        assert settled.batches <= 15
        assert not settled.fail_safe
    finally:
        tracker.stop_all()


def test_watcher_failure_enters_explicit_fail_safe(tmp_path):
    calls = 0

    def _broken_watch(*args, **kwargs):
        nonlocal calls
        calls += 1
        if False:
            yield set()
        raise RuntimeError("watch unavailable")

    tracker = SkillChangeTracker(watch_fn=_broken_watch)
    try:
        snapshot = tracker.register("global", [tmp_path])
        assert snapshot.ready
        assert snapshot.fail_safe
        assert "watch unavailable" in (snapshot.error or "")
        repeated = tracker.register("global", [tmp_path])
        assert repeated.fail_safe
        assert calls == 1
    finally:
        tracker.stop_all()


def test_timeout_yield_does_not_verify_event_delivery(tmp_path):
    tracker = SkillChangeTracker(watch_fn=_idle_watch)
    try:
        snapshot = tracker.register("global", [tmp_path])
        assert snapshot.ready
        assert snapshot.fail_safe
        assert snapshot.events == 0
        assert "unverified" in (snapshot.error or "")
        other = tracker.register("project:p", [tmp_path])
        tracker.mark_dirty("global")
        assert tracker.snapshot("global").fail_safe
        assert tracker.snapshot("project:p") == other
    finally:
        tracker.stop_all()


@pytest.mark.parametrize("has_event", [False, True])
def test_unexpected_watch_exit_enters_fail_safe(tmp_path, has_event):
    def _ended_watch(*args, **kwargs):
        yield {(1, str(tmp_path / "reference.md"))} if has_event else set()

    tracker = SkillChangeTracker(watch_fn=_ended_watch)
    try:
        tracker.register("global", [tmp_path])
        tracker._states["global"].thread.join(timeout=1)
        snapshot = tracker.snapshot("global")
        assert snapshot.ready and snapshot.fail_safe
        assert "stopped unexpectedly" in (snapshot.error or "")
        assert snapshot.generation == 1 + int(has_event)
        assert tracker.register("global", [tmp_path]) == snapshot
    finally:
        tracker.stop_all()


def test_source_root_reconfiguration_restarts_scope(tmp_path):
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    tracker = SkillChangeTracker()
    try:
        first = tracker.register("global", [first_root])
        second = tracker.register("global", [second_root])

        assert second.ready
        assert second.fail_safe == (second.events == 0)
        assert second.generation > first.generation
        assert second.roots == (str(second_root.resolve()),)
    finally:
        tracker.stop_all()


def test_stopping_one_scope_joins_only_its_watcher(tmp_path):
    tracker = SkillChangeTracker(watch_fn=_idle_watch)
    try:
        tracker.register('project:deleted', [tmp_path])
        other = tracker.register('global', [tmp_path])
        state = tracker._states['project:deleted']
        global_state = tracker._states['global']
        tracker.stop('project:deleted')
        tracker.stop('project:deleted')
        assert state.stop_event.is_set()
        assert not state.thread.is_alive()
        assert 'project:deleted' not in tracker._states
        assert tracker.snapshot('global') == other
        assert global_state.thread.is_alive()
        tracker.register('project:deleted', [tmp_path])
        assert tracker._states['project:deleted'] is not state
    finally:
        tracker.stop_all()


def test_webui_mutation_marks_scope_dirty_without_a_watcher():
    tracker = SkillChangeTracker()
    try:
        first = tracker.snapshot("global")
        generation = tracker.mark_dirty("global")
        second = tracker.snapshot("global")

        assert generation == first.generation + 1
        assert second.generation == generation
        assert second.roots == ()
    finally:
        tracker.stop_all()


def test_process_exit_joins_shared_native_watchers(tmp_path):
    """A bare adapter user must not leave watchfiles in Python GC teardown."""
    backend = Path(__file__).resolve().parents[1]
    code = '''import atexit, json, sys, threading
from pathlib import Path
atexit.register(lambda: print(json.dumps([
    t.name for t in threading.enumerate() if t.name.startswith("skill-watch-")
])))
from app.backends.ms_agent.skill_change_tracker import skill_change_tracker
snapshot = skill_change_tracker.register("exit-check", [Path(sys.argv[1])])
assert snapshot.ready
assert snapshot.fail_safe == (snapshot.events == 0)
'''
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", code, str(tmp_path)],
        cwd=backend,
        env={**os.environ, "MS_AGENT_HOME": str(tmp_path / "home")},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("[]"), result.stdout
