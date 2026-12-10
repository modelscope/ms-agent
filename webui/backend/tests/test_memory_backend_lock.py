"""Memory-backend lock: the choice freezes once memory has been enabled.

The backend decides the on-disk storage layout, so switching it after storage
went live would orphan whatever is already there. Toggling ``memory_enabled``
itself stays free — only the backend is frozen, and the lock must survive the
user turning memory back off.
"""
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
