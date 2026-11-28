"""Real advisor output used as test fixtures (public upstream text only; no tokens, hosts or links of ours)."""

# The traefik review the advisor emailed on 2026-11-28 (v3.7.19 -> v3.8.0, needs_you), as stored in the verdict's
# details. Its links name three GHSA advisories, which makes it a security fix.
TRAEFIK_261128: dict[str, object] = {
    "verdict": "needs_you",
    "summary": (
        "v3.8.0 is a minor version bump that fixes 3 CVEs (also backported to v3.7.20) and includes many "
        "enhancements and bug fixes. Since the same 3 CVEs are patched in v3.7.20, the safer path for security alone "
        "is upgrading to v3.7.20 first. Going to v3.8.0 brings a migration guide requirement, potential breaking "
        "changes, and a known access-log bug. A human should decide whether to jump to v3.8.0 or take the "
        "conservative v3.7.20 patch."
    ),
    "relevant_changes": [
        "CVE fixes: GHSA-3rh5-223h-cpwr, GHSA-42x2-976f-ph52, GHSA-9657-c2gv-wjpj (security advisories — also "
        "backported to v3.7.20)",
        "ACME/lego bumped to v5.7.0 — relevant since this deployment uses DNS-01 challenge with Cloudflare",
        "ACME: disable recursive NS propagation by default for DNS challenge — aligns with your existing "
        "disableChecks: true config",
        "ACME: new reusePrivateKey option (optional enhancement)",
        "OCSP staple cache janitor fix — relevant for TLS/Let's Encrypt cert handling",
        "Per-router responding timeouts enhancement (Docker provider) — relevant since you use Docker provider with "
        "custom timeouts",
        "File provider: improved dangling symlink handling and better error messages — relevant since you use file "
        "provider with dynamic config directory",
        "Access log: escape double quotes in quoted log fields — relevant since accessLog is enabled",
        "FastProxy: fix concurrent buffer reads on upgraded connections — relevant for WebSocket/streaming through "
        "Traefik",
        "Redact static provider fields in logs — security improvement for Docker provider",
        "Brotli writer memory limit in Compress middleware (from v3.7.20 backport)",
        "Migration guide required: https://doc.traefik.io/traefik/v3.8/migrate/v3/#v380",
    ],
    "risks": [
        "Minor version bump (3.7→3.8) with an explicit migration guide — potential breaking changes not fully "
        "visible from truncated release notes",
        "Known bug in v3.8.0: accesslog.fields.queryParameters.defaultMode=drop is ignored (issue #14393) — you have "
        "accessLog enabled",
        "v3.7.20 exists as a patch release with the same 3 CVE fixes but without the breaking-change risk; jumping "
        "straight to v3.8.0 skips the safer incremental path",
        "Large number of changes (many k8s-related, but also Docker, ACME, FastProxy, middleware) increases surface "
        "area for regressions",
        "The WUD tag filter (wud.tag.include) is pinned to the running version pattern — updating to v3.8.0 may "
        "require adjusting the Ansible variable and re-rendering the compose template",
    ],
    "links": [
        "https://github.com/traefik/traefik/releases/tag/v3.8.0",
        "https://github.com/traefik/traefik/releases/tag/v3.7.20",
        "https://doc.traefik.io/traefik/v3.8/migrate/v3/#v380",
        "https://github.com/traefik/traefik/security/advisories/GHSA-3rh5-223h-cpwr",
        "https://github.com/traefik/traefik/security/advisories/GHSA-42x2-976f-ph52",
        "https://github.com/traefik/traefik/security/advisories/GHSA-9657-c2gv-wjpj",
        "https://github.com/traefik/traefik/issues/14393",
    ],
}
