# Dependabot, a CI audit, and Playwright 1.65

> Purpose: record why the weekly update config, the CI audit job and the Playwright bump look the way they do (#40).

## 1. What changed

- `.github/dependabot.yml`: weekly (Monday 06:00 Amsterdam) grouped minor and patch updates for `uv` at the root and
  `npm` in `web/`. Majors are ignored for both, because each capped major is its own migration (#37).
- `uv` uses `versioning-strategy: lockfile-only`, so Dependabot moves `uv.lock` and never rewrites a cap in
  `pyproject.toml`. A 0.x cap such as `claude-agent-sdk<0.3` would otherwise be at risk: 0.2 to 0.3 is a semver
  minor, which the major-ignore rule does not catch.
- CI job `audit`: `pip-audit` on the exported lock and `npm audit --omit=dev` in `web/`, on every push and pull
  request.
- `@playwright/test` 1.59.1 to 1.65.2, and `web-test` back on `ubuntu-latest`. playwright-core 1.65.2 lists
  `ubuntu26.04-x64` browser builds; 1.59 did not.
- `dompurify` 3.4.17 to 3.5.1.

## 2. Decisions

- **The gate is "a fixed release exists", read from JSON.** Both tools exit non-zero on any advisory. `chromadb` has 5
  advisories with no fixed release (`docs/dependencies.md`), so a plain exit code would keep the job red forever. Each
  step writes JSON, prints every advisory, and fails only when one has a fix. A missing or malformed report fails the
  step, so a broken audit cannot pass quietly.
- **`audit` gates no deploy.** `build` and `web-build` do not need it. An advisory published upstream on a quiet day
  should turn the check red, not block an unrelated urgent fix. Dependabot opens the fix.
- **`pip-audit` is pinned (2.10.1)** so the job's behaviour does not change under it.
- No `github-actions` ecosystem in Dependabot: out of #40's scope. Several actions are a major behind (`checkout@v4`,
  `setup-uv@v4`), so it is a cheap follow-up.

## 3. Found on the way

Running the new audit locally failed at once. `dompurify` 3.4.17, a production dependency of the UI, has a fixable
high advisory (GHSA-hrxw-jjj6-2g2j, nested `<form>` bypass of `SAFE_FOR_TEMPLATES`, fixed in 3.5.0), plus
GHSA-qm7q-q8h9-jg8q. The issue's 2026-12-04 refresh showed 0 open Dependabot alerts, so the advisory is newer than that.
The UI sanitises model output with DOMPurify, so this bump is part of this unit and not a follow-up.

## 4. Checked

- Both audit steps, extracted from `ci.yml` and run locally: pass on this tree (5 unfixable `chromadb` advisories
  listed), and the fixable-count filter reports 10 for a known-vulnerable `requests==2.19.0` and 1 for the old
  `dompurify` report.
- `actionlint` clean. `npm run typecheck`, `npm run lint`, and `chat-stream.spec.ts` and `table-rendering.spec.ts` on
  `mobile-safari` (12 passed, 1 skipped) with Playwright 1.65.2.
- Not checked until merge: Dependabot's first run (it reads the config from `main`). Confirm `lockfile-only` is
  accepted for `uv` on the first Monday after merge (Insights → Dependency graph → Dependabot).
