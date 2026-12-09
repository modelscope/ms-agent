"""Titler parsing + config resolution (offline; no network)."""
import json

import httpx
import pytest

from app.backends.ms_agent import titler
from app.backends.ms_agent.titler import generate_title_and_category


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
