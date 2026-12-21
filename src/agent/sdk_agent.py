"""Claude Agent SDK integration for the Anthropic provider path.

Uses ``claude-agent-sdk``'s ``query()`` function to run the SRE agent via
the Claude Code CLI subprocess, which handles OAuth token authentication
automatically.  The LangChain agent path is preserved for OpenAI.
"""

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Collection, Iterator
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, query
from claude_agent_sdk.types import (
    AssistantMessage,
    McpHttpServerConfig,
    McpServerConfig,
    Message,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from src.agent.agent_errors import classify_agent_failure
from src.agent.demo import DEMO_FAILURE_MESSAGE, DEMO_STATUS_MESSAGE, demo_cli_env
from src.agent.history import (
    format_history_as_prompt,
    load_turns,
    save_turn,
)
from src.agent.mcp_tools import build_mcp_server
from src.agent.sdk_isolation import isolated_options
from src.agent.tool_registry import TOOL_SPECS, tool_label
from src.config import Settings, demo_request, get_settings
from src.observability.metrics import AGENT_ERRORS_TOTAL
from src.observability.sdk_metrics import (
    DOCS_PREFIX,
    SRE_PREFIX,
    SdkRequestTrace,
    extract_tool_names,
    record_sdk_llm_error,
    record_sdk_metrics,
)

logger = logging.getLogger(__name__)

_PROMPT_PATH = Path(__file__).parent / "system_prompt.md"
_SYSTEM_PROMPT_TEMPLATE = _PROMPT_PATH.read_text()
_DEMO_PROMPT_TEMPLATE = (_PROMPT_PATH.parent / "demo_system_prompt.md").read_text()

# Complete list of Claude Code built-in tools to block.
# The SRE agent must only use our MCP tools — no file/shell/web access.
_BLOCKED_BUILTINS = [
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "Bash",
    "Glob",
    "Grep",
    "WebFetch",
    "WebSearch",
    "TodoRead",
    "TodoWrite",
    "NotebookRead",
    "NotebookEdit",
    "LS",
    "Task",
    "Agent",
    "computer_use",
    "ToolSearch",
]

# Guard against CLI-side inactivity timer not being reset by MCP responses
# (anthropics/claude-agent-sdk-typescript#114).  Set to 1 hour so the CLI
# never closes stdin during long multi-tool agent loops.
_STREAM_CLOSE_TIMEOUT_MS = "3600000"

# Every tool on the SDK server, as a bare word in the system prompt. /mcp-only tools are not on it.
_TOOL_NAME_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(spec.name) for spec in TOOL_SPECS if "agent" in spec.surfaces) + r")\b"
)


def _prefix_tool_names(prompt: str) -> str:
    """Add the mcp__sre__ prefix to each SDK tool name in the system prompt.

    A name already prefixed is left alone: the ``_`` before it is a word character, so the
    pattern's word boundary does not match there.
    """
    return _TOOL_NAME_PATTERN.sub(lambda m: SRE_PREFIX + m.group(0), prompt)


def _get_memory_context() -> str:
    """Load dynamic context from memory store for the system prompt."""
    try:
        from src.memory.context import get_open_incidents_context, get_recent_patterns_context

        parts: list[str] = []
        incidents_ctx = get_open_incidents_context()
        if incidents_ctx:
            parts.append(incidents_ctx)
        patterns_ctx = get_recent_patterns_context()
        if patterns_ctx:
            parts.append(patterns_ctx)
        return "\n".join(parts)
    except Exception:
        logger.warning("Failed to load memory context for SDK system prompt", exc_info=True)
        return ""


def _demo_safe(response_text: str, result_msg: ResultMessage | None) -> str:
    """In a demo request, an SDK error result (spent or invalid key, rate limit, API error) becomes the fixed
    message; the original goes to the log only. Otherwise ``response_text`` unchanged."""
    if demo_request.get() and result_msg is not None and result_msg.is_error:
        logger.error("Demo question ended in an SDK error result (%s): %s", result_msg.subtype, response_text[:500])
        return DEMO_FAILURE_MESSAGE
    return response_text


