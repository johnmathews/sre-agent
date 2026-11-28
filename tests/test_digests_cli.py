"""The ``python -m src.digests --dry-run`` CLI behind ``make image-digest``."""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from src.digests import __main__ as cli
from src.digests.job import DigestRun
from src.digests.message import Push

PUSH = Push(
    title="Images: 2 behind",
    message="• portainer (infra vm) 63 days\nSent by the SRE agent's image digest.",
    url="https://grafana.example.com/d/image-freshness",
    url_title="Image Freshness",
)


def test_requires_dry_run() -> None:
    with pytest.raises(SystemExit):
        cli.main([])


def test_prints_the_decision_and_the_push(mock_settings: Any, capsys: pytest.CaptureFixture[str]) -> None:
    run = DigestRun(status="dry_run", reason="the set changed", push=PUSH, would_send=True)
    with patch("src.digests.__main__.run_image_digest", new=AsyncMock(return_value=run)) as fake:
        assert cli.main(["--dry-run"]) == 0
    fake.assert_awaited_once_with(dry_run=True)
    out = capsys.readouterr().out
    assert "Would send: the set changed" in out
    assert "Title: Images: 2 behind" in out
    assert "portainer (infra vm) 63 days" in out
    assert "Image Freshness" in out


def test_prints_why_it_would_not_send(mock_settings: Any, capsys: pytest.CaptureFixture[str]) -> None:
    run = DigestRun(status="dry_run", reason="nothing firing", push=None, would_send=False)
    with patch("src.digests.__main__.run_image_digest", new=AsyncMock(return_value=run)):
        assert cli.main(["--dry-run"]) == 0
    assert "Would not send: nothing firing" in capsys.readouterr().out


def test_error_exits_non_zero(mock_settings: Any, capsys: pytest.CaptureFixture[str]) -> None:
    run = DigestRun(status="error", reason="Grafana API error: HTTP 502", push=None, would_send=False)
    with patch("src.digests.__main__.run_image_digest", new=AsyncMock(return_value=run)):
        assert cli.main(["--dry-run"]) == 1
    assert "HTTP 502" in capsys.readouterr().err
