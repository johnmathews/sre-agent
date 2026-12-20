"""Integration tests for the eval framework — mock both LLM and HTTP, verify full pipeline.

These tests do NOT call the real OpenAI API. They mock the LLM response to verify
the eval pipeline (settings patching, respx mock setup, tool call extraction, scoring,
judge parsing) works end-to-end.
"""

import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatResult
from pydantic import Field

from src.eval.judge import judge_answer
from src.eval.models import EvalCase, ExpectedTools, JudgeScore, MockResponse


@pytest.mark.integration
class TestJudgeAnswer:
    """Test judge_answer with a mocked LLM."""

    async def test_judge_passes_good_answer(self) -> None:
        mock_response = AIMessage(content='{"passed": true, "explanation": "Answer covers all rubric points"}')
        with patch("src.eval.judge.ChatOpenAI") as mock_llm_cls:
            mock_instance = AsyncMock()
            mock_instance.ainvoke.return_value = mock_response
            mock_llm_cls.return_value = mock_instance

            score = await judge_answer(
                question="What alerts are firing?",
                answer="The HighCPU alert is firing on jellyfin with warning severity.",
                rubric="Should mention HighCPU and jellyfin",
                openai_api_key="sk-fake",
            )

        assert score.passed
        assert "rubric" in score.explanation.lower() or "covers" in score.explanation.lower()

    async def test_judge_fails_bad_answer(self) -> None:
        mock_response = AIMessage(content='{"passed": false, "explanation": "Answer does not mention the alert"}')
        with patch("src.eval.judge.ChatOpenAI") as mock_llm_cls:
            mock_instance = AsyncMock()
            mock_instance.ainvoke.return_value = mock_response
            mock_llm_cls.return_value = mock_instance

            score = await judge_answer(
                question="What alerts are firing?",
                answer="I'm not sure.",
                rubric="Should mention HighCPU",
                openai_api_key="sk-fake",
            )

        assert not score.passed

    async def test_judge_strips_markdown_fences(self) -> None:
        fenced = '```json\n{"passed": true, "explanation": "All criteria met"}\n```'
        mock_response = AIMessage(content=fenced)
        with patch("src.eval.judge.ChatOpenAI") as mock_llm_cls:
            mock_instance = AsyncMock()
            mock_instance.ainvoke.return_value = mock_response
            mock_llm_cls.return_value = mock_instance

            score = await judge_answer(
                question="What alerts are firing?",
                answer="HighCPU on jellyfin",
                rubric="Should mention HighCPU",
                openai_api_key="sk-fake",
            )

        assert score.passed
        assert "criteria" in score.explanation.lower()

    async def test_judge_handles_malformed_json(self) -> None:
        mock_response = AIMessage(content="This is not JSON at all")
        with patch("src.eval.judge.ChatOpenAI") as mock_llm_cls:
            mock_instance = AsyncMock()
            mock_instance.ainvoke.return_value = mock_response
            mock_llm_cls.return_value = mock_instance

            score = await judge_answer(
                question="Test?",
                answer="Answer",
                rubric="Rubric",
                openai_api_key="sk-fake",
            )

        assert not score.passed
        assert "Failed to parse" in score.explanation

    async def test_judge_extracts_last_json_from_multi_object_response(self) -> None:
        """Judge self-corrects with two JSON objects — use the last one."""
        multi_json = (
            '{"passed": false, "explanation": "Wait, let me reconsider"}\n\n'
            '{"passed": true, "explanation": "All criteria met on review"}'
        )
        mock_response = AIMessage(content=multi_json)
        with patch("src.eval.judge.ChatOpenAI") as mock_llm_cls:
            mock_instance = AsyncMock()
            mock_instance.ainvoke.return_value = mock_response
            mock_llm_cls.return_value = mock_instance

            score = await judge_answer(
                question="Test?",
                answer="Answer",
                rubric="Rubric",
                openai_api_key="sk-fake",
            )

        assert score.passed
        assert "review" in score.explanation.lower()


@pytest.mark.integration
class TestRunnerSettingsPatching:
    """Test that the runner correctly builds fake settings."""

    def test_build_fake_settings_enables_required_services(self) -> None:
        from src.eval.runner import _build_fake_settings

        case = EvalCase(
            id="test",
            description="Test",
            question="Test?",
            required_services=["proxmox", "loki"],
            expected_tools=ExpectedTools(must_call=[]),
            mocks=[],
            rubric="Test",
        )
        settings = _build_fake_settings(case, "sk-fake", "gpt-4o-mini")
        assert settings.proxmox_url == "https://proxmox.test:8006"  # type: ignore[attr-defined]
        assert settings.loki_url == "http://loki.test:3100"  # type: ignore[attr-defined]
        # Services not in required_services should be empty
        assert settings.truenas_url == ""  # type: ignore[attr-defined]
        assert settings.pbs_url == ""  # type: ignore[attr-defined]

    def test_build_fake_settings_gives_truenas_a_user_for_login(self) -> None:
        from src.eval.runner import _build_fake_settings

        case = EvalCase(
            id="test",
            description="Test",
            question="Test?",
            required_services=["truenas"],
            expected_tools=ExpectedTools(must_call=[]),
            mocks=[],
            rubric="Test",
        )
        settings = _build_fake_settings(case, "sk-fake", "gpt-4o-mini")
        assert settings.truenas_url == "https://truenas.test"  # type: ignore[attr-defined]
        assert settings.truenas_username  # type: ignore[attr-defined]  # auth.login_ex refuses an empty user

    def test_build_fake_settings_always_has_prometheus_and_grafana(self) -> None:
        from src.eval.runner import _build_fake_settings

        case = EvalCase(
            id="test",
            description="Test",
            question="Test?",
            required_services=[],
            expected_tools=ExpectedTools(must_call=[]),
            mocks=[],
            rubric="Test",
        )
        settings = _build_fake_settings(case, "sk-fake", "gpt-4o-mini")
        assert settings.prometheus_url  # type: ignore[attr-defined]
        assert settings.grafana_url  # type: ignore[attr-defined]


