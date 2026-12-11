"""Memory-backend lock: the choice freezes once memory has been enabled.

The backend decides the on-disk storage layout, so switching it after storage
went live would orphan whatever is already there. Toggling ``memory_enabled``
itself stays free — only the backend is frozen, and the lock must survive the
user turning memory back off.
"""
import importlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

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


def test_permission_callbacks_follow_project_persistence_order(unlocked_project, monkeypatch):
    from app.backends.ms_agent import runtime

    pid = unlocked_project.id
    callbacks, applied = [], []
    registry = runtime.RuntimeRegistry()
    registry._loop = SimpleNamespace(call_soon_threadsafe=lambda *args: callbacks.append(args))
    registry._runtimes['session'] = SimpleNamespace(
        project=SimpleNamespace(id=pid),
        agent=SimpleNamespace(set_permission_mode=applied.append),
    )
    monkeypatch.setattr(runtime, 'registry', registry)
    first_saved, second_waiting, release_first, second_saved = (Event() for _ in range(4))
    second_id = []
    original_save = P._save_project_update
    lock_module = importlib.import_module('ms_agent.utils.file_lock')
    original_lock = lock_module.file_lock

    @contextmanager
    def observed_lock(resource, **kwargs):
        if (second_id and get_ident() == second_id[0]
                and resource == P.Path(P.home()) / 'projects'):
            second_waiting.set()
        with original_lock(resource, **kwargs):
            yield

    monkeypatch.setattr(lock_module, 'file_lock', observed_lock)
    monkeypatch.setattr(P, 'file_lock', observed_lock)

    def save(project_id, body):
        result = original_save(project_id, body)
        if body.permission_mode == 'auto':
            first_saved.set()
            assert release_first.wait(2)
        else:
            second_saved.set()
        return result

    monkeypatch.setattr(P, '_save_project_update', save)

    def second_update():
        second_id.append(get_ident())
        return P.update_project(pid, ProjectUpdate(permission_mode='ask'))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(P.update_project, pid, ProjectUpdate(permission_mode='auto'))
        assert first_saved.wait(2)
        second = pool.submit(second_update)
        try:
            assert second_waiting.wait(2)
            assert not second_saved.wait(.1), 'second save passed the scheduling barrier'
            assert sidecar.get('projects', pid)['permission_mode'] == 'auto'
            assert callbacks == []
        finally:
            release_first.set()
        assert first.result(timeout=3).permission_mode == 'auto'
        assert second.result(timeout=3).permission_mode == 'ask'
    assert [args[2] for args in callbacks] == ['auto', 'ask']
    for callback, *args in callbacks:
        callback(*args)
    assert applied == ['auto', 'ask']
    assert P.get_project(pid).permission_mode == applied[-1]


@pytest.mark.parametrize('fields,expected_discard', [
    ({'permission_mode': 'auto'}, False),
    ({'memory_enabled': True, 'permission_mode': 'auto'}, True),
    ({'memory_llm_model': 'changed'}, True),
    ({'name': 'renamed'}, False),
])
def test_project_update_keeps_memory_discard_logic(unlocked_project, monkeypatch,
                                                  fields, expected_discard):
    from app.backends.ms_agent import runtime

    registry = SimpleNamespace(set_project_permission_mode=Mock(), discard_project=Mock())
    monkeypatch.setattr(runtime, 'registry', registry)
    P.update_project(unlocked_project.id, ProjectUpdate(**fields))
    assert registry.discard_project.call_count == int(expected_discard)
    if expected_discard:
        registry.discard_project.assert_called_once_with(unlocked_project.id)
    assert registry.set_project_permission_mode.call_count == int('permission_mode' in fields)


def test_memory_discard_does_not_hold_project_storage(unlocked_project, monkeypatch):
    from app.backends.ms_agent import runtime
    from ms_agent.utils.file_lock import file_lock

    def discard(pid):
        def read_project():
            with file_lock(P.Path(P.home()) / 'projects', timeout=.5):
                return P.get_project(pid).memory_enabled

        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(read_project).result(timeout=2) is True
        return 0

    monkeypatch.setattr(runtime, 'registry', SimpleNamespace(discard_project=discard))
    got = P.update_project(unlocked_project.id, ProjectUpdate(memory_enabled=True))
    assert got.memory_enabled is True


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


