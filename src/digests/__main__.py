"""CLI: ``python -m src.digests --dry-run`` (``make image-digest``) reads Grafana, decides and prints the image digest.

Nothing is sent and nothing is recorded. The decision uses the stored last digest when ``INCIDENT_DB_PATH`` points
at a readable database, so on the infra VM it says what the next scheduled run would do.
"""

import argparse
import asyncio
import logging
import sys

from src.digests.job import run_image_digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.digests", description="Print the image digest; send nothing.")
    parser.add_argument("--dry-run", action="store_true", required=True, help="decide and print; send nothing")
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    run = asyncio.run(run_image_digest(dry_run=True))
    if run.status == "error":
        print(f"Image digest could not run: {run.reason}", file=sys.stderr)  # noqa: T201
        return 1
    print(f"{'Would send' if run.would_send else 'Would not send'}: {run.reason}")  # noqa: T201
    if run.push is not None:
        print("\n== Push (not sent)")  # noqa: T201
        print(f"Title: {run.push.title}")  # noqa: T201
        if run.push.url:
            print(f"URL: {run.push.url} ({run.push.url_title})")  # noqa: T201
        print()  # noqa: T201
        print(run.push.message)  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
