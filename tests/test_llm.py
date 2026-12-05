"""Unit tests for the shared no-tools model call ``src.agent.llm.ask_text`` (chat model stubbed)."""

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest

from src.agent import llm as llm_mod
from src.agent.llm import CLAUDE_CODE_SYSTEM_PREFIX, ask_text, response_text


class Transient(Exception):
    status_code = 503


class Auth(Exception):
    status_code = 401


def _stub(*results: Any) -> tuple[Any, MagicMock]:
    """Patch ``create_llm`` with a model whose ``ainvoke`` returns or raises each result in turn."""
    model = MagicMock()
    side = [r if isinstance(r, Exception) else MagicMock(content=r) for r in results]
    model.ainvoke = AsyncMock(side_effect=side)
    return patch("src.agent.llm.create_llm", return_value=model), model


async def test_ask_text_returns_text_with_temperature_zero(mock_settings: Any) -> None:
    p, model = _stub("hello")
    with p as create:
        assert await ask_text("sys", "prompt") == "hello"
    assert create.call_args.kwargs["temperature"] == 0
    assert create.call_args.kwargs["model_override"] is None
    system, human = model.ainvoke.call_args.args[0]
    assert system.content == "sys"
    assert human.content == "prompt"


async def test_ask_text_passes_model_override(mock_settings: Any) -> None:
    p, _ = _stub("ok")
    with p as create:
        await ask_text("sys", "prompt", model_override="claude-sonnet-5-5")
    assert create.call_args.kwargs["model_override"] == "claude-sonnet-5-5"
    assert create.call_args.args[0] is mock_settings


async def test_ask_text_prefixes_system_for_oauth_token(mock_settings: Any) -> None:
    mock_settings.llm_provider = "anthropic"
    mock_settings.anthropic_api_key = "sk-ant-oat01-fake"
    p, model = _stub("ok")
    with p:
        await ask_text("sys", "prompt")
    system = model.ainvoke.call_args.args[0][0]
    assert system.content == CLAUDE_CODE_SYSTEM_PREFIX + "sys"
    assert system.content.startswith("You are Claude Code")


async def test_ask_text_no_prefix_for_regular_anthropic_key(mock_settings: Any) -> None:
    mock_settings.llm_provider = "anthropic"
    mock_settings.anthropic_api_key = "sk-ant-api03-fake"
    p, model = _stub("ok")
    with p:
        await ask_text("sys", "prompt")
    assert model.ainvoke.call_args.args[0][0].content == "sys"


async def test_ask_text_retries_transient_error_then_succeeds(mock_settings: Any) -> None:
    p, model = _stub(Transient("busy"), "second time")
    with p, patch("src.agent.llm.asyncio.sleep", new=AsyncMock()) as sleep:
        assert await ask_text("sys", "prompt") == "second time"
    assert model.ainvoke.await_count == 2
    assert sleep.await_count == 1


async def test_ask_text_non_retryable_error_raises_at_once(mock_settings: Any) -> None:
    p, model = _stub(Auth("no"))
    with p, patch("src.agent.llm.asyncio.sleep", new=AsyncMock()) as sleep, pytest.raises(Auth):
        await ask_text("sys", "prompt")
    assert model.ainvoke.await_count == 1
    assert sleep.await_count == 0


async def test_ask_text_budget_bounds_retries(mock_settings: Any) -> None:
    clock = [0.0]

    async def fake_sleep(s: float) -> None:
        clock[0] += s

    model = MagicMock()
    model.ainvoke = AsyncMock(side_effect=Transient("busy"))
    with (
        patch("src.agent.llm.create_llm", return_value=model),
        patch("src.agent.llm.asyncio.sleep", new=fake_sleep),
        patch("src.agent.llm.time.monotonic", side_effect=lambda: clock[0]),
        pytest.raises(Transient),
    ):
        await ask_text("sys", "prompt", budget_s=60.0)
    assert 1 < model.ainvoke.await_count < 10
    assert clock[0] <= 60.0


async def test_ask_text_hung_call_times_out(mock_settings: Any) -> None:
    import asyncio

    async def hang(*_a: Any, **_k: Any) -> None:
        await asyncio.sleep(3600)

    model = MagicMock()
    model.ainvoke = hang
    with (
        patch("src.agent.llm.create_llm", return_value=model),
        patch("src.agent.llm.MIN_CALL_TIMEOUT", 0.05),
        pytest.raises(TimeoutError),
    ):
        await ask_text("sys", "prompt", budget_s=0.0)


def test_response_text_joins_content_blocks() -> None:
    assert response_text("plain") == "plain"
    assert response_text([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}, "c"]) == "abc"


def test_default_budget_matches_review() -> None:
    from src.upgrades import review

    assert llm_mod.DEFAULT_RETRY_BUDGET_SECONDS == review.RETRY_BUDGET_SECONDS == 120.0


