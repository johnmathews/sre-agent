"""Tests for the Claude Agent SDK agent path."""

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from prometheus_client import REGISTRY

from src.agent.demo import DEMO_STATUS_MESSAGE
from src.agent.sdk_agent import (
    _BLOCKED_BUILTINS,
    _STREAM_CLOSE_TIMEOUT_MS,
    _build_system_prompt,
    _prefix_tool_names,
    _summarize_sdk_tool_input,
    _tool_display_name,
    build_sdk_options,
    invoke_sdk_agent,
    stream_sdk_agent,
)
from src.agent.tool_registry import TOOL_SPECS, input_schema, tool_label
from tests.sdk_stream_fixtures import (
    GET_TIME,
    SEARCH_METRICS,
    End,
    Hook,
    Start,
    Step,
    Text,
    Thinking,
    ToolUse,
    as_query,
    build_stream,
    init,
    parallel_tools_run,
    rate_limit,
    result,
    status,
    tool_result,
)
from tests.test_tool_calls import LOGGER as TOOL_CALL_LOGGER
from tests.test_tool_calls import fields, tool_call_records

AGENT_SPECS = [s for s in TOOL_SPECS if "agent" in s.surfaces]


class TestPrefixToolNames:
    """Test system prompt tool name prefixing for the SDK path."""

    def test_prefixes_known_tool_names(self) -> None:
        text = "Use `prometheus_instant_query` to check metrics."
        result = _prefix_tool_names(text)
        assert "mcp__sre__prometheus_instant_query" in result

    def test_prefixes_multiple_tools(self) -> None:
        text = "Call grafana_get_alerts and then runbook_search."
        result = _prefix_tool_names(text)
        assert "mcp__sre__grafana_get_alerts" in result
        assert "mcp__sre__runbook_search" in result

    def test_does_not_double_prefix(self) -> None:
        text = "mcp__sre__prometheus_instant_query"
        result = _prefix_tool_names(text)
        # Should not become mcp__sre__mcp__sre__...
        assert "mcp__sre__mcp__sre__" not in result

    def test_leaves_non_tool_names_alone(self) -> None:
        text = "This is a normal sentence about CPU usage."
        result = _prefix_tool_names(text)
        assert result == text

    def test_tool_name_pattern_covers_registry(self) -> None:
        """Every tool on the SDK server is rewritten to its mcp__sre__ name; /mcp-only tools are not on it."""
        for spec in TOOL_SPECS:
            text = f"Call `{spec.name}` first."
            expected = f"Call `mcp__sre__{spec.name}` first." if "agent" in spec.surfaces else text
            assert _prefix_tool_names(text) == expected, spec.name


class TestBuildSystemPrompt:
    """Test system prompt construction."""

    @pytest.fixture(autouse=True)
    def _patch_settings(self, mock_settings: object) -> None:
        pass

    def test_contains_current_date(self) -> None:
        from datetime import UTC, datetime

        prompt = _build_system_prompt()
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        assert today in prompt

    def test_contains_tool_references(self) -> None:
        prompt = _build_system_prompt()
        # Should have MCP-prefixed tool names
        assert "mcp__sre__prometheus_instant_query" in prompt

    def test_contains_retention_cutoff(self) -> None:
        prompt = _build_system_prompt()
        assert "retains data" in prompt.lower() or "retention" in prompt.lower()

    def test_contains_weekday(self) -> None:
        from datetime import UTC, datetime

        prompt = _build_system_prompt()
        today_weekday = datetime.now(UTC).strftime("%A")
        assert today_weekday in prompt

    def test_contains_get_current_time_tool_with_mcp_prefix(self) -> None:
        prompt = _build_system_prompt()
        assert "mcp__sre__get_current_time" in prompt

    def test_contains_elapsed_time_guidance(self) -> None:
        prompt = _build_system_prompt()
        assert "Computing Elapsed Time" in prompt
        assert "epoch" in prompt.lower()

    def test_no_unfilled_placeholders(self) -> None:
        prompt = _build_system_prompt()
        # Catch leftover {placeholder} patterns from the prompt template
        import re

        leftover = re.findall(r"\{[a-z_]+\}", prompt)
        assert leftover == [], f"unfilled placeholders: {leftover}"


class TestBuildSdkOptions:
    """Test SDK options construction."""

    @pytest.fixture(autouse=True)
    def _patch_settings(self, mock_settings: object) -> None:
        pass

    def test_builds_options_with_correct_model(self) -> None:
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            options = build_sdk_options(model_override="claude-sonnet-4-20250514")
            assert options.model == "claude-sonnet-4-20250514"

    def test_has_mcp_servers(self) -> None:
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            options = build_sdk_options()
            assert "sre" in options.mcp_servers

    def test_allowed_tools_wildcard(self) -> None:
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            options = build_sdk_options()
            assert "mcp__sre__*" in options.allowed_tools

    def test_disallowed_tools_blocks_builtins(self) -> None:
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            options = build_sdk_options()
            for tool in _BLOCKED_BUILTINS:
                assert tool in options.disallowed_tools

    def test_permission_mode_makes_allowed_tools_an_allow_list(self) -> None:
        # bypassPermissions approves any loaded tool whatever allowed_tools says; dontAsk denies every unlisted one.
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            for demo in (False, True):
                options = build_sdk_options(demo=demo)
                assert options.permission_mode == "dontAsk"
                assert options.allowed_tools[0] == "mcp__sre__*"

    def test_max_turns_set(self) -> None:
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            options = build_sdk_options()
            assert options.max_turns == 25

    def test_env_strips_anthropic_api_key(self) -> None:
        """ANTHROPIC_API_KEY must be cleared so the CLI uses OAuth credentials."""
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            options = build_sdk_options()
            assert options.env.get("ANTHROPIC_API_KEY") == ""

    def test_exclude_reaches_the_sdk_server(self, mock_settings: Any) -> None:
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            build_sdk_options(exclude={"runbook_search"})
        mock_mcp.assert_called_once_with(mock_settings, exclude={"runbook_search"}, demo=False)

    def test_env_sets_stream_close_timeout(self) -> None:
        """CLAUDE_CODE_STREAM_CLOSE_TIMEOUT guards against CLI inactivity timer bug."""
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            options = build_sdk_options()
            assert options.env.get("CLAUDE_CODE_STREAM_CLOSE_TIMEOUT") == _STREAM_CLOSE_TIMEOUT_MS
            # Must be a large value (at least 10 minutes) to survive long agent loops
            assert int(_STREAM_CLOSE_TIMEOUT_MS) >= 600_000