@pytest.mark.integration
class TestEvalCaseYamlParsing:
    """Verify all shipped YAML eval cases parse and have sensible content."""

    def test_all_cases_load_successfully(self) -> None:
        from src.eval.loader import load_eval_cases

        cases = load_eval_cases()
        assert len(cases) >= 15, f"Expected at least 15 cases, got {len(cases)}"

    def test_all_case_ids_are_unique(self) -> None:
        from src.eval.loader import load_eval_cases

        cases = load_eval_cases()
        ids = [c.id for c in cases]
        assert len(ids) == len(set(ids)), f"Duplicate case IDs: {[x for x in ids if ids.count(x) > 1]}"

    def test_all_non_memory_cases_have_at_least_one_mock(self) -> None:
        from src.eval.loader import load_eval_cases

        cases = load_eval_cases()
        for case in cases:
            # Memory-only cases use local SQLite — no HTTP mocks needed
            if case.id.startswith("memory-"):
                continue
            # Cases with only prometheus/grafana (always-on) still need mocks; TrueNAS answers count as mocks
            assert len(case.mocks) + len(case.truenas) > 0, f"Case {case.id} has no mocks"

    def test_no_case_mocks_the_truenas_rest_api(self) -> None:
        """TrueNAS tools speak JSON-RPC over wss (#38): a REST mock would never be reached, so the tool would fail."""
        from src.eval.loader import load_eval_cases

        for case in load_eval_cases():
            rest = [m.url for m in case.mocks if "truenas" in m.url]
            assert rest == [], f"Case {case.id} mocks TrueNAS over HTTP; use truenas: instead"
            if case.truenas:
                assert "truenas" in case.required_services, f"Case {case.id} answers TrueNAS but does not enable it"

    def test_all_cases_have_rubric(self) -> None:
        from src.eval.loader import load_eval_cases

        cases = load_eval_cases()
        for case in cases:
            assert len(case.rubric.strip()) > 10, f"Case {case.id} has too short a rubric"


class _ScriptedChatModel(FakeMessagesListChatModel):
    """A fake chat model that the LangGraph agent can bind tools to; it replies from a script and keeps its inputs."""

    seen: list[list[BaseMessage]] = Field(default_factory=list)

    def bind_tools(self, tools: Any, **kwargs: Any) -> "_ScriptedChatModel":  # type: ignore[override]
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        self.seen.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


def _prometheus_case() -> EvalCase:
    return EvalCase(
        id="mocked-prometheus",
        description="A case answered from one mocked Prometheus query",
        question="Is everything up?",
        expected_tools=ExpectedTools(must_call=["prometheus_instant_query"], must_not_call=["proxmox_list_guests"]),
        mocks=[
            MockResponse(
                url="http://prometheus.test:9090/api/v1/query",
                method="GET",
                body={"status": "success", "data": {"resultType": "vector", "result": []}},
            )
        ],
        rubric="1. Says whether the targets are up",
    )


@pytest.mark.integration
class TestRunEvalCase:
    """run_eval_case reaches a score on both agent paths, with a mocked model and a mocked judge (#51)."""

    async def test_langgraph_path_runs_the_case_and_reaches_a_score(self) -> None:
        from src.eval.runner import run_eval_case

        model = _ScriptedChatModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "prometheus_instant_query", "args": {"query": "up"}, "id": "call-1"}],
                ),
                AIMessage(content="All targets are up."),
            ]
        )
        judge = AsyncMock(return_value=JudgeScore(passed=True, explanation="ok"))
        with patch("src.agent.agent.create_llm", return_value=model), patch("src.eval.runner.judge_answer", judge):
            result = await run_eval_case(_prometheus_case(), openai_api_key="sk-fake", openai_model="gpt-4o-mini")

        assert result.tool_score.called_tools == ["prometheus_instant_query"]
        assert result.tool_score.passed
        assert result.agent_answer == "All targets are up."
        assert result.judge_score.passed
        assert result.passed
        assert judge.await_args is not None
        assert judge.await_args.kwargs["answer"] == "All targets are up."
        # The tool really ran inside the case: its query reached the mock at the fake Prometheus URL.
        tool_results = [str(m.content) for m in model.seen[-1] if isinstance(m, ToolMessage)]
        assert len(tool_results) == 1
        assert "unmocked" not in tool_results[0]
        assert "503" not in tool_results[0]

    async def test_sdk_path_runs_the_case_and_reaches_a_score(self) -> None:
        from claude_agent_sdk.types import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

        from src.eval.runner import run_eval_case

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            assert prompt == "Is everything up?"
            yield AssistantMessage(
                content=[ToolUseBlock(id="t1", name="mcp__sre__prometheus_instant_query", input={"query": "up"})],
                model="claude",
            )
            yield AssistantMessage(content=[TextBlock(text="Let me summarise.")], model="claude")
            yield ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=2,
                session_id="s",
                result="All targets are up.",
            )

        judge = AsyncMock(return_value=JudgeScore(passed=True, explanation="ok"))
        with patch("src.eval.runner.query", fake_query), patch("src.eval.runner.judge_answer", judge):
            result = await run_eval_case(
                _prometheus_case(),
                openai_api_key="",
                openai_model="",
                llm_provider="anthropic",
                anthropic_api_key="sk-ant-fake",
            )

        assert result.tool_score.called_tools == ["prometheus_instant_query"]
        assert result.agent_answer == "All targets are up."
        assert result.passed

    async def test_sdk_path_falls_back_to_the_last_text_block(self) -> None:
        from claude_agent_sdk.types import AssistantMessage, TextBlock

        from src.eval.runner import run_eval_case

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            yield AssistantMessage(content=[TextBlock(text="Partial answer.")], model="claude")

        judge = AsyncMock(return_value=JudgeScore(passed=False, explanation="no"))
        with patch("src.eval.runner.query", fake_query), patch("src.eval.runner.judge_answer", judge):
            result = await run_eval_case(
                _prometheus_case(), openai_api_key="", openai_model="", llm_provider="anthropic"
            )

        assert result.agent_answer == "Partial answer."
        assert result.tool_score.missing_tools == ["prometheus_instant_query"]
        assert not result.passed


