"""Memory-backend lock: the choice freezes once memory has been enabled.

The backend decides the on-disk storage layout, so switching it after storage
went live would orphan whatever is already there. Toggling ``memory_enabled``
itself stays free — only the backend is frozen, and the lock must survive the
user turning memory back off.
"""
from threading import Event
from types import SimpleNamespace

import pytest

from ms_agent.personalization import PersonalizationSettings

from app.backends.errors import BadRequest
from app.backends.ms_agent import projects as P, sidecar
from app.schemas.project import MEMORY_MODEL_FIELDS, ProjectCreate, ProjectUpdate


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))


@pytest.fixture
def unlocked_project():
    """A project created with memory OFF — backend still switchable."""
    proj = P.create_project(
        ProjectCreate(name="lock-test", memory_enabled=False,
                      memory_backend="file"))
    yield proj
    P.delete_project(proj.id)


def test_backend_unlocked_while_memory_never_enabled(unlocked_project):
    assert unlocked_project.memory_enabled is False
    assert unlocked_project.memory_backend_locked is False

    got = P.update_project(unlocked_project.id,
                           ProjectUpdate(memory_backend="vector"))
    assert got.memory_backend == "vector"
    assert got.memory_backend_locked is False


def test_enabling_memory_locks_the_backend(unlocked_project):
    got = P.update_project(unlocked_project.id,
                           ProjectUpdate(memory_enabled=True))
    assert got.memory_backend_locked is True


def test_lock_survives_disabling_memory_again(unlocked_project):
    """The rule that motivates a sticky flag rather than reading
    ``memory_enabled``: storage exists from the first enable onwards."""
    P.update_project(unlocked_project.id, ProjectUpdate(memory_enabled=True))
    got = P.update_project(unlocked_project.id,
                           ProjectUpdate(memory_enabled=False))
    assert got.memory_enabled is False
    assert got.memory_backend_locked is True


def test_changing_locked_backend_is_rejected(unlocked_project):
    P.update_project(unlocked_project.id, ProjectUpdate(memory_enabled=True))
    with pytest.raises(BadRequest):
        P.update_project(unlocked_project.id,
                         ProjectUpdate(memory_backend="vector"))


def test_resending_same_locked_backend_is_tolerated(unlocked_project):
    """The edit form submits the whole shape; an unchanged value must not 400."""
    P.update_project(unlocked_project.id, ProjectUpdate(memory_enabled=True))
    got = P.update_project(unlocked_project.id,
                           ProjectUpdate(memory_backend="file",
                                         memory_enabled=True))
    assert got.memory_backend == "file"


def test_created_with_memory_on_is_locked_immediately():
    proj = P.create_project(
        ProjectCreate(name="lock-test-on", memory_enabled=True,
                      memory_backend="vector"))
    try:
        assert proj.memory_backend == "vector"
        assert proj.memory_backend_locked is True
        with pytest.raises(BadRequest):
            P.update_project(proj.id, ProjectUpdate(memory_backend="file"))
    finally:
        P.delete_project(proj.id)


def test_project_path_cannot_be_changed_after_creation(unlocked_project):
    """The directory IS the project's identity and holds all of its data; the
    SDK's update() only rewrites the field, nothing moves on disk."""
    with pytest.raises(BadRequest):
        P.update_project(unlocked_project.id,
                         ProjectUpdate(local_path="/tmp/somewhere-else"))


def test_resending_same_project_path_is_tolerated(unlocked_project):
    """The edit form submits the whole shape; an unchanged path must not 400."""
    got = P.update_project(
        unlocked_project.id,
        ProjectUpdate(local_path=unlocked_project.local_path, name="renamed"))
    assert got.name == "renamed"
    assert got.local_path == unlocked_project.local_path


def test_reopening_folder_keeps_existing_project_settings(tmp_path, monkeypatch):
    monkeypatch.setenv('MS_AGENT_HOME', str(tmp_path / 'home'))
    folder = tmp_path / 'existing-folder'
    folder.mkdir()
    first = P.create_project(ProjectCreate(name='original', local_path=str(folder)))
    P.update_project(first.id, ProjectUpdate(description='keep me', permission_mode='auto',
                                             memory_llm_model='chosen', memory_recall_top_k=7))
    second = P.create_project(ProjectCreate(name='reopened', local_path=str(folder)))
    assert second.id == first.id and second.name == 'original'
    assert second.description == 'keep me'
    assert second.memory_llm_model == 'chosen' and second.memory_recall_top_k == 7
    assert second.permission_mode == 'auto'


