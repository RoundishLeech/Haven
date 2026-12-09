import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


path = Path(__file__).parent.parent / "guest" / "setup-runtime.py"
spec = importlib.util.spec_from_file_location("setup_runtime", path)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.bootstrap = root / "bootstrap"
        self.bootstrap.mkdir()
        self.sacred = root / "sacred"
        self.sacred.mkdir()
        self.state = root / "state"
        self.state.mkdir()
        self.etc = root / "etc"
        self.expected = self.state / "bootstrap.uuid"
        self.sacred_expected = self.state / "sacred.uuid"
        self.uuid = "11111111-1111-4111-8111-111111111111"
        self.expected.write_text(self.uuid)
        self.sacred_expected.write_text(self.uuid)
        self.commands = []
        for item in (patch.object(runtime, "BOOTSTRAP", self.bootstrap),
                     patch.object(runtime, "STATE_DIR", self.state),
                     patch.object(runtime, "EXPECTED_UUID", self.expected),
                     patch.object(runtime, "SACRED", self.sacred),
                     patch.object(runtime, "SACRED_UUID", self.sacred_expected),
                     patch.object(runtime, "ETC", self.etc)):
            item.start()
            self.addCleanup(item.stop)

    def test_guard_rejects_missing_or_wrong_mount(self):
        for mounted, value in ((False, self.uuid), (True, "22222222-2222-4222-8222-222222222222")):
            with self.subTest(mounted=mounted, value=value), \
                    patch.object(runtime.os.path, "ismount", return_value=mounted), \
                    patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(stdout=value)):
                with self.assertRaisesRegex(RuntimeError, "missing or has the wrong UUID"):
                    runtime.verify_mount()

    def test_sacred_guard_requires_expected_mounted_filesystem(self):
        for mounted, value in ((False, self.uuid), (True, "22222222-2222-4222-8222-222222222222")):
            with self.subTest(mounted=mounted, value=value), \
                    patch.object(runtime.os.path, "ismount", return_value=mounted), \
                    patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(stdout=value)):
                with self.assertRaisesRegex(RuntimeError, "sacred disk is missing or has the wrong UUID"):
                    runtime.verify_sacred_mount()
        with patch.object(runtime.os.path, "ismount", return_value=True), \
                patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(stdout=self.uuid)) as run:
            runtime.verify_sacred_mount()
        self.assertEqual(run.call_args.args[0][-1], str(self.sacred))

    def test_setup_fails_before_changes_if_mount_guard_fails(self):
        with patch.object(runtime, "verify_mount", side_effect=RuntimeError("bad mount")), \
                patch.object(runtime, "command") as command:
            with self.assertRaisesRegex(RuntimeError, "bad mount"):
                runtime.setup()
        command.assert_not_called()
        self.assertFalse((self.state / "runtime-ready").exists())

    def test_setup_masks_daemons_and_installs_guards_before_apt(self):
        def fake_command(*args, env=None):
            self.commands.append(args)
            if args[:2] == ("apt-get", "install"):
                for service in ("docker", "containerd"):
                    conf = (self.etc / "systemd/system" / f"{service}.service.d/haven-bootstrap.conf").read_text()
                    self.assertIn("BindsTo=srv-haven-bootstrap.mount", conf)
                    self.assertIn("--verify-mount", conf)
                self.assertEqual(json.loads((self.etc / "docker/daemon.json").read_text())["data-root"],
                                 str(self.bootstrap / "runtime/docker"))
                self.assertIn('/srv/haven/bootstrap/runtime/containerd',
                              (self.etc / "containerd/config.toml").read_text())

        with patch.object(runtime, "verify_mount"), patch.object(runtime.shutil, "which", return_value=None), \
                patch.object(runtime, "command", side_effect=fake_command), \
                patch.object(runtime.subprocess, "run", side_effect=[
                    SimpleNamespace(stdout=f'root = "{self.bootstrap}/runtime/containerd"'),
                    SimpleNamespace(stdout=str(self.bootstrap / "runtime/docker")),
                ]):
            runtime.setup()
        self.assertEqual(self.commands[0][:2], ("systemctl", "mask"))
        self.assertTrue((self.state / "runtime-ready").exists())
        self.assertLess(self.commands.index(("apt-get", "install", "-y", "--no-install-recommends",
                                             "-o", "Dpkg::Options::=--force-confold",
                                             "docker.io", "docker-cli", "containerd")),
                        self.commands.index(("systemctl", "unmask", "docker.service", "docker.socket",
                                             "containerd.service")))

    def test_apt_failure_leaves_daemons_masked(self):
        def fail(*args, env=None):
            self.commands.append(args)
            if args[:2] == ("apt-get", "install"):
                raise RuntimeError("installation failed")
        with patch.object(runtime, "verify_mount"), patch.object(runtime.shutil, "which", return_value=None), \
                patch.object(runtime, "command", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "installation failed"):
                runtime.setup()
        self.assertFalse(any(args[:2] == ("systemctl", "unmask") for args in self.commands))
        self.assertFalse((self.state / "runtime-ready").exists())

    def test_failed_index_refresh_retries_then_stops_before_install(self):
        def fail(*args, env=None):
            self.commands.append(args)
            if args[0] == "apt-get":
                raise subprocess.CalledProcessError(100, args)
        with patch.object(runtime, "verify_mount"), patch.object(runtime.shutil, "which", return_value=None), \
                patch.object(runtime, "command", side_effect=fail), patch.object(runtime.time, "sleep") as sleep:
            with self.assertRaises(subprocess.CalledProcessError):
                runtime.setup()
        updates = [args for args in self.commands if args[0] == "apt-get"]
        self.assertEqual(len(updates), 6)
        self.assertTrue(all("APT::Update::Error-Mode=any" in args for args in updates))
        self.assertEqual(sleep.call_count, 5)
        self.assertFalse(any(args[:2] == ("systemctl", "unmask") for args in self.commands))
        self.assertFalse((self.state / "runtime-ready").exists())

    def test_index_refresh_retries_transient_error(self):
        with patch.object(runtime, "command", side_effect=[subprocess.CalledProcessError(100, "apt"), None]) as command, \
                patch.object(runtime.time, "sleep") as sleep:
            runtime.update_packages({})
        self.assertEqual(command.call_count, 2)
        sleep.assert_called_once_with(15)

    def test_unexpected_runtime_root_does_not_mark_ready(self):
        with patch.object(runtime, "verify_mount"), patch.object(runtime.shutil, "which", return_value=None), \
                patch.object(runtime, "command"), patch.object(runtime.subprocess, "run", side_effect=[
                    SimpleNamespace(stdout=f'root = "{self.bootstrap}/runtime/containerd"'),
                    SimpleNamespace(stdout="/var/lib/docker"),
                ]):
            with self.assertRaisesRegex(RuntimeError, "storage paths"):
                runtime.setup()
        self.assertFalse((self.state / "runtime-ready").exists())

    def test_existing_runtime_is_not_modified(self):
        with patch.object(runtime, "verify_mount"), patch.object(runtime.shutil, "which", return_value="/usr/bin/docker"), \
                patch.object(runtime, "command") as command:
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                runtime.setup()
            command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
