"""Tests for the advisor's dry-run CLI (``make advisor``)."""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from src.upgrades import __main__ as cli
from src.upgrades.job import ItemResult, RunSummary


@pytest.mark.parametrize(
    ("kind", "line"),
    [
        ("digest", "Would send: the weekly digest"),
        ("urgent", "Would send: an urgent email (a new security fix)"),
        ("none", "Would send: no email today"),
    ],
)
def test_the_dry_run_prints_the_email_it_would_send(
    kind: str, line: str, capsys: pytest.CaptureFixture[str], mock_settings: Any
) -> None:
    summary = RunSummary(email_kind=kind, items=[ItemResult(container="alpha", verdict="hold", hold_reason="r")])  # type: ignore[arg-type]
    with patch.object(cli, "run_advisor", AsyncMock(return_value=summary)) as run:
        assert cli.main(["--dry-run"]) == 0
    run.assert_awaited_once_with(send_email=False)
    out = capsys.readouterr().out
    assert out.splitlines()[0] == line
    assert "alpha" in out  # then the email's content


def test_the_dry_run_reports_an_aborted_run(capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(cli, "run_advisor", AsyncMock(return_value=RunSummary(aborted="IsADirectoryError"))):
        assert cli.main(["--dry-run"]) == 1
    assert "could not run: IsADirectoryError" in capsys.readouterr().out
