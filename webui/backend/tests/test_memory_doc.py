"""File-backend memory as ONE markdown document.

With ``memory_backend="file"`` memory is a single MEMORY.md that the agent
reads, so the UI previews/edits it as a document rather than as separate items.
The document and item APIs are two views of the SAME store. The vector backend
has no such file and must reject the document API.
"""
import asyncio

import pytest

from app.backends.errors import BadRequest
from app.backends.ms_agent import memory as M
from app.backends.ms_agent import projects as P
from app.schemas.memory import MemoryDocUpdate, MemoryItemCreate
from app.schemas.project import ProjectCreate


@pytest.fixture
def file_project():
    proj = P.create_project(
        ProjectCreate(name="doc-test", memory_enabled=True,
                      memory_backend="file"))
    yield proj
    P.delete_project(proj.id)


@pytest.fixture
def vector_project():
    proj = P.create_project(
        ProjectCreate(name="doc-test-vec", memory_enabled=True,
                      memory_backend="vector"))
    yield proj
    P.delete_project(proj.id)


def test_empty_document_on_a_fresh_project(file_project):
    assert M.get_doc(file_project.id).content == ""


def test_document_roundtrip(file_project):
    md = "# Project memory\n\n- prefers Chinese\n- keep it short\n"
    saved = M.put_doc(file_project.id, MemoryDocUpdate(content=md))
    assert "prefers Chinese" in saved.content
    assert M.get_doc(file_project.id).content == saved.content


def test_document_and_items_share_one_store(file_project):
    """An item added the old way shows up in the document, and document lines
    show up as items — they are the same MEMORY.md."""
    M.create_item(file_project.id, MemoryItemCreate(content="likes brevity"))
    assert "likes brevity" in M.get_doc(file_project.id).content

    M.put_doc(file_project.id, MemoryDocUpdate(content="- written as a doc\n"))
    contents = [i.content for i in asyncio.run(M.list_items(file_project.id))]
    assert "- written as a doc" in contents


def test_document_conflict_preserves_external_content(file_project):
    from app.backends.errors import Conflict

    baseline = M.put_doc(file_project.id, MemoryDocUpdate(content="original")).content
    M.create_item(file_project.id, MemoryItemCreate(content="external note"))
    latest = M.get_doc(file_project.id).content
    with pytest.raises(Conflict):
        M.put_doc(file_project.id, MemoryDocUpdate(
            content="draft", expected_content=baseline))
    assert M.get_doc(file_project.id).content == latest
    saved = M.put_doc(file_project.id, MemoryDocUpdate(
        content="draft", expected_content=latest))
    assert saved.content == "draft\n"


def test_document_conflict_detects_in_place_external_edit(file_project):
    from app.backends.errors import Conflict

    baseline = M.put_doc(file_project.id, MemoryDocUpdate(content="original")).content
    storage = M._storage(M._guard(file_project.id))
    storage.memory_path.write_text("external\n", encoding="utf-8")
    with pytest.raises(Conflict):
        M.put_doc(file_project.id, MemoryDocUpdate(
            content="draft", expected_content=baseline))
    assert storage.memory_path.read_text(encoding="utf-8") == "external\n"


