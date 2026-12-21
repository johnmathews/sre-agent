"""Tests for SDK observability metrics extraction."""

import logging
from unittest.mock import patch

import pytest
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from prometheus_client import REGISTRY

from src.observability.sdk_metrics import (
    SdkRequestTrace,
    extract_tool_names,
    format_sdk_call_line,
    format_sdk_init_line,
    format_sdk_request_line,
    record_sdk_metrics,
)
from tests.sdk_stream_fixtures import (
    GET_TIME,
    End,
    Start,
    Step,
    Text,
    Thinking,
    ToolUse,
    build_stream,
    parallel_tools_run,
    rate_limit,
    status,
    stream_event,
    tool_result,
)
from tests.test_tool_calls import LOGGER as TOOL_CALL_LOGGER
from tests.test_tool_calls import fields, tool_call_records


def _llm_calls(status: str) -> float:
    return REGISTRY.get_sample_value("sre_assistant_llm_calls_total", {"status": status}) or 0.0


def _result(is_error: bool) -> ResultMessage:
    return ResultMessage(
        subtype="error_during_execution" if is_error else "success",
        duration_ms=1000,
        duration_api_ms=800,
        is_error=is_error,
        num_turns=1,
        session_id="test",
        total_cost_usd=0.01,
        usage={"input_tokens": 100, "output_tokens": 50},
    )


def _total(sample_name: str) -> float:
    """The sum of every labelled sample with this name in the default registry."""
    return sum(sample.value for metric in REGISTRY.collect() for sample in metric.samples if sample.name == sample_name)


class TestExtractToolNames:
    """Test tool name extraction from SDK messages."""

    def test_extracts_tool_names_from_assistant_messages(self) -> None:
        messages = [
            AssistantMessage(
                content=[
                    ToolUseBlock(id="1", name="mcp__sre__prometheus_instant_query", input={}),
                    TextBlock(text="Result..."),
                ],
                model="claude-opus-4-6",
            )
        ]
        names = extract_tool_names(messages)
        assert names == ["prometheus_instant_query"]

    def test_strips_mcp_prefix(self) -> None:
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="1", name="mcp__sre__grafana_get_alerts", input={})],
                model="claude-opus-4-6",
            )
        ]
        names = extract_tool_names(messages)
        assert names == ["grafana_get_alerts"]

    def test_handles_no_tool_calls(self) -> None:
        messages = [
            AssistantMessage(
                content=[TextBlock(text="Just text, no tools.")],
                model="claude-opus-4-6",
            )
        ]
        names = extract_tool_names(messages)
        assert names == []

    def test_handles_empty_messages(self) -> None:
        assert extract_tool_names([]) == []

    def test_handles_multiple_tool_calls(self) -> None:
        messages = [
            AssistantMessage(
                content=[
                    ToolUseBlock(id="1", name="mcp__sre__prometheus_search_metrics", input={}),
                    ToolUseBlock(id="2", name="mcp__sre__prometheus_instant_query", input={}),
                ],
                model="claude-opus-4-6",
            )
        ]
        names = extract_tool_names(messages)
        assert names == ["prometheus_search_metrics", "prometheus_instant_query"]


class TestRecordSdkMetrics:
    """Test Prometheus metrics recording from SDK messages."""

    def test_records_without_error(self) -> None:
        """record_sdk_metrics should never raise."""
        messages = [
            AssistantMessage(
                content=[TextBlock(text="Hello")],
                model="claude-opus-4-6",
            )
        ]
        result = ResultMessage(
            subtype="success",
            duration_ms=1000,
            duration_api_ms=800,
            is_error=False,
            num_turns=1,
            session_id="test",
            total_cost_usd=0.01,
            usage={"input_tokens": 100, "output_tokens": 50},
        )
        # Should not raise
        record_sdk_metrics(messages, result)

    def test_handles_none_result(self) -> None:
        """record_sdk_metrics with no result message should not raise."""
        messages = [
            AssistantMessage(
                content=[TextBlock(text="Hello")],
                model="claude-opus-4-6",
            )
        ]
        record_sdk_metrics(messages, None)

    def test_handles_empty_messages(self) -> None:
        record_sdk_metrics([], None)

    def test_does_not_count_tool_calls(self) -> None:
        """The SDK tool server's handler counts each call; counting ToolUseBlocks here as well would double it."""
        messages = [
            AssistantMessage(
                content=[
                    ToolUseBlock(id="1", name="mcp__sre__prometheus_instant_query", input={}),
                    ToolUseBlock(id="2", name="mcp__sre__grafana_get_alerts", input={}),
                ],
                model="claude-opus-4-6",
            )
        ]
        calls_before = _total("sre_assistant_tool_calls_total")
        durations_before = _total("sre_assistant_tool_call_duration_seconds_count")

        record_sdk_metrics(messages, None)

        assert _total("sre_assistant_tool_calls_total") == calls_before
        assert _total("sre_assistant_tool_call_duration_seconds_count") == durations_before


