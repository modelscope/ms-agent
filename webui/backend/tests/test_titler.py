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


async def test_generate_uses_reply_and_user_context(titler_http):
    text = "Please fix the login issue"
    reply = "Fixed the expired token handling in the login flow"

    result = await titler.generate_title_and_category(text, reply=reply)

    assert result == ("Fix login bug", "coding")
    assert len(titler_http) == 1
    payload = titler_http[0]
    system = payload.get("system", payload["messages"][0]["content"])
    assert system == titler._SYSTEM.replace(
        "from the user's first message",
        "primarily from the assistant's reply, using the user message for context",
    )
    assert payload["messages"][-1] == {
        "role": "user",
        "content": f"Assistant reply:\n{reply}\n\nUser message:\n{text}",
    }


@pytest.mark.parametrize(
    "reply", ["Fixed the login issue", "Assistant result " * 200],
    ids=["short-reply", "long-reply"],
)
async def test_generate_bounds_input_and_retains_reply_for_long_user(titler_http, reply):
    text = "User context " * 500

    result = await titler.generate_title_and_category(text, reply=reply)

    assert result == ("Fix login bug", "coding")
    assert len(titler_http) == 1
    content = titler_http[0]["messages"][-1]["content"]
    assert len(content) <= 2000
    assert content == f"Assistant reply:\n{reply[:1400]}\n\nUser message:\n{text[:500]}"


async def test_generate_uses_reply_without_user_text(titler_http):
    result = await titler.generate_title_and_category('', reply='Completed the attached file analysis')
    assert result == ('Fix login bug', 'coding')
    assert titler_http[0]['messages'][-1]['content'].startswith('Assistant reply:\nCompleted the attached file analysis')


async def test_generate_without_reply_keeps_original_prompt(titler_http):
    text = "Please fix the login issue"

    result = await titler.generate_title_and_category(text)

    assert result == ("Fix login bug", "coding")
    assert len(titler_http) == 1
    payload = titler_http[0]
    system = payload.get("system", payload["messages"][0]["content"])
    assert system == titler._SYSTEM
    assert "from the user's first message" in system
    assert payload["messages"][-1] == {"role": "user", "content": text}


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


@pytest.fixture(params=("openai", "anthropic"))
def pinned_model_settings(model_settings, request):
    protocol = request.param
    model_settings.add_provider("pinned", api_key="pinned-test-key", protocol=protocol,
                                base_url="https://pinned.invalid/gateway/", models=["pinned-model"])
    return model_settings, protocol


def test_llm_config_uses_pinned_model_despite_keyless_default(pinned_model_settings, tmp_path):
    _, protocol = pinned_model_settings
    before = (tmp_path / "settings.json").read_bytes()

    assert titler._llm_config() == ("default-model", "", "https://default.invalid/v1", "openai")
    assert titler._llm_config(("pinned", "pinned-model")) == (
        "pinned-model", "pinned-test-key", "https://pinned.invalid/gateway/", protocol,
    )
    assert (tmp_path / "settings.json").read_bytes() == before


def test_llm_config_does_not_inherit_another_providers_key(model_settings, tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'global-environment-key')
    model_settings.add_provider("default", api_key="other-provider-key")
    model_settings.add_provider("pinned", protocol="anthropic",
                                base_url="https://pinned.invalid", models=["pinned-model"])
    before = (tmp_path / "settings.json").read_bytes()

    assert titler._llm_config(("pinned", "pinned-model")) == (
        "pinned-model", "", "https://pinned.invalid", "anthropic",
    )
    assert (tmp_path / "settings.json").read_bytes() == before


@pytest.mark.parametrize("provider,protocol", [("legacy", "anthropic"), ("anthropic", None)])
def test_llm_config_uses_same_provider_legacy_credentials_and_resolved_protocol(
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

    assert titler._llm_config((provider, "pinned-model")) == (
        "pinned-model", "legacy-test-key", "https://legacy.invalid", "anthropic",
    )
    assert (tmp_path / "settings.json").read_bytes() == before


async def test_generate_sends_pinned_model_request_with_keyless_default(
    pinned_model_settings, tmp_path, monkeypatch,
):
    _, protocol = pinned_model_settings
    requests = []
    content = '{"title": "Fix login bug", "category": "coding"}'

    def handle_request(request):
        requests.append(request)
        if protocol == "anthropic":
            data = {"content": [{"type": "text", "text": content}]}
        else:
            data = {"choices": [{"message": {"content": content}}]}
        return httpx.Response(200, json=data)

    original_factory = httpx.AsyncClient
    transport = httpx.MockTransport(handle_request)
    monkeypatch.setattr(
        titler.httpx, "AsyncClient",
        lambda *args, **kwargs: original_factory(*args, transport=transport, **kwargs),
    )
    before = (tmp_path / "settings.json").read_bytes()
    text = "Please fix the login issue"
    reply = "Fixed the expired token handling in the login flow"

    result = await titler.generate_title_and_category(
        text, reply=reply, model_key=("pinned", "pinned-model"),
    )

    assert result == ("Fix login bug", "coding")
    assert len(requests) == 1
    request = requests[0]
    endpoint = "v1/messages" if protocol == "anthropic" else "chat/completions"
    assert str(request.url) == f"https://pinned.invalid/gateway/{endpoint}"
    assert request.method == "POST"
    if protocol == "anthropic":
        assert request.headers["x-api-key"] == "pinned-test-key"
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in request.headers
    else:
        assert request.headers["authorization"] == "Bearer pinned-test-key"
        assert "x-api-key" not in request.headers
    payload = json.loads(request.content)
    assert payload["model"] == "pinned-model"
    assert payload["messages"][-1] == {
        "role": "user", "content": f"Assistant reply:\n{reply}\n\nUser message:\n{text}",
    }
    assert (tmp_path / "settings.json").read_bytes() == before