class TestDocumentationMcp:
    """The external documentation MCP server: added only when its URL is set; its token goes in a header."""

    URL = "http://docs.test:8080/mcp"

    def _options(self, mock_settings: Any, url: str, token: str) -> Any:
        mock_settings.documentation_mcp_url = url
        mock_settings.documentation_mcp_token = token
        with patch("src.agent.sdk_agent.build_mcp_server") as mock_mcp:
            mock_mcp.return_value = MagicMock()
            return build_sdk_options(mock_settings)

    def test_absent_without_a_url(self, mock_settings: Any) -> None:
        options = self._options(mock_settings, "", "tok")
        assert "docs" not in options.mcp_servers
        assert "mcp__docs__*" not in options.allowed_tools

    def test_no_header_without_a_token(self, mock_settings: Any) -> None:
        options = self._options(mock_settings, self.URL, "")
        assert options.mcp_servers["docs"] == {"type": "http", "url": self.URL}
        assert "mcp__docs__*" in options.allowed_tools

    def test_the_token_is_sent_as_a_bearer_header(self, mock_settings: Any) -> None:
        options = self._options(mock_settings, self.URL, "docs-token-123")
        assert options.mcp_servers["docs"] == {
            "type": "http",
            "url": self.URL,
            "headers": {"Authorization": "Bearer docs-token-123"},
        }

    def test_surrounding_whitespace_is_dropped(self, mock_settings: Any) -> None:
        options = self._options(mock_settings, self.URL, "  docs-token-123\n")
        assert options.mcp_servers["docs"]["headers"] == {"Authorization": "Bearer docs-token-123"}

    def test_a_blank_token_sends_no_header(self, mock_settings: Any) -> None:
        options = self._options(mock_settings, self.URL, "   ")
        assert "headers" not in options.mcp_servers["docs"]


class TestToolDisplayName:
    """Test MCP prefix stripping for display."""

    def test_strips_sre_prefix(self) -> None:
        assert _tool_display_name("mcp__sre__prometheus_instant_query") == "prometheus_instant_query"

    def test_strips_docs_prefix(self) -> None:
        assert _tool_display_name("mcp__docs__search_docs") == "search_docs"

    def test_no_prefix_unchanged(self) -> None:
        assert _tool_display_name("runbook_search") == "runbook_search"

    def test_sre_prefix_takes_priority_over_docs(self) -> None:
        # Ensure sre prefix is checked first
        name = "mcp__sre__some_tool"
        result = _tool_display_name(name)
        assert result == "some_tool"


class TestSummarizeSdkToolInput:
    """Test parameter summary extraction for tool_start events."""

    def test_extracts_query_param(self) -> None:
        assert _summarize_sdk_tool_input({"query": "up{job='node'}"}) == "up{job='node'}"

    def test_extracts_search_term_param(self) -> None:
        assert _summarize_sdk_tool_input({"search_term": "disk"}) == "disk"

    def test_extracts_dashboard_param(self) -> None:
        assert _summarize_sdk_tool_input({"dashboard": "node-exporter"}) == "node-exporter"

    def test_summary_keys_are_real_parameters(self) -> None:
        """Each key is a parameter of some tool the SDK agent can call."""
        from src.agent.sdk_agent import _SUMMARY_KEYS

        params = {name for spec in AGENT_SPECS for name in input_schema(spec)["properties"]}
        assert [k for k in _SUMMARY_KEYS if k not in params] == []

    def test_summary_covers_every_required_string_parameter(self) -> None:
        """A tool that takes a required string shows something in its tool_start line."""
        for spec in AGENT_SPECS:
            schema = input_schema(spec)
            strings = [n for n in schema.get("required", []) if schema["properties"][n].get("type") == "string"]
            if strings:
                assert _summarize_sdk_tool_input({n: "x" for n in strings}) == "x", spec.name

    def test_returns_empty_for_no_matching_keys(self) -> None:
        assert _summarize_sdk_tool_input({"unrelated": "value"}) == ""

    def test_returns_empty_for_none(self) -> None:
        assert _summarize_sdk_tool_input(None) == ""

    def test_returns_empty_for_empty_dict(self) -> None:
        assert _summarize_sdk_tool_input({}) == ""

    def test_truncates_long_values(self) -> None:
        long_query = "x" * 200
        result = _summarize_sdk_tool_input({"query": long_query})
        assert len(result) == 80

    def test_skips_non_string_values(self) -> None:
        assert _summarize_sdk_tool_input({"query": 42}) == ""

    def test_priority_order(self) -> None:
        """First matching key in priority order wins."""
        result = _summarize_sdk_tool_input({"label": "container", "query": "up"})
        # 'query' comes before 'label' in the priority list
        assert result == "up"


class TestStreamLabels:
    @pytest.mark.integration
    async def test_every_tool_has_label_on_sdk_stream(self, mock_settings: Any) -> None:
        """Each tool's tool_start and tool_end events carry its registry label."""
        blocks = [ToolUseBlock(id=f"t{i}", name=f"mcp__sre__{s.name}", input={}) for i, s in enumerate(AGENT_SPECS)]

        async def fake_query(**kwargs: object):  # type: ignore[no-untyped-def]
            yield AssistantMessage(content=list(blocks), model="test-model")

        options = MagicMock()
        options.model = "test-model"
        with (
            patch("src.agent.sdk_agent.query", side_effect=fake_query),
            patch("src.agent.oauth_refresh.ensure_valid_token", new_callable=AsyncMock),
            patch("src.agent.sdk_agent._build_system_prompt", return_value="test prompt"),
            patch("src.agent.sdk_agent.record_sdk_metrics"),
            patch("src.agent.sdk_agent._post_response_actions", return_value=""),
        ):
            events = [ev async for ev in stream_sdk_agent(options, "hi")]

        expected = [(s.name, s.label) for s in AGENT_SPECS]
        starts = [(e["tool_name"], e["content"]) for e in events if e["type"] == "tool_start"]
        ends = [(e["tool_name"], e["content"]) for e in events if e["type"] == "tool_end"]
        assert starts == expected
        assert ends == expected


