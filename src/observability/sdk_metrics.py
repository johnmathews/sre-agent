"""Metrics extraction for the Claude Agent SDK path.

Translates SDK message types into the same LLM counters used by the LangChain callback handler, keeping
dashboards unified. ``sre`` tool calls are not counted here: the SDK tool server's handler
(``src/agent/mcp_tools.py``) records each call it runs through ``observe_tool_call``, with its real duration.
``SdkRequestTrace`` logs each request's CLI tool surface and per-API-call usage, and observes the documentation MCP's
tool calls, which no handler of ours runs.
"""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from src.observability.metrics import (
    LLM_CALLS_TOTAL,
    LLM_ESTIMATED_COST,
    LLM_TOKEN_USAGE,
)
from src.observability.tool_calls import Outcome, observe_tool_call

logger = logging.getLogger(__name__)

# Type alias for the union of SDK message types
type SdkMessage = Any


def record_sdk_metrics(messages: list[SdkMessage], result: ResultMessage | None) -> None:
    """Record the LLM call, token usage and cost of one ``invoke_sdk_agent()`` / ``stream_sdk_agent()`` call.

    The request counts as one LLM call: ``error`` when the SDK returned no ``ResultMessage`` or one with
    ``is_error``, otherwise ``success``. A request whose query raised never reaches this function; the caller counts
    it with ``record_sdk_llm_error()``.

    Tool calls are not recorded here: the SDK tool server's handler records each one, so counting the
    ``ToolUseBlock``s in ``messages`` too would count each call twice.
    """
    try:
        _record_sdk_metrics_inner(messages, result)
    except Exception:
        logger.warning("Failed to record SDK metrics", exc_info=True)


def record_sdk_llm_error() -> None:
    """Count one failed LLM call for an SDK request whose query raised. Never raises."""
    try:
        LLM_CALLS_TOTAL.labels(status="error").inc()
    except Exception:
        logger.warning("Failed to record SDK LLM error", exc_info=True)


def _record_sdk_metrics_inner(messages: list[SdkMessage], result: ResultMessage | None) -> None:
    # LLM call count — one per request (SDK abstraction)
    failed = result is None or result.is_error
    LLM_CALLS_TOTAL.labels(status="error" if failed else "success").inc()

    if result is None:
        return

    # Cost
    if result.total_cost_usd is not None:
        LLM_ESTIMATED_COST.inc(result.total_cost_usd)

    # Token usage
    usage = result.usage
    if isinstance(usage, dict):
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        cache_read = usage.get("cache_read_input_tokens", 0)
        cache_creation = usage.get("cache_creation_input_tokens", 0)

        if input_tokens:
            LLM_TOKEN_USAGE.labels(type="prompt").inc(input_tokens)
        if output_tokens:
            LLM_TOKEN_USAGE.labels(type="completion").inc(output_tokens)
        if cache_read:
            LLM_TOKEN_USAGE.labels(type="cache_read").inc(cache_read)
        if cache_creation:
            LLM_TOKEN_USAGE.labels(type="cache_creation").inc(cache_creation)


def extract_tool_names(messages: list[SdkMessage]) -> list[str]:
    """Extract tool names from SDK messages for post-response actions.

    Returns short names (without mcp__sre__ prefix).
    """
    tool_names: list[str] = []
    for msg in messages:
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    name = block.name
                    if name.startswith(SRE_PREFIX):
                        name = name[len(SRE_PREFIX) :]
                    tool_names.append(name)
    return tool_names


# ---------------------------------------------------------------------------
# Per-call usage and documentation-MCP tool calls, one request at a time
# ---------------------------------------------------------------------------

DOCS_PREFIX = "mcp__docs__"
"""Tool-name prefix of the documentation MCP server's tools, as the CLI names them."""
SRE_PREFIX = "mcp__sre__"
"""Tool-name prefix of the in-process ``sre`` tool server's tools."""
_USAGE_KEYS = (
    ("input", "input_tokens"),
    ("cache_read", "cache_read_input_tokens"),
    ("cache_creation", "cache_creation_input_tokens"),
    ("output", "output_tokens"),
)


def format_sdk_call_line(
    n: int, model: str, usage: Mapping[str, Any] | None, elapsed_ms: int, *, output_known: bool = True
) -> str:
    """``sdk_call n=… model=… input=… cache_read=… cache_creation=… output=… elapsed_ms=…`` for one API call.

    A key missing from ``usage`` counts as 0; no usage at all shows each count as ``-``. ``output_known=False`` shows
    ``output=-``: the call's final output count is not known, only the start-of-message placeholder.
    """

    def value(label: str, key: str) -> str:
        if usage is None or (label == "output" and not output_known):
            return "-"
        return str(int(usage.get(key) or 0))

    counts = " ".join(f"{label}={value(label, key)}" for label, key in _USAGE_KEYS)
    return f"sdk_call n={n} model={model} {counts} elapsed_ms={elapsed_ms}"


