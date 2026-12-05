# The eval judge signs in like the agent (#78)

`make eval` on `LLM_PROVIDER=anthropic` scored tool choice but the judge failed every case with a 401. #78 put that
down to the judge sending an OAuth token as an API key. Reading the code showed otherwise: `create_anthropic_chat`
already sends an OAuth token as `Authorization: Bearer` with the Claude Code headers, and the quoted 401 said
`OAuth access token has been revoked`. The token had been revoked. The real gaps were that the judge signed in
another way than the agent (from `ANTHROPIC_API_KEY`, without the "You are Claude Code" system line an OAuth token
wants), and that nothing noticed until the agent had spent its run on every case.

## Decision

John picked the first option in #78: on `anthropic` the judge asks Claude through the Agent SDK's `query()`, with no
built-in tools, no MCP servers, one turn and `ANTHROPIC_API_KEY` emptied for the CLI, as `sdk_agent.py` does. It signs
in through the Claude Code login, so it works whether `ANTHROPIC_API_KEY` holds an OAuth token, a real key or a
placeholder. The other options were patching the direct API call (still dependent on Anthropic accepting OAuth tokens
outside Claude Code) and a separate `EVAL_JUDGE_API_KEY`.

## What changed

- `src/eval/judge.py`: `JUDGE_MODELS` moved here from the runner; `_ask_claude` runs the SDK call and raises
  `JudgeUnavailableError` on an `AssistantMessage.error` or an error `ResultMessage`; `check_judge(provider)` asks the
  judge model one short question on anthropic and wraps any failure with how to sign in. `judge_answer` lost its
  `anthropic_api_key` argument.
- `scripts/run_eval.py` runs `check_judge` before the first case and exits 2 with the message when it fails.
- `.env.example` no longer implies `ANTHROPIC_API_KEY` is unused: the no-tools calls (report narrative, Upgrade
  Advisor, incident verdict) still call the API with it directly. Production holds a real API key there.
- Docs: `architecture.md`, `code-flow.md`, `dependencies.md` and `eval-quality.md` describe the judge per provider.

## Not done

- The judge's temperature is now the CLI default; the SDK has no setting for it.
- The OpenAI judge has no up-front check.
- No paid run: the tests mock `query()`.