@pytest.mark.integration
class TestRunnerSettingsReachEveryModule:
    """Every get_settings() call inside a case returns the case's fake settings, whichever module makes it."""

    def test_fake_settings_is_a_full_settings_object(self) -> None:
        from src.config import Settings
        from src.eval.runner import _build_fake_settings

        settings = _build_fake_settings(_prometheus_case(), "sk-fake", "gpt-4o-mini")
        assert isinstance(settings, Settings)
        assert settings.conversation_history_dir == ""
        assert settings.memory_db_path == ""

    def test_settings_patch_covers_modules_added_after_the_runner(self) -> None:
        import src.agent.tools.service_health as service_health
        from src.eval.runner import _build_fake_settings, _patched_settings

        fake = _build_fake_settings(_prometheus_case(), "sk-fake", "gpt-4o-mini")
        with _patched_settings(fake):
            assert service_health.get_settings() is fake


def _truenas_tool_result(model: _ScriptedChatModel) -> str:
    results = [str(m.content) for m in model.seen[-1] if isinstance(m, ToolMessage)]
    assert len(results) == 1
    return results[0]


def _calls(tool: str, answer: str) -> _ScriptedChatModel:
    return _ScriptedChatModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": tool, "args": {}, "id": "call-1"}]),
            AIMessage(content=answer),
        ]
    )


@pytest.mark.integration
class TestTruenasCases:
    """TrueNAS cases answer through the fake JSON-RPC server, not respx (#38 follow-up)."""

    async def test_pool_health_case_runs_end_to_end_against_the_fake(self) -> None:
        from src.eval.loader import load_eval_cases
        from src.eval.runner import run_eval_case

        (case,) = load_eval_cases(case_ids=["truenas-pool-health"])
        model = _calls("truenas_pool_status", "tank is ONLINE with 10 TiB free.")
        judge = AsyncMock(return_value=JudgeScore(passed=True, explanation="ok"))
        with patch("src.agent.agent.create_llm", return_value=model), patch("src.eval.runner.judge_answer", judge):
            result = await run_eval_case(case, openai_api_key="sk-fake", openai_model="gpt-4o-mini")

        assert result.tool_score.passed
        assert result.passed
        tool_result = _truenas_tool_result(model)
        assert "tank" in tool_result
        assert "ONLINE" in tool_result
        assert "data (MIRROR): sda, sdb" in tool_result
        assert "tank: used=5.0 TiB, avail=10.0 TiB" in tool_result  # from the pool.dataset.query answer
        assert judge.await_args is not None
        available = judge.await_args.kwargs["available_data"]
        assert "TrueNAS pool.query" in available
        assert "TrueNAS pool.dataset.query" in available

    async def test_nfs_shares_case_reaches_its_shares(self) -> None:
        from src.eval.loader import load_eval_cases
        from src.eval.runner import run_eval_case

        (case,) = load_eval_cases(case_ids=["truenas-nfs-shares"])
        model = _calls("truenas_list_shares", "Two NFS shares.")
        judge = AsyncMock(return_value=JudgeScore(passed=True, explanation="ok"))
        with patch("src.agent.agent.create_llm", return_value=model), patch("src.eval.runner.judge_answer", judge):
            result = await run_eval_case(case, openai_api_key="sk-fake", openai_model="gpt-4o-mini")

        assert result.tool_score.passed
        tool_result = _truenas_tool_result(model)
        assert "/mnt/tank/media" in tool_result
        assert "/mnt/tank/backups" in tool_result

    async def test_a_method_the_case_does_not_answer_is_method_not_found(self) -> None:
        """The runner installs its own fake for every case, so an unanswered call fails like an unknown method on a
        real TrueNAS, never by reaching a network (in tests, the conftest guard would say "never reach")."""
        from src.eval.runner import run_eval_case

        case = EvalCase(
            id="truenas-unanswered",
            description="TrueNAS enabled, no answers",
            question="Pools?",
            required_services=["truenas"],
            expected_tools=ExpectedTools(must_call=["truenas_pool_status"]),
            mocks=[],
            rubric="1. Anything",
        )
        model = _calls("truenas_pool_status", "Could not read the pools.")
        judge = AsyncMock(return_value=JudgeScore(passed=False, explanation="no"))
        with patch("src.agent.agent.create_llm", return_value=model), patch("src.eval.runner.judge_answer", judge):
            await run_eval_case(case, openai_api_key="sk-fake", openai_model="gpt-4o-mini")

        tool_result = _truenas_tool_result(model)
        assert "Method does not exist" in tool_result
        assert "never reach" not in tool_result

    async def test_the_previous_connector_is_back_after_the_case(self) -> None:
        from src.agent.tools import truenas_rpc
        from src.eval.runner import run_eval_case

        def current() -> object:
            connector = truenas_rpc.set_connector(None)
            truenas_rpc.set_connector(connector)
            return connector

        before = current()
        model = _calls("prometheus_instant_query", "All targets are up.")
        judge = AsyncMock(return_value=JudgeScore(passed=True, explanation="ok"))
        with patch("src.agent.agent.create_llm", return_value=model), patch("src.eval.runner.judge_answer", judge):
            await run_eval_case(_prometheus_case(), openai_api_key="sk-fake", openai_model="gpt-4o-mini")

        assert current() is before