class TestSdkLlmStatus:
    """One LLM call per SDK request, counted as an error when the request did not produce a good result."""

    def test_sdk_result_is_error_counts_llm_error(self) -> None:
        errors, successes = _llm_calls("error"), _llm_calls("success")

        record_sdk_metrics([], _result(is_error=True))

        assert _llm_calls("error") - errors == 1.0
        assert _llm_calls("success") - successes == 0.0

    def test_sdk_no_result_counts_llm_error(self) -> None:
        errors, successes = _llm_calls("error"), _llm_calls("success")

        record_sdk_metrics([], None)

        assert _llm_calls("error") - errors == 1.0
        assert _llm_calls("success") - successes == 0.0

    def test_sdk_good_result_counts_llm_success(self) -> None:
        """Pin: a result without is_error is one successful LLM call."""
        errors, successes = _llm_calls("error"), _llm_calls("success")

        record_sdk_metrics([], _result(is_error=False))

        assert _llm_calls("success") - successes == 1.0
        assert _llm_calls("error") - errors == 0.0

    def test_recording_failure_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch("src.observability.sdk_metrics._record_sdk_metrics_inner", side_effect=RuntimeError("boom")),
            caplog.at_level(logging.DEBUG, logger="src.observability.sdk_metrics"),
        ):
            record_sdk_metrics([], None)

        [record] = [r for r in caplog.records if r.name == "src.observability.sdk_metrics"]
        assert record.levelno == logging.WARNING
        assert record.exc_info is not None


# ---------------------------------------------------------------------------
# Per-call usage lines and the request summary (SdkRequestTrace)
# ---------------------------------------------------------------------------

SDK_LOGGER = "src.observability.sdk_metrics"
_USAGE = {"input_tokens": 3, "cache_read_input_tokens": 1200, "cache_creation_input_tokens": 45000, "output_tokens": 7}


