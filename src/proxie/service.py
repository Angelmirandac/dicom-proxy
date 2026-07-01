"""Full proxy service: interceptor SCP + spool worker in one process.

    Senders ──C-STORE──▶ SCP ──▶ spool/incoming ──▶ worker ──▶ transcode ──▶ PACS

Run with `python src/main.py` (or `uv run python src/main.py`).
"""

from __future__ import annotations

import logging
import signal
import threading

from .config import Settings, settings
from .dimse_proxy import start_scp
from .worker import SpoolWorker

logger = logging.getLogger("dimse-proxy")


def run_service(cfg: Settings = settings) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    stop = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; shutting down", signum)
        stop.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    server = start_scp(cfg)
    worker = SpoolWorker(cfg, stop_event=stop)

    logger.info("DICOM HTJ2K proxy running -> forwarding to %s @ %s:%s",
                cfg.pacs_ae_title, cfg.pacs_host, cfg.pacs_port)
    try:
        worker.run()  # blocks until `stop` is set
    finally:
        server.shutdown()
        logger.info("Interceptor SCP stopped; proxy shut down")


if __name__ == "__main__":
    run_service()
