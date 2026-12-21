import http.client
from contextlib import closing
import importlib.util
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
from pathlib import Path
from unittest.mock import patch


guest = Path(__file__).parent.parent / "guest"
spec = importlib.util.spec_from_file_location("haven_install", guest / "haven-install.py")
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
spec = importlib.util.spec_from_file_location("install_setup", guest / "setup-first-run.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("test.hvn.nz", timeout=5)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for key, value in (("SACRED", self.root / "sacred"), ("SCRIPTS", self.root / "scripts"),
                           ("RECIPES", guest / "apps")):
            patcher = patch.object(web.app, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / "scripts").mkdir()
        ready = patch.object(web.app, "require_ready")
        ready.start()
        self.addCleanup(ready.stop)
        # Job files are written root-owned; tests do not run as root.
        chown = patch.object(web.app.os, "fchown")
        chown.start()
        self.addCleanup(chown.stop)
        self.installer = web.Installer(self.root / "jobs")
        self.server = web.Server(str(self.root / "http.sock"), web.Handler)
        self.server.hostname = "test.hvn.nz"
        self.server.installer = self.installer
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method="GET", body=None, **headers):
        headers = {"Host": "test.hvn.nz", **headers}
        if body is not None:
            body = urllib.parse.urlencode(body)
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        with closing(UnixConnection(self.root / "http.sock")) as connection:
            connection.request(method, "/install/", body=body, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()

    def submit(self, name="filestash", **headers):
        headers.setdefault("Origin", "https://test.hvn.nz")
        return self.request("POST", {"app": name, "csrf": self.installer.token}, **headers)

    def test_page_has_confirmation_and_get_never_installs(self):
        with patch.object(self.installer, "start") as start:
            code, headers, page = self.request()
        self.assertEqual(code, 200)
        self.assertIn('method="post"', page)
        self.assertIn('name="csrf"', page)
        self.assertIn("Filestash", page)
        self.assertIn("no-store", headers["Cache-Control"])
        start.assert_not_called()

    def test_rejects_forged_requests_and_unknown_apps(self):
        with patch.object(web.subprocess, "run") as run:
            self.assertEqual(self.submit(Origin="https://evil.example")[0], 403)
            self.assertEqual(self.request("POST", {"app": "filestash", "csrf": "wrong"},
                                          Origin="https://test.hvn.nz")[0], 403)
            for name in ("unknown", "filestash;touch /tmp/injected", "../filestash"):
                self.assertEqual(self.submit(name)[0], 400)
            self.assertEqual(self.submit(Host="evil.example")[0], 400)
            self.assertEqual(self.request("POST", {"app": "filestash", "csrf": self.installer.token})[0], 403)
        run.assert_not_called()

    def test_claim_required_for_page_and_install(self):
        with patch.object(web.app, "require_ready", side_effect=web.app.AppError("not ready")), \
                patch.object(web.subprocess, "run") as run:
            self.assertEqual(self.request()[0], 503)
            self.assertEqual(self.submit()[0], 503)
        run.assert_not_called()

    def test_duplicate_submission_is_rejected_while_job_runs(self):
        with patch.object(web.threading, "Thread") as thread:
            self.assertEqual(self.submit()[0], 303)
            self.assertEqual(self.submit()[0], 400)
            self.assertEqual(self.submit("openwebui")[0], 400)
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs["args"], ("filestash",))
        self.assertEqual(json.loads((self.root / "jobs/filestash.json").read_text())["status"], "running")
        self.assertIn('http-equiv="refresh"', self.request()[2])

    def test_existing_install_is_not_redeployed(self):
        path = web.app.record_path("filestash")
        path.parent.mkdir(parents=True)
        path.write_text('{"published": true}')
        with patch.object(web.threading, "Thread") as thread:
            self.assertEqual(self.submit()[0], 400)
            self.assertIn("installed", self.request()[2])
        thread.assert_not_called()
        path.write_text('{"published": false}')
        self.assertIn("incomplete", self.request()[2])

    def test_configuration_errors_are_reported(self):
        with patch.object(web.app, "recipe", side_effect=web.app.AppError("invalid recipe")):
            code, _, page = self.request()
        self.assertEqual(code, 503)
        self.assertIn("Could not load applications", page)

    def test_service_requires_systemd_socket_activation(self):
        with patch.dict(web.os.environ, {"LISTEN_PID": "0", "LISTEN_FDS": "1"}), \
                patch.object(web.os, "umask"):
            with self.assertRaisesRegex(RuntimeError, "socket-activated"):
                web.main()

    def test_service_uses_inherited_socket(self):
        with patch.dict(web.os.environ, {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}), \
                patch.object(web.os, "umask"), \
                patch.object(web, "Server") as server, \
                patch.object(web.socket, "socket") as inherited, \
                patch.object(web.app, "hostname", return_value="test.hvn.nz"), \
                patch.object(web, "Installer") as installer:
            web.main()
        inherited.assert_called_once_with(fileno=3)
        instance = server.return_value.__enter__.return_value
        self.assertEqual(instance.hostname, "test.hvn.nz")
        self.assertEqual(instance.installer, installer.return_value)
        instance.serve_forever.assert_called_once()

    def test_real_background_process_and_durable_success_failure(self):
        script = self.root / "scripts/haven-app.py"
        for exit_code, expected in ((0, "complete"), (1, "failed")):
            with self.subTest(exit_code=exit_code):
                script.write_text(f"import sys\nprint(sys.argv[1:])\nsys.exit({exit_code})\n")
                original = web.threading.Thread
                workers = []

                def launch(*args, **kwargs):
                    worker = original(*args, **kwargs)
                    workers.append(worker)
                    return worker

                with patch.object(web.threading, "Thread", side_effect=launch):
                    code, headers, _ = self.submit()
                self.assertEqual(code, 303)
                self.assertEqual(headers["Location"], "/install/")
                workers[0].join(timeout=5)
                self.assertFalse(workers[0].is_alive())
                job = json.loads((self.root / "jobs/filestash.json").read_text())
                self.assertEqual(job["status"], expected)
                self.assertEqual((self.root / "jobs/filestash.log").read_text().strip(),
                                 "['install', 'filestash']")
                self.assertEqual((self.root / "jobs/filestash.log").stat().st_mode & 0o777, 0o600)
                restored = web.Installer(self.root / "jobs")
                self.assertEqual(restored.jobs["filestash"]["status"], expected)
                self.assertIsNone(self.installer.active)

    def test_restart_marks_unfinished_job_interrupted(self):
        (self.root / "jobs/filestash.json").write_text('{"status":"running"}')
        restored = web.Installer(self.root / "jobs")
        self.assertEqual(restored.jobs["filestash"]["status"], "interrupted")
        self.assertIn("interrupted", restored.page())
        self.assertNotIn('http-equiv="refresh"', restored.page())

    def test_oversize_or_duplicate_form_fields_are_rejected(self):
        with closing(UnixConnection(self.root / "http.sock")) as connection:
            connection.request("POST", "/install/", "a" * 1025,
                               {"Host": "test.hvn.nz", "Origin": "https://test.hvn.nz",
                                "Content-Type": "application/x-www-form-urlencoded"})
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
        with closing(UnixConnection(self.root / "http.sock")) as connection:
            connection.request("POST", "/install/", "app=filestash&app=openwebui&csrf=x",
                               {"Host": "test.hvn.nz", "Origin": "https://test.hvn.nz",
                                "Content-Type": "application/x-www-form-urlencoded"})
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()

    def reset(self, confirm=web.RESET_CONFIRMATION):
        return self.request("POST", {"csrf": self.installer.token, "action": web.RESET, "confirm": confirm},
                            Origin="https://test.hvn.nz")

    def test_dev_reset_requires_confirmation_and_blocks_installs(self):
        (self.root / "jobs/filestash.json").write_text('{"status": "failed"}')
        self.installer.jobs["filestash"] = {"status": "failed"}
        self.assertIn('name="confirm"', self.request()[2])
        with patch.object(web.threading, "Thread") as thread:
            self.assertEqual(self.reset("no")[0], 400)
            self.assertEqual(self.reset()[0], 303)
            self.assertEqual(self.submit()[0], 400)
            self.assertEqual(self.reset()[0], 400)
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs["args"], (web.RESET,))
        self.assertFalse((self.root / "jobs/filestash.json").exists())
        page = self.request()[2]
        self.assertIn("Development reset", page)
        self.assertIn('http-equiv="refresh"', page)
        self.assertNotIn("<form", page)

    def test_dev_reset_runs_haven_app_and_restarts_installer(self):
        (self.root / "scripts/haven-app.py").write_text("import sys\nprint(sys.argv[1:])\n")
        restarted = []
        self.installer.restart = lambda: restarted.append(True)
        self.installer.active = web.RESET
        self.installer.execute(web.RESET)
        self.assertEqual((self.root / "jobs/dev-reset.log").read_text().strip(), "['dev-reset']")
        self.assertEqual(json.loads((self.root / "jobs/dev-reset.json").read_text())["status"], "complete")
        self.assertEqual(restarted, [True])
        self.assertIn("Last reset: complete", self.request()[2])

    @unittest.skipUnless(os.environ.get("HAVEN_CONTAINER_TESTS") == "1",
                         "container integration is opt-in")
    def test_nginx_auth_gate_and_socket_mount_in_real_container(self):
        def command(*args):
            return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()

        def cleanup(*args):
            subprocess.run(["docker", *args], check=True, capture_output=True)

        name = "haven-install-test-" + uuid.uuid4().hex[:12]
        network, nginx, auth = name + "-net", name + "-nginx", name + "-auth"
        command("docker", "network", "create", network)
        self.addCleanup(cleanup, "network", "rm", network)
        auth_stub = """
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204 if self.headers.get('Cookie') == 'authorized=yes' else 401)
        self.end_headers()
HTTPServer(('0.0.0.0', 9000), Handler).serve_forever()
"""
        command("docker", "run", "-d", "--name", auth, "--network", network,
                "--network-alias", "haven-authentik-server", setup.PYTHON, "python", "-c", auth_stub)
        self.addCleanup(cleanup, "rm", "-f", auth)
        cert = self.root / "cert/live/test.hvn.nz"
        cert.mkdir(parents=True)
        command("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-keyout", str(cert / "privkey.pem"), "-out", str(cert / "fullchain.pem"),
                "-subj", "/CN=test.hvn.nz", "-addext", "subjectAltName=DNS:test.hvn.nz")
        (self.root / "nginx.conf").write_text(setup.nginx_config("test.hvn.nz"))
        claim = self.root / "claim"
        claim.mkdir(mode=0o755)
        self.root.chmod(0o700)
        (self.root / "http.sock").chmod(0o666)
        command("docker", "run", "-d", "--name", nginx, "--network", network,
                "--mount", setup.mount(self.root / "http.sock", "/run/haven-install.sock", True),
                "--mount", setup.mount(self.root / "nginx.conf", "/etc/nginx/nginx.conf", True),
                "--mount", setup.mount(self.root / "cert", "/etc/letsencrypt", True),
                "--mount", setup.mount(claim, "/var/www/claim", True), setup.NGINX)
        self.addCleanup(cleanup, "rm", "-f", nginx)
        command("docker", "exec", nginx, "nginx", "-t")
        curl = ["docker", "exec", nginx, "curl", "--silent", "--show-error", "--noproxy", "*",
                "--max-time", "10", "--cacert", "/etc/letsencrypt/live/test.hvn.nz/fullchain.pem",
                "--resolve", "test.hvn.nz:443:127.0.0.1"]
        url = "https://test.hvn.nz/install/"
        self.assertEqual(command(*curl, "-o", "/dev/null", "-w", "%{http_code}", url), "404")
        (claim / "complete.html").touch()
        code = ""
        for _ in range(15):
            code = command(*curl, "-o", "/dev/null", "-w", "%{http_code}", url)
            if code == "302":
                break
            time.sleep(1)
        self.assertEqual(code, "302")
        page = command(*curl, "-H", "Cookie: authorized=yes", url)
        self.assertIn("Install Haven apps", page)
        self.assertIn("Filestash", page)
        (self.root / "scripts/haven-app.py").write_text("print('fake install complete')\n")
        fields = urllib.parse.urlencode({"app": "filestash", "csrf": self.installer.token})
        self.assertEqual(command(*curl, "-o", "/dev/null", "-w", "%{http_code}",
                                 "-H", "Cookie: authorized=yes", "-H", "Origin: https://evil.example",
                                 "--data", fields, url), "403")
        self.assertEqual(command(*curl, "-o", "/dev/null", "-w", "%{http_code}",
                                 "-H", "Cookie: authorized=yes", "-H", "Origin: https://test.hvn.nz",
                                 "--data", fields, url), "303")
        for _ in range(50):
            with self.installer.lock:
                if self.installer.active is None:
                    break
            time.sleep(0.1)
        self.assertEqual(self.installer.jobs["filestash"]["status"], "complete")


if __name__ == "__main__":
    unittest.main()
