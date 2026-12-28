"""ModelScope fallbacks reach WebUI previews without changing saved model IDs."""
import pytest
from fastapi.testclient import TestClient

from app.backends.ms_agent import common, session_models
from app.backends.ms_agent.config import build_agent
from app.core import model_discovery
from ms_agent.llm import model_catalog, spec
from ms_agent.llm.context_budget import resolve_context_budget
from ms_agent.llm.vision import resolve_supports_vision
from ms_agent.ui.events import RecordingSink


@pytest.fixture
def state(tmp_path, monkeypatch):
    from app.core.settings import settings

    monkeypatch.setenv("MS_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(settings, "ms_agent_llm_model", "")
    monkeypatch.setattr(model_catalog, "_cache", model_catalog.validate_bundle())
    monkeypatch.setattr(spec, "_registry", None)
    monkeypatch.setattr(model_discovery, "fetch_model_ids", lambda *args: [])
    return tmp_path


def data(response):
    assert response.status_code < 300, response.text
    return response.json()["data"]


@pytest.mark.parametrize("name,source,output,effort", [
    ("Qwen/Qwen3.8-Flash-Next", "models.dev/alibaba-cn", 131072, "medium"),
    ("deepseek-ai/DeepSeek-V4.1-Flash-1214", "models.dev/alibaba-cn", 393216, "max"),
    ("deepseek-ai/DeepSeek-V4.1-Flash-1017", "Alibaba Model Studio", 393216, "high"),
])
def test_modelscope_metadata_and_selected_effort_reach_session(state, name, source, output, effort):
    from app.main import create_app

    if source == "Alibaba Model Studio":
        model_catalog._cache[0]["modelscope"]["models"].pop(name, None)
        model_catalog._cache[0]["alibaba-cn"]["models"].pop("deepseek-v4.1-flash-1017", None)

    with TestClient(create_app()) as client:
        data(client.patch("/api/providers/modelscope", json={"api_key": "test-placeholder"}))
        assert name in data(client.get("/api/providers/modelscope/available-models"))
        model = data(client.post("/api/models", json={"provider_id": "modelscope", "name": name}))
        assert model["name"] == name and model["provider_id"] == "modelscope"
        assert model["supports_vision"] is None and model["effective_supports_vision"]
        assert model["catalog"]["source"] == source
        assert model["catalog"]["provider_id"] == "modelscope"
        assert model["catalog"]["output_limit"] == output
        assert model["context_budget"]["context_limit"] == (1048576 if name.startswith("deepseek-ai/") else 1000000)
        assert model["generation_defaults"]["wire_params"] == {}
        preview = data(client.get("/api/models/generation-defaults", params={
            "provider_id": "modelscope", "model": name, "reasoning_effort": effort,
        }))
        assert preview["effective"] == effort
        assert preview["wire_params"] == {"reasoning_effort": effort}

        if name.startswith("Qwen/"):
            assert preview["context_budget"]["input_limit"] == 983616
            off = data(client.get("/api/models/generation-defaults", params={
                "provider_id": "modelscope", "model": name, "reasoning_effort": "off",
            }))
            assert off["context_budget"]["input_limit"] == 991808

        project = common.pm().create(name="Automatic model defaults", memory_enabled=False)
        session = session_models.create(project, model_id=model["id"])
        data(client.patch(f"/api/sessions/{session.id}/thinking", json={
            "model_id": model["id"], "reasoning_effort": effort,
        }))
        session, snapshot = session_models.prepare(project, session)
        agent = build_agent(project, session, event_sink=RecordingSink(),
                            input_source=None, mcp_config={}, model_snapshot=snapshot)
        assert agent.config.llm.model == name
        assert agent.config.llm.get("supports_vision") is None
        assert agent.config.llm.get("context_limit") is None
        assert resolve_context_budget(agent.config) == model["context_budget"]
        assert resolve_supports_vision(config=agent.config)
        assert agent.config.generation_config.reasoning_effort == effort

    with TestClient(create_app()) as restarted:
        restored = next(row for row in data(restarted.get("/api/models", params={
            "provider_id": "modelscope"})) if row["id"] == model["id"])
        assert restored["generation_defaults"]["effort"] == effort
        assert restored["generation_defaults"]["wire_params"] == preview["wire_params"]


def test_retired_effort_falls_back_only_for_saved_selections(state):
    from app.backends.ms_agent import models, sidecar
    from app.backends.ms_agent.mapping import session_to_schema
    from app.backends.errors import BadRequest
    from app.schemas.model import ModelCreate, ModelUpdate

    name = "Qwen/Qwen3.5-27B"
    model = models.create_model(ModelCreate(provider_id="modelscope", name=name))
    project = common.pm().create(name="Legacy thinking", memory_enabled=False)
    old = common.sm_for(project).create(model_provider="modelscope", model=name,
                                        reasoning_efforts={"modelscope": {name: "high"}})
    sidecar.merge("models", model.id, {"advanced_params": {"reasoning_effort": "high"}})
    restored = models.list_models("modelscope")[0]
    assert restored.advanced_params["reasoning_effort"] == restored.generation_defaults.effort == "auto"
    assert not restored.generation_defaults.configuration_error
    fresh = session_models.create(project, model_id=model.id)
    for session in (old, fresh):
        assert session_to_schema(session).reasoning_efforts[model.id] == "auto"
        _, snapshot = session_models.prepare(project, session)
        assert snapshot.metadata["models"][model.id]["advanced_params"]["reasoning_effort"] == "auto"
    assert sidecar.get("models", model.id)["advanced_params"]["reasoning_effort"] == "high"
    assert common.sm_for(project).get(old.id).reasoning_efforts["modelscope"][name] == "high"
    with pytest.raises(BadRequest, match="thinking"):
        models.update_model(model.id, ModelUpdate(reasoning_effort="high"))
    session_models.change_thinking(project, old.id, model.id, "on")
    assert session_to_schema(common.sm_for(project).get(old.id)).reasoning_efforts[model.id] == "on"
