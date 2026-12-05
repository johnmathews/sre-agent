"""Integration tests for the eval framework — mock both LLM and HTTP, verify full pipeline.

These tests do NOT call the real OpenAI API. They mock the LLM response to verify
the eval pipeline (settings patching, respx mock setup, tool call extraction, scoring,
judge parsing) works end-to-end.
"""

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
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
