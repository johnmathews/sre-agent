# anthropic 2.x

> Purpose: record the anthropic 0.x → 2.x move (#37, part 1), the private `Omit` workaround it removed, and how it
> was checked, including the one paid call.

## 1. What changed

- `pyproject.toml`: `anthropic>=2.17,<3` (was `>=0.120,<1`). Lock: anthropic 0.125.0 → 2.17.0, langchain-anthropic
  1.7.10 → 1.9.0, langchain-core 1.8.0 → 1.9.1, langchain-protocol 0.0.21 → 0.0.22.
- `src/agent/llm.py`: the post-construction block that imported the private `anthropic._types.Omit` and set it as
  `_custom_headers["X-Api-Key"]` on both clients is gone. anthropic 2.x sends every credential as
  `Authorization: Bearer` and never an `X-Api-Key`, so there is no header left to suppress. The OAuth path keeps the
  placeholder `api_key` (so the SDK never reads `ANTHROPIC_API_KEY` or other ambient credentials) and puts the
  token's `Authorization` in `default_headers`, which the SDK merges last.
- `docs/code-flow.md` (the OAuth steps) and `docs/dependencies.md` (runtime row, caps rows, the OAuth and API-key
  text) say the same.

## 2. Why the old cap is gone

The cap's note said 2.x answered `temperature` with a 400, which broke every no-tools call. Two things now cover it.
`create_anthropic_chat` already sends no `temperature` to models after Claude 4.6 (`accepts_sampling_params` in
`src/agent/llm.py`, unchanged here). For the models that take it, langchain-anthropic 1.9 sends it to anthropic 2.x
through `extra_body`. `tests/test_llm.py` checks both on the wire: no `temperature` in the body for
`claude-sonnet-5-5`, and `temperature: 0.0` for `claude-opus-4-6`. The paid e2e below sent temperature 0 to
`claude-opus-4-6` and got its answer.

## 3. Things to know

- anthropic 2.x sends through `httpx2`. `respx` patches `httpx` only, so a respx route for `api.anthropic.com`
  intercepts nothing and the request goes to the network. The new tests put a `httpx2.MockTransport` under the SDK
  clients (`chat._client._client`, `chat._async_client._client`) and read the requests that would leave the machine.
  The first draft of these tests used respx and reached the real API with a fake key (a 401, no cost); that is how
  this was found.
- Wire tests in `tests/test_llm.py`: an OAuth token goes as Bearer with no `x-api-key`, with and without
  `ANTHROPIC_API_KEY` in the environment; an API key goes as Bearer; 429, 503, 529, a refused connection and a read
  timeout from the SDK still classify as retryable, 400 and 401 do not.
- The Claude Agent SDK path, which production's `/ask` runs, does not use this package: it drives the bundled CLI.
  `ask_text` (the report, the incident verdict, the upgrade review) and the LangGraph path with `LLM_PROVIDER=anthropic`
  do.

## 4. Checked

- `make lint`, `make typecheck`; `tests/test_llm.py` and the other touched test files pass.
- The paid e2e, once, with the owner's go:
  `E2E_LLM=1 pytest --run-e2e tests/test_e2e_live.py::test_ask_text_returns_an_answer` passed (4 s) on 2026-12-05.
  It ran `ask_text` → `create_llm` → `ChatAnthropic` on anthropic 2.17.0 with a regular API key (so the Bearer
  API-key path) against the default model `claude-opus-4-6` at temperature 0.
- Not checked live: the OAuth path. The local OAuth token was revoked (the first e2e attempt got a 401 "OAuth access
  token has been revoked"), and the owner chose an API key for the rerun. The OAuth headers are checked on the wire
  by the mocked tests only.