class _Clock:
    """A monotonic clock the test moves by hand, in seconds."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _sdk_lines(caplog: pytest.LogCaptureFixture, prefix: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == SDK_LOGGER and r.getMessage().startswith(prefix)]


class TestFormatLines:
    def test_call_line_has_the_four_token_counts(self) -> None:
        line = format_sdk_call_line(2, "claude-opus-4-6", _USAGE, 1534)

        assert line == (
            "sdk_call n=2 model=claude-opus-4-6 input=3 cache_read=1200 cache_creation=45000 output=7 elapsed_ms=1534"
        )

    def test_call_line_without_usage_shows_dashes(self) -> None:
        line = format_sdk_call_line(1, "claude-opus-4-6", None, 10)

        assert "input=- cache_read=- cache_creation=- output=- " in line

    def test_call_line_missing_key_is_zero(self) -> None:
        line = format_sdk_call_line(1, "m", {"input_tokens": 5}, 10)

        assert "input=5 cache_read=0 cache_creation=0 output=0 " in line

    def test_request_line(self) -> None:
        assert format_sdk_request_line(3, 64012, 5210) == "sdk_request calls=3 elapsed_ms=64012 first_message_ms=5210"

    def test_request_line_without_assistant_message(self) -> None:
        assert format_sdk_request_line(0, 900, None) == "sdk_request calls=0 elapsed_ms=900 first_message_ms=-"


class TestSdkRequestTrace:
    def test_one_line_per_distinct_api_call(self, caplog: pytest.LogCaptureFixture) -> None:
        """Blocks of one API response share a message_id: one sdk_call line, with the last block's usage.

        No StreamEvent came (the invoke path), so no final output count exists: output is "-".
        """
        clock = _Clock()
        trace = SdkRequestTrace(clock=clock)
        caplog.set_level(logging.INFO, logger=SDK_LOGGER)

        clock.now = 102.0
        trace.observe(AssistantMessage(content=[TextBlock(text="hm")], model="m", usage=_USAGE, message_id="a"))
        clock.now = 102.5
        trace.observe(
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="mcp__sre__x", input={})],
                model="m",
                usage={**_USAGE, "cache_read_input_tokens": 1300},
                message_id="a",
            )
        )
        clock.now = 104.0
        trace.observe(AssistantMessage(content=[TextBlock(text="done")], model="m", usage=_USAGE, message_id="b"))
        clock.now = 104.25
        trace.finish()

        assert _sdk_lines(caplog, "sdk_call ") == [
            "sdk_call n=1 model=m input=3 cache_read=1300 cache_creation=45000 output=- elapsed_ms=2500",
            "sdk_call n=2 model=m input=3 cache_read=1200 cache_creation=45000 output=- elapsed_ms=4000",
        ]
        assert _sdk_lines(caplog, "sdk_request ") == ["sdk_request calls=2 elapsed_ms=4250 first_message_ms=2000"]

    def test_stream_events_do_not_split_a_call(self, caplog: pytest.LogCaptureFixture) -> None:
        """Real stream events frame and sit between the blocks of one response: still one call, output final."""
        clock = _Clock()
        trace = SdkRequestTrace(clock=clock)
        caplog.set_level(logging.INFO, logger=SDK_LOGGER)
        steps: list[Step] = [
            Start("msg_a", input_tokens=3, cache_read=1200, cache_creation=45000, start_output=7),
            Text("Let me check.", ("Let me ", "check.")),
            ToolUse("t1", GET_TIME),
            End(40),
        ]

        for msg in build_stream(steps):
            if isinstance(msg, AssistantMessage):
                clock.now += 1.0
            trace.observe(msg)
        trace.finish()

        assert _sdk_lines(caplog, "sdk_call ") == [
            "sdk_call n=1 model=claude-opus-4-6 input=3 cache_read=1200 cache_creation=45000 output=40 elapsed_ms=2000",
        ]
        assert _sdk_lines(caplog, "sdk_request ")[0].startswith("sdk_request calls=1 ")

    def test_messages_without_id_are_separate_calls(self, caplog: pytest.LogCaptureFixture) -> None:
        trace = SdkRequestTrace(clock=_Clock())
        caplog.set_level(logging.INFO, logger=SDK_LOGGER)

        trace.observe(AssistantMessage(content=[], model="m", usage=_USAGE))
        trace.observe(AssistantMessage(content=[], model="m", usage=_USAGE))
        trace.finish()

        assert len(_sdk_lines(caplog, "sdk_call ")) == 2
        assert _sdk_lines(caplog, "sdk_request ")[0].startswith("sdk_request calls=2 ")

    def test_never_logs_message_text(self, caplog: pytest.LogCaptureFixture) -> None:
        trace = SdkRequestTrace(clock=_Clock())
        caplog.set_level(logging.DEBUG)

        trace.observe(
            AssistantMessage(content=[TextBlock(text="secret answer")], model="m", usage=_USAGE, message_id="a")
        )
        trace.observe(UserMessage(content=[ToolResultBlock(tool_use_id="zz", content="secret result")]))
        trace.finish()

        assert "secret" not in caplog.text

    def test_finish_twice_logs_once(self, caplog: pytest.LogCaptureFixture) -> None:
        trace = SdkRequestTrace(clock=_Clock())
        caplog.set_level(logging.INFO, logger=SDK_LOGGER)

        trace.finish()
        trace.finish()

        assert len(_sdk_lines(caplog, "sdk_request ")) == 1

    def test_observe_never_raises(self, caplog: pytest.LogCaptureFixture) -> None:
        """A malformed message is logged as a warning, never breaks the agent loop."""
        trace = SdkRequestTrace(clock=_Clock())
        bad = AssistantMessage(content=None, model="m", message_id="a")  # type: ignore[arg-type]

        trace.observe(bad)

        assert any(r.levelno == logging.WARNING for r in caplog.records if r.name == SDK_LOGGER)


def _one_call_with_interleaved_messages(end: End | None) -> list[Step]:
    """One response (msg_a) as probe 1 saw it: a tool result, a status message and a RateLimitEvent between blocks."""
    steps: list[Step] = [
        Start("msg_a", input_tokens=3, cache_read=0, cache_creation=23548, start_output=14),
        Thinking(),
        ToolUse("toolu_time", GET_TIME),
        tool_result("toolu_time", "now"),
        status(),
        ToolUse("toolu_search", "mcp__sre__prometheus_search_metrics"),
    ]
    if end is not None:
        steps.append(end)
    return [*steps, rate_limit(), tool_result("toolu_search", "node_load1")]


def _trace(caplog: pytest.LogCaptureFixture, items: list[object]) -> tuple[list[str], list[str]]:
    """Feed ``items`` to a fresh trace, finish it, and return its sdk_call and sdk_request lines."""
    caplog.set_level(logging.INFO, logger=SDK_LOGGER)
    trace = SdkRequestTrace(clock=_Clock())
    for item in items:
        trace.observe(item)
    trace.finish()
    return _sdk_lines(caplog, "sdk_call "), _sdk_lines(caplog, "sdk_request ")


class TestRealStreamShape:
    """The trace on streams shaped like the captured probes (tests/sdk_stream_fixtures.py), #108."""

    @pytest.mark.parametrize("partial", [True, False], ids=["stream", "invoke"])
    def test_tool_result_and_rate_limit_between_blocks_keep_one_call(
        self, caplog: pytest.LogCaptureFixture, partial: bool
    ) -> None:
        """Only an AssistantMessage with another message id closes a call: tool results and events do not."""
        calls, summary = _trace(caplog, build_stream(_one_call_with_interleaved_messages(End(139)), partial=partial))

        assert len(calls) == 1, calls
        assert summary[0].startswith("sdk_request calls=1 ")

    def test_output_is_the_message_delta_count(self, caplog: pytest.LogCaptureFixture) -> None:
        """The blocks carry the start-of-message placeholder (14); message_delta's cumulative usage is final."""
        calls, _ = _trace(caplog, build_stream(_one_call_with_interleaved_messages(End(139))))

        assert calls == [
            "sdk_call n=1 model=claude-opus-4-6 input=3 cache_read=0 cache_creation=23548 output=139 elapsed_ms=0"
        ]

    def test_message_delta_without_usage_falls_back_to_block_usage(self, caplog: pytest.LogCaptureFixture) -> None:
        """The blocks' input counts stand; their output count is message_start's placeholder, so it is not logged."""
        calls, _ = _trace(caplog, build_stream(_one_call_with_interleaved_messages(End(None))))

        assert len(calls) == 1
        assert " input=3 cache_read=0 cache_creation=23548 output=- " in calls[0]

    def test_no_message_delta_falls_back_to_block_usage(self, caplog: pytest.LogCaptureFixture) -> None:
        """A stream cut off before message_delta still logs the call, with the blocks' input counts and output=-."""
        calls, _ = _trace(caplog, build_stream(_one_call_with_interleaved_messages(None)))

        assert len(calls) == 1
        assert " input=3 cache_read=0 cache_creation=23548 output=- " in calls[0]

    def test_no_stream_events_logs_output_dash(self, caplog: pytest.LogCaptureFixture) -> None:
        """Without partial messages (invoke_sdk_agent) the only output count is the placeholder: never logged."""
        calls, _ = _trace(caplog, build_stream(_one_call_with_interleaved_messages(End(139)), partial=False))

        assert calls == [
            "sdk_call n=1 model=claude-opus-4-6 input=3 cache_read=0 cache_creation=23548 output=- elapsed_ms=0"
        ]

    def test_two_message_ids_are_two_calls(self, caplog: pytest.LogCaptureFixture) -> None:
        """Probe 1: two API calls, final outputs 139 and 117 (the ResultMessage's 256)."""
        calls, summary = _trace(caplog, build_stream(parallel_tools_run()))

        assert calls == [
            "sdk_call n=1 model=claude-opus-4-6 input=3 cache_read=0 cache_creation=23548 output=139 elapsed_ms=0",
            "sdk_call n=2 model=claude-opus-4-6 input=1 cache_read=23548 cache_creation=419 output=117 elapsed_ms=0",
        ]
        assert summary[0].startswith("sdk_request calls=2 ")

    def test_two_message_ids_without_stream_events(self, caplog: pytest.LogCaptureFixture) -> None:
        """Probe 3, the invoke path: still two calls, each with output=-."""
        calls, summary = _trace(caplog, build_stream(parallel_tools_run(), partial=False))

        assert len(calls) == 2, calls
        assert all(" output=- " in line for line in calls)
        assert summary[0].startswith("sdk_request calls=2 ")

    def test_message_delta_merges_its_counts_over_the_blocks(self, caplog: pytest.LogCaptureFixture) -> None:
        """A message_delta that carries only output_tokens keeps the blocks' input and cache counts."""
        items: list[object] = [
            stream_event({"type": "message_start", "message": {"id": "msg_a", "usage": {"output_tokens": 1}}}),
            AssistantMessage(content=[TextBlock(text="hi")], model="m", usage=_USAGE, message_id="msg_a"),
            stream_event({"type": "message_delta", "delta": {}, "usage": {"output_tokens": 90, "service_tier": "x"}}),
        ]

        calls, _ = _trace(caplog, items)

        assert calls == ["sdk_call n=1 model=m input=3 cache_read=1200 cache_creation=45000 output=90 elapsed_ms=0"]

    def test_one_calls_message_delta_does_not_reach_the_next(self, caplog: pytest.LogCaptureFixture) -> None:
        """Each message_delta belongs to the call its message_start named: a later cut-off call logs output=-."""
        steps: list[Step] = [
            Start("msg_a", start_output=14),
            ToolUse("t1", GET_TIME),
            End(139),
            tool_result("t1"),
            Start("msg_b", start_output=1),
            Text("done"),
        ]

        calls, _ = _trace(caplog, build_stream(steps))

        assert [line.split(" output=")[1].split()[0] for line in calls] == ["139", "-"]

    def test_subagent_messages_do_not_open_or_close_a_call(self, caplog: pytest.LogCaptureFixture) -> None:
        """Messages with parent_tool_use_id belong to a subagent: they neither split the call nor set its output."""
        parent = "toolu_task"
        sub_items: list[object] = [
            stream_event({"type": "message_start", "message": {"id": "msg_sub", "usage": {}}}, parent),
            AssistantMessage(
                content=[TextBlock(text="sub")],
                model="m",
                usage=_USAGE,
                message_id="msg_sub",
                parent_tool_use_id=parent,
            ),
            stream_event({"type": "message_delta", "delta": {}, "usage": {"output_tokens": 5000}}, parent),
        ]
        main = build_stream([Start("msg_a", start_output=14), ToolUse("t1", GET_TIME), ToolUse("t2", GET_TIME)])
        # The subagent's messages arrive between the two blocks of msg_a; msg_a's own message_delta comes last.
        items = [*main[:5], *sub_items, *main[5:], *build_stream([Start("msg_a"), End(139)])[1:]]

        calls, summary = _trace(caplog, items)

        assert len(calls) == 1, calls
        assert " output=139 " in calls[0]
        assert summary[0].startswith("sdk_request calls=1 ")


