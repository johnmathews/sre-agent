"""Build SDK message streams shaped like the ones the Claude Code CLI really yields.

The shape comes from three live probes of one parallel-tool question (2026-12-20, SDK 0.2.189, claude-opus-4-6):

- The CLI splits one API response into one ``AssistantMessage`` per content block, all with the response's
  ``message_id``. Every block carries the *start-of-message* usage: its ``output_tokens`` is a placeholder (1 to 14).
- It runs a tool as soon as that tool's block is complete, so the tool's result (a ``UserMessage`` with a
  ``ToolResultBlock``), a ``RateLimitEvent`` or a status ``SystemMessage`` can arrive between two blocks of one
  response.
- With ``include_partial_messages`` each response is framed by raw API events: ``message_start`` (the id and the start
  usage), then per block ``content_block_start``, deltas, the block's ``AssistantMessage``, ``content_block_stop``, and
  at the end ``message_delta`` (the stop reason and the final, cumulative usage) and ``message_stop``.
- Without partial messages (``invoke_sdk_agent``) the same run has no ``StreamEvent`` at all.

A stream is a list of steps for ``build_stream``: ``Start`` opens an API call, ``Thinking``/``Text``/``ToolUse`` add
blocks to it, ``End`` closes it. Any other item (an SDK message from ``tool_result``, ``rate_limit``, ``status``,
``init``, ``result``, or a ``Hook``) is passed through where it stands, so a test places it between blocks exactly as
the CLI does. ``parallel_tools_run`` is probe 1 as steps.
"""

