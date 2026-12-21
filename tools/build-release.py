#!/usr/bin/env python3
"""Build a reproducible archive of Git-tracked guest files and its SHA-256."""

import argparse
import gzip
import hashlib
import io
import subprocess
import tarfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def build(output):
    files = subprocess.run(
        ["git", "ls-files", "-z", "--", "guest/"], cwd=ROOT,
        check=True, capture_output=True,
    ).stdout.decode("utf-8").split("\0")
    files = sorted(name for name in files if name)
    if not files:
        raise RuntimeError("no Git-tracked guest files found")
    output.mkdir(parents=True, exist_ok=True)
    archive = output / "haven-guest.tar.gz"
    with archive.open("wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=0) as compressed, tarfile.open(
                fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as bundle:
        for name in files:
            source = ROOT / name
            if source.is_symlink() or not source.is_file():
                raise RuntimeError(f"guest source is not a regular file: {name}")
            data = source.read_bytes()
            # Demo photos are binary JPEGs; every other guest file must use LF line endings.
            if b"\r\n" in data and not (name.startswith("guest/demo/photos/") and name.endswith(".jpg")):
                raise RuntimeError(f"guest source has Windows (CRLF) line endings: {name}")
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            entry.mode = 0o755 if source.suffix in (".py", ".sh") else 0o644
            bundle.addfile(entry, io.BytesIO(data))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksum = output / "haven-guest.tar.gz.sha256"
    checksum.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    return archive, checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    try:
        archive, checksum = build(args.output)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Release packaging failed: {error}\n")
    print(archive)
    print(checksum.read_text(), end="")


if __name__ == "__main__":
    main()