def _count(value: Any) -> str:
    return str(len(value)) if isinstance(value, list) else "-"


def format_sdk_init_line(data: Mapping[str, Any]) -> str:
    """``sdk_init tools=… mcp_servers=<name:status,…> skills=… plugins=…`` from the CLI's init message.

    Counts and server names only (spaces in a name become ``_``), never paths, the session id or the auth source. A
    field the CLI did not send shows as ``-``.
    """
    servers = data.get("mcp_servers")
    if isinstance(servers, list):
        listed = ",".join(
            f"{str(server.get('name', '?')).replace(' ', '_')}:{server.get('status', '?')}"
            for server in servers
            if isinstance(server, dict)
        )
        servers_text = listed or "none"
    else:
        servers_text = "-"
    tools, skills, plugins = (_count(data.get(key)) for key in ("tools", "skills", "plugins"))
    return f"sdk_init tools={tools} mcp_servers={servers_text} skills={skills} plugins={plugins}"


def format_sdk_request_line(calls: int, elapsed_ms: int, first_message_ms: int | None) -> str:
    """``sdk_request calls=… elapsed_ms=… first_message_ms=…``: ``-`` when no assistant message arrived."""
    first = "-" if first_message_ms is None else str(first_message_ms)
    return f"sdk_request calls={calls} elapsed_ms={elapsed_ms} first_message_ms={first}"


def tool_result_chars(content: str | list[dict[str, Any]] | None) -> int:
    """The length of a tool result's text: a string, or the ``text`` of each text block in a list."""
    if isinstance(content, str):
        return len(content)
    if not content:
        return 0
    return sum(len(block.get("text") or "") for block in content if block.get("type") == "text")


@dataclass
class _Call:
    """One API call: every ``AssistantMessage`` with the same ``message_id``."""

    model: str
    usage: dict[str, Any] | None
    last_ms: int


@dataclass
class _DocsUse:
    name: str
    arguments: dict[str, Any]
    started: float


