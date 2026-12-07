# Web UI (`web/`) — Claude Code instructions

Vue 3 SPA frontend for the SRE Agent, one of the server's two first-class
interfaces (ADR-0007). The backend is the rest of this repo (FastAPI, `src/`);
the root `CLAUDE.md` covers it. This file covers only `web/`. Paths below are
relative to `web/`, except those marked "repo root".

## Stack

- Vue 3 (Composition API, `<script setup>`) + TypeScript
- Vite 8 (dev server + production build)
- Pinia 3 (state)
- Tailwind CSS v4 (styling, configured via `@tailwindcss/vite`)
- `marked` + `DOMPurify` (markdown rendering of LLM output)
- Playwright (E2E tests, with a mocked backend)

Node 22+ is required.

## Repo layout

```
src/
  api/          fetch wrappers; SSE parser in stream.ts
  stores/       Pinia: auth (session, demo), chat (messages + streaming), conversations, health
  components/   SignIn, Sidebar, ChatWindow, ChatMessage, ErrorBubble, ToolProgress, ConversationList/Row/Search,
                HealthPanel
  composables/  useTheme (light/dark)
  lib/          markdown renderer
  App.vue       root layout (sidebar + chat), mobile breakpoint, visualViewport tracking
  style.css     Tailwind import + global resets, safe-area helpers, markdown styles
docker/         nginx.conf.template (used at container start via envsubst)
tests/e2e/      Playwright specs

Docs live in the repo root's docs/web/ (architecture, api-integration,
deployment, development). Journal entries go in the root journal/.
```

## Commands

```sh
npm run dev        # Vite on :5173, proxies /api/* → http://localhost:8000
npm run build      # vue-tsc + vite build → dist/
npm run typecheck  # vue-tsc -b
npm run lint       # ESLint, no warnings allowed (lint:fix autofixes)
npm run preview    # serve the built dist/
npm test           # playwright test (mocked backend; no real API needed)
npm run test:headed
npm run test:ui
```

Override the proxy target: `VITE_API_PROXY_TARGET=http://other-host:8000 npm run dev`.

## API contract

The frontend never embeds the backend origin — it always calls `/api/*` and
relies on either Vite's proxy (dev) or nginx's `API_UPSTREAM` upstream (prod).

- `GET /health` — health badge
- `GET /conversations`, `GET /conversations/:session_id`, `DELETE /conversations/:session_id`
- `POST /ask/stream` — Server-Sent Events; chunks of assistant text plus
  tool-progress events parsed in `src/api/stream.ts`
- `GET /auth/me`, `POST /auth/login`, `POST /auth/logout` — sign-in
  (`src/api/auth.ts`, `src/stores/auth.ts`, `src/components/SignIn.vue`)
- `GET /auth/demo`, `POST /auth/demo` — the public demo (repo root
  `docs/demo.md`); `auth.demo` hides the account-only parts of the app

Every endpoint but `/health` needs a session (repo root `docs/auth.md`). A 401
with reason `auth` from any call returns the UI to the sign-in form
(`noteUnauthorized` in `src/api/client.ts`). Playwright's `mockBackend` starts
signed in; pass `{ signedIn: false }` to start at the form, and call
`mockSignedIn(page)` in a spec that mocks its routes by hand. A new UI path
also goes in the nginx allowlist (`docker/nginx.conf.template`) and repo
root `tests/test_web_nginx.py`.

nginx sends a Content-Security-Policy with the UI's pages (only this origin,
no remote images, no framing; repo root `docs/web/deployment.md`). Load
nothing from another origin: no CDN script, font or image. The one exception
is the Cloudflare Web Analytics beacon that Cloudflare's edge injects
(`script-src` admits `https://static.cloudflareinsights.com`).

When changing endpoints, change the backend (repo root `src/api/main.py`), the
types in `src/api/*.ts` and repo root `docs/web/api-integration.md` in the same
PR. Repo root `tests/test_web_contract.py` fails when the TypeScript types, stream
event types or special-cased error reasons drift from the server.

## Deployment

Multi-stage Dockerfile builds the SPA with Node, then serves `dist/` via nginx.
Image is published to `ghcr.io/johnmathews/sre-webapp:latest` on every push to
`main` that changes `web/`, after `web-test` passes (root
`.github/workflows/ci.yml`, job `web-build`).

The nginx config is a `.template` that envsubsts `API_UPSTREAM` at container
start (default `http://sre-agent:8000`). Do not hardcode upstream hosts — set
them through the env var.

The root `docker-compose.demo.yml` is the canonical "pull from GHCR and run"
stack (webapp + backend); the root `docker-compose.yml` builds both from
source. Production runs on the `infra` VM (root `CLAUDE.md`, "Shipping").

## iOS / mobile considerations

Primary form factor is an **installed iOS PWA in portrait**. Several pieces
of CSS, HTML, and JS exist specifically to keep the iOS experience clean —
be careful when touching these:

1. **`index.html` PWA shell**. The manifest link, `apple-mobile-web-app-capable`,
   `apple-mobile-web-app-status-bar-style="black-translucent"`,
   `apple-touch-icon`, and `theme-color` tags are what make iOS launch
   the home-screen bookmark in standalone mode. Without them
   `env(safe-area-inset-*)` resolves to 0 and the title overlaps the
   status bar. **Don't remove any of these tags.** Status-bar style
   must stay `black-translucent` — the alternatives either reserve a
   white strip or paint a black bar that fights the dark theme.
