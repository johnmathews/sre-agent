# Update cross-spawn in the web UI

Lane unit W11d. The owner asked on 2026-12-03 for the open Dependabot alert on `web/package-lock.json` to be
fixed now. The alert named `cross-spawn` 7.0.6 and asked for 7.1.0 or later.

## Decisions

- **Only the lockfile changes.** `cross-spawn` comes in through `eslint` 10.14.0 alone, and eslint asks for
  `^7.0.6`, which 7.1.x satisfies. So `npm update cross-spawn` moved it to 7.1.2, the newest release in that range,
  with no change to `package.json` and no `overrides` entry. The lockfile diff is 3 lines, all in that one package,
  and its dependencies are unchanged.
- **It is a dev dependency.** It is used by eslint, at lint time. The UI image serves the built files from
  nginx, so the image's contents do not change apart from the rebuild itself.

## Verified

- `npm ls cross-spawn`: `eslint@10.14.0 → cross-spawn@7.0.6` before, `cross-spawn@7.1.2` after.
- `npm audit` in `web/`: 0 vulnerabilities.
- `make web-check`: typecheck and lint clean, Playwright 270 passed. `make web-image` built.

## What is deliberately not done

- Nothing else in `web/` was updated. Other packages wait for their own Dependabot PRs.
