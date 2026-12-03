"""Run the fixture server: ``python -m src.demo_fixture``.

Environment: ``DEMO_FIXTURE_PORT`` (default 8090), ``DEMO_PROMETHEUS_UPSTREAM`` and ``DEMO_LOKI_UPSTREAM`` (the
demo Prometheus and Loki, e.g. ``http://demo-prometheus:9090``), ``DEMO_PUSH_LOGS`` (default ``true``).
"""

from __future__ import annotations

import logging
import os

import uvicorn

from src.demo_fixture.server import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = create_app(
        prometheus_upstream=os.environ.get("DEMO_PROMETHEUS_UPSTREAM", "").rstrip("/"),
        loki_upstream=os.environ.get("DEMO_LOKI_UPSTREAM", "").rstrip("/"),
        push_logs=os.environ.get("DEMO_PUSH_LOGS", "true").lower() == "true",
    )
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("DEMO_FIXTURE_PORT", "8090")), access_log=False)  # noqa: S104


if __name__ == "__main__":
    main()