2. **`index.html` viewport meta** has `viewport-fit=cover` — required
   for `env(safe-area-inset-*)` to return non-zero values, on top of
   the PWA shell tags.
3. **`src/style.css`** defines `.composer-area`, `.app-header-mobile`,
   and `.chat-scroll-area`. They apply
   `max(<floor>, var(--safe-area-inset-*, env(safe-area-inset-*)))` so
   the input bar clears the home indicator and the header clears the
   status bar. The CSS-variable indirection lets tests in
   `tests/e2e/helpers/pwa.ts` simulate notched insets without a real
   device. If you restyle these regions with raw Tailwind padding,
   you'll re-introduce the curved-corner clip.
4. **`src/style.css`** forces `font-size: max(16px, 1rem)` on
   `input/textarea/select`. This prevents iOS Safari's auto-zoom on
   focus. Don't lower input font-size below 16px.
5. **Root container uses `100dvh`** (`src/App.vue`). We *removed* the
   old `--vvh` JS observer that drove a CSS variable from
   `window.visualViewport`. `dvh` is Baseline Widely Available since
   2025 and shrinks correctly when the keyboard opens. If you see
   keyboard-overlap regressions on a future iOS, prefer adding a
   feature-detected fallback over reverting to the JS observer.
6. **The page never scrolls; `App.vue` puts it back at the top.** `html`
   and `body` are `overflow: hidden` (`src/style.css`). iOS Safari scrolls
   the page for the keyboard anyway and can leave it scrolled, hiding the
   header under the blurred status bar where its buttons cannot be tapped.
   `resetPageScroll` (focusout and visualViewport resize) scrolls back once
   no field has focus. Keep both if you touch the layout.
7. **Composer Enter behaviour is platform-aware** (`ChatWindow.vue#handleKeydown`).
   On `(pointer: coarse)` Enter inserts a newline (mobile soft
   keyboards have no Shift modifier for textareas; otherwise users
   can't write multi-line lists). On desktop Enter submits and
   Shift+Enter inserts. Cmd/Ctrl+Enter always submits. `enterkeyhint`
   is `"send"`. Don't UA-sniff — the pointer-quality media query
   correctly puts iPad with a hardware keyboard on the desktop path.
8. **View mode** is a singleton composable
   (`src/composables/useViewMode.ts`) with `viewMode` (user preference,
   localStorage-persisted) and `effectiveViewMode` (clamped to
   `conversation` below `lg:` 1024px so a desktop-stored `document`
   choice doesn't break the phone layout). The toggle button is only
   rendered at `lg:` and lives at the top of `ChatWindow.vue`.
   `ChatMessage.vue` branches on `effectiveViewMode`. `ErrorBubble`
   renders identically in both modes — errors should always look like
   errors regardless of layout preference.
9. **Markdown tables** are wrapped in `<div class="md-table-wrap">`
   by `src/lib/markdown.ts` — `overflow-x: auto` on the wrap keeps
   wide tables inside the bubble. The flex chain has `min-width: 0`
   on `.markdown` so children can clip; **do not remove that rule**
   or wide tables will burst through the bubble background again
   (the desktop bug from the May 2026 evaluation).

If you change the mobile layout, verify on a real iPhone PWA install.
The Playwright suite covers a lot — including a simulated-inset test on
all four projects — but device-only behaviour (real keyboard, real
network handoff, real Dynamic Island) needs a real-device pass. See
`docs/web/development.md` § "Mobile testing checklist".

## Conventions

- Composition API with `<script setup lang="ts">` only — no Options API.
- Pinia stores are the source of truth for chat state; components stay thin.
- API calls live in `src/api/`; components/stores import from there, never
  `fetch` directly.
- Markdown from the LLM is **always** sanitised through `src/lib/markdown.ts`
  (marked → DOMPurify). Never `v-html` raw model output.
- Use Tailwind utilities in templates; reach for `style.css` only for things
  that don't fit utilities (markdown styles, safe-area helpers, dynamic vars).
- Dark mode is toggled by the `dark` class on `<html>` (custom variant in
  `style.css`); use `dark:` prefix in templates.

## Testing

Playwright specs live in `tests/e2e/` and run against a mocked backend so
they don't require the real FastAPI service. Add tests when:

- Adding a new user-visible flow (conversation switching, search, etc.)
- Fixing a regression that wasn't caught (write the failing test first)
- Touching streaming or SSE parsing — these are the most fragile areas

Run `npm test` (or `make web-check` from the repo root) before pushing UI
changes. CI runs typecheck, ESLint and Playwright on every PR that touches `web/`.

## Lint

`npm run lint` (ESLint, `eslint.config.js`) runs Vue's `essential` rules and typescript-eslint's
`recommended` rules with no warnings allowed; formatting rules are off. `vue/no-v-html` is an error:
any `v-html` needs a disable comment saying how its input is made safe (`src/lib/markdown.ts` for
model output, escaping for search snippets).

`package.json` overrides `minimatch` to `^11.0.8`: ESLint 10's dependencies pull in
10.2.6, which GHSA-g3hv-75wg-m249 flags. Drop the override once `npm ls minimatch`
without it shows 11.0.1 or later.

## Related

- Backend and repo-wide rules: the root `CLAUDE.md` (`../CLAUDE.md`).
