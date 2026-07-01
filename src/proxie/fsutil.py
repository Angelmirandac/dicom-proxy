"""Filesystem helpers that are safe for deep DICOM spool paths.

Nesting Study/Series/SOP UIDs (up to 64 chars each) easily pushes paths past
Windows' default MAX_PATH (260). The `\\?\` extended-length prefix lifts that
limit but must be an absolute path with backslashes. These helpers apply it on
Windows and are no-ops elsewhere, so the rest of the code can use plain
``pathlib.Path`` objects and convert only at the syscall boundary.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def fs_path(path: os.PathLike | str) -> str:
    """Return a string path safe to pass to open()/os.* on any platform."""
    p = os.path.abspath(str(path))
    if sys.platform == "win32" and not p.startswith("\\\\?\\"):
        p = "\\\\?\\" + p
    return p


def makedirs(path: os.PathLike | str) -> None:
    os.makedirs(fs_path(path), exist_ok=True)


def move(src: os.PathLike | str, dst: os.PathLike | str) -> None:
    """Atomically move src -> dst, creating parent directories as needed."""
    makedirs(Path(dst).parent)
    os.replace(fs_path(src), fs_path(dst))


def remove(path: os.PathLike | str) -> None:
    """Delete a file if it exists (long-path safe)."""
    try:
        os.remove(fs_path(path))
    except FileNotFoundError:
        pass
