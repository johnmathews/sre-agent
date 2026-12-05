"""Core eval runner — patches settings, mocks HTTP and TrueNAS, invokes agent, scores results.

Runs on either agent path ``build_agent`` builds: LangGraph (``LLM_PROVIDER=openai``) or the Claude Agent SDK
(``LLM_PROVIDER=anthropic``).
"""

import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import httpx
import respx
from claude_agent_sdk import query
from claude_agent_sdk.types import AssistantMessage, Message, ResultMessage, TextBlock
from langchain_core.messages import AIMessage, HumanMessage

from src.agent.agent import SREAgent, build_agent
from src.agent.tools.truenas_fake import FakeTruenas
from src.config import Settings
from src.eval.judge import judge_answer
from src.eval.models import EvalCase, EvalResult, JudgeScore, MemorySeed, ToolScore
from src.observability.sdk_metrics import extract_tool_names

logger = logging.getLogger(__name__)


async def _with_progress[T](label: str, coro: Coroutine[Any, Any, T]) -> T:
    """Await a coroutine while printing elapsed seconds to stderr."""
    task = asyncio.create_task(coro)
    start = time.monotonic()
    while not task.done():
        elapsed = time.monotonic() - start
        print(f"\r  {label} ({elapsed:.0f}s)...", end="", file=sys.stderr, flush=True)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
        except TimeoutError:
            continue
        except Exception:
            break
    elapsed = time.monotonic() - start
    print(f"\r  {label} ({elapsed:.0f}s)    ", file=sys.stderr, flush=True)
    return task.result()


_MAX_RETRIES = 3
_RETRY_BACKOFF = [30, 60, 120]  # seconds to wait before each retry

# Use a different model for the judge to avoid self-evaluation bias.
# The judge task (structured rubric assessment) is simpler than the agent task,
# so a smaller/cheaper model works well.
_JUDGE_MODELS: dict[str, str] = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-haiku-4-5-20251001",
}


def _is_rate_limit_error(exc: BaseException) -> bool:
    """Check if an exception is a rate limit (429) error."""
    msg = str(exc).lower()
    return "429" in msg or "rate_limit" in msg or "rate limit" in msg


