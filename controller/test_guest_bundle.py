import hashlib
import importlib.util
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
import urllib.error
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bootstrap = load("guest_bootstrap", ROOT / "guest/bootstrap.py")
release = load("build_release", ROOT / "tools/build-release.py")
publish = load("publish_release", ROOT / "tools/publish-release.py")


def archive_bytes(extra=None, missing=None):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name in sorted(bootstrap.REQUIRED - {missing}):
            data = (ROOT / "guest" / name).read_bytes()
            entry = tarfile.TarInfo("guest/" + name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
        if extra is not None:
            archive.addfile(extra, io.BytesIO(b"x" * extra.size))
    return output.getvalue()


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.archive = archive_bytes()
        self.bundle = {"url": "https://github.com/RoundishLeech/Haven/releases/download/test/haven-guest.tar.gz",
                       "sha256": hashlib.sha256(self.archive).hexdigest()}
        self.config = {"guest_bundle": self.bundle,
                       "disks": {"bootstrap": {"size_gib": 50}, "sacred": {"size_gib": 20}}}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(redirect_stdout(io.StringIO()))

    def paths(self):
        for name, value in (("STATE", self.root / "state"), ("SCRIPTS", self.root / "scripts"),
                            ("UNIT", self.root / "haven-first-boot.service")):
            self.stack.enter_context(patch.object(bootstrap, name, value))

    def test_download_retries_partial_failure_and_verifies_complete_bytes(self):
        opener = self.stack.enter_context(patch.object(bootstrap.urllib.request, "build_opener")).return_value
        partial = io.BytesIO(b"partial")
        partial.read = unittest.mock.Mock(side_effect=[b"partial", TimeoutError()])
        opener.open.side_effect = [partial, io.BytesIO(self.archive)]
        sleep = self.stack.enter_context(patch.object(bootstrap.time, "sleep"))
        target = self.root / "download"
        bootstrap.download(self.bundle, target)
        self.assertEqual(target.read_bytes(), self.archive)
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once_with(5)

    def test_download_exhaustion_is_an_explicit_failure(self):
        opener = self.stack.enter_context(patch.object(bootstrap.urllib.request, "build_opener")).return_value
        opener.open.side_effect = urllib.error.URLError("unavailable")
        self.stack.enter_context(patch.object(bootstrap.time, "sleep"))
        with self.assertRaisesRegex(RuntimeError, "failed after 3 attempts"):
            bootstrap.download(self.bundle, self.root / "download")
        self.assertEqual(opener.open.call_count, 3)

    def test_rejects_non_https_download_and_redirect_before_following(self):
        opener = self.stack.enter_context(patch.object(bootstrap.urllib.request, "build_opener"))
        for url in ("http://example.com/archive", "https://user:pass@example.com/archive",
                    "file:///tmp/archive"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    bootstrap.download(dict(self.bundle, url=url), self.root / "download")
                with self.assertRaises(ValueError):
                    bootstrap.HTTPSRedirect().redirect_request(None, None, 302, "", {}, url)
        opener.assert_not_called()

    def test_verified_bundle_installs_and_preserves_setup_order(self):
        self.paths()
        opener = self.stack.enter_context(patch.object(bootstrap.urllib.request, "build_opener")).return_value
        opener.open.return_value = io.BytesIO(self.archive)
        run = self.stack.enter_context(patch.object(bootstrap.subprocess, "run"))
        bootstrap.install(self.config)
        self.assertEqual(bootstrap.UNIT.read_bytes(), (ROOT / "guest/haven-first-boot.service").read_bytes())
        self.assertEqual((bootstrap.SCRIPTS / "first-run.py").read_bytes(),
                         (ROOT / "guest/first-run.py").read_bytes())
        self.assertEqual((bootstrap.SCRIPTS / "haven-install.py").read_bytes(),
                         (ROOT / "guest/haven-install.py").read_bytes())
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [bootstrap.sys.executable, str(bootstrap.SCRIPTS / "init-storage.py"), "50", "20"],
            [bootstrap.sys.executable, str(bootstrap.SCRIPTS / "setup-runtime.py")],
            ["/bin/systemctl", "daemon-reload"],
            ["/bin/systemctl", "start", "--no-block", "haven-first-boot.service"],
        ])
        with self.assertRaisesRegex(RuntimeError, "already exist"):
            bootstrap.install(self.config)

    def test_provider_device_links_reach_storage_and_invalid_links_stop_before_download(self):
        disks = {"bootstrap": {"size_gb": 50, "device": "/dev/disk/by-id/virtio-syd-a"},
                 "sacred": {"size_gb": 20, "device": "/dev/disk/by-id/virtio-syd-b"}}
        self.assertEqual(bootstrap.storage_args(disks), [
            "--links", "/dev/disk/by-id/virtio-syd-a", "/dev/disk/by-id/virtio-syd-b", "50", "20"])
        self.assertEqual(bootstrap.storage_args(self.config["disks"]), ["50", "20"])
        self.paths()
        opener = self.stack.enter_context(patch.object(bootstrap.urllib.request, "build_opener"))
        for device in ("/dev/sdb", "/dev/disk/by-id/virtio-syd-a"):
            with self.subTest(device=device):
                bad = {"bootstrap": dict(disks["bootstrap"]), "sacred": dict(disks["sacred"], device=device)}
                with self.assertRaises(ValueError):
                    bootstrap.install(dict(self.config, disks=bad))
        opener.assert_not_called()
        self.assertFalse(bootstrap.STATE.exists())

    def test_checksum_mismatch_never_extracts_installs_or_executes(self):
        self.paths()
        opener = self.stack.enter_context(patch.object(bootstrap.urllib.request, "build_opener")).return_value
        opener.open.return_value = io.BytesIO(b"not the approved release")
        unpack = self.stack.enter_context(patch.object(bootstrap, "unpack"))
        run = self.stack.enter_context(patch.object(bootstrap.subprocess, "run"))
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            bootstrap.install(self.config)
        unpack.assert_not_called()
        run.assert_not_called()
        self.assertFalse(bootstrap.SCRIPTS.exists())
        self.assertFalse(bootstrap.UNIT.exists())
        with self.assertRaises(FileExistsError):
            bootstrap.install(self.config)
        self.assertEqual(opener.open.call_count, 1)

    def test_archive_rejects_traversal_links_duplicates_and_missing_files(self):
        entries = [tarfile.TarInfo("../outside"), tarfile.TarInfo("/outside"),
                   tarfile.TarInfo("guest/../../outside"), tarfile.TarInfo("other/file"),
                   tarfile.TarInfo("guest/first-run.py")]
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE):
            entry = tarfile.TarInfo("guest/link")
            entry.type = kind
            entry.linkname = "/outside"
            entries.append(entry)
        for entry in entries:
            with self.subTest(name=entry.name, kind=entry.type):
                archive = self.root / "archive"
                archive.write_bytes(archive_bytes(extra=entry))
                destination = self.root / "unpacked"
                with self.assertRaisesRegex(RuntimeError, "unsafe"):
                    bootstrap.unpack(archive, destination)
                self.assertFalse(destination.exists())
        archive.write_bytes(archive_bytes(missing="init-storage.py"))
        with self.assertRaisesRegex(RuntimeError, "missing required"):
            bootstrap.unpack(archive, destination)
        self.assertFalse(destination.exists())

    def test_setup_failure_stops_and_main_reports_nonzero(self):
        self.paths()
        config = self.root / "config.json"
        config.write_text(json.dumps(self.config))
        self.stack.enter_context(patch.object(bootstrap, "CONFIG", config))
        opener = self.stack.enter_context(patch.object(bootstrap.urllib.request, "build_opener")).return_value
        opener.open.return_value = io.BytesIO(self.archive)
        run = self.stack.enter_context(patch.object(
            bootstrap.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["setup"])))
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(bootstrap.main(), 1)
        self.assertIn("Bundle bootstrap failed", errors.getvalue())
        self.assertIn("do not rerun", errors.getvalue())
        self.assertEqual(run.call_count, 1)


