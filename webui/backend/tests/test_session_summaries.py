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