async def _invoke_with_retry[T](call: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run ``call()`` (one agent run), starting it again after a rate limit error."""
    for attempt in range(_MAX_RETRIES + 1):
        try:
            return await _with_progress("Agent thinking", call())
        except Exception as exc:
            if _is_rate_limit_error(exc) and attempt < _MAX_RETRIES:
                wait = _RETRY_BACKOFF[attempt]
                print(
                    f"\n  Rate limited — waiting {wait}s before retry ({attempt + 1}/{_MAX_RETRIES})...",
                    file=sys.stderr,
                    flush=True,
                )
                await asyncio.sleep(wait)
                continue
            raise
    raise RuntimeError("Unreachable")  # pragma: no cover


@contextlib.contextmanager
def _patched_settings(fake: Settings) -> Iterator[None]:
    """Make every ``get_settings()`` call return ``fake`` while a case runs.

    ``get_settings`` reads ``src.config._load_settings`` at each call, so patching the loader reaches every module,
    however it imported ``get_settings``. (A list of per-module patch sites went stale as tools were added: #51.)
    """
    with patch("src.config._load_settings", return_value=fake):
        yield


# Service name → settings attribute that controls conditional tool registration
_SERVICE_URL_ATTRS: dict[str, str] = {
    "proxmox": "proxmox_url",
    "pbs": "pbs_url",
    "loki": "loki_url",
    "truenas": "truenas_url",
}


def _build_fake_settings(
    case: EvalCase,
    openai_api_key: str,
    openai_model: str,
    openai_base_url: str = "",
    llm_provider: str = "openai",
    anthropic_api_key: str = "",
    anthropic_model: str = "claude-sonnet-4-20250514",
) -> Settings:
    """Build settings with real LLM creds and fake infra URLs, every other field at its default.

    Only services listed in case.required_services get non-empty URLs;
    the rest get empty strings so their tools are not registered. Nothing is read from the environment or ``.env``.
    """
    attrs: dict[str, Any] = {
        "llm_provider": llm_provider,
        "openai_api_key": openai_api_key,
        "openai_model": openai_model,
        "openai_base_url": openai_base_url,
        "anthropic_api_key": anthropic_api_key,
        "anthropic_model": anthropic_model,
        "extra_docs_dirs": "",
        # Always-required services
        "prometheus_url": "http://prometheus.test:9090",
        "grafana_url": "http://grafana.test:3000",
        "grafana_service_account_token": "glsa_eval_fake",
        # Defaults for optional services (empty = disabled)
        "proxmox_url": "",
        "proxmox_api_token": "",
        "proxmox_verify_ssl": False,
        "proxmox_ca_cert": "",
        "proxmox_node": "proxmox",
        "pbs_url": "",
        "pbs_api_token": "",
        "pbs_verify_ssl": False,
        "pbs_ca_cert": "",
        "pbs_node": "localhost",
        "pbs_default_datastore": "backups",
        "loki_url": "",
        "truenas_url": "",
        "truenas_api_key": "",
        "truenas_username": "",
        "truenas_verify_ssl": False,
        "truenas_ca_cert": "",
        "memory_db_path": "",
        "documentation_mcp_url": "",
        "conversation_history_dir": "",  # a case never reads or writes real conversation history
        "user_timezone": "UTC",
    }

    # Enable services that the case needs
    for svc in case.required_services:
        attr = _SERVICE_URL_ATTRS.get(svc)
        if attr:
            # Use the test URL from the mock definitions
            attrs[attr] = f"http://{svc}.test"
        # Also set auth tokens for services that need them
        if svc == "proxmox":
            attrs["proxmox_url"] = "https://proxmox.test:8006"
            attrs["proxmox_api_token"] = "eval@pam!eval=fake-token"
        elif svc == "pbs":
            attrs["pbs_url"] = "https://pbs.test:8007"
            attrs["pbs_api_token"] = "eval@pbs!eval=fake-token"
        elif svc == "truenas":
            attrs["truenas_url"] = "https://truenas.test"
            attrs["truenas_api_key"] = "1-fake-eval-truenas-key"
            attrs["truenas_username"] = "eval"
        elif svc == "loki":
            attrs["loki_url"] = "http://loki.test:3100"

    return Settings.model_construct(**attrs)


def _seed_memory_db(db_path: str, seed: MemorySeed) -> None:
    """Create the memory DB schema and seed it with test data."""
    from src.memory.store import get_connection, init_schema, save_baselines, save_incident, save_report

    conn = get_connection(db_path)
    try:
        init_schema(conn)
        now = datetime.now(UTC).isoformat()

        for baseline in seed.baselines:
            save_baselines(
                conn,
                [
                    {
                        "id": 0,
                        "metric_name": baseline.metric_name,
                        "labels": baseline.labels,
                        "avg_value": baseline.avg_value,
                        "p95_value": baseline.p95_value,
                        "min_value": baseline.min_value,
                        "max_value": baseline.max_value,
                        "sample_count": baseline.sample_count,
                        "window_days": baseline.window_days,
                        "computed_at": now,
                    }
                ],
            )

        for incident in seed.incidents:
            save_incident(
                conn,
                title=incident.title,
                description=incident.description,
                alert_name=incident.alert_name,
                root_cause=incident.root_cause,
                resolution=incident.resolution,
                severity=incident.severity,
                services=incident.services,
            )

        for report in seed.reports:
            save_report(
                conn,
                generated_at=now,
                lookback_days=report.lookback_days,
                report_markdown=report.report_markdown,
                report_data=report.report_data,
                active_alerts=report.active_alerts,
                slo_failures=report.slo_failures,
                total_log_errors=report.total_log_errors,
                estimated_cost=report.estimated_cost,
            )
    finally:
        conn.close()


def _truncated_json(value: object) -> str:
    text = json.dumps(value, indent=None, default=str)
    return text[:2000] + "..." if len(text) > 2000 else text


def _summarize_available_data(case: EvalCase) -> str:
    """Build a concise summary of mock data available to the agent for judge context."""
    parts: list[str] = []

    for mock in case.mocks:
        body = mock.body
        if isinstance(body, str):
            parts.append(f"- {mock.method} {mock.url}: {body[:200]}")
        else:
            parts.append(f"- {mock.method} {mock.url}: {_truncated_json(body)}")

    for method, result in case.truenas.items():
        parts.append(f"- TrueNAS {method}: {_truncated_json(result)}")

    if case.memory_seed:
        seed = case.memory_seed
        if seed.baselines:
            for b in seed.baselines:
                parts.append(
                    f"- Baseline: {b.metric_name} labels={b.labels} "
                    f"avg={b.avg_value} p95={b.p95_value} min={b.min_value} max={b.max_value}"
                )
        if seed.incidents:
            for inc in seed.incidents:
                parts.append(
                    f"- Incident: alert={inc.alert_name} title={inc.title!r} "
                    f"root_cause={inc.root_cause!r} resolution={inc.resolution!r}"
                )
        if seed.reports:
            for rpt in seed.reports:
                preview = rpt.report_markdown[:300].replace("\n", " ")
                parts.append(f"- Archived report: {preview}...")

    return "\n".join(parts) if parts else "No mock data configured for this case."


def _extract_tool_calls(messages: list[Any]) -> list[str]:
    """Extract tool names from AIMessage.tool_calls in the message history."""
    tool_names: list[str] = []
    for msg in messages:
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                name: str = tc["name"]
                tool_names.append(name)
    return tool_names


def _extract_answer(messages: list[Any]) -> str:
    """Extract the final text answer from the message history."""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and isinstance(msg.content, str) and msg.content:
            return msg.content
    return "No response generated."


async def _ask_langgraph(agent: SREAgent, question: str, case_id: str) -> tuple[list[str], str]:
    """Ask the LangGraph agent (``LLM_PROVIDER=openai``); return the tools it asked for and its final answer."""
    graph = agent.langgraph_agent
    if graph is None:
        raise RuntimeError("build_agent returned an openai agent with no LangGraph graph")
    result: dict[str, Any] = await graph.ainvoke(
        {"messages": [HumanMessage(content=question)]},
        config={"configurable": {"thread_id": f"eval-{case_id}"}},
    )
    messages: list[Any] = result.get("messages", [])
    return _extract_tool_calls(messages), _extract_answer(messages)


async def _ask_sdk(agent: SREAgent, question: str) -> tuple[list[str], str]:
    """Ask the Claude Agent SDK agent (``LLM_PROVIDER=anthropic``); return the tools it asked for and its answer.

    The answer is the result message's text, else the last text block, as ``invoke_sdk_agent`` picks it. The SDK's
    tool server runs in this process, so the case's HTTP mocks answer its tools.
    """
    messages: list[Message] = [msg async for msg in query(prompt=question, options=agent.sdk_options)]
    answer = "No response generated."
    for msg in messages:
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock) and block.text:
                    answer = block.text
        elif isinstance(msg, ResultMessage) and isinstance(msg.result, str) and msg.result.strip():
            answer = msg.result
    return extract_tool_names(messages), answer


async def _ask_agent(agent: SREAgent, question: str, case_id: str) -> tuple[list[str], str]:
    """Ask the agent the case's question on whichever path ``build_agent`` built."""
    if agent.provider == "anthropic":
        return await _ask_sdk(agent, question)
    return await _ask_langgraph(agent, question, case_id)


def _score_tools(case: EvalCase, called_tools: list[str]) -> ToolScore:
    """Score tool selection deterministically against expected_tools."""
    called_set = set(called_tools)
    must_call = set(case.expected_tools.must_call)
    must_not_call = set(case.expected_tools.must_not_call)

    missing = sorted(must_call - called_set)
    forbidden = sorted(must_not_call & called_set)

    return ToolScore(
        passed=len(missing) == 0 and len(forbidden) == 0,
        called_tools=called_tools,
        missing_tools=missing,
        forbidden_tools=forbidden,
    )


async def run_eval_case(
    case: EvalCase,
    openai_api_key: str,
    openai_model: str,
    openai_base_url: str = "",
    llm_provider: str = "openai",
    anthropic_api_key: str = "",
    anthropic_model: str = "claude-sonnet-4-20250514",
) -> EvalResult:
    """Run a single eval case: mock HTTP and TrueNAS, invoke agent, score results.

    Every case runs with its own ``FakeTruenas`` answering ``case.truenas``, so no case can reach a real TrueNAS.

    Args:
        case: The eval case definition.
        openai_api_key: Real OpenAI API key (from .env).
        openai_model: OpenAI model name for the agent.
        openai_base_url: Optional OpenAI-compatible proxy URL.
        llm_provider: "openai" or "anthropic".
        anthropic_api_key: Anthropic API key (when llm_provider=anthropic).
        anthropic_model: Anthropic model name (when llm_provider=anthropic).

    Returns:
        EvalResult with tool score, judge score, and agent answer.
    """
    fake_settings = _build_fake_settings(
        case,
        openai_api_key,
        openai_model,
        openai_base_url,
        llm_provider=llm_provider,
        anthropic_api_key=anthropic_api_key,
        anthropic_model=anthropic_model,
    )

    # Set up memory DB if the case provides seed data
    memory_db_fd: int | None = None
    memory_db_path: str | None = None
    if case.memory_seed is not None:
        memory_db_fd, memory_db_path = tempfile.mkstemp(suffix=".db", prefix=f"eval-memory-{case.id}-")
        os.close(memory_db_fd)
        _seed_memory_db(memory_db_path, case.memory_seed)
        fake_settings.memory_db_path = memory_db_path

    try:
        with (
            _patched_settings(fake_settings),
            FakeTruenas(answers=case.truenas).installed(),
            respx.mock(assert_all_called=False) as router,
        ):
            for mock_def in case.mocks:
                method_fn = getattr(router, mock_def.method.lower())
                if isinstance(mock_def.body, str):
                    response = httpx.Response(mock_def.status, text=mock_def.body)
                else:
                    response = httpx.Response(
                        mock_def.status,
                        json=mock_def.body,  # pyright: ignore[reportArgumentType]
                    )
                method_fn(url=mock_def.url).mock(return_value=response)
            # Let real LLM traffic pass through (evals use a real LLM)
            router.route(host="api.openai.com").pass_through()
            router.route(host="api.anthropic.com").pass_through()
            if openai_base_url:
                from urllib.parse import urlparse

                proxy_host = urlparse(openai_base_url).hostname
                if proxy_host:
                    router.route(host=proxy_host).pass_through()
            # Catch-all: unmocked infra routes return 503
            router.route().mock(return_value=httpx.Response(503, json={"error": "unmocked"}))

            # runbook_search needs a vector store on disk. RAG quality is tested separately;
            # the eval scores tool selection and answer quality.
            agent = build_agent(exclude={"runbook_search"})
            called_tools, answer = await _invoke_with_retry(lambda: _ask_agent(agent, case.question, case.id))

        tool_score = _score_tools(case, called_tools)

    finally:
        # Clean up temp memory DB
        if memory_db_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(memory_db_path)

    # LLM-as-judge scoring
    judge_score: JudgeScore
    available_data = _summarize_available_data(case)
    try:
        judge_model = _JUDGE_MODELS.get(llm_provider, "gpt-4o-mini")
        judge_score = await _with_progress(
            "Judge scoring",
            judge_answer(
                question=case.question,
                answer=answer,
                rubric=case.rubric,
                openai_api_key=openai_api_key,
                model=judge_model,
                base_url=openai_base_url or None,
                llm_provider=llm_provider,
                anthropic_api_key=anthropic_api_key,
                available_data=available_data,
            ),
        )
    except Exception as exc:
        logger.warning("Judge scoring failed for %s: %s", case.id, exc)
        judge_score = JudgeScore(passed=False, explanation=f"Judge error: {exc}")

    return EvalResult(
        case_id=case.id,
        description=case.description,
        tool_score=tool_score,
        judge_score=judge_score,
        agent_answer=answer,
        passed=tool_score.passed and judge_score.passed,
    )