def _result(*, text: str, is_error: bool = False) -> Any:
    from claude_agent_sdk.types import ResultMessage

    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id="s",
        result=text,
    )


def _refused_login() -> list[Any]:
    """What the Claude CLI yields when it cannot sign in."""
    from claude_agent_sdk.types import AssistantMessage, TextBlock

    return [
        AssistantMessage(
            content=[TextBlock(text="Invalid API key · Please run /login")],
            model="<synthetic>",
            error="authentication_failed",
        ),
        _result(text="Invalid API key · Please run /login", is_error=True),
    ]


@pytest.mark.integration
class TestJudgeOnClaude:
    """On the anthropic provider the judge asks Claude through the Agent SDK, on the agent's own login (#78)."""

    async def test_the_judge_goes_through_the_sdk_and_never_calls_the_api_itself(self) -> None:
        import respx

        seen: list[Any] = []

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            seen.append((prompt, options))
            yield _result(text='{"passed": true, "explanation": "All criteria met"}')

        with respx.mock(assert_all_called=False) as router:
            api = router.route(host="api.anthropic.com").respond(401)
            with patch("src.eval.judge.query", fake_query):
                score = await judge_answer(
                    question="What alerts are firing?",
                    answer="HighCPU on jellyfin.",
                    rubric="1. Mentions HighCPU",
                    llm_provider="anthropic",
                    model="claude-haiku-4-5-20251001",
                )

        assert score.passed
        assert not api.called
        prompt, options = seen[0]
        assert "HighCPU on jellyfin." in prompt
        assert options.model == "claude-haiku-4-5-20251001"
        assert options.tools == []  # no built-in tools
        assert options.mcp_servers == {}
        assert options.max_turns == 1
        # The CLI would send ANTHROPIC_API_KEY as an X-Api-Key; the judge signs in the way the agent does.
        assert options.env["ANTHROPIC_API_KEY"] == ""

    async def test_a_refused_login_raises_instead_of_scoring(self) -> None:
        from src.eval.judge import JudgeUnavailableError

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            for msg in _refused_login():
                yield msg

        with patch("src.eval.judge.query", fake_query), pytest.raises(JudgeUnavailableError, match="/login"):
            await judge_answer(question="q", answer="a", rubric="r", llm_provider="anthropic", model="m")

    async def test_the_judge_reads_the_last_text_when_the_result_is_empty(self) -> None:
        from claude_agent_sdk.types import AssistantMessage, TextBlock

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            yield AssistantMessage(content=[TextBlock(text='{"passed": false, "explanation": "No"}')], model="m")
            yield _result(text="")

        with patch("src.eval.judge.query", fake_query):
            score = await judge_answer(question="q", answer="a", rubric="r", llm_provider="anthropic", model="m")

        assert not score.passed
        assert score.explanation == "No"


@pytest.mark.integration
class TestCheckJudge:
    """``check_judge`` makes ``make eval`` stop before the first case when the judge cannot sign in (#78)."""

    async def test_a_refused_login_says_how_to_sign_in(self) -> None:
        from src.eval.judge import JudgeUnavailableError, check_judge

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            for msg in _refused_login():
                yield msg

        with patch("src.eval.judge.query", fake_query), pytest.raises(JudgeUnavailableError) as raised:
            await check_judge("anthropic")

        message = str(raised.value)
        assert "claude login" in message
        assert "Invalid API key" in message

    async def test_a_cli_that_will_not_start_is_reported_the_same_way(self) -> None:
        from src.eval.judge import JudgeUnavailableError, check_judge

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            raise RuntimeError("Claude Code not found")
            yield  # pragma: no cover

        with patch("src.eval.judge.query", fake_query), pytest.raises(JudgeUnavailableError, match="not found"):
            await check_judge("anthropic")

    async def test_a_working_login_passes(self) -> None:
        from src.eval.judge import JUDGE_MODELS, check_judge

        models: list[str] = []

        async def fake_query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
            models.append(options.model)
            yield _result(text="OK")

        with patch("src.eval.judge.query", fake_query):
            await check_judge("anthropic")

        assert models == [JUDGE_MODELS["anthropic"]]

    async def test_the_openai_judge_is_not_checked(self) -> None:
        from src.eval.judge import check_judge

        query = AsyncMock()
        with patch("src.eval.judge.query", query):
            await check_judge("openai")

        query.assert_not_called()


