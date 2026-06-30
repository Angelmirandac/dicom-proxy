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


def _get(name: str, default: str) -> str:
    return os.getenv(name, default)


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
            max_pdu_size=int(_get("MAX_PDU_SIZE", "0")),  # 0 = unlimited
            log_level=_get("LOG_LEVEL", "INFO").upper(),
        )


settings = Settings.from_env()