@pytest.mark.parametrize('closed', [False, True])
def test_memory_discard_releases_coroutine_when_scheduling_fails(monkeypatch, closed):
    import asyncio
    import inspect
    from app.backends.ms_agent import runtime

    registry = runtime.RuntimeRegistry()
    loop = asyncio.new_event_loop()
    registry._loop = loop
    scheduled = []
    if closed:
        loop.close()

    def schedule(coroutine, target):
        assert target is loop
        scheduled.append(coroutine)
        raise RuntimeError('loop stopped during scheduling')

    monkeypatch.setattr(asyncio, 'run_coroutine_threadsafe', schedule)
    try:
        assert registry.discard_project('project') == 0
    finally:
        loop.close()
    if closed:
        assert not scheduled
    else:
        assert len(scheduled) == 1
        assert inspect.getcoroutinestate(scheduled[0]) == inspect.CORO_CLOSED


@pytest.fixture
def runtime_harness(monkeypatch):
    """Exercise registry locking and fingerprints without starting an LLM."""
    import asyncio
    from unittest.mock import AsyncMock
    from app.backends.ms_agent import runtime, session_models, tool_settings

    registry = runtime.RuntimeRegistry()
    harness = SimpleNamespace(registry=registry, built=[], turn_lock=None)

    def prepare(project, session):
        assert registry._create_lock.locked()
        return session, session_models.ModelSnapshot(('offline', 'chat'), {}, sidecar._load())

    def build(project, session, mcp_config, model_snapshot=None):
        driver = asyncio.get_running_loop().create_future()
        close_lock_states = []

        async def close():
            close_lock_states.append(registry._create_lock.locked())
            driver.cancel()

        rt = SimpleNamespace(
            project=project, session=session, model_key=model_snapshot.key,
            mcp_fingerprint=runtime._mcp_fingerprint(project),
            settings_fingerprint=runtime._settings_fingerprint(project, model_snapshot),
            needs_rebuild=False, turn_lock=harness.turn_lock or asyncio.Lock(),
            run_task=driver, touch=Mock(), aclose=AsyncMock(side_effect=close),
            close_lock_states=close_lock_states,
            memory_config={
                'enabled': project.memory_enabled, 'backend': project.memory_backend,
                'models': model_snapshot.metadata.get('projects', {}).get(project.id, {}).get('memory_models'),
            },
        )
        harness.built.append(rt)
        return rt

    monkeypatch.setattr(runtime, 'registry', registry)
    monkeypatch.setattr(runtime, 'SessionRuntime', build)
    monkeypatch.setattr(runtime, '_mcp_fingerprint', lambda project: 'mcp')
    monkeypatch.setattr(session_models, 'prepare', prepare)
    monkeypatch.setattr(tool_settings, 'ensure_tool_settings', lambda home: None)
    monkeypatch.setattr(registry, '_ensure_sweeper', Mock())
    monkeypatch.setattr(registry, '_resolve_mcp', AsyncMock(return_value={}))
    monkeypatch.setattr(registry, '_release_project_memory', AsyncMock())
    return harness