@pytest.mark.parametrize("transport", ["sdk", "http"])
@pytest.mark.parametrize("interrupted", [False, True], ids=["commit", "interrupt"])
def test_memory_http_cas_excludes_workspace_write(
        file_project, tmp_path, monkeypatch, transport, interrupted):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from pathlib import Path
    from threading import Event, get_ident

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ms_agent.memory.unified.storage import file_storage as storage_mod
    from ms_agent.project.workspace import Workspace
    from ms_agent.skill.management import usage

    from app.api.memory import router as memory_router
    from app.api.workspace import router as workspace_router
    from app.core.envelope import register_exception_handlers

    monkeypatch.setattr(usage, "_admission_directory",
                        lambda: tmp_path / "admission")
    pid = file_project.id
    baseline = M.put_doc(pid, MemoryDocUpdate(content="original")).content
    path = M._storage(M._guard(pid)).memory_path
    sdk = Workspace(file_project.local_path)
    relative = str(path.relative_to(sdk.root))
    read, release, attempted, excluded, committed, aborted = (
        Event() for _ in range(6))
    reader_thread = []
    original_read = storage_mod.FileMemoryStorage._read
    original_write = storage_mod.atomic_write_text
    original_lock = usage.file_lock

    def paused_read(storage):
        value = original_read(storage)
        if storage.memory_path == path and not read.is_set():
            reader_thread.append(get_ident())
            read.set()
            assert release.wait(5)
            if interrupted:
                aborted.set()
                raise InterruptedError("interrupted before memory CAS commit")
        return value

    def observed_write(target, *args, **kwargs):
        result = original_write(target, *args, **kwargs)
        if target == path:
            committed.set()
        return result

    @contextmanager
    def observed_lock(resource, **kwargs):
        is_writer = (read.is_set() and not attempted.is_set()
                     and get_ident() != reader_thread[0]
                     and Path(resource).parent == usage._admission_directory())
        if is_writer:
            try:
                with original_lock(resource, timeout=0):
                    pass
            except TimeoutError:
                excluded.set()
            attempted.set()
        with original_lock(resource, **kwargs):
            if is_writer:
                assert committed.is_set() or aborted.is_set()
            yield

    monkeypatch.setattr(storage_mod.FileMemoryStorage, "_read", paused_read)
    monkeypatch.setattr(storage_mod, "atomic_write_text", observed_write)
    monkeypatch.setattr(usage, "file_lock", observed_lock)
    app = FastAPI()
    app.include_router(memory_router)
    app.include_router(workspace_router)
    register_exception_handlers(app)
    with TestClient(app) as client:
        def save(content, expected):
            return client.put(f"/api/projects/{pid}/memory/doc", json={
                "content": content, "expected_content": expected,
            })

        def external_write():
            if transport == "sdk":
                return sdk.write_file(relative, "external\n")
            expected = baseline if interrupted else "draft\n"
            response = client.put(
                f"/api/projects/{pid}/workspace/files/{relative}", json={
                    "content": "external\n",
                    "expected_version": hashlib.sha256(expected.encode()).hexdigest(),
                })
            assert response.status_code == 200, response.text

        with ThreadPoolExecutor(max_workers=2) as pool:
            saving = pool.submit(save, "draft", baseline)
            try:
                assert read.wait(5)
                external = pool.submit(external_write)
                assert attempted.wait(5)
                assert excluded.is_set()
                assert not external.done()
                assert path.read_text(encoding="utf-8") == baseline
            finally:
                release.set()
            if interrupted:
                with pytest.raises(InterruptedError):
                    saving.result(timeout=5)
                assert not committed.is_set()
            else:
                response = saving.result(timeout=5)
                assert response.status_code == 200, response.text
                assert committed.is_set()
            external.result(timeout=5)

        assert M.get_doc(pid).content == "external\n"
        for stale in (baseline, "draft\n"):
            assert save("retry", stale).status_code == 409
            assert path.read_text(encoding="utf-8") == "external\n"
        assert save("retry", "external\n").status_code == 200
        assert M.get_doc(pid).content == "retry\n"


def test_clearing_the_document_is_allowed(file_project):
    M.put_doc(file_project.id, MemoryDocUpdate(content="- something\n"))
    assert M.put_doc(file_project.id, MemoryDocUpdate(content="")).content == ""


def test_document_api_rejects_vector_backend(vector_project):
    with pytest.raises(BadRequest):
        M.get_doc(vector_project.id)
    with pytest.raises(BadRequest):
        M.put_doc(vector_project.id, MemoryDocUpdate(content="x"))


def test_vector_memories_are_read_only_apart_from_deletion(vector_project):
    """Vector entries come from the agent's fact extraction during conversation,
    so the UI only offers removal — creating/editing by hand is refused."""
    from app.schemas.memory import MemoryItemCreate, MemoryItemUpdate

    with pytest.raises(BadRequest):
        M.create_item(vector_project.id, MemoryItemCreate(content="manual note"))
    with pytest.raises(BadRequest):
        M.update_item(vector_project.id, "mem_whatever",
                      MemoryItemUpdate(content="edited"))


def test_file_memories_stay_writable(file_project):
    """The file backend is the editable one — the guard must not leak to it."""
    from app.schemas.memory import MemoryItemCreate

    item = M.create_item(file_project.id, MemoryItemCreate(content="a note"))
    assert item.content == "a note"