from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk.types import (
    AssistantMessage,
    ContentBlock,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

MODEL = "claude-opus-4-6"
SESSION = "fixture-session"

type StreamItem = Any
"""An SDK message as ``query()`` yields it, or a ``Hook``."""


@dataclass(frozen=True)
class Start:
    """``message_start``: one API call begins. Its usage is what every block of the call carries."""

    message_id: str
    input_tokens: int = 3
    cache_read: int = 0
    cache_creation: int = 0
    start_output: int = 14
    model: str = MODEL


@dataclass(frozen=True)
class Thinking:
    """A thinking block. Its text is never streamed as answer text."""

    thinking: str = "Let me work out which tools to call."


@dataclass(frozen=True)
class Text:
    """A text block. ``chunks`` are its ``text_delta`` events, the whole text in one delta when empty."""

    text: str
    chunks: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolUse:
    """A tool-use block. ``name`` is the CLI's name, e.g. ``mcp__sre__get_current_time``."""

    id: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class End:
    """``message_delta`` and ``message_stop``: the call's stop reason and its final usage.

    ``output_tokens`` is the final, cumulative count; ``None`` sends a ``message_delta`` without usage.
    """

    output_tokens: int | None
    stop_reason: str = "tool_use"


@dataclass(frozen=True)
class Hook:
    """Not a message: ``as_query`` calls ``fn`` when the stream reaches it, so a test can see what came before."""

    fn: Callable[[], None]


type Step = Start | Thinking | Text | ToolUse | End | StreamItem


def stream_event(event: dict[str, Any], parent_tool_use_id: str | None = None) -> StreamEvent:
    """One raw API stream event, as the SDK wraps it with ``include_partial_messages``."""
    return StreamEvent(uuid="se", session_id=SESSION, event=event, parent_tool_use_id=parent_tool_use_id)


def start_usage(start: Start) -> dict[str, Any]:
    """The usage of ``message_start`` and of every ``AssistantMessage`` of the call, keys as the API sends them."""
    return {
        "input_tokens": start.input_tokens,
        "cache_creation_input_tokens": start.cache_creation,
        "cache_read_input_tokens": start.cache_read,
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": start.cache_creation},
        "output_tokens": start.start_output,
        "service_tier": "standard",
        "inference_geo": "global",
        "speed": "standard",
    }


def final_usage(start: Start, output_tokens: int) -> dict[str, Any]:
    """A ``message_delta`` usage: the call's counts with the final output, plus the extra keys the API adds."""
    counts = {
        "input_tokens": start.input_tokens,
        "cache_creation_input_tokens": start.cache_creation,
        "cache_read_input_tokens": start.cache_read,
        "output_tokens": output_tokens,
    }
    return {
        **counts,
        "output_tokens_details": {"thinking_tokens": 0},
        "iterations": [{**counts, "type": "message"}],
    }


def tool_result(tool_use_id: str, content: str = "ok", *, is_error: bool = False) -> UserMessage:
    """The CLI's message carrying one tool's result."""
    return UserMessage(content=[ToolResultBlock(tool_use_id=tool_use_id, content=content, is_error=is_error)])


def rate_limit() -> RateLimitEvent:
    """A rate-limit status change; the CLI sent one after the first call's ``message_stop`` in every probe."""
    return RateLimitEvent(rate_limit_info=RateLimitInfo(status="allowed"), uuid="rl", session_id=SESSION)


def status() -> SystemMessage:
    """A status ``SystemMessage``; the CLI sends one before each API call on the streaming path."""
    return SystemMessage(subtype="status", data={"type": "system", "subtype": "status"})


def init(data: dict[str, Any] | None = None) -> SystemMessage:
    """The CLI's init ``SystemMessage``."""
    return SystemMessage(subtype="init", data=data or {"type": "system", "subtype": "init"})


def result(output_tokens: int, *, text: str = "", num_turns: int = 1) -> ResultMessage:
    """The run's ``ResultMessage``; its usage totals every call (``output_tokens`` is their sum)."""
    return ResultMessage(
        subtype="success",
        duration_ms=1000,
        duration_api_ms=800,
        is_error=False,
        num_turns=num_turns,
        session_id=SESSION,
        total_cost_usd=0.01,
        usage={"input_tokens": 4, "output_tokens": output_tokens},
        result=text,
    )


def _block_events(index: int, step: Thinking | Text | ToolUse) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The ``content_block_start`` event and the delta events of one block."""
    start: dict[str, Any]
    deltas: list[dict[str, Any]]
    if isinstance(step, Thinking):
        start = {"type": "thinking", "thinking": "", "signature": ""}
        deltas = [{"type": "thinking_delta", "thinking": step.thinking}]
    elif isinstance(step, Text):
        start = {"type": "text", "text": ""}
        deltas = [{"type": "text_delta", "text": chunk} for chunk in (step.chunks or (step.text,))]
    else:
        start = {"type": "tool_use", "id": step.id, "name": step.name, "input": {}}
        deltas = [{"type": "input_json_delta", "partial_json": "{}"}]
    return (
        {"type": "content_block_start", "index": index, "content_block": start},
        [{"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas],
    )


def _block(step: Thinking | Text | ToolUse) -> ContentBlock:
    if isinstance(step, Thinking):
        return ThinkingBlock(thinking=step.thinking, signature="sig")
    if isinstance(step, Text):
        return TextBlock(text=step.text)
    return ToolUseBlock(id=step.id, name=step.name, input=step.input)


def build_stream(steps: Iterable[Step], *, partial: bool = True) -> list[StreamItem]:
    """The messages ``query()`` yields for these steps.

    ``partial=True`` is ``stream_sdk_agent`` (``include_partial_messages``): every ``StreamEvent`` is there.
    ``partial=False`` is ``invoke_sdk_agent``: the same run with no ``StreamEvent``.
    """
    out: list[StreamItem] = []
    call: Start | None = None
    index = 0

    def emit(event: dict[str, Any]) -> None:
        if partial:
            out.append(stream_event(event))

    for step in steps:
        if isinstance(step, Start):
            call, index = step, 0
            message = {"id": step.message_id, "type": "message", "role": "assistant", "model": step.model}
            emit({"type": "message_start", "message": {**message, "content": [], "usage": start_usage(step)}})
        elif isinstance(step, Thinking | Text | ToolUse):
            if call is None:
                raise ValueError("a block step needs a Start before it")
            block_start, deltas = _block_events(index, step)
            emit(block_start)
            for delta in deltas:
                emit(delta)
            out.append(
                AssistantMessage(
                    content=[_block(step)], model=call.model, usage=start_usage(call), message_id=call.message_id
                )
            )
            emit({"type": "content_block_stop", "index": index})
            index += 1
        elif isinstance(step, End):
            if call is None:
                raise ValueError("End needs a Start before it")
            delta_event: dict[str, Any] = {
                "type": "message_delta",
                "delta": {"stop_reason": step.stop_reason, "stop_sequence": None},
            }
            if step.output_tokens is not None:
                delta_event["usage"] = final_usage(call, step.output_tokens)
            emit(delta_event)
            emit({"type": "message_stop"})
        else:
            out.append(step)
    return out


def as_query(items: list[StreamItem]) -> Callable[..., AsyncIterator[StreamItem]]:
    """A stand-in for ``claude_agent_sdk.query`` that yields ``items`` in order and runs each ``Hook`` it meets."""

    async def fake_query(**kwargs: object) -> AsyncIterator[StreamItem]:
        for item in items:
            if isinstance(item, Hook):
                item.fn()
            else:
                yield item

    return fake_query


GET_TIME = "mcp__sre__get_current_time"
SEARCH_METRICS = "mcp__sre__prometheus_search_metrics"


def parallel_tools_run() -> list[Step]:
    """Probe 1 as steps: two API calls, the first with two parallel tool uses, then the answer.

    Call ``msg_a`` (thinking, ``get_current_time``, ``prometheus_search_metrics``) has the first tool's result between
    its two tool blocks, a ``RateLimitEvent`` after it, and a final output of 139 against a placeholder of 14. Call
    ``msg_b`` is the answer, final output 117. The ``ResultMessage`` totals 256.
    """
    return [
        init(),
        status(),
        Start("msg_a", input_tokens=3, cache_read=0, cache_creation=23548, start_output=14),
        Thinking(),
        ToolUse("toolu_time", GET_TIME),
        tool_result("toolu_time", "2026-12-20T22:00:00Z"),
        ToolUse("toolu_search", SEARCH_METRICS, {"search_term": "node_load"}),
        End(139, "tool_use"),
        rate_limit(),
        tool_result("toolu_search", "node_load1, node_load5, node_load15"),
        status(),
        Start("msg_b", input_tokens=1, cache_read=23548, cache_creation=419, start_output=1),
        Text("The current time is 22:00 and the load is low.", ("The current time is 22:00", " and the load is low.")),
        End(117, "end_turn"),
        result(256, text="The current time is 22:00 and the load is low.", num_turns=3),
    ]
