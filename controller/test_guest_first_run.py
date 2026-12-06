import importlib.util
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


path = Path(__file__).parent.parent / "guest" / "first-run.py"
spec = importlib.util.spec_from_file_location("first_run", path)
first_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(first_run)

FIELDS = {"first_name": "Test", "surname": "User", "preferred_first_name": "",
          "external_email": "test@example.com", "external_mobile": ""}


class FirstRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.db = self.directory / "claim.sqlite3"
        self.console = self.directory / "console"
        self.console.touch()
        self.previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, self.previous_umask)
        with patch.object(first_run.secrets, "randbelow", return_value=123):
            first_run.initialize(self.db, self.console)

    def test_code_only_in_console_and_initialize_is_single_use(self):
        self.assertIn("00123", self.console.read_text())
        self.assertNotIn(b"00123", self.db.read_bytes())
        with self.assertRaises(FileExistsError):
            first_run.initialize(self.db, self.console)

    def test_five_wrong_attempts_lock_across_connections(self):
        for _ in range(5):
            self.assertEqual(first_run.claim("99999", FIELDS, self.db, self.directory), "incorrect")
        self.assertEqual(first_run.state(self.db), "locked")
        self.assertEqual(first_run.claim("00123", FIELDS, self.db, self.directory), "unavailable")
        self.assertFalse((self.directory / "first-run").exists())

    def test_expired_code_cannot_claim(self):
        with first_run.connect(self.db) as db:
            db.execute("UPDATE claim SET expires = 0")
        self.assertEqual(first_run.state(self.db), "expired")
        self.assertEqual(first_run.claim("00123", FIELDS, self.db, self.directory), "unavailable")

    def test_elapsed_monotonic_deadline_survives_wall_clock_rollback(self):
        with first_run.connect(self.db) as db:
            db.execute("UPDATE claim SET monotonic_expires = 0")
        with patch.object(first_run.time, "time", return_value=0):
            self.assertEqual(first_run.state(self.db), "expired")
        self.assertEqual(first_run.claim("00123", FIELDS, self.db, self.directory), "unavailable")

    def test_restart_reanchors_remaining_lifetime_to_monotonic_clock(self):
        boot = self.directory / "boot-id"
        boot.write_text("new-boot")
        with first_run.connect(self.db) as db:
            db.execute("UPDATE claim SET expires = 120, boot_id = 'old-boot'")
        with patch.object(first_run, "BOOT_ID", boot), \
                patch.object(first_run.time, "time", return_value=100), \
                patch.object(first_run.time, "monotonic", return_value=10):
            self.assertEqual(first_run.state(self.db), "open")
        with patch.object(first_run, "BOOT_ID", boot), \
                patch.object(first_run.time, "time", return_value=0), \
                patch.object(first_run.time, "monotonic", return_value=30):
            self.assertEqual(first_run.state(self.db), "expired")

    def test_success_creates_restricted_owner_data_and_local_ca_once(self):
        self.assertEqual(first_run.claim("00123", FIELDS, self.db, self.directory), "completed")
        owner = self.directory / "first-run"
        self.assertEqual(json.loads((owner / "owner.json").read_text()), FIELDS)
        for filename in ("owner.json", "ssh-key", "personal-ca.key"):
            self.assertEqual((owner / filename).stat().st_mode & 0o077, 0)
        self.assertEqual(owner.stat().st_mode & 0o077, 0)
        cert = subprocess.run(["openssl", "x509", "-in", str(owner / "personal-ca.crt"),
                               "-noout", "-text"], check=True, capture_output=True, text=True).stdout
        self.assertIn("CA:TRUE", cert)
        self.assertEqual(first_run.state(self.db), "completed")
        self.assertIn("FirstRun complete", (self.directory / "complete.html").read_text())
        self.assertEqual(first_run.claim("00123", FIELDS, self.db, self.directory), "unavailable")

    def test_failed_key_generation_consumes_claim(self):
        with patch.object(first_run, "create_owner_data", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                first_run.claim("00123", FIELDS, self.db, self.directory)
        self.assertEqual(first_run.state(self.db), "failed")
        self.assertEqual(first_run.claim("00123", FIELDS, self.db, self.directory), "unavailable")

    def test_missing_state_is_not_created_by_read(self):
        missing = self.directory / "missing.sqlite3"
        with self.assertRaises(sqlite3.Error):
            first_run.state(missing)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