@pytest.mark.integration
class TestRunEvalStopsWhenTheJudgeCannotSignIn:
    def test_make_eval_exits_2_before_any_case_runs(self, capsys: pytest.CaptureFixture[str]) -> None:
        import scripts.run_eval as run_eval
        from src.eval.judge import JudgeUnavailableError

        config = {
            "llm_provider": "anthropic",
            "openai_api_key": "",
            "openai_model": "",
            "openai_base_url": "",
            "anthropic_api_key": "sk-ant-fake",
            "anthropic_model": "claude-sonnet-5-5",
        }
        case_runner = AsyncMock()
        with (
            patch.object(run_eval, "_get_llm_config", return_value=config),
            patch.object(run_eval, "check_judge", AsyncMock(side_effect=JudgeUnavailableError("sign in first"))),
            patch.object(run_eval, "run_eval_case", case_runner),
            patch("sys.argv", ["run_eval"]),
            pytest.raises(SystemExit) as exited,
        ):
            run_eval.main()

        assert exited.value.code == 2
        case_runner.assert_not_called()
        assert "sign in first" in capsys.readouterr().err


# --- Mock options that answer from the request (#111) ---

PROM = "http://prometheus.test:9090"
RANGE_URL = f"{PROM}/api/v1/query_range"
QUERY_URL = f"{PROM}/api/v1/query"
NAMES_URL = f"{PROM}/api/v1/label/__name__/values"

_JELLYFIN_CPU = 'pve_cpu_usage_ratio{hostname="jellyfin"}'


def _matrix(*values: tuple[float, str]) -> dict[str, Any]:
    series = {
        "metric": {"__name__": "pve_cpu_usage_ratio", "hostname": "jellyfin"},
        "values": [list(v) for v in values],
    }
    return {"status": "success", "data": {"resultType": "matrix", "result": [series]}}


def _empty(result_type: str) -> dict[str, Any]:
    return {"status": "success", "data": {"resultType": result_type, "result": []}}


def _rising_series() -> MockResponse:
    return MockResponse(
        url=RANGE_URL,
        relative_times=True,
        body=_matrix((0, "0.15"), (900, "0.22"), (1800, "0.45"), (2700, "0.38"), (3600, "0.42")),
    )


def _get(url: str, **params: Any) -> httpx.Response:
    return httpx.get(url, params=params)


def _install(*mocks: MockResponse) -> respx.MockRouter:
    from src.eval.runner import _install_mocks  # pyright: ignore[reportPrivateUsage]

    router = respx.mock(assert_all_called=False)
    _install_mocks(router, list(mocks))
    router.route().mock(return_value=httpx.Response(503, json={"error": "unmocked"}))
    return router


