"""Configuration for the DICOM proxy, loaded from environment / .env file.

All settings have sensible defaults so the proxy can start for local testing
without any configuration. For real deployments, override via environment
variables or a `.env` file in the project root (see `.env.example`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Load a .env file from the current working directory / project root if present.
# Real environment variables always take precedence over .env values.
load_dotenv()


_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_VENDOR_WIN = _PROJECT_ROOT / "vendor" / "openjph" / "win-64"


def _get(name: str, default: str) -> str:
    return os.getenv(name, default)


def _get_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _default_ojph(tool: str) -> str:
    """Vendored Windows binary if present, else the bare name (found on PATH)."""
    exe = _VENDOR_WIN / f"{tool}.exe"
    if exe.exists():
        return str(exe)
    return tool


@dataclass(frozen=True)
class Settings:
    # --- Proxy: the SCP side that modalities/senders connect to -------------
    proxy_ae_title: str
    proxy_bind_address: str
    proxy_port: int

    # --- Upstream PACS: the SCU side we forward to (DCM4CHEE) ----------------
    # Not used yet in the interception step, but configured now so the
    # forwarding step can pick it up unchanged.
    pacs_ae_title: str
    pacs_host: str
    pacs_port: int

    # --- Storage --------------------------------------------------------------
    spool_dir: Path

    # --- HTJ2K transcoding ----------------------------------------------------
    # Path to the OpenJPH `ojph_compress` executable. Defaults to the vendored
    # Windows bundle when present, otherwise `ojph_compress` on PATH (Linux/cloud).
    ojph_compress: str
    ojph_expand: str

    # --- Forwarding (SCU) -----------------------------------------------------
    forward_retries: int          # attempts after the first failure
    forward_retry_delay: float    # seconds between attempts
    network_timeout: int          # DIMSE/ACSE/network timeout (seconds)
    # If the PACS rejects the HTJ2K presentation context (or transcoding is not
    # supported for an instance), fall back to forwarding the original instance.
    fallback_uncompressed: bool

    # --- Spool worker ---------------------------------------------------------
    worker_concurrency: int       # instances processed in parallel
    worker_poll_interval: float   # seconds between incoming/ scans
    delete_after_send: bool       # True: delete on success; False: keep in sent/

    # --- Misc -----------------------------------------------------------------
    max_pdu_size: int
    log_level: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            proxy_ae_title=_get("PROXY_AE_TITLE", "DICOMPROXY"),
            proxy_bind_address=_get("PROXY_BIND_ADDRESS", "0.0.0.0"),
            proxy_port=int(_get("PROXY_PORT", "11112")),
            pacs_ae_title=_get("PACS_AE_TITLE", "DCM4CHEE"),
            pacs_host=_get("PACS_HOST", "127.0.0.1"),
            pacs_port=int(_get("PACS_PORT", "11113")),
            spool_dir=Path(_get("SPOOL_DIR", "./spool")).resolve(),
            ojph_compress=_get("OJPH_COMPRESS", _default_ojph("ojph_compress")),
            ojph_expand=_get("OJPH_EXPAND", _default_ojph("ojph_expand")),
            forward_retries=int(_get("FORWARD_RETRIES", "3")),
            forward_retry_delay=float(_get("FORWARD_RETRY_DELAY", "5")),
            network_timeout=int(_get("NETWORK_TIMEOUT", "30")),
            fallback_uncompressed=_get_bool("FALLBACK_UNCOMPRESSED", True),
            worker_concurrency=int(_get("WORKER_CONCURRENCY", "2")),
            worker_poll_interval=float(_get("WORKER_POLL_INTERVAL", "2")),
            delete_after_send=_get_bool("DELETE_AFTER_SEND", False),
            max_pdu_size=int(_get("MAX_PDU_SIZE", "0")),  # 0 = unlimited
            log_level=_get("LOG_LEVEL", "INFO").upper(),
        )


settings = Settings.from_env()
