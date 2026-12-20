"""Pydantic models for eval cases, scores, and results."""

import re
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MockResponse(BaseModel):
    """A mocked HTTP response for a specific URL pattern.

    Most mocks return ``body`` as written. The options below make a mock answer from the request instead
    (``docs/eval-quality.md``, "Mock guidelines" 4-7); a string ``{{now}}`` anywhere in ``body`` becomes the request
    time.
    """

    model_config = ConfigDict(extra="forbid")  # a misspelt option must fail to load, not be ignored

    url: str
    method: str = "GET"
    status: int = 200
    body: list[dict[str, object]] | dict[str, object] | str = Field(default_factory=dict)
    params: dict[str, str] = Field(default_factory=dict)
    """Match only requests whose query string has each of these parameters with a value the regular expression
    finds (``re.search``, case-sensitive: anywhere in the value unless anchored); other parameters (``start``,
    ``end``, ``step``, ``time``) are ignored. Installed before mocks without ``params``; among them the first in the
    case's order that matches wins."""
    relative_times: bool = False
    """Matrix body: spread each series' values over the request's ``start``..``end``, one point per ``step``
    (the listed timestamps give relative positions). Vector body: stamp samples with the request's ``time`` or now."""
    filter_by_match: bool = False
    """Label-values body (``data`` is a list of names): return only the names the request's ``match[]`` selects."""

    @model_validator(mode="after")
    def _options_fit_the_body(self) -> Self:
        if self.params and "?" in self.url:
            raise ValueError(f"{self.url}: a mock with params cannot also have a query string in its url")
        for key, pattern in self.params.items():
            try:
                re.compile(pattern)
            except re.error as exc:
                message = f"{self.url}: params {key}={pattern!r} is not a valid regular expression: {exc}"
                raise ValueError(message) from exc
        if self.relative_times and self.filter_by_match:
            raise ValueError(f"{self.url}: relative_times and filter_by_match cannot both be set")
        data = self.body.get("data") if isinstance(self.body, dict) else None
        if self.relative_times and not (
            isinstance(data, dict) and data.get("resultType") in ("matrix", "vector") and "result" in data
        ):
            raise ValueError(f"{self.url}: relative_times needs a Prometheus matrix or vector body")
        if self.filter_by_match and not (isinstance(data, list) and all(isinstance(n, str) for n in data)):
            raise ValueError(f"{self.url}: filter_by_match needs a label-values body whose data is a list of names")
        return self


class ExpectedTools(BaseModel):
    """Tool selection expectations for an eval case."""

    must_call: list[str] = Field(default_factory=list)
    may_call: list[str] = Field(default_factory=list)
    must_not_call: list[str] = Field(default_factory=list)


class MemorySeedBaseline(BaseModel):
    """Seed data for a metric baseline record."""

    metric_name: str
    labels: str = "{}"
    avg_value: float
    p95_value: float | None = None
    min_value: float | None = None
    max_value: float | None = None
    sample_count: int = 100
    window_days: int = 7


class MemorySeedIncident(BaseModel):
    """Seed data for an incident record."""

    title: str
    description: str
    alert_name: str | None = None
    root_cause: str | None = None
    resolution: str | None = None
    severity: str = "info"
    services: str = ""


class MemorySeedReport(BaseModel):
    """Seed data for an archived report record."""

    report_markdown: str
    report_data: str = "{}"
    lookback_days: int = 7
    active_alerts: int = 0
    slo_failures: int = 0
    total_log_errors: int = 0
    estimated_cost: float = 0.0


class MemorySeed(BaseModel):
    """Seed data for the agent memory store (SQLite)."""

    baselines: list[MemorySeedBaseline] = Field(default_factory=list)
    incidents: list[MemorySeedIncident] = Field(default_factory=list)
    reports: list[MemorySeedReport] = Field(default_factory=list)


class EvalCase(BaseModel):
    """A single evaluation case loaded from YAML."""

    id: str
    description: str
    question: str
    required_services: list[str] = Field(default_factory=list)
    expected_tools: ExpectedTools
    mocks: list[MockResponse]
    truenas: dict[str, object] = Field(default_factory=dict)
    """TrueNAS JSON-RPC answers, method → result (e.g. ``pool.query``). TrueNAS speaks JSON-RPC over a websocket,
    which respx cannot see, so the runner answers it with ``FakeTruenas``; a method not listed gets TrueNAS's
    "Method does not exist" error."""
    rubric: str
    memory_seed: MemorySeed | None = None

    @model_validator(mode="after")
    def _params_urls_have_a_fallback(self) -> Self:
        """A URL keyed on ``params`` also needs a bare mock: it answers every other query (else the 503 catch-all)."""
        keyed = {(m.method.upper(), m.url) for m in self.mocks if m.params}
        bare = {(m.method.upper(), m.url) for m in self.mocks if not m.params}
        missing = sorted(keyed - bare)
        if missing:
            listed = ", ".join(f"{method} {url}" for method, url in missing)
            raise ValueError(f"{self.id}: mocks keyed on params need a bare mock for the same URL too: {listed}")
        return self


class ToolScore(BaseModel):
    """Deterministic tool selection score."""

    passed: bool
    called_tools: list[str]
    missing_tools: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)


class JudgeScore(BaseModel):
    """LLM-as-judge answer quality score."""

    passed: bool
    explanation: str


class EvalResult(BaseModel):
    """Full result for a single eval case."""

    case_id: str
    description: str
    tool_score: ToolScore
    judge_score: JudgeScore
    agent_answer: str
    passed: bool