def _build_system_prompt() -> str:
    """Build a fresh system prompt with current timestamps and SDK tool name prefixes."""
    from src.agent.tools.clock import render_prompt_time_fields

    fields = render_prompt_time_fields(get_settings())
    # The public demo has its own prompt: the made-up homelab and the demo's tools only (src/demo_fixture).
    prompt = _DEMO_PROMPT_TEMPLATE if demo_request.get() else _SYSTEM_PROMPT_TEMPLATE
    for key, value in fields.items():
        prompt = prompt.replace("{" + key + "}", value)
    # Add MCP tool name prefixes for the SDK path
    prompt = _prefix_tool_names(prompt)
    # Inject dynamic memory context
    prompt += _get_memory_context()
    return prompt


def build_sdk_options(
    settings: Settings | None = None,
    model_override: str | None = None,
    exclude: Collection[str] = (),
    demo: bool = False,
) -> ClaudeAgentOptions:
    """Build ClaudeAgentOptions for the SDK agent, its tool server minus the tools named in ``exclude``.

    The system prompt is built fresh each call with current timestamps. ``demo`` builds the public demo's agent
    (src/agent/demo.py, which also sets its key): demo tools only, ``DEMO_MAX_TURNS``, no documentation MCP.
    """
    if settings is None:
        settings = get_settings()

    model = model_override or settings.anthropic_model
    system_prompt = _build_system_prompt()
    mcp_server = build_mcp_server(settings, exclude=exclude, demo=demo)

    mcp_servers: dict[str, McpServerConfig] = {"sre": mcp_server}
    allowed_tools = [f"{SRE_PREFIX}*"]

    if settings.documentation_mcp_url and not demo:
        docs_server: McpHttpServerConfig = {
            "type": "http",
            "url": settings.documentation_mcp_url,
        }
        docs_token = settings.documentation_mcp_token.strip()
        if docs_token:
            docs_server["headers"] = {"Authorization": f"Bearer {docs_token}"}
        mcp_servers["docs"] = docs_server
        allowed_tools.append("mcp__docs__*")

    # isolated_options keeps the CLI off the host's Claude Code setup: settings, plugins, skills, other MCP servers,
    # claude.ai connectors, CLAUDE.md and auto-memory (src/agent/sdk_isolation.py).
    options = isolated_options(
        system_prompt=system_prompt,
        model=model,
        mcp_servers=mcp_servers,
        allowed_tools=allowed_tools,
        disallowed_tools=_BLOCKED_BUILTINS,
        # dontAsk makes allowed_tools a real allow-list: an unlisted tool is denied. bypassPermissions would approve any
        # tool the CLI loaded, whatever allowed_tools says (Agent SDK docs, "Configure permissions").
        permission_mode="dontAsk",
        max_turns=settings.demo_max_turns if demo else 25,
        # StreamEvents with the answer's text deltas, which stream_sdk_agent sends as answer_delta. Not for the demo:
        # it never shows the model's own text while it works (DEMO_STATUS_MESSAGE).
        include_partial_messages=not demo,
        # Strip ANTHROPIC_API_KEY from the CLI subprocess environment.
        # The app's Settings validator requires this env var, but the CLI
        # must NOT see it: the CLI treats ANTHROPIC_API_KEY as an X-Api-Key
        # header (auth precedence item 3), which fails when the value is an
        # OAuth token (sk-ant-oat*).  The CLI should fall through to OAuth
        # credentials in .credentials.json (auth precedence item 5).
        #
        # ANTHROPIC_BASE_URL and ANTHROPIC_API_URL are blanked for the same reason: the SDK merges env over the
        # process environment, so a base URL set on the container for the LangChain paths (the LLM gateway) would
        # otherwise send the subscription's calls there too. The demo sets its own (DEMO_ANTHROPIC_BASE_URL).
        env={
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_BASE_URL": "",
            "ANTHROPIC_API_URL": "",
            "CLAUDE_CODE_STREAM_CLOSE_TIMEOUT": _STREAM_CLOSE_TIMEOUT_MS,
        },
    )
    return options


