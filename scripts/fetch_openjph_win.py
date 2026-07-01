"""Bootstrap a self-contained OpenJPH (HTJ2K) toolset for Windows dev.

The conda-forge `openjph` build links `ojph_compress.exe` against libtiff and a
small closure of compression libs. This script downloads those prebuilt
conda-forge packages and extracts just the runtime binaries (.exe + .dll) into
`vendor/openjph/win-64/`, producing a self-contained folder that runs without
conda installed.

Run:  uv run python scripts/fetch_openjph_win.py
Requires: `zstandard` (uv pip install zstandard).

For Linux/cloud you don't need this — install OpenJPH via the OS package manager
or build it in the Docker image instead.
"""

from __future__ import annotations

import io
import json
import struct
import tarfile
import urllib.request
import zipfile
from pathlib import Path

import zstandard as zstd

CHANNEL = "https://conda.anaconda.org/conda-forge/win-64/"
API = "https://api.anaconda.org/package/conda-forge/"

# conda-forge packages whose Library/bin we harvest. openjph provides the
# tools; the rest satisfy ojph_compress.exe's libtiff dependency closure.
PACKAGES = [
    "openjph",
    "libtiff",
    "libzlib",
    "libdeflate",
    "libjpeg-turbo",
    "lerc",
    "liblzma",
    "zstd",
]

OUT = Path(__file__).resolve().parent.parent / "vendor" / "openjph" / "win-64"

SYSTEM_PREFIXES = ("api-ms", "kernel32", "vcruntime", "msvcp", "advapi", "user32", "ole32")


def latest_win64_url(pkg: str) -> str:
    with urllib.request.urlopen(API + pkg) as r:
        data = json.load(r)
    files = [f for f in data["files"] if f["attrs"].get("subdir") == "win-64"]
    files.sort(key=lambda f: f["attrs"].get("timestamp", 0), reverse=True)
    return CHANNEL + files[0]["basename"].split("/")[-1]


def harvest(url: str, out: Path) -> list[str]:
    with urllib.request.urlopen(url) as r:
        blob = r.read()
    z = zipfile.ZipFile(io.BytesIO(blob))
    pkg_entry = next(n for n in z.namelist() if n.startswith("pkg-"))
    raw = zstd.ZstdDecompressor().decompress(z.read(pkg_entry), max_output_size=200_000_000)
    tf = tarfile.open(fileobj=io.BytesIO(raw))
    extracted = []
    for m in tf.getmembers():
        if not m.isfile():
            continue
        name = m.name
        if not name.startswith("Library/bin/"):
            continue
        base = Path(name).name
        # Keep every runtime DLL, but only the ojph_* tools (skip the bundled
        # tiff/jpeg utilities we don't use).
        keep = base.endswith(".dll") or (base.endswith(".exe") and base.startswith("ojph_"))
        if keep:
            target = out / base
            with tf.extractfile(m) as src, open(target, "wb") as dst:
                dst.write(src.read())
            extracted.append(target.name)
    return extracted


def imported_dlls(path: Path) -> list[str]:
    d = path.read_bytes()
    e = struct.unpack_from("<I", d, 0x3C)[0]
    coff = e + 4
    _, nsec, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", d, coff)
    opt = coff + 20
    p = struct.unpack_from("<H", d, opt)[0] == 0x20B
    data_dir = opt + (112 if p else 96)
    imp_rva, imp_size = struct.unpack_from("<II", d, data_dir + 8)
    if not imp_rva:
        return []
    secs = []
    sec = opt + opt_size
    for i in range(nsec):
        _, vsize, vaddr, rawsize, rawptr = struct.unpack_from("<8sIIII", d, sec + i * 40)[:5]
        secs.append((vaddr, vsize, rawptr, rawsize))

    def r2o(rva):
        for vaddr, vsize, rawptr, rawsize in secs:
            if vaddr <= rva < vaddr + max(vsize, rawsize):
                return rawptr + (rva - vaddr)
        return None

    res = []
    off = r2o(imp_rva)
    while True:
        name_rva = struct.unpack_from("<I", d, off + 12)[0]
        if not name_rva:
            break
        no = r2o(name_rva)
        res.append(d[no:d.index(b"\0", no)].decode())
        off += 20
    return res


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print(f"Harvesting into {OUT}")
    have: set[str] = set()
    for pkg in PACKAGES:
        url = latest_win64_url(pkg)
        names = harvest(url, OUT)
        have.update(n.lower() for n in names)
        print(f"  {pkg:<16} {url.split('/')[-1]}: {names}")

    # Verify the dependency closure of the executables is satisfied.
    missing = set()
    for exe in OUT.glob("*.exe"):
        for dep in imported_dlls(exe):
            low = dep.lower()
            if low.startswith(SYSTEM_PREFIXES) or low in have:
                continue
            # VC runtime ships with Windows; treat as satisfied.
            if low.startswith(("vcruntime", "msvcp", "concrt")):
                continue
            missing.add(dep)
    if missing:
        print("WARNING: unresolved DLL dependencies:", sorted(missing))
    else:
        print("OK: all executable dependencies resolved.")


if __name__ == "__main__":
    main()
