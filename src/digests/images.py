"""Read what Grafana's three image rules have firing, leaving out the containers the Upgrade Advisor reviews.

The source is the Prometheus-compatible rules API (``/api/prometheus/grafana/api/v1/rules``), read through the same
client as the ``grafana_alerts`` tools. It is used instead of the Alertmanager alerts API because it reports each
rule's evaluation state whatever happens to its notifications: the rules are muted in Grafana so that this digest is
their only push, and a muted alert can show up as suppressed in Alertmanager. The rules API also carries the rule
uid, so the three rules are matched on uid, with the rule name as the fallback for a response without uids.

The days behind of a stale image exist only in the rendered ``summary`` annotation (the instance ``value`` is the
condition result, ``1``), so they are read from there.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Literal

from src.agent.tools import grafana_alerts
from src.config import get_settings

logger = logging.getLogger(__name__)

ItemKind = Literal["stale", "update", "nanoclaw"]

STALE_RULE_UID = "ffrx10nu94ao0b"
APP_RULE_UID = "dfryl87q8k0lcd"
NANOCLAW_RULE_UID = "bg3lt076p2mm8e"


@dataclass(frozen=True)
class RuleSpec:
    uid: str
    name: str
    kind: ItemKind


RULES: tuple[RuleSpec, ...] = (
    RuleSpec(STALE_RULE_UID, "Container image stale", "stale"),
    RuleSpec(APP_RULE_UID, "App update available", "update"),
    RuleSpec(NANOCLAW_RULE_UID, "NanoClaw update available", "nanoclaw"),
)

# Labels that do not identify an item: Grafana's internals (``__grafana_route_settings_hash__`` changes whenever a
# rule's notification settings do) and the folder, which can move without anything changing for John.
_IGNORED_LABELS = frozenset({"grafana_folder"})
_DAYS_BEHIND = re.compile(r"\bis (\d+) days? behind\b")


class GrafanaShapeError(ValueError):
    """The rules API answered with something other than ``data.groups``."""


@dataclass(frozen=True)
class ImageItem:
    """One firing alert instance of one of the three rules. ``labels`` are its identifying labels, sorted."""

    kind: ItemKind
    labels: tuple[tuple[str, str], ...]
    days_behind: int | None = None

    def _label(self, name: str) -> str | None:
        return dict(self.labels).get(name)

    @property
    def container(self) -> str | None:
        return self._label("container_name")

    @property
    def host(self) -> str | None:
        return self._label("exported_hostname")

    @property
    def image(self) -> str | None:
        return self._label("image")

    @property
    def installed(self) -> str | None:
        return self._label("installed")

    @property
    def latest(self) -> str | None:
        return self._label("latest")


@dataclass(frozen=True)
class FiringImages:
    """What the three rules have firing. ``left_out``: advised containers dropped, sorted. ``missing_rules``: rule
    names Grafana did not return at all."""

    items: list[ImageItem] = field(default_factory=lambda: [])
    left_out: list[str] = field(default_factory=lambda: [])
    missing_rules: list[str] = field(default_factory=lambda: [])


def _as_dict(value: object) -> dict[str, object]:
    return {str(k): v for k, v in value.items()} if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _as_list(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []  # pyright: ignore[reportUnknownArgumentType]


def _spec_for(rule: dict[str, object]) -> RuleSpec | None:
    uid = rule.get("uid")
    if isinstance(uid, str) and uid:
        return next((s for s in RULES if s.uid == uid), None)
    name = rule.get("name")
    return next((s for s in RULES if s.name == name), None)


def _is_firing(instance: dict[str, object]) -> bool:
    """Grafana reports ``Alerting``, sometimes with a reason such as ``Alerting (NoData)``."""
    return str(instance.get("state", "")).strip().lower().startswith("alerting")


def _item(spec: RuleSpec, instance: dict[str, object]) -> ImageItem:
    labels = {
        k: str(v)
        for k, v in _as_dict(instance.get("labels")).items()
        if not k.startswith("__") and k not in _IGNORED_LABELS
    }
    days: int | None = None
    if spec.kind == "stale":
        summary = str(_as_dict(instance.get("annotations")).get("summary", ""))
        match = _DAYS_BEHIND.search(summary)
        days = int(match.group(1)) if match else None
    return ImageItem(kind=spec.kind, labels=tuple(sorted(labels.items())), days_behind=days)


def parse_firing(payload: object, *, advised: frozenset[str]) -> FiringImages:
    """The firing instances of the three rules in a rules API response, in rule order, without advised containers.

    Raises ``GrafanaShapeError`` for a response without ``data.groups``.
    """
    groups = _as_dict(_as_dict(payload).get("data")).get("groups")
    if not isinstance(groups, list):
        msg = f"Unexpected response from Grafana rules API: expected data.groups, got {type(payload).__name__}"
        raise GrafanaShapeError(msg)

    found: dict[ItemKind, list[ImageItem]] = {spec.kind: [] for spec in RULES}
    seen: set[ItemKind] = set()
    left_out: set[str] = set()
    for group in map(_as_dict, _as_list(groups)):  # pyright: ignore[reportUnknownArgumentType]
        for rule in map(_as_dict, _as_list(group.get("rules"))):
            spec = _spec_for(rule)
            if spec is None:
                continue
            seen.add(spec.kind)
            for instance in map(_as_dict, _as_list(rule.get("alerts"))):
                if not _is_firing(instance):
                    continue
                item = _item(spec, instance)
                if item.container is not None and item.container in advised:
                    left_out.add(item.container)
                    continue
                found[spec.kind].append(item)
    return FiringImages(
        items=[item for spec in RULES for item in found[spec.kind]],
        left_out=sorted(left_out),
        missing_rules=[spec.name for spec in RULES if spec.kind not in seen],
    )


def advised_containers() -> frozenset[str]:
    """Container names on the Upgrade Advisor allowlist. When the allowlist is not set or cannot be read, nothing is
    left out and a warning says why: a digest with too much in it beats one that hides an image."""
    from src.upgrades.config import load_allowlist  # lazy: only the digest needs the advisor's config module

    path = get_settings().upgrade_advisor_config_path
    if not path:
        logger.warning("Image digest: UPGRADE_ADVISOR_CONFIG_PATH is not set; advised containers are not left out")
        return frozenset()
    try:
        return frozenset(c.name for c in load_allowlist(path))
    except Exception as exc:
        logger.warning(
            "Image digest: could not read the advisor allowlist %s (%s); advised containers are not left out",
            path,
            type(exc).__name__,
        )
        return frozenset()


async def collect() -> FiringImages:
    """Fetch the rules from Grafana and return what the three image rules have firing.

    Raises ``ToolException`` (from the Grafana client) when Grafana cannot be read, and ``GrafanaShapeError`` for an
    unexpected response.
    """
    payload = await grafana_alerts._grafana_get(grafana_alerts.RULES_PATH)  # pyright: ignore[reportPrivateUsage]
    firing = parse_firing(payload, advised=advised_containers())
    if firing.missing_rules and len(firing.missing_rules) < len(RULES):
        logger.warning("Image digest: Grafana did not return these rules: %s", ", ".join(firing.missing_rules))
    return firing


__all__ = [
    "APP_RULE_UID",
    "NANOCLAW_RULE_UID",
    "RULES",
    "STALE_RULE_UID",
    "FiringImages",
    "GrafanaShapeError",
    "ImageItem",
    "advised_containers",
    "collect",
    "parse_firing",
]
