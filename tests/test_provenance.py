"""Every SRE agent email and push names what sent it (src/provenance.py)."""

from src.provenance import SRE_AGENT, sent_by


def test_sent_by_names_the_agent_and_component() -> None:
    assert sent_by("Upgrade Advisor") == "Sent by the SRE agent's Upgrade Advisor (sre-agent on the infra VM)."


def test_sent_by_adds_the_schedule_as_a_second_sentence() -> None:
    line = sent_by("image digest", "Mondays and Thursdays at 10:00.")
    assert line == "Sent by the SRE agent's image digest (sre-agent on the infra VM). Mondays and Thursdays at 10:00."


def test_sender_display_name() -> None:
    assert SRE_AGENT == "SRE agent"
