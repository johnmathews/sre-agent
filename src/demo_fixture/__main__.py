"""Run the fixture server: ``python -m src.demo_fixture``.

Environment:
- ``DEMO_FIXTURE_PORT`` (default 8090): the app the demo agent calls (``create_app``);
- ``DEMO_FIXTURE_SCRAPE_PORT`` (default 8091): what the demo Prometheus scrapes (``create_scrape_app``);
- ``DEMO_PROMETHEUS_UPSTREAM`` and ``DEMO_LOKI_UPSTREAM``: the demo Prometheus and Loki, e.g.
  ``http://demo-prometheus:9090``;
- ``DEMO_PUSH_LOGS`` (default ``true``): push the made-up logs to the demo Loki.
"""

from __future__ import annotations

import asyncio
import logging
import os

import uvicorn

from src.demo_fixture.server import create_app, create_scrape_app


async def serve() -> None:
    app = create_app(
        prometheus_upstream=os.environ.get("DEMO_PROMETHEUS_UPSTREAM", "").rstrip("/"),
        loki_upstream=os.environ.get("DEMO_LOKI_UPSTREAM", "").rstrip("/"),
        push_logs=os.environ.get("DEMO_PUSH_LOGS", "true").lower() == "true",
    )
    servers = [
        uvicorn.Server(
            uvicorn.Config(
                app,
                host="0.0.0.0",
                port=int(os.environ.get("DEMO_FIXTURE_PORT", "8090")),  # noqa: S104
                access_log=False,
            )
        ),
        uvicorn.Server(
            uvicorn.Config(
                create_scrape_app(),
                host="0.0.0.0",  # noqa: S104
                port=int(os.environ.get("DEMO_FIXTURE_SCRAPE_PORT", "8091")),
                access_log=False,
            )
        ),
    ]
    await asyncio.gather(*(server.serve() for server in servers))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(serve())


if __name__ == "__main__":
    main()
