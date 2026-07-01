"""Spool worker: the glue that turns the spool into a running pipeline.

Continuously scans ``spool/incoming`` for instances written by the interceptor
SCP, and for each one runs: transcode to HTJ2K -> forward to the PACS ->
dispose. Files move through a small set of directories so the flow is
observable and crash-safe:

    incoming/    written (atomically) by the SCP
    processing/  claimed by a worker; being transcoded/forwarded
    sent/        successfully forwarded (kept unless DELETE_AFTER_SEND)
    failed/      gave up after retries (kept for inspection / manual retry)

Claiming is an atomic rename from incoming/ to processing/, so multiple worker
threads never process the same instance. On startup anything left in
processing/ (from a crash) is moved back to incoming/ to be retried.

Fallback: if HTJ2K can't be delivered (the PACS rejects the HTJ2K presentation
context) or an instance can't be transcoded (e.g. colour data), and
FALLBACK_UNCOMPRESSED is enabled, the original instance is forwarded as-is so
nothing gets stuck.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from itertools import islice
from pathlib import Path

from . import fsutil
from .config import Settings, settings
from .forwarder import forward_file
from .transcode import TranscodeError, transcode_to_htj2k

logger = logging.getLogger("dimse-proxy.worker")


class SpoolWorker:
    def __init__(self, cfg: Settings = settings, stop_event: threading.Event | None = None):
        self.cfg = cfg
        self.incoming = cfg.spool_dir / "incoming"
        self.processing = cfg.spool_dir / "processing"
        self.sent = cfg.spool_dir / "sent"
        self.failed = cfg.spool_dir / "failed"
        self._stop = stop_event or threading.Event()

    # --- lifecycle -----------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        for d in (self.incoming, self.processing, self.sent, self.failed):
            fsutil.makedirs(d)
        self._recover()

        logger.info(
            "Spool worker started: concurrency=%d poll=%.1fs fallback=%s delete_after_send=%s",
            self.cfg.worker_concurrency, self.cfg.worker_poll_interval,
            self.cfg.fallback_uncompressed, self.cfg.delete_after_send,
        )
        inflight: set[Future] = set()
        with ThreadPoolExecutor(max_workers=self.cfg.worker_concurrency) as pool:
            while not self._stop.is_set():
                inflight = {f for f in inflight if not f.done()}
                capacity = self.cfg.worker_concurrency - len(inflight)
                if capacity > 0:
                    for rel in islice(self._scan(), capacity):
                        if self._claim(rel):
                            inflight.add(pool.submit(self._process, rel))
                self._stop.wait(self.cfg.worker_poll_interval)
            logger.info("Spool worker stopping; waiting for %d in-flight", len(inflight))

    # --- discovery / claiming ------------------------------------------------

    def _scan(self):
        """Yield paths (relative to incoming/) of complete instances."""
        if not self.incoming.exists():
            return
        for path in self.incoming.rglob("*.dcm"):
            if path.is_file():
                yield path.relative_to(self.incoming)

    def _claim(self, rel: Path) -> bool:
        """Atomically move incoming/rel -> processing/rel. False if lost a race."""
        try:
            fsutil.move(self.incoming / rel, self.processing / rel)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            logger.warning("Could not claim %s: %s", rel, exc)
            return False

    def _recover(self) -> None:
        """Return anything stranded in processing/ (from a crash) to incoming/."""
        if not self.processing.exists():
            return
        recovered = 0
        for path in list(self.processing.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.processing)
            # Drop leftover transcode outputs; re-derive them from the original.
            if path.name.endswith(".htj2k.dcm"):
                fsutil.remove(path)
                continue
            try:
                fsutil.move(path, self.incoming / rel)
                recovered += 1
            except OSError as exc:
                logger.warning("Recovery of %s failed: %s", rel, exc)
        if recovered:
            logger.info("Recovered %d instance(s) from processing/ back to incoming/", recovered)

    # --- processing one instance ---------------------------------------------

    def _process(self, rel: Path) -> None:
        proc = self.processing / rel
        htj = proc.with_name(proc.stem + ".htj2k.dcm")
        try:
            # 1) transcode (with optional uncompressed fallback on failure)
            try:
                transcode_to_htj2k(proc, htj, self.cfg)
                to_send, label = htj, "htj2k"
            except TranscodeError as exc:
                if not self.cfg.fallback_uncompressed:
                    self._fail(rel, proc, htj, f"transcode failed: {exc}")
                    return
                logger.warning("Transcode failed for %s (%s); forwarding original", rel, exc)
                to_send, label = proc, "original(transcode-fallback)"

            # 2) forward
            result = forward_file(to_send, self.cfg)

            # 3) fallback to original if the PACS rejected the HTJ2K context
            if (not result.ok and label == "htj2k"
                    and self.cfg.fallback_uncompressed and result.context_rejected):
                logger.warning("PACS rejected HTJ2K for %s; forwarding original", rel)
                result = forward_file(proc, self.cfg)
                label = "original(context-fallback)"

            # 4) dispose
            if result.ok:
                self._succeed(rel, proc, htj, label, result)
            else:
                self._fail(rel, proc, htj, result.message)
        except Exception:
            logger.exception("Unexpected error processing %s", rel)
            self._fail(rel, proc, htj, "unexpected error (see logs)")

    def _succeed(self, rel: Path, proc: Path, htj: Path, label: str, result) -> None:
        logger.info(
            "Delivered %s as %s (status 0x%s)",
            rel.name, label, f"{result.status:04X}" if result.status is not None else "----",
        )
        if self.cfg.delete_after_send:
            fsutil.remove(proc)
            fsutil.remove(htj)
        else:
            # Keep the original in sent/ (re-transcodable); drop the temp HTJ2K.
            fsutil.move(proc, self.sent / rel)
            fsutil.remove(htj)

    def _fail(self, rel: Path, proc: Path, htj: Path, message: str) -> None:
        logger.error("Giving up on %s: %s", rel.name, message)
        dst = self.failed / rel
        fsutil.move(proc, dst)
        fsutil.remove(htj)
        # Sidecar with the reason, to aid inspection / manual retry.
        try:
            with open(fsutil.fs_path(dst.with_name(dst.name + ".error.txt")), "w") as fh:
                fh.write(message + "\n")
        except OSError:
            pass
