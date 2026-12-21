#!/usr/bin/env python3
"""Download and verify the guest release before running first-boot setup."""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath


CONFIG = Path("/etc/haven/bootstrap.json")
STATE = Path("/var/lib/haven")
SCRIPTS = Path("/usr/local/lib/haven")
UNIT = Path("/etc/systemd/system/haven-first-boot.service")
# Must match guest/init-storage.py PROVIDER_LINK.
PROVIDER_LINK = r"/dev/disk/by-id/virtio-[A-Za-z0-9][A-Za-z0-9-]{0,19}"
REQUIRED = {"init-storage.py", "setup-runtime.py", "setup-first-run.py",
            "first-run.py", "haven-app.py", "haven-install.py", "haven-first-boot.service",
            "falcosecurity-B35B1B1F.asc"}


def https_url(url):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment
            or any(ord(char) <= 32 or ord(char) >= 127 for char in url)):
        raise ValueError("bundle URL must be HTTPS without credentials or a fragment")
    return url


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        https_url(new_url)
        return super().redirect_request(request, response, code, message, headers, new_url)


def download(bundle, target):
    url = https_url(bundle["url"])
    expected = bundle["sha256"]
    if (not isinstance(expected, str) or len(expected) != 64
            or any(char not in "0123456789abcdef" for char in expected)):
        raise ValueError("bundle SHA-256 must be 64 lowercase hexadecimal characters")
    opener = urllib.request.build_opener(HTTPSRedirect())
    for attempt in range(3):
        print(f"[Haven] Downloading guest bundle (attempt {attempt + 1}/3).", flush=True)
        digest = hashlib.sha256()
        try:
            with opener.open(url, timeout=60) as response, target.open("wb") as output:
                while chunk := response.read(65536):
                    output.write(chunk)
                    digest.update(chunk)
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 2:
                raise RuntimeError("guest bundle download failed after 3 attempts") from None
            time.sleep(5)
            continue
        if digest.hexdigest() != expected:
            raise RuntimeError("guest bundle SHA-256 mismatch; refusing to run setup")
        print("[Haven] Guest bundle SHA-256 verified.", flush=True)
        return


def unpack(archive, destination):
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        names = set()
        for member in members:
            path = PurePosixPath(member.name)
            if (path.is_absolute() or ".." in path.parts or not path.parts
                    or path.parts[0] != "guest" or path in names
                    or not (member.isfile() or member.isdir())):
                raise RuntimeError("guest bundle contains an unsafe archive entry")
            names.add(path)
        if not REQUIRED.issubset({member.name.removeprefix("guest/") for member in members
                                if member.isfile()}):
            raise RuntimeError("guest bundle is missing required provisioning files")
        bundle.extractall(destination, members=members, filter="data")
    return destination / "guest"


def storage_args(disks):
    """Return init-storage.py arguments for Voyager ordered disks or provider volume links."""
    names = ("bootstrap", "sacred")
    if all("device" in disks[name] for name in names):
        sizes = [disks[name]["size_gb"] for name in names]
        links = [disks[name]["device"] for name in names]
        if (len(set(links)) != 2 or any(not isinstance(link, str) or not re.fullmatch(PROVIDER_LINK, link)
                                        for link in links)):
            raise ValueError("disk devices must be two distinct provider volume links")
        prefix = ["--links", *links]
    else:
        sizes = [disks[name]["size_gib"] for name in names]
        prefix = []
    if any(type(size) is not int or size <= 0 for size in sizes):
        raise ValueError("disk sizes must be positive integers")
    return prefix + [str(size) for size in sizes]


def install(config):
    storage = storage_args(config["disks"])
    if SCRIPTS.exists() or UNIT.exists():
        raise RuntimeError("guest provisioning files already exist; refusing to overwrite")
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "bundle-install-attempted").open("x") as marker:
        marker.write(json.dumps(config["guest_bundle"]) + "\n")
    with tempfile.TemporaryDirectory(prefix="haven-bundle-") as directory:
        temporary = Path(directory)
        archive = temporary / "guest.tar.gz"
        download(config["guest_bundle"], archive)
        source = unpack(archive, temporary)
        shutil.copytree(source, SCRIPTS)
    shutil.copyfile(SCRIPTS / "haven-first-boot.service", UNIT)
    UNIT.chmod(0o644)
    for args in (
        [sys.executable, str(SCRIPTS / "init-storage.py"), *storage],
        [sys.executable, str(SCRIPTS / "setup-runtime.py")],
        ["/bin/systemctl", "daemon-reload"],
        ["/bin/systemctl", "start", "--no-block", "haven-first-boot.service"],
    ):
        subprocess.run(args, check=True)
    print("[Haven] Guest bundle installed; First Run queued.", flush=True)


def main():
    try:
        install(json.loads(CONFIG.read_text()))
    except (OSError, ValueError, KeyError, RuntimeError, tarfile.TarError,
            subprocess.CalledProcessError) as error:
        print(f"[Haven] Bundle bootstrap failed: {error}. "
              "Inspect the failure and rebuild a fresh disposable VM; do not rerun setup.",
              file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
