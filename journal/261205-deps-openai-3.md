# openai 3

> Purpose: record the openai 2 → 3 move (#37, part 3) and how it was checked without a paid call.

## 1. What changed

- `pyproject.toml`: `openai>=3.63,<4` (was `>=2.34,<3`). Lock: openai 3.63.0, langchain-openai 1.2.1 → 1.8.7,
  jiter 0.13.0 → 0.19.0.
- No source change. langchain-openai 1.8 detects openai 3 and builds its clients on `httpx2`
  (`langchain_openai/_compat.py`). `src/agent/llm.py` still lists `openai.APIConnectionError` as a transient error.
- New tests put a `httpx2.MockTransport` under the SDK clients and read the requests that would leave the machine:
  - `tests/test_llm.py`: `create_llm` on the OpenAI provider, sync and async, to `api.openai.com` and to a custom
    `OPENAI_BASE_URL`. Bearer key, model and `temperature` checked. 429, 503, a refused connection and a read timeout
    still classify as retryable; 400 and 401 do not.
  - `tests/test_embeddings.py`: `get_embeddings` posts to `/v1/embeddings` with the model and the text.

## 2. Why it matters beyond the evals

The plan scoped openai to the LangGraph path and the evals. Production also uses it: `runbook_search` and
`make ingest` embed through `OpenAIEmbeddings` whatever `LLM_PROVIDER` says. The embeddings test exists for that
reason.

## 3. Things to know

- openai 3, like anthropic 2, sends through `httpx2`. `respx` patches `httpx` only, so a respx route for
  `api.openai.com` no longer intercepts anything; the request goes to the network. Mock with `httpx2.MockTransport`.
  `src/eval/runner.py` still has respx pass-through routes for both LLM hosts; they are now dead (lane evals' file,
  left for that lane).
- The embeddings test turns off the tiktoken length check, which runs before the SDK and downloads its encoding.
  Production keeps it on, and it is unchanged by this move.

## 4. Checked

- W9's `test_langgraph_path_runs_the_case_and_reaches_a_score` and the judge tests pass on openai 3.63.0 (the
  acceptance criterion: one eval case end to end with a mocked model).
- `make lint`, `make typecheck`, and `tests/test_llm.py`, `test_embeddings.py`, `test_eval_integration.py`,
  `test_ingest_runbooks.py`, `test_proxy_support.py`, `test_agent.py`, `test_report.py`: 255 passed.
- Not checked: a live OpenAI call. Optional, paid, and the owner's call: one `embed_query` from production config
  would confirm `runbook_search`.