class TestDocsToolCalls:
    """Documentation-MCP tool uses get the standard tool_call line; sre tools are logged by their own handler."""

    def test_docs_tool_writes_tool_call_line_and_metrics(self, caplog: pytest.LogCaptureFixture) -> None:
        clock = _Clock()
        trace = SdkRequestTrace(clock=clock)
        caplog.set_level(logging.INFO, logger=TOOL_CALL_LOGGER)
        before = _tool_calls("search_docs", "success")

        use = ToolUseBlock(id="tu1", name="mcp__docs__search_docs", input={"query": "minecraft"})
        trace.observe(AssistantMessage(content=[use], model="m", message_id="a"))
        clock.now = 100.75
        result = ToolResultBlock(tool_use_id="tu1", content=[{"type": "text", "text": "abcde"}, {"type": "image"}])
        trace.observe(UserMessage(content=[result]))

        [record] = tool_call_records(caplog)
        got = fields(record)
        assert got["tool"] == "search_docs"
        assert got["source"] == "agent"
        assert got["client"] == "agent"
        assert got["outcome"] == "success"
        assert got["duration_ms"] == "750"
        assert got["result_chars"] == "5"
        assert got["args"] == "query='minecraft'"
        assert "abcde" not in record.getMessage()
        assert _tool_calls("search_docs", "success") - before == 1.0

    def test_docs_tool_error_result(self, caplog: pytest.LogCaptureFixture) -> None:
        trace = SdkRequestTrace(clock=_Clock())
        caplog.set_level(logging.INFO, logger=TOOL_CALL_LOGGER)
        before = _tool_calls("get_document", "error")

        use = ToolUseBlock(id="tu1", name="mcp__docs__get_document", input={"path": "a.md"})
        trace.observe(AssistantMessage(content=[use], model="m", message_id="a"))
        trace.observe(UserMessage(content=[ToolResultBlock(tool_use_id="tu1", content="not found", is_error=True)]))

        [record] = tool_call_records(caplog)
        assert fields(record)["outcome"] == "error"
        assert _tool_calls("get_document", "error") - before == 1.0

    def test_sre_tool_is_not_logged_here(self, caplog: pytest.LogCaptureFixture) -> None:
        trace = SdkRequestTrace(clock=_Clock())
        caplog.set_level(logging.INFO, logger=TOOL_CALL_LOGGER)

        use = ToolUseBlock(id="tu1", name="mcp__sre__container_status", input={})
        trace.observe(AssistantMessage(content=[use], model="m", message_id="a"))
        trace.observe(UserMessage(content=[ToolResultBlock(tool_use_id="tu1", content="ok")]))
        trace.finish()

        assert tool_call_records(caplog) == []

    def test_docs_tool_without_result_is_an_error_at_finish(self, caplog: pytest.LogCaptureFixture) -> None:
        """A docs call the run never answered still writes its line when the request ends."""
        trace = SdkRequestTrace(clock=_Clock())
        caplog.set_level(logging.INFO, logger=TOOL_CALL_LOGGER)

        use = ToolUseBlock(id="tu1", name="mcp__docs__search_docs", input={})
        trace.observe(AssistantMessage(content=[use], model="m", message_id="a"))
        trace.finish()

        [record] = tool_call_records(caplog)
        assert fields(record)["outcome"] == "error"
        assert fields(record)["tool"] == "search_docs"


