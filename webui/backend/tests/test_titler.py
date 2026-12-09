"""Titler parsing + config resolution (offline; no network)."""
import base64
import json

import httpx
import pytest

from app.backends.ms_agent import model_link, titler
from app.backends.ms_agent.titler import generate_title_and_category
from ms_agent.config.model_settings import ModelSettingsManager


@pytest.fixture(autouse=True)
def real_titler(monkeypatch, _stub_titler):
    monkeypatch.setattr(titler, "generate_title_and_category", generate_title_and_category)


def test_parse_valid_json():
    out = titler._parse('{"title": "Plan a trip abroad", "category": "planning"}')
    assert out == ("Plan a trip abroad", "planning")


def test_parse_strips_code_fence_and_quotes():
    raw = '```json\n{"title": "\\"Fix login bug\\"", "category": "coding"}\n```'
    title, category = titler._parse(raw)
    assert title == "Fix login bug"
    assert category == "coding"


def test_parse_unknown_category_falls_back_to_general():
    out = titler._parse('{"title": "随便聊聊", "category": "banana"}')
    assert out == ("随便聊聊", "general")


def test_parse_empty_title_returns_none():
    assert titler._parse('{"title": "", "category": "coding"}') is None


def test_parse_non_json_returns_none():
    assert titler._parse("sorry, I cannot help") is None


async def test_generate_returns_none_without_credentials(monkeypatch):
    # No model/key/base_url resolved -> no network call, graceful None.
    monkeypatch.setattr(titler, "_llm_config", lambda: ("", "", "", "openai"))
    assert await titler.generate_title_and_category("hello") is None


async def test_generate_returns_none_for_blank_text():
    assert await titler.generate_title_and_category("   ") is None


@pytest.fixture(params=("openai", "anthropic"))
def titler_http(monkeypatch, request):
    protocol = request.param
    payloads = []
    content = '{"title": "Fix login bug", "category": "coding"}'

    def handle_request(http_request):
        payloads.append(json.loads(http_request.content))
        if protocol == "anthropic":
            data = {"content": [{"type": "text", "text": content}]}
        else:
            data = {"choices": [{"message": {"content": content}}]}
        return httpx.Response(200, json=data)

    original_factory = httpx.AsyncClient
    transport = httpx.MockTransport(handle_request)
    monkeypatch.setattr(
        titler, "_llm_config",
        lambda: ("test-model", "test-key", "https://titler.test", protocol),
    )
    monkeypatch.setattr(
        titler.httpx, "AsyncClient",
        lambda *args, **kwargs: original_factory(*args, transport=transport, **kwargs),
    )
    return payloads


async def test_generate_keeps_original_first_message_prompt(titler_http):
    text = "Please fix the login issue"
    result = await titler.generate_title_and_category(text)
    assert result == ("Fix login bug", "coding")
    assert len(titler_http) == 1
    payload = titler_http[0]
    system = payload.get("system", payload["messages"][0]["content"])
    assert system == titler._SYSTEM
    assert "from the user's first message" in system
    assert payload["messages"][-1] == {"role": "user", "content": text}


async def test_generate_bounds_first_message(titler_http):
    text = "User context " * 500
    assert await titler.generate_title_and_category(text) == ("Fix login bug", "coding")
    assert len(titler_http) == 1
    assert titler_http[0]["messages"][-1] == {"role": "user", "content": text[:2000]}


@pytest.fixture
def model_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("MS_AGENT_HOME", str(tmp_path))
    # Keep encryption entirely in memory rather than creating a sibling key file.
    monkeypatch.delenv("MS_AGENT_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("MS_AGENT_SECRET_KEY", base64.urlsafe_b64encode(b"0" * 32).decode())
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MS_AGENT_LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    manager = ModelSettingsManager(tmp_path)
    manager.add_provider("default", api_key="", protocol="openai",
                         base_url="https://default.invalid/v1", models=["default-model"])
    model_link.set_active_model("default", "default-model")
    return manager


def test_llm_config_keeps_default_model(model_settings, tmp_path):
    before = (tmp_path / "settings.json").read_bytes()
    assert titler._llm_config() == ("default-model", "", "https://default.invalid/v1", "openai")
    assert (tmp_path / "settings.json").read_bytes() == before


@pytest.mark.parametrize("provider,protocol", [("legacy", "anthropic"), ("anthropic", None)])
def test_llm_config_keeps_legacy_credentials_and_resolved_protocol(
    model_settings, tmp_path, provider, protocol,
):
    data = model_settings._load_raw()
    data["llm"] = {
        "provider": provider, "model": "legacy-default", "api_key": "legacy-test-key",
        "base_url": "https://legacy.invalid",
    }
    if protocol is not None:
        data["llm"]["protocol"] = protocol
    data["default_model"] = f"{provider}/legacy-default"
    model_settings._save_raw(data)
    before = (tmp_path / "settings.json").read_bytes()
    assert titler._llm_config() == (
        "legacy-default", "legacy-test-key", "https://legacy.invalid", "anthropic",
    )
    assert (tmp_path / "settings.json").read_bytes() == before