# ---------------------------------------------------------------------------
# LLM call status on the SDK path: one count per request, error when it fails
# ---------------------------------------------------------------------------


def _llm_calls(status: str) -> float:
    return REGISTRY.get_sample_value("sre_assistant_llm_calls_total", {"status": status}) or 0.0


async def _failing_query(**kwargs: object):  # type: ignore[no-untyped-def]
    raise RuntimeError("Command failed with exit code 1")
    yield  # pragma: no cover — makes this an async generator


async def _error_result_query(**kwargs: object):  # type: ignore[no-untyped-def]
    yield ResultMessage(
        subtype="error_max_turns",
        duration_ms=10,
        duration_api_ms=5,
        is_error=True,
        num_turns=1,
        session_id="test",
        result="Reached max turns",
    )


async def _cancelled_query(**kwargs: object):  # type: ignore[no-untyped-def]
    raise asyncio.CancelledError
    yield  # pragma: no cover — makes this an async generator


async def _slow_query(**kwargs: object):  # type: ignore[no-untyped-def]
    await asyncio.sleep(10)
    yield  # pragma: no cover — the /ask timeout cancels the sleep


def _sdk_patches(query_fn: Any, options: MagicMock, token: AsyncMock | None = None) -> Any:
    """Patch everything around ``query`` except the metrics, so the real counters move."""
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch("src.agent.sdk_agent.query", side_effect=query_fn))
    stack.enter_context(patch("src.agent.oauth_refresh.ensure_valid_token", token or AsyncMock()))
    stack.enter_context(patch("src.agent.sdk_agent._build_system_prompt", return_value="test prompt"))
    stack.enter_context(patch("src.agent.sdk_agent._post_response_actions", return_value=""))
    stack.enter_context(patch("src.agent.agent_errors.get_token_health", return_value=("healthy", None)))
    return stack


def _options() -> MagicMock:
    options = MagicMock()
    options.model = "test-model"
    options.env = {}
    return options


class TestSdkLlmCallStatus:
    @pytest.mark.integration
    async def test_stream_exception_counts_llm_error(self, mock_settings: Any) -> None:
        options = _options()
        errors, successes = _llm_calls("error"), _llm_calls("success")

        with _sdk_patches(_failing_query, options):
            events = [ev async for ev in stream_sdk_agent(options, "hi")]

        assert [ev["type"] for ev in events if ev["type"] == "error"] == ["error"]
        assert _llm_calls("error") - errors == 1.0
        assert _llm_calls("success") - successes == 0.0

    @pytest.mark.integration
    async def test_invoke_exception_counts_llm_error(self, mock_settings: Any) -> None:
        options = _options()
        errors, successes = _llm_calls("error"), _llm_calls("success")

        with _sdk_patches(_failing_query, options), pytest.raises(RuntimeError, match="exit code 1"):
            await invoke_sdk_agent(options, "hi")

        assert _llm_calls("error") - errors == 1.0
        assert _llm_calls("success") - successes == 0.0

    @pytest.mark.integration
    @pytest.mark.parametrize("path", ["stream", "invoke"])
    async def test_error_result_counts_llm_error_once(self, mock_settings: Any, path: str) -> None:
        """A ResultMessage with is_error goes through record_sdk_metrics once: one error, no success."""
        options = _options()
        errors, successes = _llm_calls("error"), _llm_calls("success")

        with _sdk_patches(_error_result_query, options):
            if path == "stream":
                _ = [ev async for ev in stream_sdk_agent(options, "hi")]
            else:
                _ = await invoke_sdk_agent(options, "hi")

        assert _llm_calls("error") - errors == 1.0
        assert _llm_calls("success") - successes == 0.0

    @pytest.mark.integration
    @pytest.mark.parametrize("path", ["stream", "invoke"])
    async def test_cancelled_query_counts_llm_error(self, mock_settings: Any, path: str) -> None:
        """A cancelled query records one LLM error and stays cancelled (#52)."""
        options = _options()
        errors, successes = _llm_calls("error"), _llm_calls("success")

        with _sdk_patches(_cancelled_query, options), pytest.raises(asyncio.CancelledError):
            if path == "stream":
                _ = [ev async for ev in stream_sdk_agent(options, "hi")]
            else:
                await invoke_sdk_agent(options, "hi")

        assert _llm_calls("error") - errors == 1.0
        assert _llm_calls("success") - successes == 0.0

    @pytest.mark.integration
    async def test_ask_timeout_counts_llm_error(self, mock_settings: Any) -> None:
        """/ask wraps the call in asyncio.wait_for; its timeout cancels the query mid-flight (#52)."""
        options = _options()
        errors = _llm_calls("error")

        with _sdk_patches(_slow_query, options), pytest.raises(TimeoutError):
            await asyncio.wait_for(invoke_sdk_agent(options, "hi"), timeout=0.05)

        assert _llm_calls("error") - errors == 1.0

    @pytest.mark.integration
    @pytest.mark.parametrize("path", ["stream", "invoke"])
    @pytest.mark.parametrize(
        "failure", [RuntimeError("refresh crashed"), asyncio.CancelledError()], ids=["raises", "cancelled"]
    )
    async def test_token_step_failure_counts_llm_error(
        self, mock_settings: Any, path: str, failure: BaseException
    ) -> None:
        """The token check runs before the query; when it fails or is cancelled, that is the request's LLM error."""
        options = _options()
        errors = _llm_calls("error")
        token = AsyncMock(side_effect=failure)

        with _sdk_patches(_error_result_query, options, token), pytest.raises(type(failure)):
            if path == "stream":
                _ = [ev async for ev in stream_sdk_agent(options, "hi")]
            else:
                await invoke_sdk_agent(options, "hi")

        assert _llm_calls("error") - errors == 1.0


