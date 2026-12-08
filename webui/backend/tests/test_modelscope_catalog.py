"""ModelScope fallbacks reach WebUI previews without changing saved model IDs."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.backends.ms_agent import sidecar
from app.core import model_discovery
from ms_agent.llm import model_catalog, spec

EFFORTS = json.loads((Path(__file__).resolve().parents[3] / "tests" / "fixtures" /
                     "modelscope_reasoning.json").read_text())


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


@pytest.mark.parametrize("name,source,output", [
    ("Qwen/Qwen3.8-Flash-Next", "models.dev/alibaba-cn", 131072),
    ("deepseek-ai/DeepSeek-V4.1-Flash-1017", "Alibaba Model Studio", 393216),
])
def test_model_create_preview_override_and_restart(state, name, source, output):
    from app.main import create_app

    with TestClient(create_app()) as client:
        discovered = data(client.get("/api/providers/modelscope/available-models"))
        assert name in discovered
        assert "Qwen/Qwen3.8-27B" not in discovered
        assert "stepfun-ai/Step-5-Preview" not in discovered
        model = data(client.post("/api/models", json={"provider_id": "modelscope", "name": name}))
        model_id = model["id"]
        assert model["name"] == name and model["provider_id"] == "modelscope"
        assert model["supports_vision"] is None and model["effective_supports_vision"]
        assert model["catalog"]["source"] == source
        assert model["catalog"]["provider_id"] == "modelscope"
        assert model["catalog"]["output_limit"] == output
        assert model["context_budget"]["context_limit"] == 1000000
        defaults = data(client.get("/api/models/generation-defaults", params={
            "provider_id": "modelscope", "model": name,
        }))
        assert defaults["family"] == "modelscope"
        assert defaults["reasoning"] is True
        assert defaults["effort_options"] == EFFORTS[name]
        assert defaults["wire_params"] == {}
        data(client.patch(f"/api/models/{model_id}", json={
            "supports_vision": False, "context_limit": 32000,
        }))
        assert "catalog" not in (sidecar.get("models", model_id) or {})

    with TestClient(create_app()) as client:
        rows = data(client.get("/api/models", params={"provider_id": "modelscope"}))
        restored = next(row for row in rows if row["id"] == model_id)
        assert restored["name"] == name
        assert not restored["effective_supports_vision"]
        assert restored["context_budget"]["context_limit"] == 32000
        automatic = data(client.patch(f"/api/models/{model_id}", json={
            "supports_vision": None, "context_limit": None,
        }))
        assert automatic["effective_supports_vision"]
        assert automatic["context_budget"]["context_limit"] == 1000000


def test_live_discovery_stays_authoritative(state, monkeypatch):
    from app.main import create_app

    monkeypatch.setattr(model_discovery, "fetch_model_ids", lambda *args: ["account/model"])
    with TestClient(create_app()) as client:
        assert data(client.get("/api/providers/modelscope/available-models")) == ["account/model"]


@pytest.mark.parametrize("name,options", EFFORTS.items())
def test_automatic_defaults_reach_session_agent(state, name, options):
    import asyncio
    from unittest.mock import Mock

    from app.backends.ms_agent import common, session_models
    from app.backends.ms_agent.config import build_agent
    from app.main import create_app
    from ms_agent.llm.context_budget import resolve_context_budget
    from ms_agent.llm.utils import Message
    from ms_agent.llm.vision import resolve_supports_vision
    from ms_agent.ui.events import RecordingSink

    with TestClient(create_app()) as client:
        data(client.patch("/api/providers/modelscope", json={"api_key": "test-placeholder"}))
        model = data(client.post("/api/models", json={"provider_id": "modelscope", "name": name}))
        defaults = data(client.get("/api/models/generation-defaults", params={
            "provider_id": "modelscope", "model": name,
        }))
        project = common.pm().create(name="Automatic model defaults", memory_enabled=False)
        session = session_models.create(project, model_id=model["id"])
        session, snapshot = session_models.prepare(project, session)
        agent = build_agent(project, session, event_sink=RecordingSink(),
                            input_source=None, mcp_config={}, model_snapshot=snapshot)

        # Follow the saved model through the real per-turn configuration path.
        # Automatic capabilities must not become fixed per-model overrides.
        assert agent.config.llm.model == name
        assert agent.config.llm.get("supports_vision") is None
        assert agent.config.llm.get("context_limit") is None
        budget = resolve_context_budget(agent.config)
        assert budget == defaults["context_budget"] == model["context_budget"]
        assert budget["context_limit"] == defaults["catalog"]["context_limit"]
        assert budget["context_limit"] >= 262144
        assert budget["output_reserve"] == 8192
        assembler = agent._build_assembler_config(
            agent.config.get("compaction"), agent.config.get("session_log"))
        assert {key: assembler[key] for key in budget} == budget
        vision = resolve_supports_vision(config=agent.config)
        assert vision == defaults["effective_supports_vision"]
        assert vision == ("image" in defaults["catalog"]["input_modalities"])
        assert agent.config.generation_config.reasoning_effort == "auto"
        assert defaults["reasoning"] is True
        assert defaults["reasoning_control"] == ("toggle" if "on" in options else "effort")
        assert defaults["effort_options"] == options
        assert defaults["wire_params"] == {}

        # Exercise the agent request boundary: the catalog's maximum output is
        # descriptive; the actual default request reserves a bounded 8k tokens.
        agent.llm = Mock()
        asyncio.run(agent._generate_response([Message(role="user", content="Hi")], []))
        assert agent.llm.generate.call_args.kwargs["max_tokens"] == 8192

        # A selector change must survive persistence and reach the next turn's
        # configuration; previews alone cannot catch session snapshot mistakes.
        from ms_agent.llm.thinking import plan
        for effort in options:
            preview = data(client.get("/api/models/generation-defaults", params={
                "provider_id": "modelscope", "model": name, "reasoning_effort": effort,
            }))
            data(client.patch(f"/api/sessions/{session.id}/thinking", json={
                "model_id": model["id"], "reasoning_effort": effort,
            }))
            session, snapshot = session_models.prepare(project, session)
            selected = build_agent(project, session, event_sink=RecordingSink(),
                                   input_source=None, mcp_config={}, model_snapshot=snapshot)
            assert selected.config.generation_config.reasoning_effort == effort
            resolved = plan(effort, provider_id="modelscope", model=name)
            assert preview["wire_params"] == resolved["params"]
            assert preview["effective"] == resolved["effective"]

    with TestClient(create_app()) as restarted:
        restored = next(row for row in data(restarted.get("/api/models", params={
            "provider_id": "modelscope"})) if row["id"] == model["id"])
        assert restored["generation_defaults"]["effort"] == options[-1]
        assert restored["generation_defaults"]["effort_options"] == options
