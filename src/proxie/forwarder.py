"""Forwarding layer: C-STORE SCU that sends instances to the upstream PACS.

After an instance has been transcoded to HTJ2K, we associate with the
DCM4CHEE archive and C-STORE it, negotiating a presentation context that
offers the instance's own transfer syntax (so pynetdicom sends the encoded
bytes as-is, without attempting any re-encoding it cannot do).

Failures are retried with a delay. The caller decides what to do with the
file afterwards (move to sent/ or failed/) based on the returned result.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from pydicom import dcmread
from pynetdicom import AE
from pynetdicom.status import code_to_category

from .config import Settings
from .fsutil import fs_path

logger = logging.getLogger("dimse-proxy.forward")

# C-STORE success is 0x0000; the 0xB0xx range are warnings (e.g. coercion of
# data elements) where the instance was still stored. Treat both as accepted.
_ACCEPTED_CATEGORIES = {"Success", "Warning"}


@dataclass
class ForwardResult:
    ok: bool
    attempts: int
    status: int | None = None       # DIMSE status code, if we got a response
    message: str = ""
    # True when the PACS accepted the association but not a presentation context
    # for this instance's transfer syntax (e.g. HTJ2K unsupported). Signals the
    # caller that retrying is pointless but an uncompressed fallback may work.
    context_rejected: bool = False

    def __bool__(self) -> bool:
        return self.ok


def _build_ae(cfg: Settings) -> AE:
    ae = AE(ae_title=cfg.proxy_ae_title)
    ae.acse_timeout = cfg.network_timeout
    ae.dimse_timeout = cfg.network_timeout
    ae.network_timeout = cfg.network_timeout
    if cfg.max_pdu_size:
        ae.maximum_pdu_size = cfg.max_pdu_size
    return ae


def _attempt(cfg: Settings, ds, sop_class, transfer_syntax) -> ForwardResult:
    """One association + C-STORE attempt. Returns a ForwardResult."""
    ae = _build_ae(cfg)
    ae.add_requested_context(sop_class, transfer_syntax)

    assoc = ae.associate(cfg.pacs_host, cfg.pacs_port, ae_title=cfg.pacs_ae_title)
    if not assoc.is_established:
        return ForwardResult(
            ok=False, attempts=1,
            message=(
                f"Association rejected/aborted by {cfg.pacs_ae_title} "
                f"@ {cfg.pacs_host}:{cfg.pacs_port} "
                f"(is the {transfer_syntax.name} context accepted?)"
            ),
        )
    try:
        # If the association is up but our SOP class + transfer syntax context
        # was not accepted, pynetdicom raises ValueError before sending.
        rsp = assoc.send_c_store(ds)
    except ValueError as exc:
        return ForwardResult(
            ok=False, attempts=1, context_rejected=True,
            message=f"{transfer_syntax.name} context not accepted by PACS: {exc}",
        )
    finally:
        assoc.release()

    if not rsp or "Status" not in rsp:
        return ForwardResult(ok=False, attempts=1, message="No C-STORE response from PACS")

    status = int(rsp.Status)
    category = code_to_category(status)
    ok = category in _ACCEPTED_CATEGORIES
    return ForwardResult(
        ok=ok, attempts=1, status=status,
        message=f"C-STORE status 0x{status:04X} ({category})",
    )


def forward_file(path: Path, cfg: Settings) -> ForwardResult:
    """Send a single DICOM file to the PACS, retrying on failure.

    Retries up to `cfg.forward_retries` times after the first failure, pausing
    `cfg.forward_retry_delay` seconds between attempts.
    """
    ds = dcmread(fs_path(path))
    sop_class = ds.file_meta.MediaStorageSOPClassUID
    transfer_syntax = ds.file_meta.TransferSyntaxUID

    last: ForwardResult | None = None
    total_attempts = cfg.forward_retries + 1
    for attempt in range(1, total_attempts + 1):
        try:
            result = _attempt(cfg, ds, sop_class, transfer_syntax)
        except Exception as exc:  # network errors, aborts, etc.
            logger.warning("Forward attempt %d/%d errored: %s", attempt, total_attempts, exc)
            result = ForwardResult(ok=False, attempts=1, message=str(exc))

        result.attempts = attempt
        if result.ok:
            logger.info(
                "Forwarded %s to %s (attempt %d): %s",
                path.name, cfg.pacs_ae_title, attempt, result.message,
            )
            return result

        last = result
        logger.warning(
            "Forward of %s failed (attempt %d/%d): %s",
            path.name, attempt, total_attempts, result.message,
        )
        # A rejected presentation context will be rejected every time — don't
        # waste retries; let the caller decide on an uncompressed fallback.
        if result.context_rejected:
            break
        if attempt < total_attempts:
            time.sleep(cfg.forward_retry_delay)

    # Note: a failed ForwardResult is falsy (see __bool__), so check identity,
    # not truthiness, to preserve the real diagnostic message.
    return last if last is not None else ForwardResult(
        ok=False, attempts=total_attempts, message="unknown failure"
    )


def verify_pacs(cfg: Settings) -> bool:
    """C-ECHO the upstream PACS to check connectivity/AE configuration."""
    from pynetdicom.sop_class import Verification

    ae = _build_ae(cfg)
    ae.add_requested_context(Verification)
    assoc = ae.associate(cfg.pacs_host, cfg.pacs_port, ae_title=cfg.pacs_ae_title)
    if not assoc.is_established:
        logger.error("C-ECHO association to %s failed", cfg.pacs_ae_title)
        return False
    try:
        rsp = assoc.send_c_echo()
        ok = bool(rsp) and int(rsp.Status) == 0x0000
    finally:
        assoc.release()
    logger.info("C-ECHO to %s: %s", cfg.pacs_ae_title, "OK" if ok else "FAILED")
    return ok
