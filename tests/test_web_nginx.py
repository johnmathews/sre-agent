"""Which server paths the web UI's nginx forwards (web/docker/nginx.conf.template).

The UI's container proxies /api/<path> to the server. It forwards only the paths the UI itself calls
(web/src/api/) and the Upgrade Advisor's emailed approval pages, and answers 404 for the rest of
/api/, so /mcp, /ask, /report, /metrics, /incidents/* and the OpenAPI docs are reached only on the
server itself. These tests read the template and check its allowlist against both sides.

The regex is applied with Python's `re`; the pattern uses only syntax that PCRE (nginx) reads the
same way.
"""

import re
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "web" / "docker" / "nginx.conf.template"
WEB_API = REPO / "web" / "src" / "api"

_LOCATION_RE = re.compile(r"^\s*location\s+(~\*?|=|\^~)?\s*(\S+)\s*\{(.*?)^\s*\}", re.MULTILINE | re.DOTALL)

# Paths the UI calls, as web/src/api/ builds them (an id stands in for each path parameter).
UI_PATHS = [
    "/api/health",
    "/api/ask/stream",
    "/api/conversations",
    "/api/conversations/search",
    "/api/conversations/3f2a9c1e-session",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/me",
]
# The Upgrade Advisor's approval link and its two forms (src/api/upgrades.py).
APPROVAL_PATHS = [
    "/api/upgrades/batches/b-123",
    "/api/upgrades/batches/b-123/view",
]
# Server endpoints the UI never calls. Each must get the 404.
REFUSED_PATHS = [
    "/api/mcp",
    "/api/mcp/",
    "/api/metrics",
    "/api/docs",
    "/api/redoc",
    "/api/openapi.json",
    "/api/ask",
    "/api/report",
    "/api/incidents/gatus",
    "/api/upgrades/batches",
    "/api/upgrades/batches/b-123/approve",
    "/api/conversations/a/b",
    "/api/healthz",
    "/api/health/extra",
    "/api/auth",
    "/api/auth/",
    "/api/auth/users",
    "/api/auth/me/extra",
    "/api/",
]


def _locations() -> list[tuple[str, str, str]]:
    """(modifier, pattern, body) for every location block in the template."""
    return [(m or "", p, body) for m, p, body in _LOCATION_RE.findall(TEMPLATE.read_text())]


def _proxied() -> re.Pattern[str]:
    regex = [p for m, p, body in _locations() if m == "~" and "proxy_pass" in body]
    assert len(regex) == 1, regex
    return re.compile(regex[0])


def _forwards(path: str) -> bool:
    """True when nginx would proxy `path`: a regex location beats the /api/ prefix."""
    return _proxied().search(path) is not None


def test_only_the_allowlist_location_proxies() -> None:
    proxies = [(m, p) for m, p, body in _locations() if "proxy_pass" in body]
    assert len(proxies) == 1
    assert proxies[0][0] == "~"


def test_the_rest_of_api_is_a_404() -> None:
    api = [body for m, p, body in _locations() if m == "" and p == "/api/"]
    assert len(api) == 1
    assert "return 404;" in api[0]


@pytest.mark.parametrize("path", UI_PATHS + APPROVAL_PATHS)
def test_forwards_what_the_ui_and_the_approval_link_use(path: str) -> None:
    assert _forwards(path), path


@pytest.mark.parametrize("path", REFUSED_PATHS)
def test_refuses_every_other_server_path(path: str) -> None:
    assert not _forwards(path), path


def test_every_path_the_ui_builds_is_listed_above() -> None:
    # A new UI endpoint has to be added to the template and to UI_PATHS, or the UI gets a 404.
    source = "\n".join(p.read_text() for p in sorted(WEB_API.glob("*.ts")))
    built = set(re.findall(r"[`'}](/[a-z]+(?:/[a-z]+)?)[`'?/$]", source)) - {"/api"}  # API_BASE itself
    known = {re.sub(r"^/api", "", p) for p in UI_PATHS}
    assert built, "found no API paths in web/src/api/"
    assert built <= known | {"/conversations"}, built - known


def test_every_server_route_is_either_forwarded_on_purpose_or_refused(mock_settings: Any) -> None:
    from src.api.main import app

    allowed = {"/health", "/ask/stream", "/conversations", "/conversations/search", "/conversations/{session_id}"}
    allowed |= {"/upgrades/batches/{batch_id}", "/upgrades/batches/{batch_id}/view"}
    allowed |= {"/auth/login", "/auth/logout", "/auth/me"}
    # include_router() adds a wrapper with no path; its routes are on original_router.
    routes = [r for route in app.routes for r in getattr(getattr(route, "original_router", None), "routes", [route])]
    paths = {getattr(r, "path", None) for r in routes} - {None}
    assert allowed <= paths, f"allowed paths the server no longer has: {allowed - paths}"
    for path in paths:
        concrete = "/api" + re.sub(r"\{[^}]+\}", "x1", path)
        assert _forwards(concrete) == (path in allowed), path