def test_partial_memory_model_updates_preserve_other_fields(unlocked_project):
    P.update_project(unlocked_project.id, ProjectUpdate(memory_llm_provider_id='first',
                                                        memory_llm_model='M1', memory_recall_top_k=5))
    got = P.update_project(unlocked_project.id, ProjectUpdate(memory_recall_top_k=9))
    assert got.memory_llm_model == 'M1' and got.memory_llm_provider_id == 'first'
    assert got.memory_recall_top_k == 9
    got = P.update_project(unlocked_project.id, ProjectUpdate(memory_llm_model=None))
    assert got.memory_llm_model is None and got.memory_recall_top_k == 9


@pytest.mark.asyncio
async def test_memory_update_and_runtime_creation_do_not_reverse_locks(unlocked_project, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from app.backends.ms_agent import runtime
    from ms_agent.utils.file_lock import file_lock

    pid = unlocked_project.id
    registry = runtime.RuntimeRegistry()
    registry._loop = asyncio.get_running_loop()
    registry._runtimes['session'] = SimpleNamespace(
        project=SimpleNamespace(id=pid), session=SimpleNamespace(id='session'),
        turn_lock=asyncio.Lock(), aclose=AsyncMock(),
    )
    monkeypatch.setattr(registry, '_release_project_memory', AsyncMock())
    monkeypatch.setattr(runtime, 'registry', registry)
    creating, persisted = asyncio.Event(), Event()
    original_save = P._save_project_update

    def save(project_id, body):
        result = original_save(project_id, body)
        persisted.set()
        return result

    monkeypatch.setattr(P, '_save_project_update', save)

    def prepare():
        assert persisted.wait(2)
        with file_lock(P.Path(P.home()) / 'projects', timeout=.5):
            return P.get_project(pid)

    async def start():
        async with registry._create_lock:
            creating.set()
            return await asyncio.to_thread(prepare)

    starting = asyncio.create_task(start())
    await creating.wait()
    updated, prepared = await asyncio.wait_for(asyncio.gather(
        asyncio.to_thread(P.update_project, pid, ProjectUpdate(memory_enabled=True)),
        starting,
    ), timeout=3)
    assert updated.memory_enabled is prepared.memory_enabled is True
    assert not registry._runtimes


def test_disabled_creation_ignores_requested_vector_models():
    PersonalizationSettings().update(memory_enabled=True, memory_backend='vector')
    proj = P.create_project(ProjectCreate(
        name='disabled-vector', memory_enabled=False, memory_backend='vector',
        memory_llm_provider_id='invalid-provider', memory_llm_model='bad-llm',
        memory_embed_mode='provider', memory_embed_provider_id='modelscope',
        memory_embed_model='unsloth/Qwen4-35B-A3B-GGUF', memory_recall_top_k=7))
    for got in (proj, P.get_project(proj.id)):
        assert got.memory_enabled is False
        assert got.memory_backend == 'file'
        assert got.memory_backend_locked is False
        assert got.memory_embed_mode == 'provider'
        assert all(getattr(got, key) is None for key in MEMORY_MODEL_FIELDS
                   if key != 'memory_embed_mode')
    assert sidecar.get('projects', proj.id)['memory_models'] == {}


def test_disabled_vector_project_keeps_models_when_reopened(tmp_path):
    folder = tmp_path / 'vector-folder'
    folder.mkdir()
    project = P.create_project(ProjectCreate(
        name='toggle-vector', local_path=str(folder), memory_enabled=True, memory_backend='vector',
        memory_llm_provider_id='zhipu', memory_llm_model='glm-5', memory_recall_top_k=7))
    disabled = P.update_project(project.id, ProjectUpdate(memory_enabled=False))
    reopened = P.create_project(ProjectCreate(
        name='reopened', local_path=str(folder), memory_enabled=False, memory_backend='file'))
    assert reopened == disabled
    assert not reopened.memory_enabled
    with pytest.raises(BadRequest):
        P.update_project(project.id, ProjectUpdate(memory_backend='file'))
    P.update_project(project.id, ProjectUpdate(memory_enabled=True))
    for current in (reopened, P.get_project(project.id)):
        assert current.memory_backend == 'vector' and current.memory_backend_locked
        assert current.memory_llm_model == 'glm-5'
        assert current.memory_recall_top_k == 7
