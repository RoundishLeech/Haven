#!/usr/bin/env python3
"""Initialize disposable pilot disks during first boot."""

import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

STATE_DIR = Path("/var/lib/haven")
FSTAB = Path("/etc/fstab")
MOUNT_DIR = Path("/srv/haven")
DISK_LINKS = (
    Path("/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi0-0-2-0"),
    Path("/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi0-0-3-0"),
)
# Provider volume links passed with --links, e.g. Vultr's /dev/disk/by-id/virtio-<mount_id>.
PROVIDER_LINK = r"/dev/disk/by-id/virtio-[A-Za-z0-9][A-Za-z0-9-]{0,19}"


class StorageError(Exception):
    pass


def run(*args):
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()
    except subprocess.CalledProcessError as error:
        raise StorageError(f"{args[0]} failed: {error.stderr.strip()}") from None


def inspect_disk(path, size, unit="GiB"):
    resolved = path.resolve(strict=True)
    if not stat.S_ISBLK(resolved.stat().st_mode):
        raise StorageError(f"{path} is not a block device")
    data = json.loads(run("lsblk", "--json", "--bytes", "--output",
                          "KNAME,TYPE,SIZE,MOUNTPOINTS", str(resolved)))
    disks = data.get("blockdevices")
    if not isinstance(disks, list) or len(disks) != 1:
        raise StorageError(f"cannot identify {path} uniquely")
    disk = disks[0]
    if unit == "GiB":
        expected = disk.get("size") == size * 1024**3
    else:
        # Provider "GB" may be decimal or binary; identity comes from the provider's device link.
        expected = type(disk.get("size")) is int and size * 10**9 <= disk["size"] <= size * 1024**3
    if (disk.get("type") != "disk" or not expected
            or disk.get("children") or disk.get("mountpoints") not in ([], [None])):
        raise StorageError(f"{path} has unexpected size, type, partitions, holders or mounts")
    kname = disk.get("kname")
    if not isinstance(kname, str) or not kname or "/" in kname:
        raise StorageError(f"{path} has invalid kernel device name")
    holders = Path("/sys/class/block") / kname / "holders"
    if any(holders.iterdir()):
        raise StorageError(f"{path} is in use by another block device")
    if run("wipefs", "--noheadings", "--output", "TYPE", str(resolved)):
        raise StorageError(f"{path} has existing signatures")
    return resolved


def initialize(sizes, links=None):
    unit = "GiB" if links is None else "GB"
    links = DISK_LINKS if links is None else links
    state = STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    marker = state / "storage-initialization-started"
    try:
        with marker.open("x", encoding="utf-8") as file:
            file.write("Storage initialization attempted; do not rerun on this VM.\n")
    except FileExistsError:
        raise StorageError("storage initialization was already attempted; do not rerun") from None

    # Provider volumes are attached after the instance starts, so allow up to 15 minutes.
    for _ in range(60 if unit == "GiB" else 450):
        if all(path.exists() for path in links):
            break
        time.sleep(2)
    else:
        if unit == "GiB":
            raise StorageError("expected Voyager SCSI target 2 and 3 devices did not appear")
        raise StorageError("expected provider volume devices did not appear: "
                           + ", ".join(str(link) for link in links))

    def check(link, size):
        return inspect_disk(link, size) if unit == "GiB" else inspect_disk(link, size, unit)

    devices = [check(link, size) for link, size in zip(links, sizes)]
    if os.stat(devices[0]).st_rdev == os.stat(devices[1]).st_rdev:
        raise StorageError("bootstrap and sacred devices are identical")

    mounts = [MOUNT_DIR / "bootstrap", MOUNT_DIR / "sacred"]
    fstab = FSTAB
    for line in fstab.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if fields and not fields[0].startswith("#") and len(fields) >= 2:
            if fields[1] in {str(mount) for mount in mounts}:
                raise StorageError(f"mount point {fields[1]} already exists in /etc/fstab")
    for mount in mounts:
        if mount.is_symlink() or (mount.exists() and (not mount.is_dir() or any(mount.iterdir()))):
            raise StorageError(f"mount point {mount} is not an empty directory")
        mount.mkdir(parents=True, exist_ok=True)
        if os.path.ismount(mount):
            raise StorageError(f"mount point {mount} is already mounted")

    uuids = []
    for role, link, device, size in zip(("bootstrap", "sacred"), links, devices, sizes):
        if check(link, size) != device:
            raise StorageError(f"{role} device changed during initialization")
        run("mkfs.ext4", "-L", f"haven-{role}", str(device))
        value = run("blkid", "-s", "UUID", "-o", "value", str(device))
        try:
            uuids.append(str(uuid.UUID(value)))
        except ValueError:
            raise StorageError(f"{role} filesystem UUID is invalid") from None
    if uuids[0] == uuids[1]:
        raise StorageError("filesystem UUIDs are not unique")
    with fstab.open("a", encoding="utf-8") as file:
        for value, mount in zip(uuids, mounts):
            file.write(f"\nUUID={value} {mount} ext4 defaults,nofail,x-systemd.device-timeout=30s 0 2\n")
    run("systemctl", "daemon-reload")
    for mount, expected_uuid in zip(mounts, uuids):
        run("mount", str(mount))
        actual_uuid = run("findmnt", "--noheadings", "--output", "UUID", "--mountpoint", str(mount))
        if not os.path.ismount(mount) or actual_uuid != expected_uuid:
            raise StorageError(f"{mount} is not mounted from its expected filesystem")
    (state / "bootstrap.uuid").write_text(uuids[0] + "\n", encoding="ascii")
    (state / "sacred.uuid").write_text(uuids[1] + "\n", encoding="ascii")
    (state / "storage-ready").write_text("Both pilot disks initialized and mounted.\n", encoding="utf-8")
    print("Haven storage initialization completed.", flush=True)


def main():
    args = sys.argv[1:]
    links = None
    if args[:1] == ["--links"]:
        links = args[1:3]
        if (len(links) != 2 or len(set(links)) != 2
                or any(not re.fullmatch(PROVIDER_LINK, link) for link in links)):
            raise StorageError("expected two distinct provider volume links")
        links, args = tuple(Path(link) for link in links), args[3:]
    if len(args) != 2 or any(not value.isascii() or not value.isdigit() or int(value) <= 0 for value in args):
        raise StorageError("expected positive bootstrap and sacred sizes")
    initialize([int(value) for value in args], links)


if __name__ == "__main__":
    try:
        main()
    except (StorageError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Haven storage initialization failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
