import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, patch
from contextlib import redirect_stdout


path = Path(__file__).parent.parent / "guest" / "setup-first-run.py"
spec = importlib.util.spec_from_file_location("setup_first_run", path)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)
CLIENT_CERT = ("-----BEGIN CERTIFICATE-----\n"
               "QUJDRA==\n"
               "-----END CERTIFICATE-----\n")


class FirstRunSetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.console = Path(directory.name) / "console"
        console = patch.object(setup, "CONSOLE", self.console)
        console.start()
        self.addCleanup(console.stop)

    def test_stage_reports_progress_to_console_and_journal_until_completed(self):
        output = io.StringIO()
        with patch.object(setup.threading, "Event") as event, \
                patch.object(setup.threading, "Thread") as thread, \
                patch.object(setup.time, "monotonic", side_effect=[0, 30, 31]), \
                redirect_stdout(output):
            event.return_value.wait.side_effect = [False, True]
            thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
            with setup.stage("Waiting for public DNS"):
                self.assertNotIn(": complete", self.console.read_text())
        text = self.console.read_text()
        self.assertEqual(text, output.getvalue())
        self.assertIn("Waiting for public DNS: starting.", text)
        self.assertIn("still working (30s elapsed)", text)
        self.assertIn("Waiting for public DNS: complete (31s elapsed).", text)
        self.assertEqual(event.return_value.wait.call_args_list,
                         [unittest.mock.call(30), unittest.mock.call(30)])
        event.return_value.set.assert_called_once()
        thread.return_value.join.assert_called_once()

    def test_failed_stage_stops_heartbeat_and_does_not_log_command_secrets(self):
        error = subprocess.CalledProcessError(1, ["command", "secret-value"])
        with patch.object(setup.threading, "Event") as event, \
                patch.object(setup.threading, "Thread") as thread, \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                setup.provision("Requesting certificate", unittest.mock.Mock(side_effect=error))
        self.assertIs(raised.exception, error)
        text = self.console.read_text()
        self.assertIn("Requesting certificate: FAILED", text)
        self.assertNotIn(": complete", text)
        self.assertNotIn("secret-value", text)
        event.return_value.set.assert_called_once()
        thread.return_value.join.assert_called_once()

    def test_installs_and_starts_time_sync_before_clock_check(self):
        with patch.object(setup, "run") as run:
            setup.install_packages()
        calls = run.call_args_list
        self.assertEqual(calls[1].args[:6],
                         ("apt-get", "-o", "DPkg::Lock::Timeout=600", "install", "-y",
                          "--no-install-recommends"))
        self.assertIn("systemd-timesyncd", calls[1].args)
        self.assertIn("knot", calls[1].args)
        self.assertIn("python3-certbot-dns-rfc2136", calls[1].args)
        self.assertIn("docker-compose", calls[1].args)
        self.assertEqual(calls[2].args, ("systemctl", "enable", "--now", "systemd-timesyncd.service"))
        self.assertIn("ufw", calls[1].args)

    def test_security_tools_use_pinned_signed_falco_and_warn_if_it_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            (root / "scripts" / setup.FALCO_KEY).write_text("KEY\n", encoding="ascii")
            cases = (("active", "0", 0, False), ("activating", "1", 0, True), ("failed", "0", 1, True))
            for state, restarts, start_code, warns in cases:
                for name in ("keyrings", "sources"):
                    shutil.rmtree(root / name, ignore_errors=True)
                with self.subTest(state=state, start_code=start_code), \
                        patch.object(setup, "SCRIPTS", root / "scripts"), \
                        patch.object(setup, "KEYRINGS", root / "keyrings"), \
                        patch.object(setup, "APT_SOURCES", root / "sources"), \
                        patch.object(setup.time, "sleep"), \
                        patch.object(setup.subprocess, "run",
                                     return_value=SimpleNamespace(returncode=start_code)) as start, \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                        patch.object(setup, "run",
                                     return_value=SimpleNamespace(stdout=f"{state}\n{restarts}\n")) as run:
                    setup.install_security_tools()
                    self.assertEqual("WARNING: Falco" in stderr.getvalue(), warns)
                    start.assert_called_once_with(
                        ("systemctl", "enable", "--now", "falco-modern-bpf.service"), check=False)
                    install = next(call for call in run.call_args_list if "install" in call.args)
                    self.assertIn(f"falco={setup.FALCO_VERSION}", install.args)
                    self.assertIn("clamav-freshclam", install.args)
                    env = install.kwargs["env"]
                    self.assertEqual((env["FALCO_DRIVER_CHOICE"], env["FALCOCTL_ENABLED"]),
                                     ("modern_ebpf", "no"))
                    self.assertEqual((root / "keyrings" / setup.FALCO_KEY).read_text(), "KEY\n")
                    self.assertIn(f"Signed-By: {root / 'keyrings' / setup.FALCO_KEY}\n",
                                  (root / "sources/falcosecurity.sources").read_text())

    def test_malware_scan_is_unprivileged_offline_and_read_only(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(setup, "SYSTEMD", Path(directory)):
            setup.unit_files()
            unit = (Path(directory) / "haven-malware-scan.service").read_text()
            timer = (Path(directory) / "haven-malware-scan.timer").read_text()
        lines = set(unit.splitlines())
        self.assertIn("ExecStart=/usr/bin/clamscan --recursive --infected --cross-fs=no "
                      "/srv/haven/bootstrap /srv/haven/sacred", lines)
        for line in ("User=clamav", "CapabilityBoundingSet=CAP_DAC_READ_SEARCH",
                     "AmbientCapabilities=CAP_DAC_READ_SEARCH", "ProtectSystem=strict",
                     "PrivateNetwork=yes", "NoNewPrivileges=yes",
                     "ExecStartPre=+/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-mount",
                     "ExecStartPre=+/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py "
                     "--verify-sacred-mount"):
            self.assertIn(line, lines)
        self.assertIn("OnCalendar=*-*-* 02:30:00", timer)

    def test_firewall_replaces_image_rules_and_allows_only_haven_ipv4_ports(self):
        with patch.object(setup, "run", return_value=SimpleNamespace(stdout="Status: active\n")) as run:
            setup.configure_firewall()
        calls = [call.args for call in run.call_args_list]
        self.assertEqual(calls[0], ("ufw", "--force", "reset"))
        self.assertIn(("ufw", "default", "deny", "incoming"), calls)
        allowed = {(c[3], c[9]) for c in calls if c[:2] == ("ufw", "allow")}
        self.assertEqual(allowed, {("tcp", "22"), ("udp", "53"), ("tcp", "53"), ("tcp", "80"), ("tcp", "443")})
        self.assertTrue(all(c[7] == "0.0.0.0/0" for c in calls if c[:2] == ("ufw", "allow")))
        self.assertIn(("ufw", "logging", "off"), calls)
        self.assertLess(max(i for i, c in enumerate(calls) if c[:2] == ("ufw", "allow")),
                        calls.index(("ufw", "--force", "enable")))
        with patch.object(setup, "run", return_value=SimpleNamespace(stdout="Status: inactive\n")):
            with self.assertRaisesRegex(RuntimeError, "not active"):
                setup.configure_firewall()

    def test_ssh_disables_password_login_and_verifies_effective_config(self):
        effective = "port 22\npasswordauthentication no\nkbdinteractiveauthentication no\n"
        with tempfile.TemporaryDirectory() as directory:
            drop_in = Path(directory) / "sshd_config.d/00-haven.conf"
            drop_in.parent.mkdir()
            drop_in.write_text("PasswordAuthentication yes\n")
            with patch.object(setup, "SSHD_DROP_IN", drop_in), \
                    patch.object(setup, "run", return_value=SimpleNamespace(stdout=effective)) as run:
                setup.configure_ssh()
            self.assertEqual(drop_in.read_text(), "PasswordAuthentication no\nKbdInteractiveAuthentication no\n")
            self.assertEqual([call.args for call in run.call_args_list],
                             [("sshd", "-t"), ("systemctl", "reload", "ssh.service"), ("sshd", "-T")])
            with patch.object(setup, "SSHD_DROP_IN", drop_in), \
                    patch.object(setup, "run", return_value=SimpleNamespace(stdout="passwordauthentication yes\n")):
                with self.assertRaisesRegex(RuntimeError, "still enabled"):
                    setup.configure_ssh()

    def test_prepare_app_storage_grants_hermes_read_only_file_acls(self):
        uids = {"haven-filestash": 61201, "haven-immich": 61202,
                "haven-openwebui": 61203, "haven-hermes": 61204}

        def account(name):
            return SimpleNamespace(pw_uid=uids[name], pw_gid=uids[name])

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(setup, "SACRED", Path(directory)), \
                patch.object(setup.pwd, "getpwnam", side_effect=account), \
                patch.object(setup, "run") as run, patch.object(setup.os, "chown"):
            setup.prepare_app_storage()
        acl_calls = [call.args for call in run.call_args_list if call.args[0] == "setfacl"]
        self.assertIn("u:61204:rx", acl_calls[0][2])
        self.assertIn("d:u:61204:rx", acl_calls[0][2])
        self.assertIn("u:61204:rx", acl_calls[1][2])
        self.assertIn("d:u:61204:rx", acl_calls[1][2])

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("setfacl") and shutil.which("setpriv"),
                         "filesystem permission test needs root, setfacl and setpriv")
    def test_app_storage_limits_access_and_shares_read_only_user_files(self):
        run = setup.run
        uids = {"haven-filestash": 61201, "haven-immich": 61202,
                "haven-openwebui": 61203, "haven-hermes": 61204}

        def account(name):
            return SimpleNamespace(pw_uid=uids[name], pw_gid=uids[name])

        def prepare(*args):
            if args[0] != "useradd":
                return run(*args)

        def as_app(app, *args):
            uid = str(uids[f"haven-{app}"])
            return subprocess.run(["setpriv", "--reuid", uid, "--regid", uid, "--clear-groups",
                                   "--no-new-privs", *args], capture_output=True, text=True)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o711)
            with patch.object(setup, "SACRED", root), patch.object(setup.pwd, "getpwnam", account), \
                    patch.object(setup, "run", side_effect=prepare):
                setup.prepare_app_storage()
            files = root / "files"
            album = files / "photos/album"
            photo = album / "photo.jpg"
            other = files / "private.txt"
            for app, command, path in (("filestash", "touch", other),
                                       ("filestash", "mkdir", album),
                                       ("immich", "touch", photo),
                                       ("filestash", "touch", photo)):
                result = as_app(app, command, path)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotEqual(as_app("immich", "ls", files).returncode, 0)
            self.assertNotEqual(as_app("immich", "cat", other).returncode, 0)
            self.assertNotEqual(as_app("openwebui", "cat", photo).returncode, 0)
            self.assertEqual(as_app("hermes", "cat", other).returncode, 0)
            self.assertEqual(as_app("hermes", "cat", photo).returncode, 0)
            self.assertNotEqual(as_app("hermes", "touch", files / "new.txt").returncode, 0)
            self.assertNotEqual(as_app("hermes", "touch", photo).returncode, 0)
            for name, uid in uids.items():
                app = name.removeprefix("haven-")
                self.assertEqual((root / "state" / app).stat().st_uid, uid)
                self.assertEqual((root / "secrets" / app).stat().st_mode & 0o777, 0o700)

    def test_setup_writes_services_and_requests_all_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "os-state").mkdir()
            (root / "systemd").mkdir()
            (root / "sbin").mkdir()
            host_key = root / "ssh_host_ed25519_key.pub"
            host_key.write_text("ssh-ed25519 AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= test\n")
            with patch.object(setup, "BASE", root / "bootstrap"), \
                    patch.object(setup, "STATE", root / "os-state"), \
                    patch.object(setup, "SYSTEMD", root / "systemd"), \
                    patch.object(setup, "SCRIPTS", root / "scripts"), \
                    patch.object(setup, "HAVEN_APP_LINK", root / "sbin/haven-app"), \
                    patch.object(setup, "SSH_HOST_KEY", host_key), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "install_packages"), \
                    patch.object(setup, "install_security_tools"), \
                    patch.object(setup, "prepare_app_storage") as prepare_storage, \
                    patch.object(setup, "wait_for_clock"), \
                    patch.multiple(setup, configure_ssh=DEFAULT, configure_firewall=DEFAULT) as host, \
                    patch.object(setup, "public_ipv4", return_value="8.8.8.8"), \
                    patch.object(setup, "configure_dns") as configure, \
                    patch.object(setup, "wait_for_dns") as wait, \
                    patch.object(setup, "bootstrap_password_hash", return_value="pbkdf2_sha256$test"), \
                    patch.object(setup, "instance",
                                  return_value=("example.hvn.nz", "admin@example.com", None, None)), \
                    patch.object(setup.os, "chown"), \
                    patch.object(setup, "certbot") as certbot, \
                    patch.object(setup, "run",
                                 return_value=SimpleNamespace(stdout="172.18.0.2\n")) as run:
                setup.setup()
            prepare_storage.assert_called_once()
            host["configure_ssh"].assert_called_once()
            host["configure_firewall"].assert_called_once()
            configure.assert_called_once_with("example.hvn.nz", "8.8.8.8")
            wait.assert_called_once_with("example.hvn.nz", "8.8.8.8")
            certbot.assert_called_once()
            args = certbot.call_args.args
            self.assertEqual(args[args.index("--authenticator") + 1], "dns-rfc2136")
            self.assertEqual([args[i + 1] for i, value in enumerate(args) if value == "-d"],
                             ["example.hvn.nz", "*.example.hvn.nz"])
            self.assertNotIn("webroot", " ".join(args))
            self.assertTrue((root / "os-state/first-run-configured").is_file())
            self.assertTrue((root / "systemd/haven-pilot.service").is_file())
            self.assertEqual((root / "sbin/haven-app").readlink(), root / "scripts/haven-app.py")
            self.assertTrue(any("haven-pilot.service" in call.args for call in run.call_args_list))
            self.assertEqual((root / "bootstrap/secrets/authentik.env").stat().st_mode & 0o077, 0)
            self.assertTrue((root / "bootstrap/secrets/first-run/token").is_file())
            self.assertFalse((root / "bootstrap/secrets/authentik-worker.env").exists())
            services = json.loads((root / "bootstrap/config/homepage/services.yaml").read_text())
            self.assertEqual(services[0]["Haven"][0]["Install apps"]["href"],
                             "https://example.hvn.nz/install/")
            homepage = next(call for call in run.call_args_list if "haven-homepage" in call.args)
            self.assertIn(setup.HOMEPAGE, homepage.args)
            self.assertNotIn("-p", homepage.args)
            nginx = next(call for call in run.call_args_list if "haven-nginx" in call.args)
            self.assertIn("dst=/etc/nginx/apps", " ".join(nginx.args))
            self.assertIn("dst=/run/haven-install.sock,readonly", " ".join(nginx.args))
            socket_start = next(i for i, call in enumerate(run.call_args_list)
                                if call.args == ("systemctl", "enable", "--now", "haven-install.socket"))
            nginx_create = next(i for i, call in enumerate(run.call_args_list)
                                if "create" in call.args and "haven-nginx" in call.args)
            self.assertLess(socket_start, nginx_create)
            self.assertIn(unittest.mock.call("systemctl", "enable", "--now", "haven-malware-scan.timer"),
                          run.call_args_list)

    def test_dns_failure_does_not_request_certificate_or_create_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "os-state").mkdir()
            with patch.object(setup, "BASE", root / "bootstrap"), \
                    patch.object(setup, "STATE", root / "os-state"), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "install_packages"), \
                    patch.object(setup, "install_security_tools"), \
                    patch.object(setup, "prepare_app_storage"), \
                    patch.object(setup, "wait_for_clock"), patch.object(setup, "configure_firewall"), \
                    patch.object(setup, "configure_ssh"), \
                    patch.object(setup, "public_ipv4", return_value="8.8.8.8"), \
                    patch.object(setup, "configure_dns"), \
                    patch.object(setup, "wait_for_dns", side_effect=RuntimeError("DNS failure")), \
                    patch.object(setup, "instance",
                                  return_value=("example.hvn.nz", "admin@example.com", None, None)), \
                    patch.object(setup.os, "chown"), patch.object(setup, "run"), \
                    patch.object(setup, "certbot") as certbot, patch.object(setup, "create_containers") as create:
                with self.assertRaisesRegex(RuntimeError, "DNS failure"):
                    setup.setup()
            certbot.assert_not_called()
            create.assert_not_called()
            self.assertFalse((root / "os-state/first-run-configured").exists())
            text = self.console.read_text()
            self.assertIn("Waiting for public DNS delegation (up to 30 minutes): FAILED", text)
            self.assertNotIn("Provisioning complete", text)

    def test_unsynchronized_clock_stops_startup(self):
        with patch.object(setup, "run", return_value=SimpleNamespace(stdout="no")), \
                patch.object(setup.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "clock did not synchronize"):
                setup.wait_for_clock()

    def test_public_ipv4_requires_exactly_one_global_address(self):
        def interfaces(*addresses):
            return SimpleNamespace(stdout=json.dumps([{"addr_info": [
                {"family": "inet", "local": address} for address in addresses]}]))
        with patch.object(setup, "run", return_value=interfaces("10.0.0.5", "8.8.8.8")):
            self.assertEqual(setup.public_ipv4(), "8.8.8.8")
        for addresses in (("10.0.0.5",), ("8.8.8.8", "9.9.9.9")):
            with self.subTest(addresses=addresses), patch.object(setup, "run", return_value=interfaces(*addresses)):
                with self.assertRaisesRegex(RuntimeError, "exactly one public IPv4"):
                    setup.public_ipv4()

    def test_zone_is_authoritative_with_wildcard_and_caa(self):
        zone = setup.zone_file("example.hvn.nz", "8.8.8.8")
        self.assertIn("@ SOA ns-example.hvn.nz. hostmaster.example.hvn.nz.", zone)
        self.assertIn("@ NS ns-example.hvn.nz.", zone)
        self.assertIn("@ A 8.8.8.8", zone)
        self.assertIn("* A 8.8.8.8", zone)
        self.assertIn('@ CAA 0 issuewild "letsencrypt.org"', zone)
        self.assertNotIn("AAAA", zone)

    def test_knot_only_accepts_localhost_tsig_challenge_updates(self):
        config = setup.knot_config("example.hvn.nz", "8.8.8.8")
        self.assertIn("listen: [ 8.8.8.8@53, 127.0.0.1@53 ]", config)
        for line in ("address: 127.0.0.1", "key: haven-acme", "update-type: TXT",
                     "update-owner-match: equal", "update-owner-name: [ _acme-challenge ]",
                     "global-module: mod-rrl/default", 'version: ""'):
            self.assertIn(line, config)
        self.assertNotIn("secret", config)

    def test_configure_dns_keeps_tsig_secret_restricted_and_waits_for_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "base/secrets").mkdir(parents=True)
            (root / "bootstrap").mkdir()
            answers = [SimpleNamespace(returncode=9, stdout=""), SimpleNamespace(returncode=0, stdout="8.8.8.8\n")]
            with patch.object(setup, "DNS", root / "bootstrap/dns"), patch.object(setup, "BASE", root / "base"), \
                    patch.object(setup, "KNOT_CONF", root / "knot.conf"), patch.object(setup, "SYSTEMD", root / "systemd"), \
                    patch.object(setup.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=0)), \
                    patch.object(setup.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=0)), \
                    patch.object(setup.os, "chown"), patch.object(setup, "run") as run, \
                    patch.object(setup.subprocess, "run", side_effect=answers), patch.object(setup.time, "sleep"):
                setup.configure_dns("example.hvn.nz", "8.8.8.8")
                key = (root / "bootstrap/dns/acme-tsig.conf").read_text()
                credentials = root / "base/secrets/rfc2136.ini"
                secret = credentials.read_text().split("dns_rfc2136_secret = ")[1].split()[0]
                self.assertIn(secret, key)
                self.assertNotIn(secret, (root / "knot.conf").read_text())
                self.assertEqual(credentials.stat().st_mode & 0o077, 0)
                self.assertEqual((root / "bootstrap/dns/acme-tsig.conf").stat().st_mode & 0o007, 0)
                self.assertIn("BindsTo=srv-haven-bootstrap.mount",
                              (root / "systemd/knot.service.d/haven.conf").read_text())
                self.assertIn(("systemctl", "restart", "knot.service"), [call.args for call in run.call_args_list])
                with self.assertRaisesRegex(RuntimeError, "already exists"):
                    setup.configure_dns("example.hvn.nz", "8.8.8.8")

    def resolv_conf(self, content):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "resolv.conf"
        path.write_text(content)
        return patch.object(setup, "RESOLV_CONF", path)

    def test_dns_waits_until_delegated_names_resolve_via_recursive_dns(self):
        answers = iter(["9.9.9.9\n", "8.8.8.8\n", "8.8.8.8\n"])
        queried = []

        def kdig(command, **kwargs):
            queried.append(command[-3])
            return SimpleNamespace(returncode=0, stdout=next(answers))

        conf = ("nameserver 127.0.0.1\nnameserver 8.8.8.8\nnameserver 127.0.0.53\n"
                "nameserver 2001:db8::1\nnameserver 108.61.10.10\nnameserver 108.61.10.10\n")
        # Hosts-file lookups must not be used: they can map the VM's own FQDN to 127.0.1.1.
        with self.resolv_conf(conf), \
                patch.object(setup.subprocess, "run", side_effect=kdig), \
                patch.object(setup.time, "sleep") as sleep:
            setup.wait_for_dns("example.hvn.nz", "8.8.8.8")
        sleep.assert_called_once_with(15)
        self.assertEqual(queried, ["@108.61.10.10"] * 3)

    def test_dns_check_requires_an_external_resolver(self):
        with self.resolv_conf("nameserver 127.0.0.53\nnameserver 8.8.8.8\n"), \
                patch.object(setup.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "no non-loopback IPv4 resolver"):
                setup.wait_for_dns("example.hvn.nz", "8.8.8.8")
        run.assert_not_called()

    def test_dns_timeout_stops_bootstrap(self):
        with self.resolv_conf("nameserver 108.61.10.10\n"), \
                patch.object(setup.time, "monotonic", side_effect=[0, 0, 1801]), \
                patch.object(setup.time, "sleep"), \
                patch.object(setup.subprocess, "run", return_value=SimpleNamespace(returncode=9, stdout="")):
            with self.assertRaisesRegex(RuntimeError, "did not resolve the delegated Haven zone"):
                setup.wait_for_dns("example.hvn.nz", "8.8.8.8")

    def test_http_only_redirects_haven_names(self):
        config = setup.nginx_config("example.hvn.nz")
        self.assertIn("server_name example.hvn.nz *.example.hvn.nz;\n        return 301 https://$host$request_uri;", config)
        self.assertNotIn("acme-challenge", config)
        self.assertIn("include /etc/nginx/apps/*.conf;", config)

    def test_controller_endpoints_are_read_only_and_claim_code_is_deny_by_default(self):
        config = setup.nginx_config("example.hvn.nz")
        status = config.split("location = /_haven/pilot/status {", 1)[1].split("\n        }", 1)[0]
        claim_code = config.split("location = /_haven/pilot/claim-code {", 1)[1].split("\n        }", 1)[0]
        self.assertIn("limit_except GET { deny all; }", status)
        self.assertIn("access_log off;", status)
        self.assertIn("deny all;", claim_code)
        self.assertNotIn("allow ", claim_code)
        self.assertIn("access_log off;", claim_code)
        self.assertIn("proxy_buffering off;", claim_code)
        self.assertNotIn("ssl_verify_client", config)
        self.assertIn("X-Real-IP $remote_addr", claim_code)

        restricted = setup.nginx_config("example.hvn.nz", "8.8.8.8", True)
        claim_code = restricted.split("location = /_haven/pilot/claim-code {", 1)[1].split("\n        }", 1)[0]
        self.assertIn("allow 8.8.8.8;", claim_code)
        self.assertIn("deny all;", claim_code)
        self.assertIn("ssl_verify_client optional;", restricted)
        self.assertIn("if ($ssl_client_verify != SUCCESS) { return 403; }", claim_code)
        with self.assertRaisesRegex(RuntimeError, "controller egress"):
            setup.nginx_config("example.hvn.nz", "127.0.0.1", True)
        with self.assertRaisesRegex(RuntimeError, "requires a client certificate"):
            setup.nginx_config("example.hvn.nz", "8.8.8.8")

    def test_instance_requires_valid_client_certificate_for_egress_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "instance.json"
            config = {"hostname": "example.hvn.nz", "acme_email": "a@b.nz",
                      "controller_egress_ipv4": "8.8.8.8",
                      "controller_client_certificate": CLIENT_CERT}
            path.write_text(json.dumps(config))
            with patch.object(setup, "INSTANCE", path):
                self.assertEqual(setup.instance(), (
                    "example.hvn.nz", "a@b.nz", "8.8.8.8", CLIENT_CERT))
            del config["controller_client_certificate"]
            path.write_text(json.dumps(config))
            with patch.object(setup, "INSTANCE", path):
                with self.assertRaisesRegex(RuntimeError, "requires a client certificate"):
                    setup.instance()

    def test_controller_progress_is_bounded_and_root_only(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(setup, "BASE", Path(directory)):
            setup.report_controller_progress("storage_verified")
            path = Path(directory) / "state/claim/controller-progress"
            self.assertEqual(path.read_text(), "storage_verified\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(RuntimeError, "invalid controller progress"):
                setup.report_controller_progress("raw error text")

    def test_first_run_container_trusts_only_nginx_and_mounts_public_host_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "secrets").mkdir()
            (root / "state").mkdir()
            host_key = root / "ssh_host_ed25519_key.pub"
            host_key.write_text("ssh-ed25519 AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= test\n")
            created = []
            with patch.object(setup, "BASE", root), patch.object(setup, "SACRED", root / "sacred"), \
                    patch.object(setup, "SSH_HOST_KEY", host_key), \
                    patch.object(setup, "bootstrap_password_hash", return_value="hash"), \
                    patch.object(setup, "docker_create", side_effect=lambda name, *args: created.append((name, args))), \
                    patch.object(setup, "run", return_value=SimpleNamespace(stdout="172.18.0.2\n")):
                setup.create_containers("example.hvn.nz", "8.8.8.8", True)
            names = [name for name, _ in created]
            self.assertLess(names.index("haven-nginx"), names.index("haven-first-run"))
            args = created[names.index("haven-first-run")][1]
            self.assertIn("HAVEN_NGINX_IP=172.18.0.2", args)
            self.assertIn("HAVEN_CONTROLLER_EGRESS_IPV4=8.8.8.8", args)
            nginx_args = created[names.index("haven-nginx")][1]
            self.assertIn(
                "type=bind,src=" + str(root / "config/pilot-controller-client.crt")
                + ",dst=/etc/nginx/pilot-controller-client.crt,readonly",
                nginx_args)
            self.assertIn("type=bind,src=" + str(host_key)
                          + ",dst=/app/ssh_host_ed25519_key.pub,readonly", args)

    def test_service_gates_start_and_stops_containers_on_failure(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(setup, "SYSTEMD", Path(directory)):
            setup.unit_files()
            unit = (Path(directory) / "haven-pilot.service").read_text()
            renewal = (Path(directory) / "haven-cert-renew.service").read_text()
            installer = (Path(directory) / "haven-install.service").read_text()
            listener = (Path(directory) / "haven-install.socket").read_text()
        self.assertIn("BindsTo=docker.service srv-haven-bootstrap.mount srv-haven-sacred.mount", unit)
        self.assertIn("--verify-mount", unit)
        self.assertIn("--verify-sacred-mount", unit)
        self.assertIn("ExecStopPost=", unit)
        self.assertIn("is-active --quiet haven-pilot.service\nExecStartPre=/usr/bin/systemctl is-active --quiet knot.service", renewal)
        self.assertNotIn("Requires=haven-pilot.service", renewal)
        self.assertIn("Requires=haven-install.socket", unit)
        self.assertIn("--verify-sacred-mount", installer)
        self.assertIn("haven-install.py", installer)
        self.assertIn("DirectoryMode=0700", listener)
        self.assertIn("ListenStream=/run/haven-install/http.sock", listener)

    def test_install_route_requires_claim_and_authentik(self):
        config = setup.nginx_config("example.hvn.nz")
        location = config.split("location /install/ {", 1)[1].split("\n        }", 1)[0]
        self.assertIn("if (!-f /var/www/claim/complete.html) { return 404; }", location)
        self.assertIn("auth_request /outpost.goauthentik.io/auth/nginx;", location)
        self.assertIn("error_page 401 = @authentik_signin;", location)
        self.assertIn("proxy_pass http://unix:/run/haven-install.sock;", location)

    def test_initial_claim_waits_for_healthy_trusted_https(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first-run-configured").touch()
            module = SimpleNamespace(initialize=unittest.mock.Mock(), state=unittest.mock.Mock(),
                                     remove_claim_code=unittest.mock.Mock())
            command = unittest.mock.Mock(return_value=SimpleNamespace(returncode=0))
            with patch.object(setup, "STATE", root), patch.object(setup, "BASE", root), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "wait_for_clock"),                     patch.object(setup, "instance",
                                                                     return_value=("example.hvn.nz", "a@b.nz", None, None)), \
                    patch.object(setup, "wait_for_authentik"), \
                    patch.object(setup, "wait_for_homepage"), \
                    patch.object(setup, "claim_module", return_value=module), \
                    patch.object(setup, "run") as run, patch.object(setup.subprocess, "run", command):
                setup.start()
            self.assertTrue(any("haven-first-run" in call.args for call in run.call_args_list))
            self.assertEqual(command.call_count, 2)
            module.remove_claim_code.assert_called_once_with(root / "state/claim/claim.sqlite3")
            module.initialize.assert_called_once_with(root / "state/claim/claim.sqlite3", Path("/dev/console"))
            self.assertIn("Verifying trusted HTTPS (up to 2 minutes): complete",
                          self.console.read_text())

    def test_unhealthy_https_never_generates_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first-run-configured").touch()
            module = SimpleNamespace(initialize=unittest.mock.Mock(), state=unittest.mock.Mock(),
                                     remove_claim_code=unittest.mock.Mock())
            def probe(args, **kwargs):
                return SimpleNamespace(returncode=0 if args[0] == "docker" else 1)
            with patch.object(setup, "STATE", root), patch.object(setup, "BASE", root), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "wait_for_clock"),                     patch.object(setup, "instance",
                                                                     return_value=("example.hvn.nz", "a@b.nz", None, None)), \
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
                                     remove_claim_code=unittest.mock.Mock(),
                                     write_completed=unittest.mock.Mock())
            with patch.object(setup, "STATE", root), patch.object(setup, "BASE", root), \
                    patch.object(setup, "verify_disks"), patch.object(setup, "wait_for_clock"),                     patch.object(setup, "instance",
                                                                     return_value=("example.hvn.nz", "a@b.nz", None, None)), \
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
        self.assertEqual(run.call_args_list, [unittest.mock.call("systemctl", "is-active", "--quiet", unit)
                                              for unit in ("haven-pilot.service", "knot.service")])


if __name__ == "__main__":
    unittest.main()