@pytest.mark.integration
class TestMockOptions:
    """The runner's mock options answer from the request: params, relative_times, filter_by_match and {{now}}."""

    def test_a_range_mock_s_timestamps_fall_inside_the_request_s_window(self) -> None:
        start, end, step = 1_766_260_000, 1_766_263_600, 15
        with _install(_rising_series()):
            body = _get(RANGE_URL, query=_JELLYFIN_CPU, start=start, end=end, step=step).json()

        values = body["data"]["result"][0]["values"]
        stamps = [point[0] for point in values]
        assert stamps[0] == start
        assert stamps[-1] == end
        assert all(start <= t <= end for t in stamps)
        assert len(values) == (end - start) // step + 1  # one point per step, as Prometheus returns them
        numbers = [float(point[1]) for point in values]
        assert numbers[0] == pytest.approx(0.15)
        assert numbers[-1] == pytest.approx(0.42)
        # The listed peak sits at the middle of the window; every point is within the 4% jitter of the line.
        assert numbers[len(numbers) // 2] == pytest.approx(0.45, rel=0.04)
        assert max(numbers) == pytest.approx(0.45, rel=0.04)
        assert len(set(numbers[1:4])) == 3  # not a ruler-straight line

    def test_a_range_mock_follows_another_window_too(self) -> None:
        with _install(_rising_series()):
            body = _get(RANGE_URL, query=_JELLYFIN_CPU, start=1000, end=1060, step=30).json()

        assert [p[0] for p in body["data"]["result"][0]["values"]] == [1000, 1030, 1060]

    def test_a_range_request_without_a_window_gets_prometheus_s_bad_data_error(self) -> None:
        with _install(_rising_series()):
            response = _get(RANGE_URL, query=_JELLYFIN_CPU)

        assert response.status_code == 400
        assert response.json()["errorType"] == "bad_data"

    def test_a_range_over_11000_points_is_refused_like_prometheus(self) -> None:
        with _install(_rising_series()):
            response = _get(RANGE_URL, query=_JELLYFIN_CPU, start=0, end=200_000, step=1)

        assert response.status_code == 400
        assert "11,000" in response.json()["error"]

    def test_a_vector_sample_is_stamped_with_the_request_s_time(self) -> None:
        mock = MockResponse(
            url=QUERY_URL,
            relative_times=True,
            body={
                "status": "success",
                "data": {
                    "resultType": "vector",
                    "result": [{"metric": {"hostname": "jellyfin"}, "value": [0, "0.42"]}],
                },
            },
        )
        with _install(mock):
            at_time = _get(QUERY_URL, query="x", time=1_766_263_600).json()
            now = _get(QUERY_URL, query="x").json()

        assert at_time["data"]["result"][0]["value"] == [1_766_263_600, "0.42"]
        stamped = now["data"]["result"][0]["value"][0]
        assert abs(stamped - time.time()) < 60

    def test_a_query_range_mock_matches_on_query_despite_start_end_and_step(self) -> None:
        keyed = MockResponse(url=RANGE_URL, params={"query": _JELLYFIN_CPU}, body=_matrix((1, "0.5")))
        bare = MockResponse(url=RANGE_URL, body=_empty("matrix"))
        with _install(keyed, bare):
            body = _get(RANGE_URL, query=_JELLYFIN_CPU, start=1, end=2, step=15).json()

        assert body["data"]["result"][0]["metric"]["hostname"] == "jellyfin"

    def test_an_unexpected_query_on_a_params_endpoint_gets_an_empty_result(self) -> None:
        keyed = MockResponse(url=RANGE_URL, params={"query": _JELLYFIN_CPU}, body=_matrix((1, "0.5")))
        bare = MockResponse(url=RANGE_URL, body=_empty("matrix"))
        with _install(keyed, bare):
            response = _get(RANGE_URL, query='node_load1{hostname="jellyfin"}', start=1, end=2, step=15)

        assert response.status_code == 200
        assert response.json()["data"]["result"] == []

    def test_params_mocks_win_even_when_the_bare_url_is_listed_first(self) -> None:
        bare = MockResponse(url=RANGE_URL, body=_empty("matrix"))
        keyed = MockResponse(url=RANGE_URL, params={"query": _JELLYFIN_CPU}, body=_matrix((1, "0.5")))
        with _install(bare, keyed):
            body = _get(RANGE_URL, query=_JELLYFIN_CPU, start=1, end=2, step=15).json()

        assert body["data"]["result"] != []

    def test_params_values_match_as_a_regular_expression_anywhere_in_the_value(self) -> None:
        keyed = MockResponse(url=RANGE_URL, params={"query": r"pve_cpu_usage_ratio\b"}, body=_matrix((1, "0.5")))
        bare = MockResponse(url=RANGE_URL, body=_empty("matrix"))
        spellings = [
            'pve_cpu_usage_ratio{name="jellyfin"}',
            'pve_cpu_usage_ratio{name=~".*jellyfin.*"}',
            "pve_cpu_usage_ratio",
            'avg_over_time(pve_cpu_usage_ratio{hostname="jellyfin"}[5m])',
        ]
        with _install(keyed, bare):
            answered = [_get(RANGE_URL, query=q, start=1, end=2, step=15).json() for q in spellings]
            longer_name = _get(RANGE_URL, query="pve_cpu_usage_ratio_total", start=1, end=2, step=15).json()
            other_case = _get(RANGE_URL, query="PVE_CPU_USAGE_RATIO", start=1, end=2, step=15).json()

        assert all(body["data"]["result"] != [] for body in answered)
        assert longer_name["data"]["result"] == []  # \b keeps a longer metric name out
        assert other_case["data"]["result"] == []  # case-sensitive, as PromQL names are

    def test_the_first_matching_params_mock_wins(self) -> None:
        first = MockResponse(url=QUERY_URL, params={"query": "cpu"}, body=_matrix((1, "0.1")))
        second = MockResponse(url=QUERY_URL, params={"query": "pve"}, body=_matrix((1, "0.2")))
        bare = MockResponse(url=QUERY_URL, body=_empty("vector"))
        with _install(first, second, bare):
            both = _get(QUERY_URL, query="pve_cpu_usage_ratio").json()
            only_second = _get(QUERY_URL, query="pve_up").json()

        assert both["data"]["result"][0]["values"] == [[1, "0.1"]]
        assert only_second["data"]["result"][0]["values"] == [[1, "0.2"]]

    def test_a_request_without_the_keyed_parameter_falls_through(self) -> None:
        keyed = MockResponse(url=QUERY_URL, params={"query": ".*"}, body=_matrix((1, "0.1")))
        bare = MockResponse(url=QUERY_URL, body=_empty("vector"))
        with _install(keyed, bare):
            body = _get(QUERY_URL, time=1).json()

        assert body["data"]["result"] == []

    def test_a_label_values_search_returns_only_the_matching_names(self) -> None:
        mock = MockResponse(
            url=NAMES_URL,
            filter_by_match=True,
            body={"status": "success", "data": ["node_memory_MemFree_bytes", "node_load1", "go_memstats_alloc_bytes"]},
        )
        with _install(mock):
            memory = _get(NAMES_URL, **{"match[]": '{__name__=~".*memory.*"}'}).json()
            mem = _get(NAMES_URL, **{"match[]": '{__name__=~".*mem.*"}'}).json()
            dotted = _get(NAMES_URL, **{"match[]": '{__name__=~".*node\\\\.load.*"}'}).json()
            everything = _get(NAMES_URL).json()

        assert memory["data"] == ["node_memory_MemFree_bytes"]
        assert mem["data"] == ["node_memory_MemFree_bytes", "go_memstats_alloc_bytes"]
        assert dotted["data"] == []  # the escaped '.' is a literal dot, which no name has
        assert len(everything["data"]) == 3

    def test_a_match_without_a_name_matcher_is_a_bad_request(self) -> None:
        mock = MockResponse(url=NAMES_URL, filter_by_match=True, body={"status": "success", "data": ["up"]})
        with _install(mock):
            response = _get(NAMES_URL, **{"match[]": '{job="node"}'})

        assert response.status_code == 400

    async def test_the_search_tool_gets_only_matching_names(self, mock_settings: Any) -> None:
        from src.agent.tools.prometheus import prometheus_search_metrics

        mock = MockResponse(
            url=NAMES_URL,
            filter_by_match=True,
            body={"status": "success", "data": ["node_memory_MemFree_bytes", "node_load1", "pve_memory_usage_bytes"]},
        )
        with _install(mock):
            result = await prometheus_search_metrics.ainvoke({"search_term": "memory"})

        assert 'Found 2 metrics matching "memory"' in result
        assert "node_load1" not in result

    def test_now_is_replaced_with_the_request_time(self) -> None:
        mock = MockResponse(url=f"{PROM}/api/v1/targets", body={"data": {"activeTargets": [{"lastScrape": "{{now}}"}]}})
        with _install(mock):
            body = _get(f"{PROM}/api/v1/targets").json()

        scraped = datetime.fromisoformat(body["data"]["activeTargets"][0]["lastScrape"])
        assert abs(scraped.timestamp() - time.time()) < 60

    def test_an_exact_name_matcher_picks_that_name_only(self) -> None:
        mock = MockResponse(url=NAMES_URL, filter_by_match=True, body={"status": "success", "data": ["up", "up_total"]})
        with _install(mock):
            body = _get(NAMES_URL, **{"match[]": '{__name__="up"}'}).json()

        assert body["data"] == ["up"]

    def test_a_zero_step_is_refused_like_prometheus(self) -> None:
        with _install(_rising_series()):
            response = _get(RANGE_URL, query=_JELLYFIN_CPU, start=1, end=2, step=0)

        assert response.status_code == 400

    def test_now_works_in_a_text_body(self) -> None:
        with _install(MockResponse(url=f"{PROM}/ready", body="ready at {{now}}")):
            text = _get(f"{PROM}/ready").text

        assert "{{now}}" not in text
        assert text.startswith(f"ready at {datetime.now(UTC):%Y-}")

    def test_the_judge_summary_says_how_each_mock_answers(self) -> None:
        from src.eval.loader import load_eval_cases
        from src.eval.runner import _summarize_available_data  # pyright: ignore[reportPrivateUsage]

        summary = _summarize_available_data(load_eval_cases(case_ids=["prom-range-query"])[0])

        assert "query_range when query matches the regular expression " in summary
        assert "(timestamps fitted to the request's time window)" in summary
        assert "(only the names matching the search are returned)" in summary

    def test_the_judge_summary_names_the_unmocked_answer(self) -> None:
        """The judge must know an unmocked request gets a 503, or it reads a true report of one as made up."""
        from src.eval.loader import load_eval_cases
        from src.eval.runner import _summarize_available_data  # pyright: ignore[reportPrivateUsage]

        summary = _summarize_available_data(load_eval_cases(case_ids=["prom-search-metrics"])[0])

        assert summary.endswith('HTTP 503 {"error": "unmocked"}')


@pytest.mark.integration
class TestMockOptionValidation:
    """A case cannot use a mock option on the wrong body, or key a URL on params with no answer for other queries."""

    def test_a_params_mock_cannot_also_carry_a_query_string(self) -> None:
        with pytest.raises(ValueError, match="query string"):
            MockResponse(url=f"{QUERY_URL}?query=up", params={"query": "up"})

    def test_a_params_value_must_be_a_valid_regular_expression(self) -> None:
        with pytest.raises(ValueError, match="regular expression"):
            MockResponse(url=QUERY_URL, params={"query": "node_cpu_seconds_total[5m"}, body=_empty("vector"))
        with pytest.raises(ValueError, match="regular expression"):
            MockResponse(url=QUERY_URL, params={"query": "rate(x[5m]"}, body=_empty("vector"))

    def test_relative_times_needs_a_matrix_or_vector_body(self) -> None:
        with pytest.raises(ValueError, match="relative_times"):
            MockResponse(url=QUERY_URL, relative_times=True, body={"status": "success", "data": ["up"]})

    def test_filter_by_match_needs_a_list_of_names(self) -> None:
        with pytest.raises(ValueError, match="filter_by_match"):
            MockResponse(url=NAMES_URL, filter_by_match=True, body=_empty("vector"))

    def test_a_url_keyed_on_params_needs_a_bare_fallback(self) -> None:
        with pytest.raises(ValueError, match="bare"):
            EvalCase(
                id="no-fallback",
                description="d",
                question="q",
                expected_tools=ExpectedTools(),
                mocks=[MockResponse(url=RANGE_URL, params={"query": "up"}, body=_matrix((1, "1")))],
                rubric="1. something",
            )


@pytest.mark.integration
class TestShippedCasesOnTheirMocks:
    """Every case's mocks install, and the two #111 cases give their tools realistic answers."""

    def test_every_plain_mock_still_answers_its_own_url(self) -> None:
        from src.eval.loader import load_eval_cases

        for case in load_eval_cases():
            plain = [m for m in case.mocks if not (m.params or m.relative_times or m.filter_by_match)]
            with _install(*case.mocks):
                for mock in plain:
                    response = httpx.request(mock.method, mock.url)
                    assert response.status_code == mock.status, f"{case.id}: {mock.method} {mock.url}"
                    if not isinstance(mock.body, str) and "{{now}}" not in json.dumps(mock.body):
                        assert response.json() == mock.body, f"{case.id}: {mock.method} {mock.url}"

    async def test_prom_range_query_gives_a_recent_rising_series(self, mock_settings: Any) -> None:
        from src.agent.tools.prometheus import prometheus_range_query
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-range-query"])
        with _install(*case.mocks):
            single = await prometheus_range_query.ainvoke({"query": "pve_cpu_usage_ratio{hostname='jellyfin'}"})
            double = await prometheus_range_query.ainvoke({"query": _JELLYFIN_CPU})
            other = await prometheus_range_query.ainvoke({"query": 'node_load1{hostname="jellyfin"}'})

        today = datetime.now(UTC).strftime("%Y-%m-%d")
        for result in (single, double):
            assert "series count: 1" in result
            assert "min: 0.1" in result  # about 0.15, give or take the jitter
            assert "max: 0.4" in result  # about 0.45
            assert today in result
            assert "2024" not in result
        assert "Query returned no results" in other

    async def test_prom_range_query_answers_targets_and_the_current_value(self, mock_settings: Any) -> None:
        from src.agent.tools.prometheus import prometheus_instant_query
        from src.agent.tools.prometheus_targets import scrape_targets
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-range-query"])
        with _install(*case.mocks):
            targets = await scrape_targets.ainvoke({})
            current = await prometheus_instant_query.ainvoke({"query": _JELLYFIN_CPU})
            other = await prometheus_instant_query.ainvoke({"query": "up"})

        assert "0 down" in targets
        assert "job=pve" in targets
        assert "s ago)" in targets  # scraped seconds ago, not years
        assert "=> 0.42" in current
        assert "Query returned no results" in other

    async def test_prom_search_metrics_finds_different_names_for_different_terms(self, mock_settings: Any) -> None:
        from src.agent.tools.prometheus import prometheus_search_metrics
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-search-metrics"])
        with _install(*case.mocks):
            memory = await prometheus_search_metrics.ainvoke({"search_term": "memory"})
            swap = await prometheus_search_metrics.ainvoke({"search_term": "Swap"})  # case-sensitive, as in Prometheus
            cpu = await prometheus_search_metrics.ainvoke({"search_term": "cpu"})

        assert "node_memory_MemAvailable_bytes" in memory
        assert "container_memory_working_set_bytes" in memory
        assert "node_cpu_seconds_total" not in memory
        assert "node_memory_SwapFree_bytes" in swap
        assert "node_memory_SwapTotal_bytes" in swap
        assert "container_memory_swap" not in swap
        assert "node_cpu_seconds_total" in cpu
        assert "memory" not in cpu.split("\n", 1)[1]


# The queries Opus 4.6 sent in prom-range-query on 2026-12-20 (W6), every one answered empty by W5's mocks (#111).
_RANGE_QUERIES_4_6_SENT = [
    'pve_cpu_usage_ratio{name="jellyfin"}',
    '1 - avg(rate(node_cpu_seconds_total{hostname="jellyfin", mode="idle"}[5m]))',
]
_INSTANT_CPU_QUERIES_4_6_SENT = [
    'node_cpu_seconds_total{hostname="jellyfin", mode="idle", cpu="0"}',
    'pve_cpu_usage_ratio{name="jellyfin"}',
    'pve_cpu_usage_ratio{name=~".*jellyfin.*"}',
    "pve_cpu_usage_ratio",
]


@pytest.mark.integration
class TestPromRangeQueryAnswersTheVariantsModelsSend:
    """prom-range-query's mocks answer every jellyfin CPU spelling, the guest metrics and node_exporter (W9)."""

    @pytest.mark.parametrize("query", _RANGE_QUERIES_4_6_SENT)
    async def test_a_range_query_gets_a_recent_rising_jellyfin_series(self, mock_settings: Any, query: str) -> None:
        from src.agent.tools.prometheus import prometheus_range_query
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-range-query"])
        with _install(*case.mocks):
            result = await prometheus_range_query.ainvoke({"query": query})

        assert "series count: 1" in result
        assert "jellyfin" in result
        assert "min: 0.1" in result  # about 0.15, give or take the jitter
        assert "max: 0.4" in result  # about 0.45
        assert datetime.now(UTC).strftime("%Y-%m-%d") in result

    @pytest.mark.parametrize("query", _INSTANT_CPU_QUERIES_4_6_SENT)
    async def test_an_instant_cpu_query_gets_jellyfin_s_current_value(self, mock_settings: Any, query: str) -> None:
        from src.agent.tools.prometheus import prometheus_instant_query
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-range-query"])
        with _install(*case.mocks):
            result = await prometheus_instant_query.ainvoke({"query": query})
            raw = _get(QUERY_URL, query=query).json()

        assert "series count: 1" in result
        assert "jellyfin" in result
        assert "=> 0.42" in result
        assert abs(raw["data"]["result"][0]["value"][0] - time.time()) < 60  # stamped now, not 2024

    @pytest.mark.parametrize(("query", "expected"), [("pve_guest_info", 'type="qemu"'), ("pve_up", 'id="qemu/105"')])
    async def test_the_guest_metrics_show_jellyfin_up(self, mock_settings: Any, query: str, expected: str) -> None:
        from src.agent.tools.prometheus import prometheus_instant_query
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-range-query"])
        with _install(*case.mocks):
            result = await prometheus_instant_query.ainvoke({"query": query})

        assert "series count: 1" in result
        assert expected in result
        assert "=> 1" in result

    async def test_the_node_exporter_job_has_jellyfin_up(self, mock_settings: Any) -> None:
        from src.agent.tools.prometheus_targets import scrape_targets
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-range-query"])
        with _install(*case.mocks):
            node = await scrape_targets.ainvoke({"job": "node_exporter"})
            every = await scrape_targets.ainvoke({})

        assert "0 down" in node
        assert "instance=jellyfin:9100" in node
        assert "health=up" in node
        assert "s ago)" in node
        assert "job=pve" in every
        assert "job=prometheus" in every
        assert "job=node_exporter" in every

    async def test_an_unrelated_query_still_gets_an_empty_result(self, mock_settings: Any) -> None:
        from src.agent.tools.prometheus import prometheus_instant_query, prometheus_range_query
        from src.eval.loader import load_eval_cases

        (case,) = load_eval_cases(case_ids=["prom-range-query"])
        with _install(*case.mocks):
            instant = await prometheus_instant_query.ainvoke({"query": 'up{job="nope"}'})
            range_ = await prometheus_range_query.ainvoke({"query": 'up{job="nope"}'})
            uptime = await prometheus_instant_query.ainvoke({"query": "pve_uptime_seconds"})  # not pve_up

        for result in (instant, range_, uptime):
            assert "Query returned no results" in result