@pytest.mark.asyncio
@pytest.mark.parametrize('unrelated_live', [False, True], ids=['empty-registry', 'unrelated-runtime'])
@pytest.mark.parametrize('busy', [False, True], ids=['idle-build', 'busy-build'])
async def test_memory_discard_waits_for_cold_build(
        unlocked_project, monkeypatch, runtime_harness, unrelated_live, busy):
    import asyncio
    from unittest.mock import AsyncMock

    registry = runtime_harness.registry
    project = P.pm().get(unlocked_project.id)
    session = SimpleNamespace(id='cold-session')
    unrelated = SimpleNamespace(
        project=SimpleNamespace(id='other-project'), session=SimpleNamespace(id='other-session'),
        turn_lock=asyncio.Lock(), needs_rebuild=False, aclose=AsyncMock(),
    )
    if unrelated_live:
        registry._runtimes[unrelated.session.id] = unrelated
    if busy:
        runtime_harness.turn_lock = asyncio.Lock()
        await runtime_harness.turn_lock.acquire()
    resolving, release, discarding = (asyncio.Event() for _ in range(3))
    original_discard = registry._discard_project

    async def resolve_mcp(build_project):
        assert build_project.memory_enabled is False
        resolving.set()
        await release.wait()
        return {}

    async def discard(pid):
        discarding.set()
        return await original_discard(pid)

    monkeypatch.setattr(registry, '_resolve_mcp', resolve_mcp)
    monkeypatch.setattr(registry, '_discard_project', discard)
    starting = asyncio.create_task(registry.get(project, session))
    updating = None
    try:
        await asyncio.wait_for(resolving.wait(), timeout=2)
        assert session.id not in registry._runtimes
        updating = asyncio.create_task(asyncio.to_thread(
            P.update_project, project.id,
            ProjectUpdate(memory_enabled=True, memory_llm_model='current-model', memory_recall_top_k=9),
        ))
        await asyncio.wait_for(discarding.wait(), timeout=2)
        assert not updating.done(), 'discard must wait for the unregistered build'
        assert P.get_project(project.id).memory_enabled is True
        release.set()
        created, updated = await asyncio.wait_for(asyncio.gather(starting, updating), timeout=3)
        assert updated.memory_llm_model == 'current-model'
        assert created.memory_config['enabled'] is False
        if busy:
            assert registry.peek_exact(session.id) is created
            assert created.needs_rebuild is True
            created.aclose.assert_not_awaited()
            assert not created.run_task.done()
            assert await registry.get(project, session) is created
            created.aclose.assert_not_awaited()
            created.turn_lock.release()
        else:
            assert registry.peek_exact(session.id) is None
            created.aclose.assert_awaited_once()
            assert created.close_lock_states == [False]
            registry._release_project_memory.assert_awaited_once_with(project)
        if unrelated_live:
            assert registry.peek_exact(unrelated.session.id) is unrelated
            assert unrelated.needs_rebuild is False
            unrelated.aclose.assert_not_awaited()
        runtime_harness.turn_lock = None
        monkeypatch.setattr(registry, '_resolve_mcp', AsyncMock(return_value={}))
        current = await registry.get(project, session)  # deliberately pass the old project
        assert current is not created
        assert current.memory_config['enabled'] is True
        assert current.memory_config['models']['llm_model'] == 'current-model'
        assert current.memory_config['models']['recall_top_k'] == 9
        assert await registry.get(project, session) is current
    finally:
        release.set()
        await asyncio.gather(starting, *([updating] if updating is not None else []), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('fields', [
    {'memory_enabled': True}, {'memory_backend': 'vector'}, {'memory_recall_top_k': 9},
], ids=['enabled', 'backend', 'models'])
async def test_memory_fingerprint_rebuilds_when_discard_misses(
        unlocked_project, monkeypatch, runtime_harness, fields):
    import asyncio

    registry = runtime_harness.registry
    project = P.pm().get(unlocked_project.id)
    session = SimpleNamespace(id='fingerprint-session')
    original = await registry.get(project, session)
    await original.turn_lock.acquire()
    monkeypatch.setattr(registry, 'discard_project', Mock(return_value=0))
    updated = await asyncio.to_thread(P.update_project, project.id, ProjectUpdate(**fields))
    assert original.needs_rebuild is False
    assert await registry.get(project, session) is original
    original.aclose.assert_not_awaited()
    assert not original.run_task.done()
    original.turn_lock.release()
    current = await registry.get(project, session)
    assert current is not original
    original.aclose.assert_awaited_once()
    assert current.settings_fingerprint != original.settings_fingerprint
    assert current.memory_config['enabled'] is updated.memory_enabled
    assert current.memory_config['backend'] == updated.memory_backend
    if 'memory_recall_top_k' in fields:
        assert current.memory_config['models']['recall_top_k'] == 9
    assert await registry.get(project, session) is current


@pytest.mark.parametrize('snapshot', [False, True], ids=['files-only', 'model-snapshot'])
def test_memory_models_are_in_settings_fingerprint(unlocked_project, snapshot):
    from app.backends.ms_agent import runtime, session_models

    project = P.pm().get(unlocked_project.id)

    def fingerprint():
        model_snapshot = session_models.ModelSnapshot(('offline', 'chat'), {}, sidecar._load()) if snapshot else None
        return runtime._settings_fingerprint(project, model_snapshot)

    before = fingerprint()
    sidecar.merge('projects', project.id, {'memory_models': {'recall_top_k': 9}})
    assert fingerprint() != before


@pytest.fixture
def vector_models():
    return {
        'llm_provider_id': 'zhipu',
        'llm_model': 'glm-5',
        'embed_mode': 'provider',
        'embed_provider_id': 'openai',
        'embed_model': 'text-embedding-3-small',
        'recall_top_k': 7,
    }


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


@pytest.mark.parametrize('memory_enabled', [False, None], ids=['explicit', 'omitted'])
def test_disabled_creation_does_not_inherit_global_vector_models(memory_enabled):
    PersonalizationSettings().update(memory_enabled=False, memory_backend='vector')
    sidecar.put('agent_settings', 'memory_models', {
        'llm_provider_id': 'invalid-provider', 'llm_model': 'bad-llm',
        'embed_mode': 'local', 'embed_provider_id': 'invalid-provider',
        'embed_model': 'unsloth/Qwen4-35B-A3B-GGUF', 'recall_top_k': 7,
    })
    fields = {} if memory_enabled is None else {'memory_enabled': memory_enabled}
    proj = P.create_project(ProjectCreate(name='disabled-defaults', **fields))
    for got in (proj, P.get_project(proj.id)):
        assert got.memory_enabled is False
        assert got.memory_backend == 'file'
        assert got.memory_backend_locked is False
        assert got.memory_embed_mode == 'provider'
        assert all(getattr(got, key) is None for key in MEMORY_MODEL_FIELDS
                   if key != 'memory_embed_mode')
    assert sidecar.get('projects', proj.id)['memory_models'] == {}


def test_enabled_vector_creation_preserves_global_model_snapshot(vector_models):
    PersonalizationSettings().update(memory_enabled=True, memory_backend='vector')
    sidecar.put('agent_settings', 'memory_models', vector_models)
    proj = P.create_project(ProjectCreate(name='enabled-defaults'))
    sidecar.put('agent_settings', 'memory_models', {'embed_model': 'bad-model'})
    for got in (proj, P.get_project(proj.id)):
        assert got.memory_enabled is True
        assert got.memory_backend == 'vector'
        assert got.memory_backend_locked is True
        assert {key.removeprefix('memory_'): getattr(got, key)
                for key in MEMORY_MODEL_FIELDS} == vector_models
    assert sidecar.get('projects', proj.id)['memory_models'] == vector_models


def test_disabling_enabled_vector_project_preserves_backend_models_and_lock(vector_models):
    proj = P.create_project(ProjectCreate(
        name='toggle-vector', memory_enabled=True, memory_backend='vector',
        **{f'memory_{key}': value for key, value in vector_models.items()}))
    disabled = P.update_project(proj.id, ProjectUpdate(
        memory_enabled=False, memory_backend='vector'))
    for got in (disabled, P.get_project(proj.id)):
        assert got.memory_enabled is False
        assert got.memory_backend == 'vector'
        assert got.memory_backend_locked is True
        assert {key.removeprefix('memory_'): getattr(got, key)
                for key in MEMORY_MODEL_FIELDS} == vector_models
    assert sidecar.get('projects', proj.id)['memory_models'] == vector_models
    with pytest.raises(BadRequest):
        P.update_project(proj.id, ProjectUpdate(memory_backend='file'))
    enabled = P.update_project(proj.id, ProjectUpdate(memory_enabled=True))
    for got in (enabled, P.get_project(proj.id)):
        assert got.memory_enabled is True
        assert got.memory_backend == 'vector'
        assert got.memory_backend_locked is True
        assert {key.removeprefix('memory_'): getattr(got, key)
                for key in MEMORY_MODEL_FIELDS} == vector_models
    assert sidecar.get('projects', proj.id)['memory_models'] == vector_models


@pytest.mark.parametrize('memory_enabled', [True, False], ids=['memory-on', 'memory-off'])
@pytest.mark.parametrize('creation', ['create', 'open-folder'], ids=['random-id', 'path-id'])
def test_reopening_vector_folder_with_memory_off_preserves_configuration(
        tmp_path, vector_models, memory_enabled, creation):
    from ms_agent.project.paths import project_key

    fields = {}
    if creation == 'open-folder':
        folder = tmp_path / 'vector-folder'
        folder.mkdir()
        fields['local_path'] = str(folder)
    first = P.create_project(ProjectCreate(
        name='original-vector', description='keep me',
        memory_enabled=True, memory_backend='vector', **fields,
        **{f'memory_{key}': value for key, value in vector_models.items()}))
    assert (first.id == project_key(first.local_path)) is (creation == 'open-folder')
    if not memory_enabled:
        first = P.update_project(first.id, ProjectUpdate(memory_enabled=False))
    original_side = sidecar.get('projects', first.id)
    sidecar_path = sidecar._path()
    original_bytes = sidecar_path.read_bytes()
    original_mtime = sidecar_path.stat().st_mtime_ns
    second = P.create_project(ProjectCreate(
        name='reopened-vector', local_path=first.local_path + '/.', description='replace me',
        memory_enabled=False, memory_backend='file',
        memory_embed_model='unsloth/Qwen4-35B-A3B-GGUF'))
    assert second == first
    assert P.get_project(first.id) == first
    assert second.description == 'keep me'
    assert second.memory_enabled is memory_enabled
    assert second.memory_backend == 'vector'
    assert second.memory_backend_locked is True
    assert {key.removeprefix('memory_'): getattr(second, key)
            for key in MEMORY_MODEL_FIELDS} == vector_models
    assert sidecar.get('projects', first.id) == original_side
    assert original_side['memory_models'] == vector_models
    assert sidecar_path.read_bytes() == original_bytes
    assert sidecar_path.stat().st_mtime_ns == original_mtime
