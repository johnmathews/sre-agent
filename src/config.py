import contextlib
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextvars import ContextVar
from functools import lru_cache
from typing import Any, ClassVar, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# A client name as it appears in logs and metric labels (MCP_CLIENT_NAMES).
CLIENT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
# UPGRADE_ADVISOR_DIGEST_WEEKDAY values, in date.weekday() order (Monday is 0).
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# One hostname in REPORT_CLOUDFLARE_HOSTS: labels and dots, no scheme, port or path.
HOSTNAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
ROW_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")


def _host_items(raw: str) -> list[tuple[str, str]]:
    """``(name, host)`` per item of a comma-separated host list; an item may be ``name=host``, name "" otherwise."""
    items: list[tuple[str, str]] = []
    for item in raw.split(","):
        name, _, host = item.rpartition("=")
        if host.strip():
            items.append((name.strip().lower(), host.strip().lower()))
    return items


def parse_upgrade_commands(raw: str) -> dict[str, str]:
    """``make a-upgrade=svc1 svc2;make b-upgrade=svc3`` -> container -> command. Empty items are skipped.

    The command is everything before the last ``=`` (a command may hold ``=``, a container name never does); a
    container named twice keeps its last command. Raises ValueError on an item without ``=``, command or container.
    """
    commands: dict[str, str] = {}
    for position, item in enumerate((i for i in raw.split(";") if i.strip()), start=1):
        command, sep, containers = item.rpartition("=")
        names = containers.split()
        if not sep or not command.strip() or not names:
            raise ValueError(f"REPORT_UPGRADE_COMMANDS item {position} is not 'command=container container ...'")
        for name in names:
            commands[name] = command.strip()
    return commands


def parse_hosts(raw: str) -> list[str]:
    """Split a comma-separated host list: trimmed, lower-cased, empty items skipped, order kept.

    An item may carry a name, ``blog=johnmathews.is``; this returns the hosts only (``host_names`` has the names).
    """
    return [host for _, host in _host_items(raw)]


def host_names(raw: str) -> dict[str, str]:
    """The names given in a host list (``blog=johnmathews.is`` -> ``{"johnmathews.is": "blog"}``), lower-cased."""
    return {host: name for name, host in _host_items(raw) if name}


def site_label(host: str, hosts: Sequence[str], names: Mapping[str, str] | None = None) -> str:
    """The row's name: the name the setting gives it (``blog=johnmathews.is``), else the host's first label
    (``www.`` skipped), or the whole host when two hosts would share that label."""
    if names and host in names:
        return names[host]

    def first(name: str) -> str:
        labels = name.split(".")
        return labels[1] if labels[0] == "www" and len(labels) > 2 else labels[0]

    label = first(host)
    return host if sum(1 for other in hosts if first(other) == label) > 1 else label


def parse_client_names(raw: str) -> dict[str, str]:
    """Parse ``MCP_CLIENT_NAMES`` (``identity=name`` pairs, comma-separated) into lowercased identity -> name.

    Whitespace around pairs, identities and names is trimmed, and empty items (a trailing comma) are skipped. A
    malformed pair raises ``ValueError``. The message gives the pair's position only, never its text: an identity is a
    service token's Client ID or a person's email.
    """
    names: dict[str, str] = {}
    for position, item in enumerate(raw.split(","), start=1):
        pair = item.strip()
        if not pair:
            continue
        identity, sep, name = pair.rpartition("=")
        identity, name = identity.strip(), name.strip()
        if not sep or not identity:
            raise ValueError(f"MCP_CLIENT_NAMES pair {position} is not identity=name")
        if not CLIENT_NAME_RE.fullmatch(name):
            raise ValueError(f"MCP_CLIENT_NAMES pair {position}: the name must match {CLIENT_NAME_RE.pattern}")
        key = identity.lower()
        if key in names:
            raise ValueError(f"MCP_CLIENT_NAMES pair {position} repeats an identity named earlier")
        names[key] = name
    return names