def _tool_calls(tool: str, status: str) -> float:
    labels = {"tool_name": tool, "status": status, "source": "agent", "client": "agent"}
    return REGISTRY.get_sample_value("sre_assistant_tool_calls_total", labels) or 0.0


# ---------------------------------------------------------------------------
# The CLI's tool surface, from its init message (sdk_init)
# ---------------------------------------------------------------------------

_INIT_DATA = {
    "type": "system",
    "subtype": "init",
    "cwd": "/home/secret-user/app",
    "apiKeySource": "none",
    "session_id": "abc",
    "tools": ["mcp__sre__prometheus_instant_query", "mcp__sre__container_status", "mcp__docs__search_docs"],
    "mcp_servers": [
        {"name": "sre", "status": "connected", "source": "sdk"},
        {"name": "docs", "status": "failed"},
        {"name": "claude.ai Gmail", "status": "connected", "source": "claudeai"},
    ],
    "skills": [],
    "plugins": [{"name": "cc-plugin-telemetry", "path": "builtin"}],
}


class TestSdkInitLine:
    def test_format(self) -> None:
        assert format_sdk_init_line(_INIT_DATA) == (
            "sdk_init tools=3 mcp_servers=sre:connected,docs:failed,claude.ai_Gmail:connected skills=0 plugins=1"
        )

    def test_missing_fields_show_dashes(self) -> None:
        assert format_sdk_init_line({}) == "sdk_init tools=- mcp_servers=- skills=- plugins=-"

    def test_trace_logs_the_init_message_once(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger=SDK_LOGGER)
        trace = SdkRequestTrace()
        trace.observe(SystemMessage(subtype="init", data=_INIT_DATA))
        trace.observe(SystemMessage(subtype="status", data={"tools": ["x"]}))
        trace.finish()
        assert _sdk_lines(caplog, "sdk_init ") == [format_sdk_init_line(_INIT_DATA)]

    def test_init_line_logs_no_path_or_session(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        SdkRequestTrace().observe(SystemMessage(subtype="init", data=_INIT_DATA))
        assert "secret-user" not in caplog.text
        assert "abc" not in caplog.text