# ---------------------------------------------------------------------------
# Per-call usage lines and docs MCP tool_call lines from the agent loop (W1)
# ---------------------------------------------------------------------------

_SDK_LOGGER = "src.observability.sdk_metrics"


def _usage(cache_creation: int, output: int) -> dict[str, int]:
    return {
        "input_tokens": 4,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": cache_creation,
        "output_tokens": output,
    }


async def _docs_run_query(**kwargs: object):  # type: ignore[no-untyped-def]
    """Three API calls: text + a docs tool use (one response, two blocks), an sre tool use, the answer."""
    yield AssistantMessage(
        content=[TextBlock(text="Let me look")], model="claude-test", usage=_usage(50000, 3), message_id="msg_1"
    )
    yield AssistantMessage(
        content=[ToolUseBlock(id="tu_docs", name="mcp__docs__search_docs", input={"query": "minecraft"})],
        model="claude-test",
        usage=_usage(50000, 30),
        message_id="msg_1",
    )
    yield UserMessage(content=[ToolResultBlock(tool_use_id="tu_docs", content=[{"type": "text", "text": "abcdef"}])])
    yield AssistantMessage(
        content=[ToolUseBlock(id="tu_sre", name="mcp__sre__container_status", input={"name": "minecraft"})],
        model="claude-test",
        usage=_usage(800, 20),
        message_id="msg_2",
    )
    yield UserMessage(content=[ToolResultBlock(tool_use_id="tu_sre", content="No containers")])
    yield AssistantMessage(
        content=[TextBlock(text="The final answer")], model="claude-test", usage=_usage(300, 150), message_id="msg_3"
    )
    yield ResultMessage(
        subtype="success",
        duration_ms=10,
        duration_api_ms=5,
        is_error=False,
        num_turns=3,
        session_id="test",
        result="The final answer",
    )


def _docs_calls() -> float:
    labels = {"tool_name": "search_docs", "status": "success", "source": "agent", "client": "agent"}
    return REGISTRY.get_sample_value("sre_assistant_tool_calls_total", labels) or 0.0


async def _run(path: str, options: MagicMock) -> None:
    if path == "stream":
        _ = [ev async for ev in stream_sdk_agent(options, "is minecraft ok?")]
    else:
        _ = await invoke_sdk_agent(options, "is minecraft ok?")


