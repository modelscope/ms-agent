"""Exercise sidebar reads against journals shared with other SDK clients."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from app.backends.ms_agent import common, sessions, sidecar


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setenv("MS_AGENT_HOME", str(tmp_path))
    projects = common.pm()
    projects.initialize()
    return common.sm_for(projects.get_default_project())


def test_session_summary_is_read_only_and_tracks_external_writes(manager):
    session = manager.create()
    path = manager.sessions_dir / session.id / f"{session.session_key}.jsonl"
    sidecar.put("sessions", session.id, {"preview": "from creation"})
    assert sessions.get_session(session.id).preview == "from creation"
    assert not path.exists()

    log = manager.get_session_log(session)
    log.append({"role": "user", "content": [{"type": "text", "text": "First line\nmore"}]})
    log.append({"role": "assistant", "content": "answer"})
    log.record_input_event({"input": {"input_id": "queued", "state": "pending"}})
    [row] = sessions.list_sessions()
    assert (row.title, row.preview, row.pending_status) == ("First line", "First line", "paused")
    assert manager.get(session.id).name == session.name

    # A second handle can deliver input without a second input_event.
    writer = manager.get_session_log(session)
    writer.append({"role": "user", "input_id": "queued",
                   "content": "<system-reminder>hidden</system-reminder>Next line\n[Attached files]\n- a"})
    writer.append({"role": "user", "content": "[Attached files]\n- b"})
    assert sessions.get_session(session.id).pending_status is None
    [row] = sessions.list_sessions()
    assert (row.title, row.preview) == ("First line", "Next line")

    # Atomic replacement with identical size and modification time.
    stat = path.stat()
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes().replace(b"Next line", b"New words"))
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(path)
    assert sessions.get_session(session.id).preview == "New words"
    path.write_bytes(b"")
    assert sessions.get_session(session.id).preview == "from creation"


def test_session_summary_uses_committed_history(manager):
    session = manager.create(name="My title")
    path = manager.sessions_dir / session.id / f"{session.session_key}.jsonl"
    rows = [
        {"seq": 0, "role": "user", "content": "x" * 130},
        {"seq": 1, "role": "user", "content": "sealed"},
        {"seq": 2, "_type": "context_resume", "seal_seqs": [1]},
        {"seq": 3, "_type": "compaction_event", "transaction_id": "c", "message_count": 1},
        {"seq": 4, "_compaction_id": "c", "role": "user", "content": "compacted"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows) + '{"seq":', encoding="utf-8")
    [row] = sessions.list_sessions()
    assert (row.title, row.preview) == ("My title", "x" * 120)
    with path.open("a", encoding="utf-8") as stream:
        stream.write('\n{"seq":5,"_type":"compaction_commit","transaction_id":"c",'
                     '"context_start":4,"context_end":4}\n')
    assert sessions.get_session(session.id).preview == "compacted"


def test_legacy_title_and_damaged_events_do_not_break_the_list(manager):
    session = manager.create()
    path = manager.sessions_dir / session.id / f"{session.session_key}.jsonl"
    path.write_text('{"role":"user","content":"Legacy first message"}\n')
    [row] = sessions.list_sessions()
    assert row.title == "Legacy first message"

    sidecar.put("sessions", session.id, {"preview": "fallback"})
    path.write_text('{"seq":1,"_type":"context_resume","seal_seqs":null}\n'
                    '{"seq":2,"_type":"input_event","input":{"input_id":"x","state":"pending"}}\n')
    [row] = sessions.list_sessions()
    assert (row.preview, row.pending_status) == ("fallback", "paused")
    path.write_text('{"seq":1,"_type":"input_event","input":{"unexpected":true}}\n'
                    '{"seq":2,"role":"user","content":"still visible"}\n')
    [row] = sessions.list_sessions()
    assert row.preview == "still visible"


def test_concurrent_lists_share_one_read_per_changed_journal(manager, monkeypatch):
    logs = [manager.get_session_log(manager.create()) for _ in range(2)]
    for log in logs:
        log.append({"role": "user", "content": "hello"})
    reads = []
    original = Path.open

    def counted(path, mode="r", *args, **kwargs):
        if path.suffix == ".jsonl" and "r" in mode:
            reads.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    barrier = Barrier(4)

    def sidebar(_):
        barrier.wait(timeout=5)
        return [item.preview for item in sessions.list_sessions()]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(sidebar, range(4))) == [["hello", "hello"]] * 4
    assert len(reads) == len(set(reads)) == 2
    sessions.list_sessions()
    assert len(reads) == 2
    logs[0].append({"role": "user", "content": "changed"})
    assert sorted(row.preview for row in sessions.list_sessions()) == ["changed", "hello"]
    assert len(reads) == 3


def test_large_list_keeps_recent_history_and_reads_one_metadata_snapshot(manager, monkeypatch):
    from app.backends.ms_agent.mapping import encode_model_id

    # Use a small limit to exercise overflow without thousands of files.
    monkeypatch.setattr(sessions, "_RECENT_HISTORY", 2)
    model_id = encode_model_id("legacy", "m1")
    for i in range(3):
        session = manager.create(name=f"fixture-{i}")
        manager.get_session_log(session).append({"role": "user", "content": f"message-{i}"})
        sidecar.put("sessions", session.id, {"model_id": model_id, "unread": True})

    reads = []
    original = Path.open

    def counted(path, mode="r", *args, **kwargs):
        if "r" in mode and (path.suffix == ".jsonl" or path.name == "webui_meta.json"):
            reads.append(path.name)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    rows = sessions.list_sessions()
    assert len(rows) == 3 and all(row.model_id == model_id and row.unread for row in rows)
    assert reads.count("webui_meta.json") == 1
    sidecar.merge("sessions", rows[0].id, {"unread": False})
    reads.clear()
    again = sessions.list_sessions()
    assert not again[0].unread and again[1:] == rows[1:]
    assert sorted(reads) == [f"session_{rows[-1].id}.jsonl", "webui_meta.json"]


def test_startup_only_migrates_incomplete_models_and_rechecks_the_session(manager, monkeypatch):
    from app.backends.ms_agent import session_models
    from app.backends.ms_agent.mapping import encode_model_id

    ready = manager.create(model_provider="current", model="m1",
                           reasoning_efforts={"current": {"m1": "auto"}})
    missing = manager.create()
    old = manager.create()
    incomplete = manager.create(model_provider="current", model="m2")
    deleted = manager.create()
    changed = manager.create()
    for item in (old, deleted, changed):
        sidecar.put("sessions", item.id, {"model_id": encode_model_id("legacy", "v1")})
    metadata = sidecar.section("sessions")
    original = manager.list
    snapshot = original()
    manager.delete(deleted.id)
    manager.update(changed.id, model_provider="other", model="new",
                   reasoning_efforts={"other": {"new": "auto"}})
    with monkeypatch.context() as patch:
        patch.setattr(manager, "list", lambda: snapshot)
        session_models.migrate_project_sessions(manager, metadata)
    assert manager.get(ready.id) == ready
    assert manager.get(missing.id) == missing
    assert manager.get(deleted.id) is None
    assert manager.get(changed.id).model_provider == "other"
    migrated = manager.get(old.id)
    assert (migrated.model_provider, migrated.model) == ("legacy", "v1")
    assert migrated.updated_at == old.updated_at
    assert manager.get(incomplete.id).reasoning_efforts == {"current": {"m2": "auto"}}
    # A second boot can skip the now-complete rows without opening the shared file.
    def unexpected():
        pytest.fail("complete rows must not reload shared metadata")

    monkeypatch.setattr(sidecar, "_load", unexpected)
    session_models.migrate_project_sessions(manager, metadata)
