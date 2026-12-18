#!/usr/bin/env python3
"""Build, publish and verify a guest release from an up-to-date main branch."""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
REPO = "RoundishLeech/Haven"
BRANCH = "main"
TAG_PATTERN = re.compile(r"^guest-v(\d+)\.(\d+)\.(\d+)-pilot\.(\d+)$")
ASSET_URL = "https://github.com/{repo}/releases/download/{tag}/haven-guest.tar.gz"


class ReleaseError(Exception):
    pass


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()


def check_source():
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if branch != BRANCH:
        raise ReleaseError(f"switch to {BRANCH} first (currently on {branch})")
    git("fetch", "--quiet", "origin", BRANCH)
    head = git("rev-parse", "HEAD")
    if head != git("rev-parse", f"origin/{BRANCH}"):
        raise ReleaseError(f"local {BRANCH} differs from origin/{BRANCH}; pull or push first")
    if git("status", "--porcelain", "--", "guest", "tools"):
        raise ReleaseError("uncommitted changes under guest/ or tools/")
    return head


def remote_tags():
    output = git("ls-remote", "--tags", "--refs", "origin", "refs/tags/guest-v*")
    return [line.split("refs/tags/", 1)[1] for line in output.splitlines() if "refs/tags/" in line]


def next_tag(tags):
    found = []
    for tag in tags:
        match = TAG_PATTERN.match(tag)
        if match:
            found.append(tuple(int(part) for part in match.groups()))
    if not found:
        raise ReleaseError("no existing guest-vX.Y.Z-pilot.N tag found; pass --tag")
    major, minor, patch, pilot = max(found)
    return f"guest-v{major}.{minor}.{patch}-pilot.{pilot + 1}"


def build():
    spec = importlib.util.spec_from_file_location("build_release", ROOT / "tools/build-release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    archive, checksum = module.build(ROOT / "dist")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if checksum.read_text(encoding="ascii") != f"{digest}  {archive.name}\n":
        raise ReleaseError("checksum file does not match the built archive")
    return archive, checksum, digest


def find_gh():
    gh = shutil.which("gh")
    if gh is None and os.name == "nt":
        candidate = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "GitHub CLI" / "gh.exe"
        gh = str(candidate) if candidate.is_file() else None
    if gh is None:
        raise ReleaseError("GitHub CLI (gh) not found; install it and run 'gh auth login'")
    return gh


def publish(gh, tag, head, archive, checksum):
    subprocess.run([
        gh, "release", "create", tag, str(archive), str(checksum),
        "--repo", REPO, "--target", head, "--prerelease",
        "--title", "Haven guest pilot",
        "--notes", f"Guest provisioning bundle from {head[:7]}; disposable unencrypted pilot only.",
    ], check=True)


def verify_download(url, digest, attempts=5, delay=5):
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                downloaded = hashlib.sha256(response.read()).hexdigest()
            break
        except OSError:
            if attempt == attempts:
                raise
            time.sleep(delay)
    if downloaded != digest:
        raise ReleaseError(f"published asset SHA-256 {downloaded} does not match {digest}")


def update_request(path, url, digest):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ReleaseError(f"{path} is not a JSON object")
    data["guest_bundle"] = {"url": url, "sha256": digest}
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, help="request file whose guest_bundle to update")
    parser.add_argument("--tag", help="release tag (default: next guest-vX.Y.Z-pilot.N)")
    parser.add_argument("--dry-run", action="store_true", help="check and build without publishing")
    args = parser.parse_args()
    try:
        if args.request is not None and not args.request.is_file():
            raise ReleaseError(f"request file not found: {args.request}")
        head = check_source()
        tags = remote_tags()
        tag = args.tag or next_tag(tags)
        if not tag.startswith("guest-v"):
            raise ReleaseError("tag must start with guest-v")
        if tag in tags:
            raise ReleaseError(f"tag {tag} already exists")
        archive, checksum, digest = build()
        url = ASSET_URL.format(repo=REPO, tag=tag)
        print(f"Commit:  {head}\nTag:     {tag}\nSHA-256: {digest}")
        if args.dry_run:
            print("Dry run: nothing published.")
            return
        publish(find_gh(), tag, head, archive, checksum)
        try:
            verify_download(url, digest)
        except (OSError, ReleaseError) as error:
            raise ReleaseError(f"{tag} was published but its download check failed: {error}") from error
        print(f"Published and verified {url}")
        if args.request is not None:
            update_request(args.request, url, digest)
            print(f"Updated guest_bundle in {args.request}")
    except (OSError, ValueError, ReleaseError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Release failed: {error}\n")
    print(json.dumps({"guest_bundle": {"url": url, "sha256": digest}}, indent=2))


if __name__ == "__main__":
    main()