def _rebuild_options(options: ClaudeAgentOptions, *, include_partial_messages: bool) -> ClaudeAgentOptions:
    """The options for one request: ``options`` with a fresh system prompt, the demo's environment on a demo request,
    and the CLI isolation applied again (``isolated_options`` sets the isolation fields, so they need no copying).

    Every other field ``build_sdk_options`` sets must be copied here, or it is silently dropped.
    """
    return isolated_options(
        system_prompt=_build_system_prompt(),
        model=options.model,
        mcp_servers=options.mcp_servers,
        allowed_tools=options.allowed_tools,
        disallowed_tools=options.disallowed_tools,
        permission_mode=options.permission_mode,
        max_turns=options.max_turns,
        env=demo_cli_env(options.env) if demo_request.get() else options.env,
        cwd=options.cwd,
        include_partial_messages=include_partial_messages,
    )


def _post_response_actions(tool_names: list[str], question: str, response_text: str) -> str:
    """Run post-response actions: save query pattern, detect incident suggestion.

    Returns any text to append to the response, or empty string. Never raises.
    """
    try:
        from src.memory.context import detect_incident_suggestion
        from src.memory.store import (
            cleanup_old_query_patterns,
            get_initialized_connection,
            is_memory_configured,
            save_query_pattern,
        )

        if not is_memory_configured():
            return ""

        try:
            conn = get_initialized_connection()
            try:
                save_query_pattern(conn, question=question, tool_names=",".join(tool_names))
                cleanup_old_query_patterns(conn, keep=100)
            finally:
                conn.close()
        except Exception:
            logger.debug("Failed to save query pattern", exc_info=True)

        return detect_incident_suggestion(tool_names, response_text)
    except Exception:
        logger.debug("Post-response actions failed", exc_info=True)
        return ""


@contextlib.contextmanager
def _llm_error_if_interrupted() -> Iterator[None]:
    """Count the request's one LLM error when the block raises or is cancelled, then re-raise.

    ``CancelledError`` is a ``BaseException``: the ``/ask`` timeout (``asyncio.wait_for``) cancels a query mid-flight,
    and ``except Exception`` alone would let that request leave no LLM count at all.
    """
    try:
        yield
    except (Exception, asyncio.CancelledError):
        record_sdk_llm_error()
        raise


