# Demo tests freeze the tools' clock

From 2026-12-04 `tests/test_demo_fixture.py::TestStubToolsInDemo::test_pbs` failed on every run (#72). The demo
fixture runs at a fixed time `T` (2026-12-03 15:52 UTC), and the test harness already patched `time.time` to `T`.
The PBS tool measures a backup's age with `datetime.now(UTC)`, which that patch does not reach. So "8d ago" became
"9d ago" once the real date moved on, and `make check` failed: the pre-push hook blocked every push and CI on `main`
would have gone red on its next run.

## Decisions

- **Fix the test, not the tool.** Production should keep using the real clock. The harness now also freezes
  `datetime.now()` in every loaded `src.agent.tools.*` module (`_tools_clock_at`), so no demo tool's answer can drift
  with the calendar, not only PBS's. Twelve tool modules read `datetime.now`.
- **Keep the age in the assertion.** "8d ago" is what a demo visitor reads, so the test still checks it.
- **No new dependency.** A frozen `datetime` subclass with a metaclass that keeps `isinstance(x, datetime)` true for
  real datetimes covers it; the first version without the metaclass broke `src/agent/tools/_common.py`'s
  `isinstance` check.

## Verified

- `test_pbs` failed before the change (`1 failed`) and passes after; the whole file: 79 passed.
- Mutation: removing `_tools_clock_at(T)` from the fixture brings the failure back.
- `make check`: lint, mypy and 2843 passed, coverage 94%.
