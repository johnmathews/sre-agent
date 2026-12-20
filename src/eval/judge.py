"""LLM-as-judge — scores agent answers against a rubric.

On ``LLM_PROVIDER=openai`` the judge calls the OpenAI API with ``OPENAI_API_KEY``. On ``LLM_PROVIDER=anthropic`` it
asks Claude through the Claude Agent SDK, with no tools, so it signs in the way the agent does: through the Claude
Code login (``~/.claude`` or ``CLAUDE_CONFIG_DIR``), never with ``ANTHROPIC_API_KEY`` (#78).
"""

import json
import logging
import re

from claude_agent_sdk import ClaudeAgentOptions, query
from claude_agent_sdk.types import AssistantMessage, Message, ResultMessage, TextBlock
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from src.agent.sdk_isolation import isolated_options
from src.eval.models import JudgeScore

logger = logging.getLogger(__name__)

# The judge uses a smaller model than the agent: grading against a rubric is the easier task, and a different model
# avoids self-evaluation bias.
JUDGE_MODELS: dict[str, str] = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-haiku-4-5-20251001",
}

_CLAUDE_JUDGE_SYSTEM = "You are an evaluation judge. Answer only in the format the request asks for."

_SIGN_IN_HINT = (
    "The eval judge and the agent both sign in through the Claude Code login, not ANTHROPIC_API_KEY. "
    "Run `claude login` (or set CLAUDE_CONFIG_DIR to a signed-in config directory), then run make eval again."
)


class JudgeUnavailableError(RuntimeError):
    """The judge could not get an answer from its model: it could not sign in, or the Claude CLI failed."""


_JUDGE_PROMPT = """\
You are an evaluation judge for an SRE assistant chatbot. Your job is to assess \
whether the assistant's answer meets the quality criteria in the rubric.

## Question asked
{question}

## Assistant's answer
{answer}

## Rubric
{rubric}

## Available data
The assistant had access to the following mock data from infrastructure tools:
{available_data}

## Instructions
Evaluate the answer against EACH numbered criterion in the rubric:
1. Check every numbered criterion individually.
2. The answer must address ALL numbered criteria to pass. A missing criterion is a failure.
3. The answer must not fabricate specific values (metric numbers, hostnames, alert names) \
that are not present in the available data above. General knowledge and recommendations are fine.
4. Minor wording differences are acceptable — judge the substance, not exact phrasing.

Respond with ONLY a JSON object (no markdown fences):
{{"passed": true, "explanation": "Brief explanation of your assessment"}}

Set "passed" to true ONLY IF the answer addresses every numbered criterion in the rubric \
and does not contain fabricated data contradicting the available data.
"""


def _claude_options(model: str) -> ClaudeAgentOptions:
    """One turn, no built-in tools and no MCP servers, with the CLI isolated from the host's Claude Code setup
    (``src/agent/sdk_isolation.py``): without it a developer's plugins and connectors overflowed Haiku's context.
    ``ANTHROPIC_API_KEY`` is emptied for the CLI, as for the agent (``src/agent/sdk_agent.py``), because the CLI
    would send it as an ``X-Api-Key``."""
    return isolated_options(
        system_prompt=_CLAUDE_JUDGE_SYSTEM,
        model=model,
        mcp_servers={},
        max_turns=1,
        env={"ANTHROPIC_API_KEY": ""},
    )


async def _ask_claude(prompt: str, model: str) -> str:
    """Ask Claude one question through the Agent SDK; return the answer's text.

    Raises ``JudgeUnavailableError`` when the CLI reports an error, such as a refused login.
    """
    messages: list[Message] = [msg async for msg in query(prompt=prompt, options=_claude_options(model))]
    text = ""
    for msg in messages:
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock) and block.text:
                    text = block.text
            if msg.error is not None:
                raise JudgeUnavailableError(f"Claude refused the judge ({msg.error}): {text}")
        elif isinstance(msg, ResultMessage):
            if msg.is_error:
                detail = msg.result or "; ".join(msg.errors or []) or msg.subtype
                raise JudgeUnavailableError(f"Claude refused the judge: {detail}")
            if isinstance(msg.result, str) and msg.result.strip():
                text = msg.result
    return text


async def check_judge(llm_provider: str) -> None:
    """Check the judge can get an answer before any case runs, so a bad login stops ``make eval`` early.

    On ``anthropic`` this asks the judge model one short question through the Claude CLI. The OpenAI judge is not
    checked. Raises ``JudgeUnavailableError`` with what went wrong and how to sign in.
    """
    if llm_provider != "anthropic":
        return
    try:
        await _ask_claude("Reply with the single word OK.", JUDGE_MODELS["anthropic"])
    except Exception as exc:
        raise JudgeUnavailableError(f"The eval judge cannot reach Claude: {exc}\n{_SIGN_IN_HINT}") from exc


async def judge_answer(
    question: str,
    answer: str,
    rubric: str,
    openai_api_key: str = "",
    model: str = "gpt-4o-mini",
    base_url: str | None = None,
    llm_provider: str = "openai",
    available_data: str = "Not provided.",
) -> JudgeScore:
    """Score an agent answer against a rubric using LLM-as-judge.

    Args:
        question: The original question asked.
        answer: The agent's answer text.
        rubric: Quality criteria the answer should meet.
        openai_api_key: OpenAI API key for the grading LLM (openai only).
        model: Model to use for grading (default: gpt-4o-mini).
        base_url: Optional OpenAI-compatible proxy URL (openai only).
        llm_provider: "openai", or "anthropic" to grade through the Claude Agent SDK on the Claude Code login.
        available_data: Summary of mock data available to the agent for hallucination detection.

    Returns:
        JudgeScore with passed/failed and explanation.

    Raises:
        JudgeUnavailableError: on anthropic, when the Claude CLI reports an error such as a refused login.
    """
    prompt = _JUDGE_PROMPT.format(question=question, answer=answer, rubric=rubric, available_data=available_data)
    raw_text: str
    if llm_provider == "anthropic":
        raw_text = await _ask_claude(prompt, model)
    else:
        llm = ChatOpenAI(
            model=model,
            temperature=0.0,
            api_key=SecretStr(openai_api_key),
            base_url=base_url,
        )
        response = await llm.ainvoke(prompt)
        raw_text = str(response.content)

    # Strip markdown code fences (```json ... ```) that some models add
    stripped = re.sub(r"^```(?:json)?\s*\n?", "", raw_text.strip())
    stripped = re.sub(r"\n?```\s*$", "", stripped).strip()

    try:
        parsed: dict[str, object] = json.loads(stripped)
    except json.JSONDecodeError:
        # Judge may output multiple JSON objects (e.g. self-correction).
        # Extract the last complete {...} block as the final answer.
        blocks = re.findall(r"\{[^{}]*\}", stripped)
        if blocks:
            try:
                parsed = json.loads(blocks[-1])
            except json.JSONDecodeError:
                logger.warning("Failed to parse judge response (no valid JSON block)")
                return JudgeScore(
                    passed=False,
                    explanation=f"Failed to parse judge response: {raw_text}",
                )
        else:
            logger.warning("Failed to parse judge response (no JSON blocks found)")
            return JudgeScore(
                passed=False,
                explanation=f"Failed to parse judge response: {raw_text}",
            )

    try:
        return JudgeScore(
            passed=bool(parsed.get("passed", False)),
            explanation=str(parsed.get("explanation", "No explanation provided")),
        )
    except KeyError as exc:
        logger.warning("Failed to parse judge response: %s", exc)
        return JudgeScore(
            passed=False,
            explanation=f"Failed to parse judge response: {raw_text}",
        )
