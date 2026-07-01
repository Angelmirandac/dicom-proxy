"""DIMSE interception layer.

A Storage SCP that sits in front of the PACS. Modalities and other senders
associate with *this* server and send their studies here via C-STORE. Each
received instance is spooled to disk, keyed by Study/Series/SOP UID.

This is step 1 of the pipeline: receive and durably persist. A later step
picks instances up from the spool, transcodes them to HTJ2K, and forwards
them to the upstream PACS via C-STORE SCU.

Spool layout:
    <spool_dir>/incoming/<StudyInstanceUID>/<SeriesInstanceUID>/<SOPInstanceUID>.dcm
"""

from __future__ import annotations

import logging
from pathlib import Path

from pydicom.uid import generate_uid
from pynetdicom import AE, AllStoragePresentationContexts, evt
from pynetdicom.presentation import VerificationPresentationContexts

from .config import Settings, settings
from .fsutil import fs_path, move

logger = logging.getLogger("dimse-proxy")

# C-STORE status codes (DICOM PS3.4).
STORE_SUCCESS = 0x0000
STORE_OUT_OF_RESOURCES = 0xA700
STORE_PROCESSING_FAILURE = 0xC001


def _instance_path(cfg: Settings, ds) -> Path:
    """Build the spool path for an instance, falling back to generated UIDs
    when a sender omits the relevant identifiers."""
    study_uid = getattr(ds, "StudyInstanceUID", None) or "unknown-study"
    series_uid = getattr(ds, "SeriesInstanceUID", None) or "unknown-series"
    sop_uid = getattr(ds, "SOPInstanceUID", None) or generate_uid()

    directory = cfg.spool_dir / "incoming" / str(study_uid) / str(series_uid)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{sop_uid}.dcm"


def handle_store(event, cfg: Settings):
    """Handle a C-STORE request: persist the incoming dataset to the spool."""
    try:
        ds = event.dataset
        # Attach the File Meta Information so the dataset can be written as a
        # valid Part-10 file (preserving the original transfer syntax).
        ds.file_meta = event.file_meta

        path = _instance_path(cfg, ds)
        # Write to a temp sibling then atomically rename, so the spool worker
        # never observes a half-written file in incoming/.
        tmp = path.with_name(path.name + ".part")
        ds.save_as(fs_path(tmp), enforce_file_format=True)
        move(tmp, path)

        logger.info(
            "Stored instance sop=%s study=%s ts=%s -> %s",
            getattr(ds, "SOPInstanceUID", "?"),
            getattr(ds, "StudyInstanceUID", "?"),
            ds.file_meta.TransferSyntaxUID,
            path,
        )
        return STORE_SUCCESS
    except OSError:
        logger.exception("Failed to write instance to spool (I/O error)")
        return STORE_OUT_OF_RESOURCES
    except Exception:
        logger.exception("Failed to handle C-STORE")
        return STORE_PROCESSING_FAILURE


def handle_echo(event):
    """Handle a C-ECHO (verification) request."""
    logger.info("C-ECHO from %s", event.assoc.requestor.ae_title)
    return STORE_SUCCESS


def handle_open(event):
    req = event.assoc.requestor
    logger.info("Association opened from %s @ %s:%s", req.ae_title, req.address, req.port)


def handle_close(event):
    req = event.assoc.requestor
    logger.info("Association closed from %s", req.ae_title)


def build_ae(cfg: Settings) -> AE:
    ae = AE(ae_title=cfg.proxy_ae_title)
    if cfg.max_pdu_size:
        ae.maximum_pdu_size = cfg.max_pdu_size

    # Accept every storage SOP class plus verification (C-ECHO).
    ae.supported_contexts = AllStoragePresentationContexts + VerificationPresentationContexts
    return ae


def start_scp(cfg: Settings = settings):
    """Start the interceptor Storage SCP without blocking; returns the server.

    Call ``server.shutdown()`` to stop it.
    """
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)
    ae = build_ae(cfg)

    handlers = [
        (evt.EVT_C_STORE, handle_store, [cfg]),
        (evt.EVT_C_ECHO, handle_echo),
        (evt.EVT_ACCEPTED, handle_open),
        (evt.EVT_RELEASED, handle_close),
    ]

    logger.info(
        "Interceptor SCP: AE=%s listening on %s:%s, spool=%s",
        cfg.proxy_ae_title,
        cfg.proxy_bind_address,
        cfg.proxy_port,
        cfg.spool_dir,
    )
    return ae.start_server(
        (cfg.proxy_bind_address, cfg.proxy_port),
        block=False,
        evt_handlers=handlers,
    )


def run(cfg: Settings = settings) -> None:
    """Run the interceptor SCP only (blocking). See service.run_service for the
    full receive -> transcode -> forward pipeline."""
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    server = start_scp(cfg)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down interceptor SCP")
        server.shutdown()
