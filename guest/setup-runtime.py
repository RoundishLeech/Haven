#!/usr/bin/env python3
"""Install the pilot Docker runtime only on the verified bootstrap disk."""

import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path

BOOTSTRAP = Path("/srv/haven/bootstrap")
SACRED = Path("/srv/haven/sacred")
EXPECTED_UUID = Path("/var/lib/haven/bootstrap.uuid")
SACRED_UUID = Path("/var/lib/haven/sacred.uuid")
STATE_DIR = Path("/var/lib/haven")
ETC = Path("/etc")


def command(*args, env=None):
    subprocess.run(args, check=True, env=env)


def verify_disk(mount, expected_uuid, role):
    expected = str(uuid.UUID(expected_uuid.read_text(encoding="ascii").strip()))
    if not os.path.ismount(mount):
        raise RuntimeError(f"{role} disk is missing or has the wrong UUID")
    actual = subprocess.run(
        ["findmnt", "--noheadings", "--output", "UUID", "--mountpoint", str(mount)],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if actual != expected:
        raise RuntimeError(f"{role} disk is missing or has the wrong UUID")


def verify_mount():
    verify_disk(BOOTSTRAP, EXPECTED_UUID, "bootstrap")


def verify_sacred_mount():
    verify_disk(SACRED, SACRED_UUID, "sacred")


def update_packages(env):
    for attempt in range(1, 7):
        try:
            command("apt-get", "-o", "APT::Update::Error-Mode=any",
                    "-o", "Acquire::http::Timeout=15", "update", env=env)
            return
        except subprocess.CalledProcessError:
            if attempt == 6:
                raise
            print(f"Package index refresh failed (attempt {attempt}/6); retrying in 15 seconds.",
                  file=sys.stderr, flush=True)
            time.sleep(15)


def setup():
    verify_mount()
    if shutil.which("docker") or shutil.which("containerd"):
        raise RuntimeError("Docker or containerd already exists; refusing to reconfigure this VM")
    for path in (ETC / "docker/daemon.json", ETC / "containerd/config.toml",
                 BOOTSTRAP / "runtime"):
        if path.exists() or path.is_symlink():
            raise RuntimeError(f"{path} already exists; refusing to overwrite it")

    # Masks prevent package maintainer scripts from starting either daemon prematurely.
    command("systemctl", "mask", "docker.service", "docker.socket", "containerd.service")
    for service in ("docker", "containerd"):
        directory = ETC / "systemd/system" / f"{service}.service.d"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "haven-bootstrap.conf").write_text(
            "[Unit]\nRequiresMountsFor=/srv/haven/bootstrap\n"
            "BindsTo=srv-haven-bootstrap.mount\nAfter=srv-haven-bootstrap.mount\n"
            "[Service]\nExecStartPre=/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-mount\n",
            encoding="utf-8",
        )
    (ETC / "docker").mkdir(parents=True, exist_ok=True)
    (ETC / "docker/daemon.json").write_text(
        json.dumps({"data-root": str(BOOTSTRAP / "runtime/docker")}) + "\n", encoding="utf-8")
    (ETC / "containerd").mkdir(parents=True, exist_ok=True)
    (ETC / "containerd/config.toml").write_text(
        'version = 2\nroot = "/srv/haven/bootstrap/runtime/containerd"\n', encoding="utf-8")
    (BOOTSTRAP / "runtime").mkdir(mode=0o700, exist_ok=False)
    command("systemctl", "daemon-reload")
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    update_packages(env)
    command("apt-get", "install", "-y", "--no-install-recommends",
            "-o", "Dpkg::Options::=--force-confold", "docker.io", "docker-cli", "containerd", env=env)
    verify_mount()
    docker_config = json.loads((ETC / "docker/daemon.json").read_text(encoding="utf-8"))
    containerd_config = subprocess.run(
        ["containerd", "config", "dump"], check=True, capture_output=True, text=True,
    ).stdout
    if (docker_config.get("data-root") != str(BOOTSTRAP / "runtime/docker")
            or tomllib.loads(containerd_config).get("root") != str(BOOTSTRAP / "runtime/containerd")):
        raise RuntimeError("runtime storage paths do not match the bootstrap configuration")
    command("systemctl", "unmask", "docker.service", "docker.socket", "containerd.service")
    command("systemctl", "daemon-reload")
    command("systemctl", "enable", "--now", "containerd.service", "docker.service")
    docker_root = subprocess.run(
        ["docker", "info", "--format", "{{.DockerRootDir}}"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if docker_root != str(BOOTSTRAP / "runtime/docker"):
        command("systemctl", "stop", "docker.socket", "docker.service", "containerd.service")
        command("systemctl", "mask", "docker.service", "docker.socket", "containerd.service")
        raise RuntimeError("runtime storage paths do not match the bootstrap configuration")
    verify_mount()
    (STATE_DIR / "runtime-ready").write_text("Docker runtime started.\n", encoding="utf-8")
    print("Haven runtime setup completed.", flush=True)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--verify-mount"]:
            verify_mount()
        elif sys.argv[1:] == ["--verify-sacred-mount"]:
            verify_sacred_mount()
        elif not sys.argv[1:]:
            setup()
        else:
            raise RuntimeError("invalid arguments")
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Haven runtime setup failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