class TestSdkCallLines:
    @pytest.mark.integration
    @pytest.mark.parametrize("path", ["stream", "invoke"])
    async def test_one_sdk_call_line_per_api_call(
        self, mock_settings: Any, path: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Each distinct API call (message_id) writes one sdk_call line with its token counts.

        The run has no StreamEvents, so no final output count exists: output is "-" (tests/test_sdk_metrics.py).
        """
        caplog.set_level(logging.INFO, logger=_SDK_LOGGER)
        with _sdk_patches(_docs_run_query, _options()):
            await _run(path, _options())

        lines = [r.getMessage() for r in caplog.records if r.name == _SDK_LOGGER]
        calls = [line for line in lines if line.startswith("sdk_call ")]
        pattern = r"sdk_call n={} model=claude-test input=4 cache_read=1000 cache_creation={} output=- elapsed_ms=\d+$"
        assert len(calls) == 3
        assert re.match(pattern.format(1, 50000), calls[0]), calls[0]
        assert re.match(pattern.format(2, 800), calls[1]), calls[1]
        assert re.match(pattern.format(3, 300), calls[2]), calls[2]
        [summary] = [line for line in lines if line.startswith("sdk_request ")]
        assert re.match(r"sdk_request calls=3 elapsed_ms=\d+ first_message_ms=\d+$", summary), summary
        assert "Let me look" not in caplog.text
        assert "The final answer" not in caplog.text

    @pytest.mark.integration
    @pytest.mark.parametrize("path", ["stream", "invoke"])
    async def test_docs_tool_use_writes_tool_call_line(
        self, mock_settings: Any, path: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A docs MCP tool use gets the standard tool_call line and counter; the sre tool is left to its handler."""
        caplog.set_level(logging.INFO, logger=TOOL_CALL_LOGGER)
        before = _docs_calls()
        with _sdk_patches(_docs_run_query, _options()):
            await _run(path, _options())

        [record] = tool_call_records(caplog)
        got = fields(record)
        expected = ("search_docs", "agent", "agent", "success")
        assert (got["tool"], got["source"], got["client"], got["outcome"]) == expected
        assert got["result_chars"] == "6"
        assert _docs_calls() - before == 1.0

    @pytest.mark.integration
    async def test_failed_stream_still_writes_summary(
        self, mock_settings: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=_SDK_LOGGER)
        with _sdk_patches(_failing_query, _options()):
            _ = [ev async for ev in stream_sdk_agent(_options(), "hi")]

        summaries = [r.getMessage() for r in caplog.records if r.getMessage().startswith("sdk_request ")]
        assert len(summaries) == 1
        assert summaries[0].startswith("sdk_request calls=0 ")


# ---------------------------------------------------------------------------
# Answer text streamed as it is written: answer_delta and answer_reset (W4)
# ---------------------------------------------------------------------------


def _se(event: dict[str, Any]) -> StreamEvent:
    """One raw Anthropic stream event, as the SDK wraps it with include_partial_messages."""
    return StreamEvent(uuid="u", session_id="s", event=event)


def _text_start(index: int) -> StreamEvent:
    return _se({"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}})


def _text_delta(index: int, text: str) -> StreamEvent:
    return _se({"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text}})


def _tool_start(index: int, tool_id: str, name: str) -> StreamEvent:
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": {}}
    return _se({"type": "content_block_start", "index": index, "content_block": block})


def _block_stop(index: int) -> StreamEvent:
    return _se({"type": "content_block_stop", "index": index})


_MESSAGE_END = [
    _se({"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}}),
    _se({"type": "message_stop"}),
]


def _streamed_run(log: list[str] | None = None) -> Any:
    """Two API calls as the CLI streams them: "Let me check" + a tool use, then the answer in two chunks.

    Each AssistantMessage follows its block's content_block_stop, as the CLI emits them. ``log`` records
    "user_message" right before the tool result is yielded, so a test can see what the consumer got before it.
    """

    async def fake_query(**kwargs: object):  # type: ignore[no-untyped-def]
        yield _se({"type": "message_start", "message": {"id": "msg_1", "model": "claude-test"}})
        yield _text_start(0)
        yield _text_delta(0, "Let me ")
        yield _text_delta(0, "check")
        yield _block_stop(0)
        yield AssistantMessage(
            content=[TextBlock(text="Let me check")], model="claude-test", usage=_usage(500, 2), message_id="msg_1"
        )
        yield _tool_start(1, "tu_1", "mcp__sre__container_status")
        yield _se(
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{"}}
        )
        yield _block_stop(1)
        yield AssistantMessage(
            content=[ToolUseBlock(id="tu_1", name="mcp__sre__container_status", input={"name": "minecraft"})],
            model="claude-test",
            usage=_usage(500, 9),
            message_id="msg_1",
        )
        for ev in _MESSAGE_END:
            yield ev
        if log is not None:
            log.append("user_message")
        yield UserMessage(content=[ToolResultBlock(tool_use_id="tu_1", content="No containers")])
        yield _se({"type": "message_start", "message": {"id": "msg_2", "model": "claude-test"}})
        yield _text_start(0)
        yield _text_delta(0, "Minecraft is ")
        yield _text_delta(0, "**healthy**.")
        yield _block_stop(0)
        yield AssistantMessage(
            content=[TextBlock(text="Minecraft is **healthy**.")],
            model="claude-test",
            usage=_usage(100, 20),
            message_id="msg_2",
        )
        yield _se({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 20}})
        yield _se({"type": "message_stop"})
        yield ResultMessage(
            subtype="success",
            duration_ms=10,
            duration_api_ms=5,
            is_error=False,
            num_turns=2,
            session_id="test",
            result="Minecraft is **healthy**.",
        )

    return fake_query


def _shown_text(events: list[dict[str, str]]) -> str:
    """What a client shows as streamed answer text when the run ends: deltas since the last reset."""
    text = ""
    for ev in events:
        if ev["type"] == "answer_delta":
            text += ev["content"]
        elif ev["type"] == "answer_reset":
            text = ""
    return text


_PHASE_STATUSES = {"Initializing...", "Thinking...", "Synthesizing response..."}


def _model_statuses(events: list[dict[str, str]]) -> list[str]:
    """The status lines that come from model text, not from the run's phases."""
    return [ev["content"] for ev in events if ev["type"] == "status" and ev["content"] not in _PHASE_STATUSES]


def _marker(log: list[str]) -> Callable[[str], Hook]:
    """A ``Hook`` factory: ``mark("x")`` in a stream logs "x" when the stream reaches it, among the logged events."""
    return lambda name: Hook(lambda: log.append(name))


def _answer(message_id: str, text: str) -> list[Step]:
    """The closing API call: one text block, then the ResultMessage carrying the same text."""
    return [status(), Start(message_id, start_output=1), Text(text), End(20, "end_turn"), result(31, text=text)]


def _preamble_run() -> list[Step]:
    """A two-line preamble streamed in two chunks, a tool use, then the answer."""
    return [
        init(),
        status(),
        Start("msg_a"),
        Text("Checking the clock first.\nThen the load.", ("Checking the clock", " first.\nThen the load.")),
        ToolUse("toolu_time", GET_TIME),
        End(11),
        rate_limit(),
        tool_result("toolu_time", "22:00"),
        *_answer("msg_b", "It is 22:00."),
    ]


async def _run_steps(steps: list[Step], log: list[str] | None = None, *, partial: bool = True) -> list[dict[str, str]]:
    """``stream_sdk_agent`` over a ``build_stream`` run; ``log`` gets "tool_start <name>" / "tool_end <name>" lines."""
    events: list[dict[str, str]] = []
    with _sdk_patches(as_query(build_stream(steps, partial=partial)), _options()):
        async for ev in stream_sdk_agent(_options(), "q"):
            events.append(ev)
            if log is not None and ev["type"] in ("tool_start", "tool_end"):
                log.append(f"{ev['type']} {ev['tool_name']}")
    return events


class TestPartialMessageOptions:
    @pytest.fixture(autouse=True)
    def _patch_settings(self, mock_settings: object) -> None:
        pass

    def test_build_sdk_options_asks_for_partial_messages(self) -> None:
        with patch("src.agent.sdk_agent.build_mcp_server", return_value=MagicMock()):
            assert build_sdk_options().include_partial_messages is True

    def test_demo_options_do_not(self) -> None:
        """The demo never streams model text (it hides the model's text behind DEMO_STATUS_MESSAGE)."""
        with patch("src.agent.sdk_agent.build_mcp_server", return_value=MagicMock()):
            assert build_sdk_options(demo=True).include_partial_messages is False

    @staticmethod
    async def _options_reaching_query(path: str, built: Any) -> Any:
        seen: list[Any] = []

        async def capture(**kwargs: Any):  # type: ignore[no-untyped-def]
            seen.append(kwargs["options"])
            yield ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id="t",
                result="ok",
            )

        with (
            patch("src.agent.sdk_agent.query", side_effect=capture),
            patch("src.agent.oauth_refresh.ensure_valid_token", new_callable=AsyncMock),
            patch("src.agent.sdk_agent._build_system_prompt", return_value="fresh prompt"),
            patch("src.agent.sdk_agent._post_response_actions", return_value=""),
            patch("src.agent.sdk_agent.record_sdk_metrics"),
        ):
            if path == "stream":
                _ = [ev async for ev in stream_sdk_agent(built, "hi")]
            else:
                await invoke_sdk_agent(built, "hi")
        [options] = seen
        return options

    @pytest.mark.integration
    async def test_stream_rebuild_carries_every_field_build_sdk_options_sets(self) -> None:
        """stream_sdk_agent rebuilds ClaudeAgentOptions field by field; a field it forgets is silently dropped."""
        import dataclasses

        from claude_agent_sdk import ClaudeAgentOptions

        with patch("src.agent.sdk_agent.build_mcp_server", return_value=MagicMock()):
            built = build_sdk_options()
        got = await self._options_reaching_query("stream", built)

        defaults = ClaudeAgentOptions()
        set_fields = [
            f.name
            for f in dataclasses.fields(ClaudeAgentOptions)
            if f.name != "system_prompt" and getattr(built, f.name) != getattr(defaults, f.name)
        ]
        assert "include_partial_messages" in set_fields
        # The CLI isolation (src/agent/sdk_isolation.py) is part of what the rebuild must keep.
        for isolation_field in ("setting_sources", "strict_mcp_config", "tools", "skills", "settings", "extra_args"):
            assert isolation_field in set_fields
        dropped = [name for name in set_fields if getattr(got, name) != getattr(built, name)]
        assert not dropped, f"stream_sdk_agent drops {dropped}"
        assert got.system_prompt == "fresh prompt"

    @pytest.mark.integration
    async def test_invoke_does_not_stream_partial_messages(self) -> None:
        """invoke_sdk_agent wants only the finished messages: no StreamEvent traffic for /ask, the report or evals."""
        with patch("src.agent.sdk_agent.build_mcp_server", return_value=MagicMock()):
            built = build_sdk_options()
        got = await self._options_reaching_query("invoke", built)
        assert got.include_partial_messages is False


class TestAnswerDeltas:
    @pytest.mark.integration
    async def test_text_deltas_stream_before_the_answer(self, mock_settings: Any) -> None:
        with _sdk_patches(_streamed_run(), _options()):
            events = [ev async for ev in stream_sdk_agent(_options(), "is minecraft ok?")]

        types = [ev["type"] for ev in events]
        deltas = [ev["content"] for ev in events if ev["type"] == "answer_delta"]
        assert deltas == ["Let me ", "check", "Minecraft is ", "**healthy**."]
        assert types[-1] == "answer"
        assert max(i for i, t in enumerate(types) if t == "answer_delta") < types.index("answer")
        assert events[-1]["content"] == "Minecraft is **healthy**."

    @pytest.mark.integration
    async def test_text_before_a_tool_call_is_reset(self, mock_settings: Any) -> None:
        """Pre-tool text ("Let me check") is withdrawn as soon as the tool use starts, then shown as a status line."""
        with _sdk_patches(_streamed_run(), _options()):
            events = [ev async for ev in stream_sdk_agent(_options(), "is minecraft ok?")]

        types = [ev["type"] for ev in events]
        assert types.count("answer_reset") == 1
        reset = types.index("answer_reset")
        assert types.index("answer_delta") < reset < types.index("tool_start")
        assert events[reset] == {"type": "answer_reset", "content": ""}
        assert _shown_text(events) == "Minecraft is **healthy**."
        # The preamble's status comes right after its reset, once: not while it is still in the answer bubble.
        assert events[reset + 1] == {"type": "status", "content": "Let me check"}
        assert _model_statuses(events) == ["Let me check"]

    @pytest.mark.integration
    async def test_the_streamed_answer_is_not_repeated_as_a_status(self, mock_settings: Any) -> None:
        """#112: the answer already streamed as answer_delta; its finished TextBlock adds no status line."""
        with _sdk_patches(_streamed_run(), _options()):
            events = [ev async for ev in stream_sdk_agent(_options(), "is minecraft ok?")]

        statuses = [ev["content"] for ev in events if ev["type"] == "status"]
        assert "Minecraft is **healthy**." not in statuses
        assert "Let me check" in statuses

    @pytest.mark.integration
    async def test_a_withdrawn_preamble_shows_its_first_line(self, mock_settings: Any) -> None:
        """On the realistic stream: the preamble's first line is the only model status, right after its reset."""
        events = await _run_steps(_preamble_run())

        reset = [ev["type"] for ev in events].index("answer_reset")
        assert events[reset + 1] == {"type": "status", "content": "Checking the clock first."}
        assert _model_statuses(events) == ["Checking the clock first."]
        assert _shown_text(events) == "It is 22:00."

    @pytest.mark.integration
    async def test_text_after_the_last_tool_use_is_withdrawn_when_the_next_call_starts(
        self, mock_settings: Any
    ) -> None:
        """Text a response writes after its tool use is not the answer: the next API call's start withdraws it."""
        steps = [
            init(),
            Start("msg_a"),
            ToolUse("toolu_time", GET_TIME),
            Text("I'll also look at the load."),
            End(11),
            tool_result("toolu_time", "22:00"),
            Start("msg_b"),
            Text("Let me check the load."),
            ToolUse("toolu_load", SEARCH_METRICS, {"search_term": "load"}),
            End(12),
            tool_result("toolu_load", "node_load1"),
            *_answer("msg_c", "Load is low."),
        ]
        events = await _run_steps(steps)

        types = [ev["type"] for ev in events]
        assert types.count("answer_reset") == 2
        assert _model_statuses(events) == ["I'll also look at the load.", "Let me check the load."]
        assert _shown_text(events) == "Load is low."

    @pytest.mark.integration
    async def test_without_streamed_text_every_text_block_is_a_status(self, mock_settings: Any) -> None:
        """Pin: with no partial messages nothing streams, so each finished TextBlock is a status, as before #112."""
        events = await _run_steps(_preamble_run(), partial=False)

        types = [ev["type"] for ev in events]
        assert "answer_delta" not in types
        assert "answer_reset" not in types
        assert _model_statuses(events) == ["Checking the clock first.", "It is 22:00."]

    @pytest.mark.integration
    async def test_demo_text_blocks_stay_demo_statuses(self, mock_settings: Any) -> None:
        """Pin: the demo streams no text, and each finished TextBlock is DEMO_STATUS_MESSAGE, never the model's text."""
        demo = MagicMock()
        demo.get.return_value = True
        with patch("src.agent.sdk_agent.demo_request", demo):
            events = await _run_steps(_preamble_run())

        assert _model_statuses(events) == [DEMO_STATUS_MESSAGE, DEMO_STATUS_MESSAGE]

    @pytest.mark.integration
    async def test_a_tool_use_without_stream_events_still_resets(self, mock_settings: Any) -> None:
        """The ToolUseBlock itself resets streamed text when no content_block_start came for it."""

        async def fake_query(**kwargs: object):  # type: ignore[no-untyped-def]
            yield _text_delta(0, "Looking")
            yield AssistantMessage(
                content=[ToolUseBlock(id="t", name="mcp__sre__get_current_time", input={})], model="m"
            )
            yield UserMessage(content=[ToolResultBlock(tool_use_id="t", content="now")])
            yield AssistantMessage(content=[TextBlock(text="Done")], model="m")

        with _sdk_patches(fake_query, _options()):
            events = [ev async for ev in stream_sdk_agent(_options(), "hi")]

        types = [ev["type"] for ev in events]
        reset = types.index("answer_reset")
        assert types.index("answer_delta") < reset < types.index("tool_start")
        assert events[reset + 1] == {"type": "status", "content": "Looking"}
        assert _shown_text(events) == ""

    @pytest.mark.integration
    async def test_stream_events_and_other_messages_do_not_end_a_tool(self, mock_settings: Any) -> None:
        """Only the tool's result ends it: not the stream events after its block, a RateLimitEvent or a status message.

        All of these arrive before the tool has run (probe 2).
        """
        log: list[str] = []
        mark = _marker(log)
        steps = [
            Start("msg_a"),
            ToolUse("toolu_time", GET_TIME),
            End(11),
            rate_limit(),
            status(),
            mark("result"),
            tool_result("toolu_time", "22:00"),
            *_answer("msg_b", "It is 22:00."),
        ]
        await _run_steps(steps, log)

        assert log == ["tool_start get_current_time", "result", "tool_end get_current_time"]

    @pytest.mark.integration
    async def test_demo_streams_no_model_text(self, mock_settings: Any) -> None:
        demo = MagicMock()
        demo.get.return_value = True
        with _sdk_patches(_streamed_run(), _options()), patch("src.agent.sdk_agent.demo_request", demo):
            events = [ev async for ev in stream_sdk_agent(_options(), "is minecraft ok?")]

        types = [ev["type"] for ev in events]
        assert "answer_delta" not in types
        assert "answer_reset" not in types
        assert types[-1] == "answer"

    @pytest.mark.integration
    async def test_stream_events_keep_one_sdk_call_line_per_api_call(
        self, mock_settings: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """StreamEvents between the blocks of one response must not split it into several sdk_call lines."""
        caplog.set_level(logging.INFO, logger=_SDK_LOGGER)
        with _sdk_patches(_streamed_run(), _options()):
            _ = [ev async for ev in stream_sdk_agent(_options(), "is minecraft ok?")]

        lines = [r.getMessage() for r in caplog.records if r.name == _SDK_LOGGER]
        calls = [line for line in lines if line.startswith("sdk_call ")]
        assert len(calls) == 2, calls
        assert " output=9 " in calls[0]
        assert " output=20 " in calls[1]
        assert "Let me" not in caplog.text


class TestToolEnds:
    """#110: a tool ends when its own result arrives, whatever else the CLI sends in between."""

    @pytest.mark.integration
    async def test_parallel_tools_end_on_their_own_results(self, mock_settings: Any) -> None:
        """Probe 2's order: both blocks, a RateLimitEvent, then A's result, then B's. A does not end at B's block."""
        log: list[str] = []
        mark = _marker(log)
        steps = [
            init(),
            status(),
            Start("msg_a", cache_read=12423, cache_creation=11132),
            Thinking(),
            ToolUse("toolu_time", GET_TIME),
            ToolUse("toolu_search", SEARCH_METRICS, {"search_term": "node_load"}),
            End(11),
            rate_limit(),
            mark("result time"),
            tool_result("toolu_time", "22:00"),
            mark("result search"),
            tool_result("toolu_search", "node_load1"),
            *_answer("msg_b", "It is 22:00 and the load is low."),
        ]
        await _run_steps(steps, log)

        assert log == [
            "tool_start get_current_time",
            "tool_start prometheus_search_metrics",
            "result time",
            "tool_end get_current_time",
            "result search",
            "tool_end prometheus_search_metrics",
        ]

    @pytest.mark.integration
    async def test_probe_one_order(self, mock_settings: Any) -> None:
        """Probe 1's order: A's result between the two blocks, a RateLimitEvent before B's result."""
        log: list[str] = []
        mark = _marker(log)
        steps: list[Step] = []
        for step in parallel_tools_run():
            if isinstance(step, UserMessage):
                [block] = step.content
                assert isinstance(block, ToolResultBlock)
                steps.append(mark(f"result {block.tool_use_id}"))
            steps.append(step)
        await _run_steps(steps, log)

        assert log == [
            "tool_start get_current_time",
            "result toolu_time",
            "tool_end get_current_time",
            "tool_start prometheus_search_metrics",
            "result toolu_search",
            "tool_end prometheus_search_metrics",
        ]

    @pytest.mark.integration
    async def test_an_error_result_ends_its_tool_in_result_order(self, mock_settings: Any) -> None:
        """B's error result arrives first: B ends then, A only on its own result."""
        log: list[str] = []
        mark = _marker(log)
        steps = [
            Start("msg_a"),
            ToolUse("toolu_time", GET_TIME),
            ToolUse("toolu_search", SEARCH_METRICS, {"search_term": "node_load"}),
            End(11),
            mark("result search"),
            tool_result("toolu_search", "boom", is_error=True),
            mark("result time"),
            tool_result("toolu_time", "22:00"),
            *_answer("msg_b", "It is 22:00."),
        ]
        await _run_steps(steps, log)

        assert log == [
            "tool_start get_current_time",
            "tool_start prometheus_search_metrics",
            "result search",
            "tool_end prometheus_search_metrics",
            "result time",
            "tool_end get_current_time",
        ]

    @pytest.mark.integration
    async def test_one_message_with_two_results_ends_both_in_order(self, mock_settings: Any) -> None:
        log: list[str] = []
        steps = [
            Start("msg_a"),
            ToolUse("toolu_time", GET_TIME),
            ToolUse("toolu_search", SEARCH_METRICS),
            End(11),
            UserMessage(
                content=[
                    ToolResultBlock(tool_use_id="toolu_search", content="node_load1"),
                    ToolResultBlock(tool_use_id="toolu_time", content="22:00"),
                ]
            ),
            *_answer("msg_b", "It is 22:00."),
        ]
        events = await _run_steps(steps, log)

        assert log[2:] == ["tool_end prometheus_search_metrics", "tool_end get_current_time"]
        assert [ev["content"] for ev in events if ev["type"] == "tool_end"] == [
            tool_label("prometheus_search_metrics"),
            tool_label("get_current_time"),
        ]

    @pytest.mark.integration
    async def test_an_unanswered_tool_ends_after_the_stream(self, mock_settings: Any) -> None:
        """A result for another id, or a UserMessage of plain text, ends nothing; the tool ends after the stream."""
        log: list[str] = []
        mark = _marker(log)
        steps = [
            Start("msg_a"),
            ToolUse("toolu_time", GET_TIME),
            End(11),
            rate_limit(),
            tool_result("toolu_other", "not ours"),
            UserMessage(content="plain text"),
            result(11, text="Stopped."),
            mark("stream over"),
        ]
        events = await _run_steps(steps, log)

        assert log == ["tool_start get_current_time", "stream over", "tool_end get_current_time"]
        types = [ev["type"] for ev in events]
        assert types.index("tool_end") < types.index("answer")
        # The flushed end still names its tool, so the UI times it from its own start.
        assert [ev.get("tool_id") for ev in events if ev["type"] in ("tool_start", "tool_end")] == [
            "toolu_time",
            "toolu_time",
        ]

    @pytest.mark.integration
    async def test_tool_events_carry_the_tool_use_id(self, mock_settings: Any) -> None:
        """#110: two parallel calls of one tool share a name, so the UI pairs start and end by the tool-use id."""
        steps = [
            Start("msg_a"),
            ToolUse("toolu_one", GET_TIME),
            ToolUse("toolu_two", GET_TIME),
            End(11),
            rate_limit(),
            tool_result("toolu_two", "22:00"),
            tool_result("toolu_one", "22:00"),
            *_answer("msg_b", "It is 22:00."),
        ]
        events = await _run_steps(steps)

        tool_events = [(ev["type"], ev["tool_name"], ev.get("tool_id")) for ev in events if "tool_name" in ev]
        assert tool_events == [
            ("tool_start", "get_current_time", "toolu_one"),
            ("tool_start", "get_current_time", "toolu_two"),
            ("tool_end", "get_current_time", "toolu_two"),
            ("tool_end", "get_current_time", "toolu_one"),
        ]


# ---------------------------------------------------------------------------
# CLI isolation: every ClaudeAgentOptions the app builds starts the CLI without the host's Claude Code setup
# ---------------------------------------------------------------------------


def _assert_isolated(options: Any) -> None:
    """The isolation src/agent/sdk_isolation.py applies, as the options carry it."""
    import json

    assert options.setting_sources == [], "filesystem settings must be off"
    assert options.strict_mcp_config is True, "only the MCP servers passed may load"
    assert options.tools == [], "no built-in tool"
    assert options.skills == [], "no skill"
    assert "disable-slash-commands" in options.extra_args
    assert options.extra_args["disable-slash-commands"] is None
    assert json.loads(options.settings) == {"autoMemoryEnabled": False}
    assert options.env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert options.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert options.env["ANTHROPIC_API_KEY"] == ""


class TestCliIsolation:
    """A builder that forgets the isolation lets the CLI load the host's plugins, skills, connectors and CLAUDE.md
    (425 tools and a 259k-token first call on a developer Mac)."""

    @staticmethod
    async def _build(builder: str) -> Any:
        from claude_agent_sdk import ClaudeAgentOptions

        from src.eval.judge import _claude_options

        bare = ClaudeAgentOptions(model="m", env={"ANTHROPIC_API_KEY": ""})
        with patch("src.agent.sdk_agent.build_mcp_server", return_value=MagicMock()):
            if builder == "build_sdk_options":
                return build_sdk_options()
            if builder == "build_sdk_options_demo":
                return build_sdk_options(demo=True)
            if builder == "stream_rebuild":
                return await TestPartialMessageOptions._options_reaching_query("stream", bare)
            if builder == "invoke_rebuild":
                return await TestPartialMessageOptions._options_reaching_query("invoke", bare)
            if builder == "eval_judge":
                return _claude_options("claude-haiku-4-5-20251001")
        raise AssertionError(builder)

    @pytest.mark.integration
    @pytest.mark.parametrize(
        "builder", ["build_sdk_options", "build_sdk_options_demo", "stream_rebuild", "invoke_rebuild", "eval_judge"]
    )
    async def test_every_builder_isolates_the_cli(self, builder: str, mock_settings: Any) -> None:
        _assert_isolated(await self._build(builder))

    def test_isolated_options_keeps_the_callers_env(self) -> None:
        from src.agent.sdk_isolation import isolated_options

        env = isolated_options(model="m", env={"ANTHROPIC_API_KEY": "", "CLAUDE_CODE_STREAM_CLOSE_TIMEOUT": "9"}).env
        assert env["CLAUDE_CODE_STREAM_CLOSE_TIMEOUT"] == "9"
        assert env["ANTHROPIC_API_KEY"] == ""
        assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"

    def test_cli_command_carries_the_isolation_flags(self, mock_settings: Any) -> None:
        """The SDK turns the options into these CLI flags (claude_agent_sdk 0.2.189); a renamed option shows here."""
        import dataclasses

        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        server = {"type": "sdk", "name": "sre", "instance": object()}
        with patch("src.agent.sdk_agent.build_mcp_server", return_value=server):
            options = dataclasses.replace(build_sdk_options(), cli_path="claude")
        cmd = SubprocessCLITransport(prompt="hi", options=options)._build_command()
        assert "--setting-sources=" in cmd
        assert "--strict-mcp-config" in cmd
        assert cmd[cmd.index("--tools") + 1] == ""
        assert "--disable-slash-commands" in cmd
        assert cmd[cmd.index("--settings") + 1] == '{"autoMemoryEnabled": false}'
