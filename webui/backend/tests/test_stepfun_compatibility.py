"""Upgrading a key-only StepFun configuration preserves WebUI model access."""
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.backends.ms_agent import common, session_models
from app.backends.ms_agent.config import build_agent
from app.backends.ms_agent.mapping import encode_model_id
from app.core import model_discovery
from ms_agent.llm import model_catalog, router, spec
from ms_agent.ui.events import RecordingSink

PROVIDERS = [
    ("stepfun", "https://api.stepfun.com/v1"),
    ("stepfun-ai", "https://api.stepfun.ai/v1"),
]
MODEL = "step-3.5-flash"
KEY = "stepfun-upgrade-placeholder-not-a-real-key"


@pytest.fixture
def state(tmp_path, monkeypatch):
    from app.core.settings import settings

    monkeypatch.setenv("MS_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(settings, "ms_agent_llm_model", "")
    monkeypatch.setattr(model_catalog, "_cache", model_catalog.validate_bundle())
    monkeypatch.setattr(spec, "_registry", None)
    return tmp_path


def data(response):
    assert response.status_code < 300, response.text
    assert KEY not in response.text
    return response.json()["data"]


def assert_builtin(client, provider, endpoint):
    rows = data(client.get("/api/providers"))
    matches = [row for row in rows if row["id"] == provider]
    assert len(matches) == 1
    row = data(client.get(f"/api/providers/{provider}"))
    assert row["kind"] == matches[0]["kind"] == "builtin"
    assert row["base_url"] == endpoint
    assert row["protocol"] == "openai"
    assert row["api_key_masked"]


@pytest.mark.parametrize("provider,default_endpoint", PROVIDERS)
@pytest.mark.parametrize("key_source", ["providers", "llm"])
@pytest.mark.parametrize("override", [None, "https://gateway.example.invalid/v1"])
def test_old_stepfun_settings_survive_upgrade_and_restart(
    state, monkeypatch, provider, default_endpoint, key_source, override,
):
    from app.main import create_app

    endpoint = override or default_endpoint
    legacy = {"default_model": f"{provider}/{MODEL}"}
    credentials = {"api_key": KEY}
    if override:
        credentials["base_url"] = override
    if key_source == "providers":
        legacy["providers"] = {provider: {**credentials, "models": [MODEL]}}
    else:
        legacy["llm"] = {"provider": provider, "model": MODEL, **credentials}
    # An old settings file has no new registration or endpoint migration.
    (state / "settings.json").write_text(json.dumps(legacy))
    discover = Mock(return_value=[MODEL])
    monkeypatch.setattr(model_discovery, "fetch_model_ids", discover)

    for _ in range(2):
        with TestClient(create_app()) as client:
            assert_builtin(client, provider, endpoint)
            assert data(client.get(f"/api/providers/{provider}/available-models")) == [MODEL]
            discover.assert_called_with(endpoint, "openai", KEY)
            assert data(client.get("/api/agent-settings"))["default_model_id"] == encode_model_id(provider, MODEL)

    # Verify the same saved selection reaches the actual SDK transport builder.
    project = common.pm().create(name="StepFun upgrade", memory_enabled=False)
    session = session_models.create(project)
    session, snapshot = session_models.prepare(project, session)
    transport = Mock()
    monkeypatch.setattr(router, "_build_transport", transport)
    agent = build_agent(project, session, event_sink=RecordingSink(),
                        input_source=None, mcp_config={}, model_snapshot=snapshot)
    routed = router.ProviderRouter().create(agent.config)
    registered, model, key, base_url, _ = transport.call_args.args
    assert routed.spec.name == registered.name == provider
    assert registered.transport == "openai_compat"
    assert (model, key, base_url) == (MODEL, KEY, endpoint)


@pytest.mark.parametrize("provider,endpoint", PROVIDERS)
def test_new_stepfun_provider_needs_only_a_key(state, monkeypatch, provider, endpoint):
    from app.main import create_app

    discover = Mock(return_value=[MODEL])
    monkeypatch.setattr(model_discovery, "fetch_model_ids", discover)
    with TestClient(create_app()) as client:
        data(client.patch(f"/api/providers/{provider}", json={"api_key": KEY}))
        assert_builtin(client, provider, endpoint)
        assert data(client.get(f"/api/providers/{provider}/available-models")) == [MODEL]
        discover.assert_called_with(endpoint, "openai", KEY)
        model = data(client.post("/api/models", json={"provider_id": provider, "name": MODEL}))
        data(client.put("/api/agent-settings", json={"default_model_id": model["id"]}))
    with TestClient(create_app()) as restarted:
        assert_builtin(restarted, provider, endpoint)
        assert data(restarted.get("/api/agent-settings"))["default_model_id"] == model["id"]