async def invoke_sdk_agent(
    options: ClaudeAgentOptions,
    message: str,
    session_id: str = "default",
) -> str:
    """Send a message to the SDK agent and return the text response.

    Each call is stateless from the SDK's perspective. Conversation
    continuity is achieved by injecting prior turns into the prompt.
    """
    from src.agent.oauth_refresh import ensure_valid_token

    trace = SdkRequestTrace()  # per-call usage lines and docs MCP tool_call lines
    if not demo_request.get():  # the demo's CLI uses the demo key, never production's login
        with _llm_error_if_interrupted():
            await ensure_valid_token()
    settings = get_settings()

    # Rebuild system prompt with fresh timestamps each call. include_partial_messages is left out on purpose: this
    # path returns only the final text, so it wants no StreamEvents. isolated_options applies the CLI isolation again.
    options = _rebuild_options(options, include_partial_messages=False)

    # Load conversation history and build prompt with context
    if settings.conversation_history_dir:
        history = load_turns(settings.conversation_history_dir, session_id)
        full_prompt = format_history_as_prompt(history, message)
    else:
        full_prompt = message

    # Call the SDK
    all_messages: list[Message] = []
    result_msg: ResultMessage | None = None
    last_text_block = ""

    # An exception or a cancellation skips record_sdk_metrics below, so the context manager makes the request's one
    # LLM count.
    with _llm_error_if_interrupted():
        try:
            async for msg in query(prompt=full_prompt, options=options):
                all_messages.append(msg)
                trace.observe(msg)
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text:
                            last_text_block = block.text
                elif isinstance(msg, ResultMessage):
                    result_msg = msg
                    if msg.is_error:
                        logger.warning("SDK query returned error: %s", msg.result)
        finally:
            trace.finish()

    # Prefer ResultMessage.result (the final synthesized answer) over
    # intermediate AssistantMessage text blocks (which may be "thinking" text
    # like "Let me check..." from mid-loop ReAct reasoning).
    if result_msg and isinstance(result_msg.result, str) and result_msg.result.strip():
        response_text = result_msg.result
    elif last_text_block:
        response_text = last_text_block
    else:
        response_text = "No response generated."
    response_text = _demo_safe(response_text, result_msg)

    # Record observability metrics
    record_sdk_metrics(all_messages, result_msg)

    # Extract tool names for post-response actions
    tool_names = extract_tool_names(all_messages)

    # Post-response actions (memory patterns, incident suggestion)
    suggestion = _post_response_actions(tool_names, message, response_text)
    if suggestion:
        response_text += suggestion

    # Save conversation history (with the timezone the user was in for this request)
    if settings.conversation_history_dir:
        from src.agent.tools.clock import effective_timezone

        model_name = options.model or settings.anthropic_model
        tz = effective_timezone(settings)
        save_turn(
            settings.conversation_history_dir,
            session_id,
            "user",
            message,
            model_name,
            "anthropic",
            user_timezone=tz,
        )
        save_turn(
            settings.conversation_history_dir,
            session_id,
            "assistant",
            response_text,
            model_name,
            "anthropic",
            user_timezone=tz,
        )

    return response_text


# ---------------------------------------------------------------------------
# Streaming invocation (SSE-friendly)
# ---------------------------------------------------------------------------


def _tool_display_name(name: str) -> str:
    """Strip MCP prefixes for display purposes."""
    if name.startswith(SRE_PREFIX):
        return name[len(SRE_PREFIX) :]
    if name.startswith(DOCS_PREFIX):
        return name[len(DOCS_PREFIX) :]
    return name


# Parameters worth showing in a tool_start line, first match wins. Each is a real tool parameter
# (tests/test_sdk_agent.py checks), and every required string parameter is covered.
_SUMMARY_KEYS: tuple[str, ...] = (
    "query",
    "search_term",
    "dashboard",
    "label",
    "name",
    "dataset",
    "datastore",
    "pool",
    "metric_name",
    "title",
    "reference_time",
)


def _summarize_sdk_tool_input(tool_input: dict[str, Any] | None) -> str:
    """Extract a short parameter summary for display in tool_start events."""
    if not tool_input:
        return ""
    for key in _SUMMARY_KEYS:
        val = tool_input.get(key)
        if val and isinstance(val, str):
            result: str = val[:80]
            return result
    return ""


def _text_delta(event: dict[str, Any]) -> str:
    """The text of a raw ``content_block_delta`` stream event carrying a ``text_delta``, else empty."""
    if event.get("type") != "content_block_delta":
        return ""
    delta = event.get("delta")
    if not isinstance(delta, dict) or delta.get("type") != "text_delta":
        return ""
    text = delta.get("text")
    return text if isinstance(text, str) else ""


def _status_line(text: str) -> str:
    """A model text's status line: its first line, within its first 120 characters."""
    return text[:120].split("\n")[0].strip()


def _starts_tool_use(event: dict[str, Any]) -> bool:
    """Whether a raw stream event starts a ``tool_use`` content block."""
    block = event.get("content_block")
    return event.get("type") == "content_block_start" and isinstance(block, dict) and block.get("type") == "tool_use"


def _starts_message(event: dict[str, Any]) -> bool:
    """Whether a raw stream event starts a new API response (``message_start``)."""
    return event.get("type") == "message_start"


