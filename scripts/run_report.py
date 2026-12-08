"""Generate the weekly reliability report: print its text, or write an HTML and text preview. Never sends email.

Usage:
    uv run python -m scripts.run_report                 # plain text to stdout (make report)
    uv run python -m scripts.run_report --preview DIR   # DIR/report-preview.html and .txt (make report-preview)
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from src.report.generator import generate_report

logging.basicConfig(
    level=logging.WARNING,
    format="%(levelname)s: %(message)s",
)


async def main(argv: list[str] | None = None) -> int:
    """Generate the report from live data; print it, or write the preview files. Returns the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--preview",
        metavar="DIR",
        type=Path,
        help="write report-preview.html and report-preview.txt into DIR instead of printing",
    )
    args = parser.parse_args(argv)
    try:
        result = await generate_report()
    except Exception as e:
        print(f"Failed to generate report: {e}", file=sys.stderr)
        return 1

    if args.preview is None:
        print(result.markdown)
        return 0

    directory: Path = args.preview
    directory.mkdir(parents=True, exist_ok=True)
    html_path = directory / "report-preview.html"
    text_path = directory / "report-preview.txt"
    html_path.write_text(result.html, encoding="utf-8")
    text_path.write_text(result.markdown, encoding="utf-8")
    print(f"Subject: [SRE] {result.subject}")
    print(f"Wrote {html_path} and {text_path}; no email sent.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