@pytest.mark.parametrize(
    ("model", "accepts"),
    [
        ("claude-opus-4-6", True),
        ("claude-sonnet-4-6", True),
        ("claude-haiku-4-5", True),
        ("claude-sonnet-4-5-20250929", True),
        ("claude-sonnet-4-20250514", True),
        ("claude-3-5-sonnet-20241022", True),
        ("claude-opus-4-7", False),
        ("claude-opus-4-8", False),
        ("claude-opus-5", False),
        ("claude-opus-5-5", False),
        ("claude-sonnet-5", False),
        ("claude-sonnet-5-5", False),
        ("claude-haiku-5-5", False),
        ("claude-fable-5-1", False),
    ],
)
def test_accepts_sampling_params(model: str, accepts: bool) -> None:
    """Newer Claude models reject temperature/top_p/top_k with a 400; only older ones take them."""
    assert llm_mod.accepts_sampling_params(model) is accepts


_MESSAGE_OK = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-4-5",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


def _sent_requests(api_key: str, model: str = "claude-sonnet-4-5") -> list[httpx2.Request]:
    """The requests one sync and one async call through ``create_anthropic_chat`` put on the wire.

    anthropic 2.x sends through httpx2, which respx does not intercept, so the SDK's own clients get a mock
    transport: nothing leaves the machine, and an unexpected URL fails the test.
    """
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        sent.append(request)
        return httpx2.Response(200, json=_MESSAGE_OK)

    chat = llm_mod.create_anthropic_chat(api_key, model, temperature=0.0, max_tokens=10)
    # The SDK clients ChatAnthropic built; create_anthropic_chat has already set their headers.
    sync_client = chat._client  # pyright: ignore[reportPrivateUsage]
    async_client = chat._async_client  # pyright: ignore[reportPrivateUsage]
    sync_client._client = httpx2.Client(transport=httpx2.MockTransport(handler))  # pyright: ignore[reportPrivateUsage]
    async_client._client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # pyright: ignore[reportPrivateUsage]
    chat.invoke("hi")
    asyncio.run(chat.ainvoke("hi"))
    assert len(sent) == 2
    return sent


def _sent_headers(api_key: str) -> httpx2.Headers:
    """The headers on the wire; the sync and async clients must agree."""
    sync_req, async_req = _sent_requests(api_key)
    for name in ("x-api-key", "authorization", "anthropic-beta", "x-app"):
        assert sync_req.headers.get(name) == async_req.headers.get(name), name
    return sync_req.headers


@pytest.mark.parametrize("env_key", [None, "sk-ant-api-from-env"])
def test_oauth_token_is_sent_as_bearer_with_no_api_key(monkeypatch: pytest.MonkeyPatch, env_key: str | None) -> None:
    # An OAuth token is rejected if any X-Api-Key goes with it, including one the SDK reads from the environment.
    if env_key is None:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    else:
        monkeypatch.setenv("ANTHROPIC_API_KEY", env_key)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    headers = _sent_headers("sk-ant-oat01-fake")
    assert headers["authorization"] == "Bearer sk-ant-oat01-fake"
    assert "x-api-key" not in headers
    assert "oauth-2025-04-20" in headers["anthropic-beta"]
    assert headers["x-app"] == "cli"


def test_api_key_is_sent_as_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    # anthropic 2.x sends an API key as a Bearer token; X-Api-Key is gone.
    headers = _sent_headers("sk-ant-api03-fake")
    assert headers["authorization"] == "Bearer sk-ant-api03-fake"
    assert "x-api-key" not in headers


def test_anthropic_chat_sends_no_temperature_to_models_that_reject_it() -> None:
    for request in _sent_requests("sk-ant-api03-fake", model="claude-sonnet-5-5"):
        assert "temperature" not in json.loads(request.content)


def test_anthropic_chat_sends_temperature_to_older_models() -> None:
    for request in _sent_requests("sk-ant-api03-fake", model="claude-opus-4-6"):
        assert json.loads(request.content)["temperature"] == 0.0


