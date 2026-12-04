# Demo banner wording; the header stays out from under the iOS status bar

The owner tried the demo on an iPhone (2026-12-04) and asked for two changes: new banner wording, and an end to the
blurred strip at the top that stopped the sidebar button from working.

## Decisions

- **Banner wording is the owner's own**: "Demo: the answers come from a demo homelab modelled on my real homelab, to
  avoid leaking confidential data. Up to 10 questions a day." The "each question starts fresh" sentence is gone. The
  fixed 10 stays until #69 reads it from the server.
- **The blur is iOS's, not the app's.** No CSS in the app blurs anything. The screenshot showed a Safari tab with the
  header about 15 pt too high, inside the status bar. iOS Safari scrolls the whole page to keep the composer above the
  keyboard and often leaves it scrolled; the header then sits under the status bar, which iOS 26 blurs and which takes
  the taps.
- **Two layers of fix.** `html` and `body` are `overflow: hidden` so the page cannot be scrolled by touch, and
  `App.vue` scrolls the page back to the top on `focusout` and on `visualViewport` resize. It does so only when no
  field has focus, so it never fights iOS while someone types.
- **Not chosen: a bigger top padding for Safari tabs.** Reports on how iOS 26 Safari fills `safe-area-inset-top` in
  a tab disagree (WebKit bugs 300965, 301108, 306465), so a padding guess could be wrong on the next iOS release.
  Keeping the page at the top works whatever the inset is.

## Verified

- New Playwright tests in `web/tests/e2e/ios-viewport.spec.ts` simulate the scroll iOS leaves behind; they failed
  before the change and pass after, 160 of 160 over 10 repeats on all four projects.
- Mutation: with the reset disabled, the reset tests fail.
- `make web-check`: typecheck, ESLint, 278 passed.
- Not verified: a real iPhone. Playwright cannot reproduce Safari's keyboard scroll or its status-bar blur, so the
  owner checks on the phone after the deploy.
