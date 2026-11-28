"""Unit tests for the image digest push text."""

from src.digests import message
from src.digests.images import FiringImages, parse_firing
from src.provenance import sent_by
from tests.digests_helpers import nanoclaw, rules_payload, stale, update


def _firing(**kwargs: object) -> FiringImages:
    return parse_firing(rules_payload(**kwargs), advised=frozenset())  # type: ignore[arg-type]


def test_title_counts_each_rule_and_names_the_nanoclaw_release() -> None:
    firing = _firing(
        stale_alerts=[stale(f"app{n}", 31 + n) for n in range(9)],
        update_alerts=[update("jellyfin")],
        nanoclaw_alerts=[nanoclaw()],
    )
    push = message.compose(firing)
    assert push.title == "Images: 9 behind, 1 update, NanoClaw 2026.11.0"


def test_title_leaves_out_rules_with_nothing_firing() -> None:
    push = message.compose(_firing(update_alerts=[update("jellyfin"), update("immich_server")]))
    assert push.title == "Images: 2 updates"


def test_body_groups_by_rule_with_stale_oldest_first() -> None:
    firing = _firing(
        stale_alerts=[stale("iperf3", 31), stale("fitness-mail-proxy", 197), stale("portainer", 63)],
        update_alerts=[update("jellyfin")],
        nanoclaw_alerts=[nanoclaw()],
    )
    lines = message.compose(firing).message.splitlines()
    stale_lines = [line for line in lines if line.endswith(" days")]
    assert [line.split()[1] for line in stale_lines] == ["fitness-mail-proxy", "portainer", "iperf3"]
    assert "197 days" in stale_lines[0]
    text = "\n".join(lines)
    assert text.index("fitness-mail-proxy") < text.index("jellyfin") < text.index("2026.11.0")


def test_push_links_the_image_freshness_dashboard() -> None:
    push = message.compose(
        _firing(stale_alerts=[stale("iperf3", 31)]), dashboard_url="https://grafana.example.com/d/image-freshness"
    )
    assert push.url == "https://grafana.example.com/d/image-freshness"
    assert push.url_title == "Image Freshness"


def test_no_dashboard_url_means_no_link() -> None:
    push = message.compose(_firing(stale_alerts=[stale("iperf3", 31)]))
    assert push.url is None
    assert push.url_title is None


def test_source_line_ends_every_push() -> None:
    push = message.compose(_firing(stale_alerts=[stale("iperf3", 31)]))
    assert push.message.endswith(message.SOURCE_LINE)
    assert (
        sent_by("image digest", "Mondays and Thursdays at 10:00; Grafana does not push these alerts itself.")
        == message.SOURCE_LINE
    )


def test_left_out_containers_are_named() -> None:
    payload = rules_payload(update_alerts=[update("open-webui"), update("jellyfin")])
    push = message.compose(parse_firing(payload, advised=frozenset({"open-webui"})))
    assert "open-webui" in push.message
    assert "Upgrade Advisor" in push.message
    assert push.title == "Images: 1 update"


def test_thirty_items_fit_pushovers_limit_and_keep_the_source_line() -> None:
    firing = _firing(
        stale_alerts=[stale(f"a-rather-long-container-name-{n:02d}", 31 + n, host="media vm") for n in range(25)],
        update_alerts=[update(f"some-app-with-a-long-name-{n}") for n in range(4)],
        nanoclaw_alerts=[nanoclaw()],
    )
    push = message.compose(firing)
    assert len(push.message) <= message.MAX_MESSAGE_CHARS
    assert len(push.title) <= message.MAX_TITLE_CHARS
    assert push.message.endswith(message.SOURCE_LINE)
    assert "more" in push.message  # items were dropped and said so
    assert "2026.11.0" in push.message  # NanoClaw is kept ahead of the long stale tail
    assert "a-rather-long-container-name-24" in push.message  # oldest stale item kept


def test_huge_labels_are_clipped() -> None:
    push = message.compose(_firing(stale_alerts=[stale("x" * 3000, 40)]))
    assert len(push.message) <= message.MAX_MESSAGE_CHARS
    assert push.message.endswith(message.SOURCE_LINE)


def test_a_custom_schedule_is_named_instead_of_the_default_days() -> None:
    push = message.compose(_firing(stale_alerts=[stale("iperf3", 31)]), cron="0 9 * * 3")
    assert push.message.endswith(message.source_line("0 9 * * 3"))
    assert "Mondays and Thursdays" not in push.message
    assert "0 9 * * 3" in push.message


def test_the_default_schedule_reads_as_days() -> None:
    assert message.source_line(message.DEFAULT_CRON) == message.SOURCE_LINE
    assert "Mondays and Thursdays at 10:00" in message.SOURCE_LINE