def _wire_error(outcome: int | Exception) -> Exception:
    """What ``ChatAnthropic.invoke`` raises when the API answers ``outcome`` (a status or a transport error)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if isinstance(outcome, Exception):
            raise outcome
        return httpx2.Response(outcome, json={"type": "error", "error": {"type": "x", "message": "x"}})

    chat = llm_mod.create_anthropic_chat("sk-ant-api03-fake", "claude-sonnet-4-5", temperature=0.0, max_tokens=10)
    client = chat._client  # pyright: ignore[reportPrivateUsage]
    client._client = httpx2.Client(transport=httpx2.MockTransport(handler))  # pyright: ignore[reportPrivateUsage]
    client.max_retries = 0  # the SDK's own retries would only add sleeps here
    with pytest.raises(Exception) as caught:
        chat.invoke("hi")
    return caught.value


@pytest.mark.parametrize(
    ("outcome", "retryable"),
    [
        (429, True),
        (503, True),
        (529, True),
        (401, False),
        (400, False),
        (httpx2.ConnectError("refused"), True),
        (httpx2.ReadTimeout("slow"), True),
    ],
)
def test_wire_errors_from_the_sdk_classify_for_retry(outcome: int | Exception, retryable: bool) -> None:
    # anthropic 2.x raises from httpx2, not httpx: the classifier must still see those errors through LangChain.
    assert llm_mod._is_retryable_llm_error(_wire_error(outcome)) is retryable  # pyright: ignore[reportPrivateUsage]


def _sdk_errors() -> list[tuple[str, Exception, bool]]:
    import anthropic
    import httpx
    import openai

    request = httpx.Request("POST", "https://llm.example/v1/messages")

    def status_error(cls: Any, status: int) -> Exception:
        return cls("boom", response=httpx.Response(status, request=request), body=None)

    wrapped = RuntimeError("wrapped transport failure")
    wrapped.__cause__ = httpx.ConnectError("refused")
    return [
        ("anthropic-connection", anthropic.APIConnectionError(request=request), True),
        ("anthropic-timeout", anthropic.APITimeoutError(request=request), True),
        ("openai-connection", openai.APIConnectionError(request=request), True),
        ("openai-timeout", openai.APITimeoutError(request=request), True),
        ("anthropic-529", status_error(anthropic.APIStatusError, 529), True),
        ("anthropic-401", status_error(anthropic.AuthenticationError, 401), False),
        ("openai-400", status_error(openai.BadRequestError, 400), False),
        ("httpx-in-cause", wrapped, True),
    ]


@pytest.mark.parametrize(("name", "exc", "retryable"), _sdk_errors(), ids=lambda v: v if isinstance(v, str) else "")
def test_is_retryable_llm_error_classifies_sdk_errors(name: str, exc: Exception, retryable: bool) -> None:
    assert llm_mod._is_retryable_llm_error(exc) is retryable, name


def test_is_retryable_llm_error_survives_a_cause_cycle() -> None:
    first = RuntimeError("first")
    second = ValueError("second")
    first.__cause__ = second
    second.__cause__ = first
    assert llm_mod._is_retryable_llm_error(first) is False  # pyright: ignore[reportPrivateUsage]


# --- openai 3.x on the wire (W5). openai 3 sends through httpx2, like anthropic 2.x, so respx cannot see it. ---

_CHAT_COMPLETION_OK = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "gpt-4o-mini",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _openai_chat(mock_settings: Any, handler: Any, base_url: str = "") -> Any:
    """``create_llm`` on the OpenAI provider, with both SDK clients on a mock transport (nothing leaves the machine)."""
    mock_settings.openai_base_url = base_url
    chat: Any = llm_mod.create_llm(mock_settings)
    chat.root_client._client = httpx2.Client(transport=httpx2.MockTransport(handler))
    chat.root_async_client._client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    chat.root_client.max_retries = 0
    chat.root_async_client.max_retries = 0
    return chat


@pytest.mark.parametrize(
    ("base_url", "expected_url"),
    [
        ("", "https://api.openai.com/v1/chat/completions"),
        ("https://llm-gateway.example/v1", "https://llm-gateway.example/v1/chat/completions"),
    ],
)
def test_openai_chat_request_on_the_wire(mock_settings: Any, base_url: str, expected_url: str) -> None:
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json=_CHAT_COMPLETION_OK)

    chat = _openai_chat(mock_settings, handler, base_url)
    assert response_text(chat.invoke("hi").content) == "ok"
    assert response_text(asyncio.run(chat.ainvoke("hi")).content) == "ok"

    assert len(sent) == 2
    for request in sent:
        assert str(request.url) == expected_url
        assert request.headers["authorization"] == "Bearer sk-proj-test-fake"
        body = json.loads(request.content)
        assert body["model"] == "gpt-4o-mini"
        assert body["temperature"] == 0.0


@pytest.mark.parametrize(
    ("outcome", "retryable"),
    [
        (429, True),
        (503, True),
        (401, False),
        (400, False),
        (httpx2.ConnectError("refused"), True),
        (httpx2.ReadTimeout("slow"), True),
    ],
)
def test_openai_wire_errors_classify_for_retry(mock_settings: Any, outcome: int | Exception, retryable: bool) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if isinstance(outcome, Exception):
            raise outcome
        return httpx2.Response(outcome, json={"error": {"message": "x", "type": "x", "code": "x"}})

    chat = _openai_chat(mock_settings, handler)
    with pytest.raises(Exception) as caught:
        chat.invoke("hi")
    assert llm_mod._is_retryable_llm_error(caught.value) is retryable  # pyright: ignore[reportPrivateUsage]