class ReleaseTests(unittest.TestCase):
    def test_packaging_is_reproducible_excludes_untracked_files_and_bootstrap_accepts_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            guest = root / "guest"
            guest.mkdir()
            for name in bootstrap.REQUIRED:
                (guest / name).write_bytes((ROOT / "guest" / name).read_bytes())
            subprocess.run(["git", "-C", str(root), "add", "guest"], check=True)
            (guest / ".env").write_text("UNTRACKED=not-for-release\n")
            with patch.object(release, "ROOT", root):
                first, first_sha = release.build(root / "first")
                for source in guest.iterdir():
                    source.touch()
                second, second_sha = release.build(root / "second")
            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(first_sha.read_bytes(), second_sha.read_bytes())
            self.assertEqual(first_sha.read_text(),
                             f"{hashlib.sha256(first.read_bytes()).hexdigest()}  haven-guest.tar.gz\n")
            with tarfile.open(first) as archive:
                self.assertEqual(set(archive.getnames()), {"guest/" + name for name in bootstrap.REQUIRED})
            unpacked = bootstrap.unpack(first, root / "unpacked")
            self.assertEqual((unpacked / "first-run.py").read_bytes(), (guest / "first-run.py").read_bytes())

    def test_packaging_rejects_crlf_line_endings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            (root / "guest").mkdir()
            (root / "guest" / "haven-app.py").write_bytes(b"#!/usr/bin/env python3\r\nprint('x')\r\n")
            subprocess.run(["git", "-C", str(root), "-c", "core.autocrlf=false", "add", "guest"], check=True)
            with patch.object(release, "ROOT", root), \
                    self.assertRaisesRegex(RuntimeError, "CRLF.*guest/haven-app.py"):
                release.build(root / "dist")
            self.assertFalse((root / "dist" / "haven-guest.tar.gz.sha256").exists())


    def test_packaging_allows_crlf_bytes_only_in_demo_photos(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            (root / "guest/demo/photos").mkdir(parents=True)
            (root / "guest/demo/photos/a.jpg").write_bytes(b"\xff\xd8\r\n\xff\xd9")
            subprocess.run(["git", "-C", str(root), "-c", "core.autocrlf=false", "add", "guest"], check=True)
            with patch.object(release, "ROOT", root):
                release.build(root / "dist")
            (root / "guest/demo/photos/manifest.json").write_bytes(b"{}\r\n")
            subprocess.run(["git", "-C", str(root), "-c", "core.autocrlf=false", "add", "guest"], check=True)
            with patch.object(release, "ROOT", root), \
                    self.assertRaisesRegex(RuntimeError, "CRLF.*manifest.json"):
                release.build(root / "dist")


class PublishReleaseTests(unittest.TestCase):
    def test_next_tag_increments_highest_pilot_numerically(self):
        tags = ["guest-v0.1.0-pilot.9", "guest-v0.1.0-pilot.10", "guest-v0.1.0-pilot.2", "guest-vX-test"]
        self.assertEqual(publish.next_tag(tags), "guest-v0.1.0-pilot.11")
        with self.assertRaises(publish.ReleaseError):
            publish.next_tag(["v1.0.0"])

    def test_refuses_branch_other_than_main_before_fetching(self):
        with patch.object(publish, "git", return_value="feature") as git:
            with self.assertRaisesRegex(publish.ReleaseError, "switch to main"):
                publish.check_source()
        git.assert_called_once_with("rev-parse", "--abbrev-ref", "HEAD")

    def test_refuses_local_main_that_differs_from_origin(self):
        answers = {("rev-parse", "HEAD"): "a" * 40, ("rev-parse", "origin/main"): "b" * 40}
        with patch.object(publish, "git", side_effect=lambda *args: answers.get(args, "main")):
            with self.assertRaisesRegex(publish.ReleaseError, "differs from origin/main"):
                publish.check_source()

    def test_update_request_replaces_guest_bundle_and_keeps_other_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            path.write_text(json.dumps({"provider": "vultr", "guest_bundle": {"url": "old", "sha256": "0"}}))
            publish.update_request(path, "https://example.test/a.tar.gz", "f" * 64)
            self.assertEqual(json.loads(path.read_text()), {
                "provider": "vultr",
                "guest_bundle": {"url": "https://example.test/a.tar.gz", "sha256": "f" * 64},
            })


if __name__ == "__main__":
    unittest.main()
