"""The line every SRE agent email and push ends with, so the reader knows what sent it.

One wording for every sender: the Upgrade Advisor's emails, deploy-failure emails, the weekly reliability report, the
incident explainer's pushes and the image digest. ``SRE_AGENT`` is also the display name on outgoing email.
"""

SRE_AGENT = "SRE agent"
# Starts the subject of every SRE agent email (added in src/report/email.py, the one place email is sent).
SUBJECT_PREFIX = "[SRE]"


def sent_by(component: str, schedule: str | None = None) -> str:
    """``Sent by the SRE agent's <component> (sre-agent on the infra VM).`` plus an optional sentence on when it
    sends, for example ``"Weekly digest on Mondays."``."""
    line = f"Sent by the {SRE_AGENT}'s {component} (sre-agent on the infra VM)."
    return f"{line} {schedule}" if schedule else line
