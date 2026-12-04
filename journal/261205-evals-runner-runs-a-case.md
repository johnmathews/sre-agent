# The eval runner runs a case again

`make eval` had scored nothing since March (#51). `run_eval_case` called `ainvoke` on the `SREAgent` wrapper, which
has no such method, so every case failed with `AttributeError` on both providers. The only test of the runner raised
inside a patched `create_agent` and never reached the call.

## Decisions

- **Dispatch on the agent's path.** The runner now asks the LangGraph graph (`LLM_PROVIDER=openai`) or the Claude
  Agent SDK's `query()` (`anthropic`). `make eval` reads `LLM_PROVIDER` from `.env`, which is `anthropic` on the
  owner's machine, so an openai-only fix would have left `make eval` broken there. The SDK path uses only
  `sdk_agent`'s public options, and its tool server runs in the eval process, so the case's respx mocks answer it.
- **One settings patch.** The runner patched `get_settings` at 14 named import sites. Eight modules added since March
  were missing (`service_health`, `upgrade_status`, `grafana_dashboards`, …), so their tools would have read the real
  `.env` mid-case. It now patches `src.config._load_settings`, which every `get_settings()` reads at call time.
- **The fake settings are a real `Settings`** (`model_construct`): every field exists at its default, nothing comes
  from the environment, and conversation history is off.
- **ADR-0004 gets a dated note, not a new decision.** Its condition "until the evals can score the SDK agent" is met in
  code. Keeping or retiring the LangGraph path stays the owner's call (#42).

## Verified

- New `TestRunEvalCase` failed first with the #51 `AttributeError`, then passed: the LangGraph and SDK paths both
  reach a score with a scripted model and a mocked judge.
- Mutation: pointing the case's mock at a wrong URL fails the LangGraph test on the tool's `unmocked` 503 result, so
  the test proves the tool really ran against the mock.
- `make lint`, `make typecheck`, and `tests/test_eval_integration.py`, `tests/test_eval.py`, `tests/test_agent.py`:
  115 passed. No paid `make eval` yet: that is the owner's call.
