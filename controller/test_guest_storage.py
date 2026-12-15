import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


path = Path(__file__).parent.parent / "guest" / "init-storage.py"
spec = importlib.util.spec_from_file_location("init_storage", path)
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


class DiskInspectionTests(unittest.TestCase):
    def setUp(self):
        self.disk = {"kname": "sdb", "type": "disk", "size": 50 * 1024**3,
                     "mountpoints": [None]}
        self.path = Path("/dev/fake")

    def inspect(self, signatures=""):
        def run(*args):
            if args[0] == "lsblk":
                return json.dumps({"blockdevices": [self.disk]})
            if args[0] == "wipefs":
                return signatures
            raise AssertionError(args)
        with patch.object(Path, "resolve", return_value=self.path), \
                patch.object(Path, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFBLK)), \
                patch.object(Path, "iterdir", return_value=iter([])), \
                patch.object(storage, "run", side_effect=run):
            return storage.inspect_disk(self.path, 50)

    def test_blank_disk_accepted(self):
        for mountpoints in ([], [None]):
            with self.subTest(mountpoints=mountpoints):
                self.disk["mountpoints"] = mountpoints
                self.assertEqual(self.inspect(), self.path)

    def test_rejects_mounted_partitioned_wrong_sized_or_signed_disk(self):
        for field, value in (("mountpoints", ["/"]), ("mountpoints", [None, "/mnt"]),
                             ("mountpoints", None), ("children", [{"type": "part"}]),
                             ("size", 20 * 1024**3), ("type", "part")):
            with self.subTest(field=field):
                old = self.disk.get(field)
                self.disk[field] = value
                with self.assertRaises(storage.StorageError):
                    self.inspect()
                if old is None:
                    del self.disk[field]
                else:
                    self.disk[field] = old
        with self.assertRaisesRegex(storage.StorageError, "signatures"):
            self.inspect("ext4")

    def test_provider_gb_accepts_decimal_or_binary_size_only(self):
        def inspect(size, unit):
            self.disk["size"] = size
            with patch.object(Path, "resolve", return_value=self.path), \
                    patch.object(Path, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFBLK)), \
                    patch.object(Path, "iterdir", return_value=iter([])), \
                    patch.object(storage, "run", side_effect=lambda *args: json.dumps(
                        {"blockdevices": [self.disk]}) if args[0] == "lsblk" else ""):
                return storage.inspect_disk(self.path, 50, unit)
        for size in (50 * 10**9, 50 * 1024**3):
            self.assertEqual(inspect(size, "GB"), self.path)
        for size, unit in ((50 * 10**9, "GiB"), (50 * 10**9 - 1, "GB"), (50 * 1024**3 + 1, "GB")):
            with self.subTest(size=size, unit=unit), self.assertRaises(storage.StorageError):
                inspect(size, unit)


class ArgumentTests(unittest.TestCase):
    def test_provider_links_are_validated_and_passed(self):
        links = ["/dev/disk/by-id/virtio-syd-abc123", "/dev/disk/by-id/virtio-syd-def456"]
        with patch.object(storage, "initialize") as initialize, \
                patch.object(storage.sys, "argv", ["init-storage.py", "--links", *links, "50", "20"]):
            storage.main()
        initialize.assert_called_once_with([50, 20], tuple(Path(link) for link in links))
        with patch.object(storage, "initialize") as initialize, \
                patch.object(storage.sys, "argv", ["init-storage.py", "50", "20"]):
            storage.main()
        initialize.assert_called_once_with([50, 20], None)
        for argv in (["--links", links[0], links[0], "50", "20"],
                     ["--links", "/dev/sdb", links[1], "50", "20"],
                     ["--links", links[0] + "x" * 20, links[1], "50", "20"],
                     ["--links", *links, "50"], ["50", "0"]):
            with self.subTest(argv=argv), patch.object(storage, "initialize") as initialize, \
                    patch.object(storage.sys, "argv", ["init-storage.py", *argv]):
                with self.assertRaises(storage.StorageError):
                    storage.main()
                initialize.assert_not_called()


class InitializationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.links = (root / "disk2", root / "disk3")
        for link in self.links:
            link.touch()
        self.fstab = root / "fstab"
        self.fstab.write_text("# existing\n")
        self.state = root / "state"
        self.mounts = root / "mounts"
        self.commands = []
        self.uuids = ["11111111-1111-4111-8111-111111111111",
                      "22222222-2222-4222-8222-222222222222"]
        self.patches = [
            patch.object(storage, "STATE_DIR", self.state),
            patch.object(storage, "FSTAB", self.fstab),
            patch.object(storage, "MOUNT_DIR", self.mounts),
            patch.object(storage, "DISK_LINKS", self.links),
            patch.object(storage, "inspect_disk", side_effect=lambda link, size: link),
            patch.object(storage.os, "stat", side_effect=self.fake_stat),
            patch.object(storage.os.path, "ismount", side_effect=self.fake_ismount),
            patch.object(storage, "run", side_effect=self.fake_run),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def fake_stat(self, path, *args, **kwargs):
        if Path(path) in self.links:
            return SimpleNamespace(st_rdev=self.links.index(Path(path)) + 1)
        return self.original_stat(path, *args, **kwargs)

    def fake_ismount(self, path):
        return ("mount", str(path)) in self.commands

    def fake_run(self, *args):
        self.commands.append(args)
        if args[0] == "blkid":
            return self.uuids[self.links.index(Path(args[-1]))]
        if args[0] == "findmnt":
            return self.uuids[0 if args[-1].endswith("bootstrap") else 1]
        return ""

    @classmethod
    def setUpClass(cls):
        cls.original_stat = staticmethod(os.stat)

    def test_first_boot_formats_mounts_and_refuses_rerun(self):
        storage.initialize([50, 20])
        self.assertEqual([cmd[0] for cmd in self.commands].count("mkfs.ext4"), 2)
        self.assertTrue((self.state / "storage-ready").is_file())
        self.assertIn(self.uuids[0], self.fstab.read_text())
        self.assertEqual((self.state / "sacred.uuid").read_text().strip(), self.uuids[1])
        with self.assertRaisesRegex(storage.StorageError, "already attempted"):
            storage.initialize([50, 20])
        self.assertEqual([cmd[0] for cmd in self.commands].count("mkfs.ext4"), 2)

    def test_provider_links_are_checked_in_provider_units(self):
        with patch.object(storage, "inspect_disk", side_effect=lambda link, size, unit: link) as inspect:
            storage.initialize([50, 20], self.links)
        self.assertEqual([call.args for call in inspect.call_args_list[:2]],
                         [(self.links[0], 50, "GB"), (self.links[1], 20, "GB")])
        self.assertTrue((self.state / "storage-ready").is_file())

    def test_missing_provider_link_never_formats(self):
        with patch.object(storage.time, "sleep") as sleep:
            with self.assertRaisesRegex(storage.StorageError, "did not appear"):
                storage.initialize([50, 20], (self.links[0], self.links[0].with_name("absent")))
        self.assertEqual(sleep.call_count, 450)
        self.assertFalse(any(cmd[0] == "mkfs.ext4" for cmd in self.commands))

    def test_invalid_second_disk_prevents_all_formatting(self):
        with patch.object(storage, "inspect_disk", side_effect=[self.links[0], storage.StorageError("bad disk")]):
            with self.assertRaisesRegex(storage.StorageError, "bad disk"):
                storage.initialize([50, 20])
        self.assertFalse(any(cmd[0] == "mkfs.ext4" for cmd in self.commands))
        self.assertTrue((self.state / "storage-initialization-started").exists())

    def test_existing_fstab_entry_prevents_formatting(self):
        self.fstab.write_text(f"UUID=old {self.mounts / 'bootstrap'} ext4 defaults 0 2\n")
        with self.assertRaisesRegex(storage.StorageError, "already exists"):
            storage.initialize([50, 20])
        self.assertFalse(any(cmd[0] == "mkfs.ext4" for cmd in self.commands))

    def test_device_changed_before_formatting_stops(self):
        with patch.object(storage, "inspect_disk",
                          side_effect=[self.links[0], self.links[1], self.links[1]]):
            with self.assertRaisesRegex(storage.StorageError, "device changed"):
                storage.initialize([50, 20])
        self.assertFalse(any(cmd[0] == "mkfs.ext4" for cmd in self.commands))

    def test_format_failure_does_not_mark_ready_or_allow_rerun(self):
        original = self.fake_run
        def failed_run(*args):
            if args[0] == "mkfs.ext4":
                raise storage.StorageError("format failed")
            return original(*args)
        with patch.object(storage, "run", side_effect=failed_run):
            with self.assertRaisesRegex(storage.StorageError, "format failed"):
                storage.initialize([50, 20])
        self.assertFalse((self.state / "storage-ready").exists())
        with self.assertRaisesRegex(storage.StorageError, "already attempted"):
            storage.initialize([50, 20])


if __name__ == "__main__":
    unittest.main()
