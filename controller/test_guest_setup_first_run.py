import importlib.util
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


path = Path(__file__).parent.parent / "guest" / "setup-first-run.py"
spec = importlib.util.spec_from_file_location("setup_first_run", path)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class FirstRunSetupTests(unittest.TestCase):
    def test_installs_and_starts_time_sync_before_clock_check(self):
        with patch.object(setup, "run") as run:
            setup.install_packages()
        calls = run.call_args_list
        self.assertIn("systemd-timesyncd", calls[1].args)
        self.assertEqual(calls[2].args, ("systemctl", "enable", "--now", "systemd-timesyncd.service"))

    def test_setup_writes_services_and_requests_all_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "os-state").mkdir()
            (root / "systemd").mkdir()
            with patch.object(setup, "BASE", root / "bootstrap"), \
                    patch.object(setup, "STATE", root / "os-state"), \
                    patch.object(setup, "SYSTEMD", root / "systemd"), \
                    patch.object(setup, "SCRIPTS", root / "scripts"), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "install_packages"), \
                    patch.object(setup, "wait_for_clock"), patch.object(setup, "wait_for_dns"), \
                    patch.object(setup, "wait_for_acme_webroot"), \
                    patch.object(setup, "bootstrap_password_hash", return_value="pbkdf2_sha256$test"), \
                    patch.object(setup, "instance", return_value=("example.hvn.nz", "admin@example.com")), \
                    patch.object(setup.os, "chown"), patch.object(setup, "cleanup_acme"), \
                    patch.object(setup, "certbot") as certbot, \
                    patch.object(setup, "run") as run:
                setup.setup()
            certbot.assert_called_once()
            self.assertIn("auth.example.hvn.nz", certbot.call_args.args)
            self.assertIn("files.example.hvn.nz", certbot.call_args.args)
            self.assertTrue((root / "os-state/first-run-configured").is_file())
            self.assertTrue((root / "systemd/haven-pilot.service").is_file())
            self.assertTrue(any("haven-pilot.service" in call.args for call in run.call_args_list))
            self.assertEqual((root / "bootstrap/secrets/authentik.env").stat().st_mode & 0o077, 0)
            self.assertTrue((root / "bootstrap/secrets/first-run/token").is_file())
            self.assertFalse((root / "bootstrap/secrets/authentik-worker.env").exists())
            self.assertEqual((root / "bootstrap/config/homepage/services.yaml").read_text(), "[]\n")
            homepage = next(call for call in run.call_args_list if "haven-homepage" in call.args)
            self.assertIn(setup.HOMEPAGE, homepage.args)
            self.assertNotIn("-p", homepage.args)

    def test_dns_failure_cleans_up_acme_and_does_not_create_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "os-state").mkdir()
            with patch.object(setup, "BASE", root / "bootstrap"), \
                    patch.object(setup, "STATE", root / "os-state"), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "install_packages"), \
                    patch.object(setup, "wait_for_clock"), patch.object(setup, "wait_for_acme_webroot"), \
                    patch.object(setup, "wait_for_dns", side_effect=RuntimeError("DNS failure")), \
                    patch.object(setup, "instance", return_value=("example.hvn.nz", "admin@example.com")), \
                    patch.object(setup.os, "chown"), patch.object(setup, "run"), \
                    patch.object(setup, "cleanup_acme") as cleanup, patch.object(setup, "create_containers") as create:
                with self.assertRaisesRegex(RuntimeError, "DNS failure"):
                    setup.setup()
            cleanup.assert_called_once()
            create.assert_not_called()
            self.assertFalse((root / "os-state/first-run-configured").exists())

    def test_unsynchronized_clock_stops_startup(self):
        with patch.object(setup, "run", return_value=SimpleNamespace(stdout="no")), \
                patch.object(setup.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "clock did not synchronize"):
                setup.wait_for_clock()

    def test_acme_webroot_waits_until_nginx_serves_expected_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            responses = [SimpleNamespace(returncode=7, stdout=""),
                         SimpleNamespace(returncode=0, stdout="probe-value")]
            with patch.object(setup.secrets, "token_hex", side_effect=["filename", "probe-value"]), \
                    patch.object(setup.subprocess, "run", side_effect=responses), \
                    patch.object(setup.time, "sleep") as sleep:
                setup.wait_for_acme_webroot(root)
            sleep.assert_called_once_with(1)
            self.assertEqual(list((root / ".well-known/acme-challenge").iterdir()), [])

    def test_acme_webroot_timeout_removes_probe_and_fails(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(setup.time, "monotonic", side_effect=[0, 0, 60]), \
                patch.object(setup.time, "sleep"), \
                patch.object(setup.subprocess, "run", return_value=SimpleNamespace(returncode=22, stdout="")):
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "did not serve the ACME"):
                setup.wait_for_acme_webroot(root)
            self.assertEqual(list((root / ".well-known/acme-challenge").iterdir()), [])

    def test_dns_waits_for_all_three_names_and_the_local_public_address(self):
        interface = [{"addr_info": [{"family": "inet", "local": "8.8.8.8"}]}]
        result = SimpleNamespace(stdout=json.dumps(interface))
        good = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 80))]
        bad = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("9.9.9.9", 80))]
        with patch.object(setup, "run", return_value=result), \
                patch.object(setup.socket, "getaddrinfo", side_effect=[good, good, bad, good, good, good]), \
                patch.object(setup.time, "sleep") as sleep:
            setup.wait_for_dns("example.hvn.nz")
        sleep.assert_called_once_with(15)

    def test_dns_timeout_stops_bootstrap(self):
        with patch.object(setup.time, "monotonic", side_effect=[0, 0, 1801]), \
                patch.object(setup.time, "sleep"), \
                patch.object(setup, "run", return_value=SimpleNamespace(stdout="[]")), \
                patch.object(setup.socket, "getaddrinfo", side_effect=socket.gaierror):
            with self.assertRaisesRegex(RuntimeError, "DNS did not resolve"):
                setup.wait_for_dns("example.hvn.nz")

    def test_service_gates_start_and_stops_containers_on_failure(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(setup, "SYSTEMD", Path(directory)):
            setup.unit_files()
            unit = (Path(directory) / "haven-pilot.service").read_text()
            renewal = (Path(directory) / "haven-cert-renew.service").read_text()
        self.assertIn("BindsTo=docker.service srv-haven-bootstrap.mount srv-haven-sacred.mount", unit)
        self.assertIn("--verify-mount", unit)
        self.assertIn("--verify-sacred-mount", unit)
        self.assertIn("ExecStopPost=", unit)
        self.assertIn("is-active --quiet haven-pilot.service", renewal)
        self.assertNotIn("Requires=haven-pilot.service", renewal)

    def test_initial_claim_waits_for_healthy_trusted_https(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first-run-configured").touch()
            module = SimpleNamespace(initialize=unittest.mock.Mock(), state=unittest.mock.Mock())
            command = unittest.mock.Mock(return_value=SimpleNamespace(returncode=0))
            with patch.object(setup, "STATE", root), patch.object(setup, "BASE", root), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "wait_for_clock"), patch.object(setup, "instance",
                                                                     return_value=("example.hvn.nz", "a@b.nz")), \
                    patch.object(setup, "wait_for_authentik"), \
                    patch.object(setup, "wait_for_homepage"), \
                    patch.object(setup, "claim_module", return_value=module), \
                    patch.object(setup, "run") as run, patch.object(setup.subprocess, "run", command):
                setup.start()
            self.assertTrue(any("haven-first-run" in call.args for call in run.call_args_list))
            self.assertEqual(command.call_count, 2)
            module.initialize.assert_called_once_with(root / "state/claim/claim.sqlite3", Path("/dev/console"))

    def test_unhealthy_https_never_generates_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first-run-configured").touch()
            module = SimpleNamespace(initialize=unittest.mock.Mock(), state=unittest.mock.Mock())
            def probe(args, **kwargs):
                return SimpleNamespace(returncode=0 if args[0] == "docker" else 1)
            with patch.object(setup, "STATE", root), patch.object(setup, "BASE", root), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "wait_for_clock"), patch.object(setup, "instance",
                                                                     return_value=("example.hvn.nz", "a@b.nz")), \
                    patch.object(setup, "wait_for_authentik"), \
                    patch.object(setup, "wait_for_homepage"), \
                    patch.object(setup, "claim_module", return_value=module), \
                    patch.object(setup, "run"), patch.object(setup.subprocess, "run", side_effect=probe), \
                    patch.object(setup.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "trusted HTTPS"):
                    setup.start()
            module.initialize.assert_not_called()

    def test_completed_claim_does_not_restart_ui(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first-run-configured").touch()
            (root / "state/claim").mkdir(parents=True)
            (root / "state/claim/claim.sqlite3").touch()
            module = SimpleNamespace(state=lambda path: "completed", initialize=unittest.mock.Mock(),
                                     write_completed=unittest.mock.Mock())
            with patch.object(setup, "STATE", root), patch.object(setup, "BASE", root), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "wait_for_clock"), patch.object(setup, "instance",
                                                                     return_value=("example.hvn.nz", "a@b.nz")), \
                    patch.object(setup, "wait_for_authentik"), \
                    patch.object(setup, "wait_for_homepage"), \
                    patch.object(setup, "claim_module", return_value=module), \
                    patch.object(setup, "run") as run, \
                    patch.object(setup.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
                setup.start()
            self.assertFalse(any("haven-first-run" in call.args for call in run.call_args_list))
            module.initialize.assert_not_called()
            module.write_completed.assert_called_once_with(root / "state/claim")

    def test_authentik_unhealthy_can_recover_during_startup(self):
        with patch.object(setup, "run", side_effect=[
                SimpleNamespace(stdout="running healthy"), SimpleNamespace(stdout="running unhealthy"),
                SimpleNamespace(stdout="running healthy"), SimpleNamespace(stdout="running healthy")]), \
                patch.object(setup.time, "sleep") as sleep:
            setup.wait_for_authentik()
        sleep.assert_called_once_with(2)

    def test_homepage_failure_stops_startup(self):
        with patch.object(setup, "run", return_value=SimpleNamespace(stdout="exited unhealthy")):
            with self.assertRaisesRegex(RuntimeError, "Homepage exited"):
                setup.wait_for_homepage()

    def test_bootstrap_worker_is_replaced_without_bootstrap_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "state").mkdir()
            pending = root / "state/bootstrap-worker-pending"
            pending.touch()
            with patch.object(setup, "BASE", root), patch.object(setup, "run") as run, \
                    patch.object(setup, "docker_create") as create, \
                    patch.object(setup, "wait_for_authentik") as healthy:
                setup.retire_bootstrap_worker()
            self.assertFalse(pending.exists())
            self.assertEqual(run.call_args_list[0].args, ("docker", "stop", "haven-authentik-worker"))
            self.assertEqual(run.call_args_list[1].args, ("docker", "rm", "haven-authentik-worker"))
            self.assertIn(str(root / "secrets/authentik.env"), create.call_args.args)
            self.assertNotIn("AUTHENTIK_BOOTSTRAP_TOKEN", str(create.call_args))
            healthy.assert_called_once()

    def test_failed_worker_replacement_keeps_pending_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "state").mkdir()
            pending = root / "state/bootstrap-worker-pending"
            pending.touch()
            with patch.object(setup, "BASE", root), patch.object(setup, "run"), \
                    patch.object(setup, "docker_create"), \
                    patch.object(setup, "wait_for_authentik", side_effect=RuntimeError("unhealthy")):
                with self.assertRaises(RuntimeError):
                    setup.retire_bootstrap_worker()
            self.assertTrue(pending.exists())

    def test_authentik_exited_fails_without_waiting(self):
        with patch.object(setup, "run", side_effect=[
                SimpleNamespace(stdout="running healthy"), SimpleNamespace(stdout="exited unhealthy")]), \
                patch.object(setup.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "exited during startup"):
                setup.wait_for_authentik()
        sleep.assert_not_called()

    def test_authentik_still_unhealthy_at_deadline_fails(self):
        with patch.object(setup.time, "monotonic", side_effect=[0, 0, 900]), \
                patch.object(setup, "run", side_effect=[
                    SimpleNamespace(stdout="running healthy"), SimpleNamespace(stdout="running unhealthy")]), \
                patch.object(setup.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "did not become healthy.*running unhealthy"):
                setup.wait_for_authentik()

    def test_renewal_dry_run_does_not_reload_nginx(self):
        with patch.object(setup, "verify_disks"), patch.object(setup, "certbot") as certbot, \
                patch.object(setup, "run") as run:
            setup.renew(dry_run=True)
        certbot.assert_called_once_with("renew", "--dry-run")
        self.assertEqual(run.call_args_list, [unittest.mock.call("systemctl", "is-active", "--quiet",
                                                                  "haven-pilot.service")])


if __name__ == "__main__":
    unittest.main()
