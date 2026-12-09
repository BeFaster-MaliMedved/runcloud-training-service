"""Basic process-wide logging setup (structured JSON logging arrives in Milestone 9)."""

from __future__ import annotations

import logging


def configure_logging(level: str) -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    logging.getLogger().setLevel(level)
