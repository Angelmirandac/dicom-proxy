"""HTJ2K (lossless) transcoding via the OpenJPH `ojph_compress` executable.

Given a DICOM instance (any transfer syntax), produce an equivalent instance
whose *Pixel Data* is encoded as High-Throughput JPEG 2000, Lossless Only
(transfer syntax 1.2.840.10008.1.2.4.201). Pixels are byte-for-byte preserved.

We shell out to OpenJPH because no maintained pure-Python package can *encode*
HTJ2K today (OpenJPEG/GDCM only decode it). Each frame is fed to
`ojph_compress` as raw planar data and the resulting J2K codestream is
encapsulated back into the dataset.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path

import numpy as np
from pydicom import dcmread
from pydicom.dataset import Dataset
from pydicom.encaps import encapsulate
from pydicom.uid import HTJ2KLossless

from .config import Settings
from .fsutil import fs_path

logger = logging.getLogger("dimse-proxy.transcode")


class TranscodeError(RuntimeError):
    """Raised when an instance cannot be transcoded to HTJ2K."""


def _frames(ds: Dataset) -> np.ndarray:
    """Return decoded pixel data shaped (frames, rows, cols) for grayscale.

    `pixel_array` decodes whatever the source transfer syntax is, giving the
    raw stored sample values (no modality/VOI LUT applied) in a dtype matching
    BitsAllocated + PixelRepresentation.
    """
    arr = ds.pixel_array
    nframes = int(getattr(ds, "NumberOfFrames", 1) or 1)
    if arr.ndim == 2:  # single frame (rows, cols)
        arr = arr[np.newaxis, ...]
    elif arr.ndim == 3 and nframes > 1:  # (frames, rows, cols)
        pass
    else:
        raise TranscodeError(
            f"Unsupported pixel array shape {arr.shape} "
            f"(SamplesPerPixel={getattr(ds, 'SamplesPerPixel', '?')})"
        )
    return arr


def _compress_frame(
    cfg: Settings,
    frame: np.ndarray,
    *,
    columns: int,
    rows: int,
    bits_stored: int,
    bits_allocated: int,
    workdir: Path,
    index: int,
) -> bytes:
    """Compress one 2-D grayscale frame to an HTJ2K codestream.

    We always encode the raw BitsStored bit-pattern as *unsigned*. For signed
    pixel data this preserves the exact bits, and DICOM's PixelRepresentation +
    BitsStored reinterpret them as signed on decode. Encoding signed samples
    directly would make OpenJPH insert an NLT marker that common DICOM decoders
    (OpenJPEG) don't honor, so we deliberately avoid it.
    """
    in_yuv = workdir / f"frame{index}.yuv"
    out_j2c = workdir / f"frame{index}.j2c"

    # Keep only the low BitsStored bits (two's-complement low bits for signed),
    # stored at the native sample width (1 byte if <=8 bits allocated, else 2).
    mask = (1 << bits_stored) - 1
    sample_dtype = np.uint8 if bits_allocated <= 8 else np.uint16
    masked = (frame.astype(np.int32) & mask).astype(sample_dtype)
    in_yuv.write_bytes(np.ascontiguousarray(masked).tobytes())

    args = [
        cfg.ojph_compress,
        "-i", str(in_yuv),
        "-o", str(out_j2c),
        "-reversible", "true",          # lossless 5/3 wavelet
        "-dims", f"{{{columns},{rows}}}",
        "-num_comps", "1",
        "-signed", "false",
        "-bit_depth", str(bits_stored),
        "-downsamp", "{1,1}",
        # No -colour_trans: it is only for multi-component data and OpenJPH
        # rejects the option entirely for raw/yuv input.
    ]
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0 or not out_j2c.exists():
        raise TranscodeError(
            f"ojph_compress failed (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return out_j2c.read_bytes()


def transcode_to_htj2k(src: Path, dst: Path, cfg: Settings) -> dict:
    """Transcode the DICOM file at `src` to HTJ2K lossless, writing to `dst`.

    Returns a small summary dict (frames, byte sizes, ratio).
    """
    ds = dcmread(fs_path(src))

    if ds.file_meta.TransferSyntaxUID == HTJ2KLossless:
        logger.info("Already HTJ2K lossless, copying unchanged: %s", src.name)
        with open(fs_path(src), "rb") as fsrc, open(fs_path(dst), "wb") as fdst:
            fdst.write(fsrc.read())
        return {"frames": None, "skipped": True}

    if int(getattr(ds, "SamplesPerPixel", 1)) != 1:
        # Color handling (planar layout + colour transform) comes later.
        raise TranscodeError("Only grayscale (SamplesPerPixel=1) is supported for now")

    columns = int(ds.Columns)
    rows = int(ds.Rows)
    bits_stored = int(ds.BitsStored)
    bits_allocated = int(ds.BitsAllocated)

    frames = _frames(ds)
    with tempfile.TemporaryDirectory(dir=cfg.spool_dir, prefix="ojph_") as tmp:
        workdir = Path(tmp)
        codestreams = [
            _compress_frame(
                cfg, frames[i],
                columns=columns, rows=rows, bits_stored=bits_stored,
                bits_allocated=bits_allocated, workdir=workdir, index=i,
            )
            for i in range(frames.shape[0])
        ]

    src_len = len(ds.PixelData)
    encapsulated = encapsulate(codestreams)

    ds.PixelData = encapsulated
    ds["PixelData"].is_undefined_length = True
    ds.file_meta.TransferSyntaxUID = HTJ2KLossless
    # PS3.5: encapsulated pixel data is always encoded as OB.
    ds["PixelData"].VR = "OB"

    dst.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(fs_path(dst), enforce_file_format=True)

    enc_len = sum(len(c) for c in codestreams)
    ratio = src_len / enc_len if enc_len else 0.0
    logger.info(
        "Transcoded %s: %d frame(s), pixel bytes %d -> %d (%.2fx)",
        src.name, len(codestreams), src_len, enc_len, ratio,
    )
    return {
        "frames": len(codestreams),
        "src_pixel_bytes": src_len,
        "htj2k_pixel_bytes": enc_len,
        "ratio": ratio,
        "skipped": False,
    }