class Settings(BaseSettings):
    """Application settings loaded from environment variables / .env file."""

    # LLM provider selection: "openai" or "anthropic"
    llm_provider: str = "openai"

    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = ""  # Optional OpenAI-compatible proxy URL

    # Anthropic API (optional — only needed when LLM_PROVIDER=anthropic)
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-opus-4-6"
    # How often the background task spends the OAuth refresh token when due,
    # so a dead login is caught without waiting for a question. 0 disables it.
    claude_credentials_check_interval_s: float = 900.0

    prometheus_url: str
    grafana_url: str
    grafana_service_account_token: str

    # Proxmox VE API (optional — empty string means not configured)
    proxmox_url: str = ""
    proxmox_api_token: str = ""
    proxmox_verify_ssl: bool = False
    proxmox_ca_cert: str = ""
    proxmox_node: str = "proxmox"

    # TrueNAS SCALE JSON-RPC API over wss:// (optional — empty string means not configured).
    # truenas_url is https://host (or wss://host); truenas_username is the user the API key belongs to.
    truenas_url: str = ""
    truenas_api_key: str = ""
    truenas_username: str = ""
    truenas_verify_ssl: bool = False
    truenas_ca_cert: str = ""

    # Loki API (optional — empty string means not configured)
    loki_url: str = ""

    # SMTP / Email (optional — empty = email disabled)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    report_recipient_email: str = ""

    # Report schedule (optional — empty = scheduler disabled)
    # APScheduler 3 numbers cron weekdays from Monday = 0, so "1" is Tuesday; a day name ("tue") is unambiguous.
    report_schedule_cron: str = ""  # e.g. "0 20 * * tue" (Tuesday 20:00)
    report_lookback_days: int = 7
    # The weekly email's Claude cost row turns red when the week's spend across all apps is above this (USD).
    report_cost_warn_usd: float = 50.0
    # Site traffic (src/report/traffic.py): the home connection's IPs, as a regex matched against the whole address
    # (alternatives for several: 203\.0\.113\.7|2001:db8:feed:.*). They are counted like every visitor and shown as
    # "home" beside each site; the "Outside home" countries leave them out. Empty tells no home apart.
    report_traffic_home_ips: str = ""
    # The apps page's host (apps.<domain>): its referrals read "apps page", and other hosts of that domain are left
    # out of "Came from". Empty shows every referrer host as it is.
    report_traffic_apps_page_host: str = ""
    # Cloudflare Web Analytics in the Site traffic section (src/report/cloudflare.py). The token needs Account
    # Analytics Read only. REPORT_CLOUDFLARE_HOSTS lists the hostnames to show, comma-separated (others, such as
    # localhost or the sites counted from the Traefik log, are left out). Any of the three empty = not configured.
    cloudflare_analytics_token: str = ""
    cloudflare_account_id: str = ""
    report_cloudflare_hosts: str = ""
    # The Home Assistant power sensor whose weekly average the report shows (src/report/hardware.py), as Prometheus
    # labels it (homeassistant_sensor_power_w{entity=...}). Empty leaves the Power section out.
    report_power_entity: str = "sensor.tech_shelf_power"
    # The command that upgrades a container, shown under the report's "To upgrade by hand" (src/report/updates.py):
    # "command=container container;command=container". Containers it does not name show no command. Empty = none.
    report_upgrade_commands: str = ""
    # The same counts into Loki every 3 hours for the Site visitors dashboard (src/report/cloudflare_export.py), in UTC
    # because its windows end on UTC 3-hour boundaries. Runs only with the three settings above and LOKI_URL set.
    cloudflare_export_cron: str = "20 */3 * * *"

    # Extra document directories for RAG ingestion (comma-separated absolute paths)
    extra_docs_dirs: str = ""
    # The server checks the runbook index at startup and every interval (0 = startup only), and rebuilds it when it
    # is out of date with the runbooks in the image, unless auto-rebuild is off. See src/agent/retrieval/index.py.
    runbook_index_auto_rebuild: bool = True
    runbook_index_check_interval_s: float = 600.0

    # Conversation history — always writes to /app/conversations in Docker.
    # Host path is configured via bind mount in docker-compose, not here.
    conversation_history_dir: str = "/app/conversations"
    # Days a conversation is kept after its last update; older files are deleted at startup and once a day.
    # 0 keeps every conversation (the owner's choice, 2026-12-05).
    conversation_retention_days: int = Field(default=0, ge=0)

    # Accounts and login for the web UI's routes (docs/auth.md). Empty AUTH_DB_PATH = login unavailable: /ask*,
    # /conversations* and /report answer 503 (fail closed). AUTH_PUBLIC_ORIGINS: comma-separated origins a write
    # may come from (the UI's https://host); empty = writes refused. AUTH_COOKIE_SECURE=false only for local http.
    auth_db_path: str = ""
    auth_public_origins: str = ""
    auth_cookie_secure: bool = True
    auth_session_days: int = 30
    # FastAPI's /docs, /redoc and /openapi.json. Off in production.
    api_docs_enabled: bool = False

    # Public demo (docs/demo.md, ADR-0009): anonymous visitors, made-up data only. Off unless DEMO_ENABLED; with it on,
    # a missing key, model or fixture URL keeps the demo off (503), never falls back to production's.
    demo_enabled: bool = False
    demo_fixture_url: str = ""  # the fixture server; the only host a demo request may reach
    demo_anthropic_api_key: str = ""  # the demo's own spend-limited key
    # Where the demo's CLI sends its calls (ANTHROPIC_BASE_URL in its env only): an Anthropic-compatible gateway, or
    # empty for Anthropic's own API. Never the SDK's own ANTHROPIC_BASE_URL on the container: the chat path's CLI
    # runs on the owner's subscription login and must not go to the gateway (docs/demo.md).
    demo_anthropic_base_url: str = ""
    demo_model: str = "claude-sonnet-5-5"
    demo_max_turns: int = 8
    demo_daily_per_address: int = 10  # questions per client address per UTC day
    demo_daily_total: int = 100  # questions per UTC day, all visitors together

    # Agent memory store (optional — empty string means disabled)
    memory_db_path: str = ""

    # Request timeout (seconds) for the /ask endpoint.  0 = no timeout.
    request_timeout_seconds: int = 120

    # Documentation MCP server (optional — empty string means not configured)
    # Provides semantic search over indexed git repos (disk-status-exporter, etc.)
    # SDK/Anthropic path only — adds as an external MCP server alongside SRE tools.
    documentation_mcp_url: str = ""
    # Bearer token for that server (optional — empty string sends no Authorization header). The documentation server
    # names a LAN caller by a static token it stores only as a SHA-256; without one, the agent is anonymous there and,
    # once that server enforces access, sees only its public sources.
    documentation_mcp_token: str = ""

    # User's local timezone (IANA name, e.g. "Europe/Madrid", "America/Los_Angeles").
    # Used by the system prompt and the get_current_time tool so the agent can render
    # "now" in the user's local clock without having to guess the offset.
    user_timezone: str = "UTC"

    # Level for the app's own loggers (src.*): DEBUG, INFO, WARNING, ERROR or CRITICAL. Library loggers stay at
    # WARNING. src/observability/logs.py.
    log_level: str = "INFO"

    # Proxmox Backup Server API (optional — empty string means not configured)
    pbs_url: str = ""
    pbs_api_token: str = ""
    pbs_verify_ssl: bool = False
    pbs_ca_cert: str = ""
    pbs_node: str = "localhost"
    pbs_default_datastore: str = ""

    # Upgrade Advisor (optional — empty config path / DB path / credentials = disabled)
    upgrade_advisor_config_path: str = ""
    upgrade_advisor_db_path: str = ""
    upgrade_advisor_cron: str = ""
    upgrade_advisor_min_age_hours: int = 72
    # How long an emailed approve link stays valid: 8 days, so a weekly digest's link outlives the week.
    upgrade_advisor_batch_ttl_hours: int = 192
    # The weekly digest's day (mon..sun, in USER_TIMEZONE). The advisor still runs daily; on other days it emails only
    # a new security fix. src/upgrades/job.py plan_email.
    upgrade_advisor_digest_weekday: str = "mon"
    upgrade_advisor_public_base_url: str = ""
    upgrade_advisor_verify_delay_seconds: int = 300
    upgrade_advisor_wud_username: str = ""
    upgrade_advisor_wud_password: str = ""
    cf_access_team_domain: str = ""
    cf_access_aud: str = ""
    # Comma-separated Cloudflare Access emails allowed to approve (case-insensitive); empty = approval disabled
    upgrade_advisor_approver_emails: str = ""
    upgrade_advisor_github_token: str = ""  # optional; empty = anonymous GitHub API

    # Incident explainer (optional — empty webhook token or DB path = POST /incidents/gatus answers 503)
    # Gatus posts every alert transition; each resolved outage gets one Pushover push explaining it.
    incident_webhook_token: str = ""  # bearer token Gatus sends in the Authorization header
    incident_db_path: str = ""  # SQLite file for incidents
    incident_model: str = "claude-sonnet-5-5"  # model that writes the verdict (no tools)
    incident_settle_seconds: float = 30.0  # wait after RESOLVED so the last logs and metrics land first
    gatus_url: str = ""  # Gatus API base URL, read for the failing results
    gatus_public_url: str = ""  # Gatus URL the push links to
    pushover_app_token: str = ""  # the explainer's own Pushover application token
    pushover_user_key: str = ""  # the Pushover user (or group) key to notify

    # Image digest (src/digests/): one push for Grafana's three image rules, through the Pushover app above, with
    # its state in INCIDENT_DB_PATH. Cron in USER_TIMEZONE; empty = off. Skipped (with a warning) unless Grafana,
    # Pushover and INCIDENT_DB_PATH are set.
    image_digest_cron: str = "0 10 * * mon,thu"
    image_digest_dashboard_url: str = ""  # the Image Freshness dashboard the push links to; empty = no link

    # Cloudflare Access check on /mcp (src/api/mcp_identity.py). The team domain is CF_ACCESS_TEAM_DOMAIN.
    # off: no check. log: verify and name the client, never reject. enforce: reject a request without a valid JWT.
    mcp_access_mode: Literal["off", "log", "enforce"] = "log"
    # Comma-separated AUD tags of the Access application(s) in front of /mcp. No fallback to CF_ACCESS_AUD.
    mcp_cf_access_aud: str = ""
    # identity=name pairs, comma-separated: a service token's Client ID or a user's email, mapped to the client name
    # used in logs and metrics. Names match [a-z0-9][a-z0-9_.-]{0,31}. Unmapped callers get a generic label.
    mcp_client_names: str = ""

    @field_validator("auth_public_origins")
    @classmethod
    def _validate_auth_origins(cls, value: str) -> str:
        """Each origin is scheme://host[:port], no path, so it compares exactly against the Origin header."""
        for origin in (o.strip() for o in value.split(",") if o.strip()):
            if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?", origin):
                raise ValueError(f"AUTH_PUBLIC_ORIGINS entry {origin!r} must be scheme://host[:port] with no path")
        return value

    @field_validator("auth_session_days")
    @classmethod
    def _validate_session_days(cls, value: int) -> int:
        if value < 1:
            raise ValueError("AUTH_SESSION_DAYS must be at least 1")
        return value

    @field_validator("report_traffic_home_ips")
    @classmethod
    def _validate_traffic_home_ips(cls, value: str) -> str:
        """Matched in Python against each visitor's address, so it must be a Python regex."""
        try:
            _ = re.compile(value)
        except re.error as exc:
            raise ValueError(f"REPORT_TRAFFIC_HOME_IPS is not a regex: {exc}") from exc
        return value

    @field_validator("report_upgrade_commands")
    @classmethod
    def _validate_upgrade_commands(cls, value: str) -> str:
        _ = parse_upgrade_commands(value)
        return value

    @field_validator("report_cloudflare_hosts")
    @classmethod
    def _validate_cloudflare_hosts(cls, value: str) -> str:
        """Hostnames only, each with an optional ``name=`` (a row name: letters, digits and hyphens).

        The list is matched against Cloudflare's requestHost, so a URL would match nothing.
        """
        for position, item in enumerate((i for i in value.split(",") if i.strip()), start=1):
            name, sep, host = item.strip().lower().partition("=")
            if not sep:
                name, host = "", name
            elif not ROW_NAME_RE.fullmatch(name.strip()):
                raise ValueError(f"REPORT_CLOUDFLARE_HOSTS item {position} has a name that is not letters, digits or -")
            if not HOSTNAME_RE.fullmatch(host.strip()):
                raise ValueError(f"REPORT_CLOUDFLARE_HOSTS item {position} is not a hostname (no scheme, port or path)")
        # Two items under one row name would add into one row (and one Loki stream): refuse it.
        hosts = parse_hosts(value)
        labels = [site_label(host, hosts, host_names(value)) for host in hosts]
        if len(set(hosts)) != len(hosts) or len(set(labels)) != len(labels):
            raise ValueError("REPORT_CLOUDFLARE_HOSTS names two items the same (a repeated host or row name)")
        return value

    @field_validator("upgrade_advisor_public_base_url")
    @classmethod
    def _validate_advisor_base_url(cls, value: str) -> str:
        """The approve link carries a bearer token, so it must be https."""
        if value and not value.startswith("https://"):
            raise ValueError("UPGRADE_ADVISOR_PUBLIC_BASE_URL must start with https://")
        return value

    @field_validator("upgrade_advisor_digest_weekday")
    @classmethod
    def _validate_digest_weekday(cls, value: str) -> str:
        """A three-letter English day name, case-insensitive (stored lower-case)."""
        day = value.strip().lower()
        if day not in WEEKDAYS:
            raise ValueError(f"UPGRADE_ADVISOR_DIGEST_WEEKDAY must be one of {', '.join(WEEKDAYS)}")
        return day

    @field_validator("upgrade_advisor_batch_ttl_hours")
    @classmethod
    def _validate_batch_ttl(cls, value: int) -> int:
        if value < 1:
            raise ValueError("UPGRADE_ADVISOR_BATCH_TTL_HOURS must be at least 1")
        return value

    @field_validator("mcp_client_names")
    @classmethod
    def _validate_mcp_client_names(cls, value: str) -> str:
        """A malformed pair fails at load; the error never quotes the value (see ``hide_input_in_errors``)."""
        parse_client_names(value)
        return value

    @field_validator("user_timezone")
    @classmethod
    def _validate_user_timezone(cls, value: str) -> str:
        """Reject non-IANA values like 'CEST' so DST is handled automatically."""
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as e:
            raise ValueError(
                f"USER_TIMEZONE={value!r} is not a valid IANA timezone. "
                "Use a continent/city name like 'Europe/Amsterdam' or 'Asia/Seoul', "
                "not an abbreviation like 'CEST' or a fixed offset. See "
                "https://en.wikipedia.org/wiki/List_of_tz_database_time_zones"
            ) from e
        return value

    @model_validator(mode="after")
    def _validate_provider_keys(self) -> "Settings":
        """Require the API key for the selected LLM provider."""
        if self.llm_provider == "anthropic" and not self.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        if self.llm_provider == "openai" and not self.openai_api_key:
            raise ValueError("OPENAI_API_KEY is required when LLM_PROVIDER=openai")
        # docker-compose env_file turns "OPENAI_BASE_URL=" into an empty-string
        # env var.  The OpenAI Python SDK reads this and tries to use "" as a
        # base URL, causing "Request URL is missing protocol".  Remove it so
        # the SDK falls back to its default (https://api.openai.com/v1).
        if not self.openai_base_url and os.environ.get("OPENAI_BASE_URL") == "":
            del os.environ["OPENAI_BASE_URL"]
        return self

    # hide_input_in_errors: a ValidationError would otherwise quote the raw input (input_value=...), which for a
    # model validator is the dict of every setting, secrets included, and for MCP_CLIENT_NAMES is the client IDs.
    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )


# True while a request from a demo visitor runs; ``get_settings`` then answers with ``demo_view``.
demo_request: ContextVar[bool] = ContextVar("demo_request", default=False)


@contextlib.contextmanager
def demo_context() -> Iterator[None]:
    """Run the enclosed code as the public demo: settings, tools and history see only ``demo_view``."""
    token = demo_request.set(True)
    try:
        yield
    finally:
        demo_request.reset(token)


# The only fields the demo view takes from production settings. Everything else is a default or a fixture value.
DEMO_KEPT_FIELDS: frozenset[str] = frozenset(
    {
        "user_timezone",
        "log_level",
        "request_timeout_seconds",
        "demo_enabled",
        "demo_fixture_url",
        "demo_anthropic_api_key",
        "demo_anthropic_base_url",
        "demo_model",
        "demo_max_turns",
        "demo_daily_per_address",
        "demo_daily_total",
    }
)


def demo_view(source: Any) -> Settings:
    """Settings for a demo request, built from an allowlist (``DEMO_KEPT_FIELDS``), never by copying ``source``.

    Every backend points at its path on the fixture server; every token is a placeholder; history, memory, the
    documentation MCP, the Upgrade Advisor, email and Pushover are off (their defaults).
    """
    kept: dict[str, Any] = {name: getattr(source, name) for name in DEMO_KEPT_FIELDS if hasattr(source, name)}
    base = str(kept.get("demo_fixture_url", "")).rstrip("/")
    return Settings.model_construct(
        **kept,
        llm_provider="anthropic",
        anthropic_api_key=kept.get("demo_anthropic_api_key", ""),
        anthropic_model=kept.get("demo_model", ""),
        prometheus_url=f"{base}/prometheus",
        grafana_url=f"{base}/grafana",
        grafana_service_account_token="demo",
        loki_url=f"{base}/loki",
        proxmox_url=f"{base}/proxmox",
        proxmox_api_token="demo@pve!demo=demo",
        proxmox_node="pve",
        proxmox_verify_ssl=False,
        proxmox_ca_cert="",
        truenas_url=f"{base}/truenas",
        truenas_api_key="demo",
        truenas_username="demo",
        truenas_verify_ssl=False,
        truenas_ca_cert="",
        pbs_url=f"{base}/pbs",
        pbs_api_token="demo@pbs!demo=demo",
        pbs_node="localhost",
        pbs_default_datastore="backups",
        pbs_verify_ssl=False,
        pbs_ca_cert="",
        conversation_history_dir="",  # the one default that names a place; the rest default to empty (tested)
    )


@lru_cache(maxsize=1)
def _load_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue] — fields loaded from env


def get_settings() -> Settings:
    """Lazily load and cache settings (fails at first call, not at import time); the demo view in a demo request."""
    real = _load_settings()
    return demo_view(real) if demo_request.get() else real


get_settings.cache_clear = _load_settings.cache_clear  # type: ignore[attr-defined]