class SdkRequestTrace:
    """Logs what one SDK request spends, from the messages its ``query()`` yields.

    - One ``sdk_init`` line from the CLI's init ``SystemMessage``: how many tools the model sees, the MCP servers
      and their status, and the skill and plugin counts. It shows the CLI isolation (``src/agent/sdk_isolation.py``)
      holding in production.
    - One ``sdk_call`` line per API call, keyed on its message id. The CLI splits one API response into one
      ``AssistantMessage`` per content block, all with the response's ``message_id``. It runs a tool as soon as that
      tool's block is complete, so the tool's result (a ``UserMessage``), a ``RateLimitEvent`` or a status
      ``SystemMessage`` can arrive between two blocks of one response. None of them closes a call: a call's line is
      written when an ``AssistantMessage`` with another ``message_id`` arrives, or at ``finish()``. A message with no
      ``message_id`` is a call of its own. ``elapsed_ms`` is when the call's last block arrived, counted from the
      trace's creation.
    - The counts: every block carries the start-of-message usage, so ``input`` and the cache counts come from the
      blocks, but their ``output_tokens`` is a placeholder. With ``include_partial_messages`` (``stream_sdk_agent``)
      the raw stream events come too: ``message_start`` names the call being streamed, and that call's
      ``message_delta`` carries the final, cumulative usage, whose four token counts replace the blocks'. A streamed
      call without a ``message_delta`` with usage (a cut-off stream) keeps the blocks' counts. A call that saw no
      stream event (``invoke_sdk_agent``, the demo) logs ``output=-``: no final count exists. The request's total is
      in ``ResultMessage.usage``, which ``record_sdk_metrics`` counts. Every other stream event is ignored.
    - Messages from a subagent (``parent_tool_use_id`` set) neither open nor close a call. The agent has no subagents.
    - One ``sdk_request`` line at ``finish()``: the number of calls, the elapsed time and the time to the first
      assistant message.
    - The standard ``tool_call`` line and tool metrics (``observe_tool_call``) for each documentation-MCP tool use
      (``mcp__docs__*``), timed from its ``ToolUseBlock`` to the ``ToolResultBlock`` with the same id. The ``sre``
      server's tools are not observed here: its handler (``src/agent/mcp_tools.py``) already does.

    Never logs message text. Neither method raises: observation must not break the agent loop.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self._calls = 0
        self._first_ms: int | None = None
        self._open_id: str | None = None
        self._open: _Call | None = None
        # Calls named by a message_start, by message id: the final token counts their message_delta gave, once it came
        self._streaming_id: str | None = None
        self._streamed: dict[str, dict[str, int]] = {}
        self._docs: dict[str, _DocsUse] = {}
        self._finished = False

    def _ms(self) -> int:
        return round((self._clock() - self._start) * 1000)

    def observe(self, msg: SdkMessage) -> None:
        """Take one message from the SDK stream, in order."""
        try:
            if isinstance(msg, StreamEvent):
                if msg.parent_tool_use_id is None:
                    self._on_stream_event(msg.event)
            elif isinstance(msg, AssistantMessage):
                self._on_assistant(msg)
            elif isinstance(msg, SystemMessage) and msg.subtype == "init":
                logger.info(format_sdk_init_line(msg.data))
            elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, ToolResultBlock):
                        self._on_tool_result(block)
        except Exception:
            logger.warning("Failed to trace an SDK message", exc_info=True)

    def finish(self) -> None:
        """Write the last call's line, a line for each docs call left unanswered, and the request's summary line.

        Only the first call does anything.
        """
        if self._finished:
            return
        self._finished = True
        try:
            self._close_call()
            for use in self._docs.values():
                self._observe_docs(use, "error", "no tool result before the run ended", 0)
            self._docs.clear()
            logger.info(format_sdk_request_line(self._calls, self._ms(), self._first_ms))
        except Exception:
            logger.warning("Failed to finish the SDK request trace", exc_info=True)

    def _on_stream_event(self, event: Mapping[str, Any]) -> None:
        """``message_start`` names the call being streamed; its ``message_delta`` gives the final token counts."""
        kind = event.get("type")
        if kind == "message_start":
            self._streaming_id = event["message"]["id"]
            self._streamed[self._streaming_id] = {}
        elif kind == "message_delta" and self._streaming_id in self._streamed:
            usage = event.get("usage")
            if not isinstance(usage, Mapping):
                return
            final = self._streamed[self._streaming_id]
            for _label, key in _USAGE_KEYS:
                count = usage.get(key)
                if isinstance(count, int):
                    final[key] = count

    def _on_assistant(self, msg: AssistantMessage) -> None:
        for block in msg.content:
            if isinstance(block, ToolUseBlock) and block.name.startswith(DOCS_PREFIX):
                name = block.name[len(DOCS_PREFIX) :]
                self._docs[block.id] = _DocsUse(name=name, arguments=dict(block.input or {}), started=self._clock())
        if msg.parent_tool_use_id is not None:
            return
        now_ms = self._ms()
        if self._first_ms is None:
            self._first_ms = now_ms
        if self._open is not None and msg.message_id is not None and msg.message_id == self._open_id:
            if msg.usage is not None:
                self._open.usage = msg.usage
            self._open.last_ms = now_ms
        else:
            self._close_call()
            self._open_id = msg.message_id
            self._open = _Call(model=msg.model, usage=msg.usage, last_ms=now_ms)

    def _close_call(self) -> None:
        if self._open is None:
            return
        self._calls += 1
        usage = self._open.usage
        final = self._streamed.pop(self._open_id, None) if self._open_id is not None else None
        if final:
            usage = {**(usage or {}), **final}
        # Only message_delta knows the final output count; without it the blocks carry message_start's placeholder.
        output_known = bool(final) and "output_tokens" in (final or {})
        line = format_sdk_call_line(self._calls, self._open.model, usage, self._open.last_ms, output_known=output_known)
        logger.info(line)
        self._open = None
        self._open_id = None

    def _on_tool_result(self, block: ToolResultBlock) -> None:
        use = self._docs.pop(block.tool_use_id, None)
        if use is None:
            return
        chars = tool_result_chars(block.content)
        if block.is_error:
            self._observe_docs(use, "error", "the documentation MCP returned an error result", chars)
        else:
            self._observe_docs(use, "success", None, chars)

    def _observe_docs(self, use: _DocsUse, outcome: Outcome, error: str | None, chars: int) -> None:
        observe_tool_call(
            tool=use.name,
            source="agent",
            client="agent",
            outcome=outcome,
            error_class="ToolResultError" if error is not None else None,
            error=error,
            duration_s=self._clock() - use.started,
            result_chars=chars,
            arguments=use.arguments,
        )
