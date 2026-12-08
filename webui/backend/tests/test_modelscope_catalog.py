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
    ("deepseek-ai/DeepSeek-V4.1-Flash-1017", "Alibaba Model Studio", 393216, "high"),
])
def test_fallback_metadata_and_selected_effort_reach_session(state, name, source, output, effort):
    from app.main import create_app

    with TestClient(create_app()) as client:
        data(client.patch("/api/providers/modelscope", json={"api_key": "test-placeholder"}))
        assert name in data(client.get("/api/providers/modelscope/available-models"))
        model = data(client.post("/api/models", json={"provider_id": "modelscope", "name": name}))
        assert model["name"] == name and model["provider_id"] == "modelscope"
        assert model["supports_vision"] is None and model["effective_supports_vision"]
        assert model["catalog"]["source"] == source
        assert model["catalog"]["provider_id"] == "modelscope"
        assert model["catalog"]["output_limit"] == output
        assert model["context_budget"]["context_limit"] == 1000000
        assert model["generation_defaults"]["wire_params"] == {}
        preview = data(client.get("/api/models/generation-defaults", params={
            "provider_id": "modelscope", "model": name, "reasoning_effort": effort,
        }))
        assert preview["effective"] == effort
        assert preview["wire_params"] == {"reasoning_effort": effort}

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