def _withdraw(streamed_text: str) -> list[dict[str, str]]:
    """``answer_reset`` for streamed text that preceded a tool use, then its first line as a ``status`` (#112)."""
    events = [{"type": "answer_reset", "content": ""}]
    line = _status_line(streamed_text)
    if line:
        events.append({"type": "status", "content": line})
    return events


async def stream_sdk_agent(
    options: ClaudeAgentOptions,
    message: str,
    session_id: str = "default",
) -> AsyncIterator[dict[str, str]]:
    """Stream SDK agent events as dicts suitable for SSE.

    Yields dicts with keys:
      - type: "status" | "tool_start" | "tool_end" | "answer_delta" | "answer_reset" | "answer" | "error"
      - content: human-readable text; on "answer_delta" the next chunk of the model's text, on "answer_reset" empty
      - tool_name (on "tool_start" / "tool_end"): short tool name
      - tool_id (on "tool_start" / "tool_end"): the tool-use id, the same on one tool's start and end, so a client
        pairs them when tools run in parallel (two calls of one tool share a name, #110)
      - session_id (only on "answer"): the session ID
      - reason (only on "error"): machine-readable failure code
      - detail (only on "error"): raw underlying cause, for a details view

    Text streams as ``answer_delta`` while the model writes it, for every text block: whether a tool call follows is
    known only once the block ends. When a tool use starts after streamed text, ``answer_reset`` withdraws that text
    (it was "Let me check..."), and a ``status`` with its first line follows. A finished text block becomes a
    ``status`` only when its text was not streamed, so the streamed answer is never repeated as one; without streamed
    text (the demo, or no partial messages) every text block gives one, the demo's ``DEMO_STATUS_MESSAGE``. The
    closing ``answer`` carries the full text and is the source of truth; a client replaces the streamed text with it.

    Each tool use is pending under its id until the ``ToolResultBlock`` with that ``tool_use_id`` arrives (an error
    result too), and its ``tool_end`` goes out then. No other message ends a tool: with parallel tool calls, the next
    tool's block or a ``RateLimitEvent`` can arrive before a tool has run. A tool with no result ends after the stream.
    """
    from src.agent.oauth_refresh import ensure_valid_token

    trace = SdkRequestTrace()  # per-call usage lines and docs MCP tool_call lines
    yield {"type": "status", "content": "Initializing..."}
    if not demo_request.get():  # the demo's CLI uses the demo key, never production's login
        with _llm_error_if_interrupted():
            await ensure_valid_token()
    settings = get_settings()

    # Rebuild system prompt with fresh timestamps (tests/test_sdk_agent.py checks every other field is kept).
    options = _rebuild_options(options, include_partial_messages=options.include_partial_messages)

    # Load history
    if settings.conversation_history_dir:
        history = load_turns(settings.conversation_history_dir, session_id)
        full_prompt = format_history_as_prompt(history, message)
    else:
        full_prompt = message

    yield {"type": "status", "content": "Thinking..."}

    all_messages: list[Message] = []
    result_msg: ResultMessage | None = None
    last_text_block = ""
    pending_tools: dict[str, str] = {}  # tool-use id -> short name, until that tool's result arrives
    stream_text = not demo_request.get()  # the demo's model text may carry an API error: never streamed
    streamed_text = ""  # answer_delta text sent since the last answer_reset

    try:
        async for msg in query(prompt=full_prompt, options=options):
            trace.observe(msg)
            if isinstance(msg, StreamEvent):
                # A partial-message event, not a whole message: it ends no pending tool (the events after a tool
                # use arrive before the tool runs) and stays out of all_messages.
                if not stream_text or msg.parent_tool_use_id is not None:
                    continue
                text = _text_delta(msg.event)
                if text:
                    streamed_text += text
                    yield {"type": "answer_delta", "content": text}
                elif streamed_text and (_starts_tool_use(msg.event) or _starts_message(msg.event)):
                    # A tool use, or a new API call after text that followed the last one's tool use: either way
                    # the text streamed so far was not the answer.
                    for ev in _withdraw(streamed_text):
                        yield ev
                    streamed_text = ""
                continue

            all_messages.append(msg)
            if isinstance(msg, UserMessage) and isinstance(msg.content, list):
                # A tool ends on its own result, in the order the results arrive; nothing else ends one (#110).
                for result_block in msg.content:
                    if isinstance(result_block, ToolResultBlock) and result_block.tool_use_id in pending_tools:
                        tool_id = result_block.tool_use_id
                        name = pending_tools.pop(tool_id)
                        yield {"type": "tool_end", "content": tool_label(name), "tool_name": name, "tool_id": tool_id}
            elif isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, ToolUseBlock):
                        if streamed_text:  # no content_block_start came for this tool use
                            for ev in _withdraw(streamed_text):
                                yield ev
                            streamed_text = ""
                        short_name = _tool_display_name(block.name)
                        label = tool_label(short_name)
                        summary = _summarize_sdk_tool_input(block.input if hasattr(block, "input") else None)
                        if summary:
                            label = f"{label} — {summary}"
                        yield {"type": "tool_start", "content": label, "tool_name": short_name, "tool_id": block.id}
                        pending_tools[block.id] = short_name
                    elif isinstance(block, TextBlock) and block.text:
                        last_text_block = block.text
                        # Streamed text went out as answer_delta: the answer, or a preamble whose status comes at
                        # its reset (#112).
                        short_text = "" if streamed_text else _status_line(block.text)
                        if short_text and demo_request.get():  # the model's text may carry an API error
                            yield {"type": "status", "content": DEMO_STATUS_MESSAGE}
                        elif short_text:
                            yield {"type": "status", "content": short_text}
            elif isinstance(msg, ResultMessage):
                result_msg = msg
    except asyncio.CancelledError:
        # Not an Exception, so the branch below misses it; it too returns before record_sdk_metrics.
        record_sdk_llm_error()
        raise
    except Exception as exc:
        logger.exception("SDK streaming failed")
        # This branch returns before record_sdk_metrics, so this is the request's one LLM count.
        record_sdk_llm_error()
        err = classify_agent_failure(exc)
        AGENT_ERRORS_TOTAL.labels(reason=err.reason.value).inc()
        if demo_request.get():  # a demo visitor sees no exception text; the log has it
            yield {"type": "error", "content": DEMO_FAILURE_MESSAGE, "reason": err.reason.value, "detail": ""}
            return
        yield {
            "type": "error",
            "content": err.message,
            "reason": err.reason.value,
            "detail": err.detail,
        }
        return
    finally:
        trace.finish()

    for tool_id, name in pending_tools.items():  # tools that never got a result
        yield {"type": "tool_end", "content": tool_label(name), "tool_name": name, "tool_id": tool_id}

    yield {"type": "status", "content": "Synthesizing response..."}

    # Prefer ResultMessage.result over intermediate AssistantMessage text
    if result_msg and isinstance(result_msg.result, str) and result_msg.result.strip():
        response_text = result_msg.result
    elif last_text_block:
        response_text = last_text_block
    else:
        response_text = "No response generated."
    response_text = _demo_safe(response_text, result_msg)

    # Record metrics
    record_sdk_metrics(all_messages, result_msg)

    # Post-response actions
    tool_names = extract_tool_names(all_messages)
    suggestion = _post_response_actions(tool_names, message, response_text)
    if suggestion:
        response_text += suggestion

    # Save conversation (with the timezone the user was in for this request)
    if settings.conversation_history_dir:
        from src.agent.tools.clock import effective_timezone

        model_name = options.model or settings.anthropic_model
        tz = effective_timezone(settings)
        save_turn(
            settings.conversation_history_dir,
            session_id,
            "user",
            message,
            model_name,
            "anthropic",
            user_timezone=tz,
        )
        save_turn(
            settings.conversation_history_dir,
            session_id,
            "assistant",
            response_text,
            model_name,
            "anthropic",
            user_timezone=tz,
        )

    yield {"type": "answer", "content": response_text, "session_id": session_id}
