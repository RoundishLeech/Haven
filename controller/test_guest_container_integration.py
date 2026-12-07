"""Opt-in local container integration test; no public ports or real credentials."""

import importlib.util
import os
import secrets
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


guest = Path(__file__).parent.parent / "guest"


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, guest / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup = load("setup_first_run_integration", "setup-first-run.py")
first_run = load("first_run_integration", "first-run.py")


@unittest.skipUnless(os.environ.get("HAVEN_CONTAINER_TESTS") == "1", "container integration is opt-in")
class ContainerIntegrationTests(unittest.TestCase):
    def command(self, *args, **kwargs):
        return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout.strip()

    def cleanup_docker(self, *args):
        subprocess.run(["docker", *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def test_https_claim_acme_path_and_missing_upstream(self):
        name = "haven-test-" + uuid.uuid4().hex[:12]
        nginx, app, network, image = name + "-nginx", name + "-app", name + "-net", name + ":pilot"
        hostname = "test.hvn.nz"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "context").mkdir()
            (root / "context/first-run.py").write_text((guest / "first-run.py").read_text())
            (root / "context/Dockerfile").write_text(
                f"FROM {setup.PYTHON}\n"
                "RUN apt-get update && apt-get install -y --no-install-recommends openssh-client openssl\n"
                'COPY first-run.py /app/first-run.py\nCMD ["python", "/app/first-run.py"]\n')
            self.command("docker", "build", "-t", image, str(root / "context"))
            self.addCleanup(self.cleanup_docker, "image", "rm", image)
            self.command("docker", "network", "create", network)
            self.addCleanup(self.cleanup_docker, "network", "rm", network)
            certdir = root / "letsencrypt/live" / hostname
            certdir.mkdir(parents=True)
            self.command("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                         "-keyout", str(certdir / "privkey.pem"), "-out", str(certdir / "fullchain.pem"),
                         "-subj", "/CN=" + hostname, "-addext",
                         "subjectAltName=DNS:" + hostname + ",DNS:auth." + hostname)
            (root / "nginx.conf").write_text(setup.nginx_config(hostname, True))
            state, data = root / "state", root / "data"
            state.mkdir(mode=0o755)
            data.mkdir()
            webroot = root / "webroot"
            challenge = webroot / ".well-known/acme-challenge"
            challenge.mkdir(parents=True)
            webroot.chmod(0o755)
            (challenge / "token").write_text("challenge")
            self.command("docker", "run", "-d", "--name", nginx, "--network", network,
                         "-p", "127.0.0.1::80", "-p", "127.0.0.1::443",
                         "--mount", setup.mount(root / "nginx.conf", "/etc/nginx/nginx.conf", True),
                         "--mount", setup.mount(webroot, "/var/www/acme", True),
                         "--mount", setup.mount(state, "/var/www/claim", True),
                         "--mount", setup.mount(root / "letsencrypt", "/etc/letsencrypt", True),
                         setup.NGINX)
            self.addCleanup(self.cleanup_docker, "rm", "-f", nginx)
            try:
                http_port = self.command("docker", "port", nginx, "80/tcp").rsplit(":", 1)[1]
                https_port = self.command("docker", "port", nginx, "443/tcp").rsplit(":", 1)[1]
            except subprocess.CalledProcessError:
                logs = subprocess.run(["docker", "logs", nginx], text=True, capture_output=True)
                self.fail(f"NGINX failed to start:\n{logs.stdout}\n{logs.stderr}")
            try:
                setup.wait_for_acme_webroot(webroot, port=int(http_port), timeout=10)
            except RuntimeError as error:
                logs = subprocess.run(["docker", "logs", nginx], text=True, capture_output=True)
                probe = subprocess.run(["curl", "--noproxy", "*", "-v", "--max-time", "3",
                                        f"http://127.0.0.1:{http_port}/.well-known/acme-challenge/token"],
                                       text=True, capture_output=True)
                top = subprocess.run(["docker", "top", nginx], text=True, capture_output=True)
                self.fail(f"{error}\n{logs.stdout}\n{logs.stderr}\n{probe.stderr}\n{top.stdout}")
            challenge_result = self.command("curl", "--fail", "--silent", "--noproxy", "*",
                                            f"http://127.0.0.1:{http_port}/.well-known/acme-challenge/token")
            self.assertEqual(challenge_result, "challenge")
            curl = ["curl", "--silent", "--show-error", "--noproxy", "*",
                    "--cacert", str(certdir / "fullchain.pem"),
                    "--resolve", f"{hostname}:{https_port}:127.0.0.1"]
            url = f"https://{hostname}:{https_port}/"
            auth_curl = ["curl", "--silent", "--show-error", "--noproxy", "*",
                         "--cacert", str(certdir / "fullchain.pem"),
                         "--resolve", f"auth.{hostname}:{https_port}:127.0.0.1"]
            auth_url = f"https://auth.{hostname}:{https_port}/"
            self.assertEqual(self.command(*auth_curl, "-o", "/dev/null", "-w", "%{http_code}", auth_url), "404")
            self.assertEqual(self.command(*curl, "-o", "/dev/null", "-w", "%{http_code}", url), "502")
            self.command("docker", "run", "-d", "--name", app, "--network", network,
                         "--network-alias", "haven-first-run", "--read-only",
                         "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m", "--cap-drop", "ALL",
                         "--security-opt", "no-new-privileges", "-e", "HAVEN_HOSTNAME=" + hostname,
                         "--mount", setup.mount(state, "/state"), "--mount", setup.mount(data, "/sacred"), image)
            self.addCleanup(self.cleanup_docker, "rm", "-f", app)
            console = root / "console"
            console.touch()
            with patch.object(first_run.secrets, "randbelow", return_value=123):
                first_run.initialize(state / "claim.sqlite3", console)
            for attempt in range(20):
                code = self.command(*curl, "-o", "/dev/null", "-w", "%{http_code}", url)
                if code == "200":
                    break
                time.sleep(1)
            self.assertEqual(code, "200")
            result = self.command(*curl, "-o", "/dev/null", "-w", "%{http_code}",
                                  "-H", f"Origin: https://{hostname}",
                                  "--data", "code=99999&first_name=Test&surname=User&preferred_first_name="
                                  "&external_email=test%40example.com&external_mobile=&username=owner"
                                  "&password=disposable-test-password&confirmation=disposable-test-password", url)
            self.assertEqual(result, "403")
            self.assertEqual(first_run.state(state / "claim.sqlite3"), "open")
            first_run.write_completed(state)
            self.assertEqual(self.command(*curl, "-o", "/dev/null", "-w", "%{http_code}", url), "302")
            self.assertIn(self.command(*auth_curl, "--max-time", "15", "-o", "/dev/null", "-w",
                                       "%{http_code}", auth_url), ("502", "504"))

    def test_authentik_and_postgresql_start_without_published_ports(self):
        name = "haven-test-" + uuid.uuid4().hex[:12]
        network, postgres, server, worker = (name + "-net", name + "-db", name + "-server", name + "-worker")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("postgres", "media", "templates"):
                (root / directory).mkdir(mode=0o700)
            for directory in ("media", "templates"):
                os.chown(root / directory, 1000, 1000)
            password = secrets.token_urlsafe(36)
            token = secrets.token_urlsafe(48)
            env = root / "authentik.env"
            env.write_text("POSTGRES_USER=authentik\nPOSTGRES_DB=authentik\n"
                           f"POSTGRES_PASSWORD={password}\nAUTHENTIK_POSTGRESQL__HOST=haven-postgresql\n"
                           "AUTHENTIK_POSTGRESQL__USER=authentik\nAUTHENTIK_POSTGRESQL__NAME=authentik\n"
                           f"AUTHENTIK_POSTGRESQL__PASSWORD={password}\n"
                           f"AUTHENTIK_SECRET_KEY={secrets.token_urlsafe(64)}\n"
                           "AUTHENTIK_WEB__BASE_URL=https://auth.test.hvn.nz\n")
            env.chmod(0o600)
            worker_env = root / "worker.env"
            worker_env.write_text(env.read_text() + f"AUTHENTIK_BOOTSTRAP_TOKEN={token}\n"
                                  f"AUTHENTIK_BOOTSTRAP_PASSWORD_HASH={setup.bootstrap_password_hash()}\n")
            worker_env.chmod(0o600)
            token_dir = root / "token"
            token_dir.mkdir()
            (token_dir / "token").write_text(token)
            self.command("docker", "network", "create", network)
            self.addCleanup(self.cleanup_docker, "network", "rm", network)
            self.command("docker", "run", "-d", "--name", postgres, "--network", network,
                         "--network-alias", "haven-postgresql", "--env-file", str(env), "--mount",
                         setup.mount(root / "postgres", "/var/lib/postgresql/data"), setup.POSTGRES)
            self.addCleanup(self.cleanup_docker, "rm", "-f", postgres)
            for _ in range(60):
                result = subprocess.run(["docker", "exec", postgres, "pg_isready", "-U", "authentik",
                                         "-d", "authentik"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if result.returncode == 0:
                    break
                time.sleep(2)
            else:
                self.fail("PostgreSQL did not become ready")
            for container, role in ((server, "server"), (worker, "worker")):
                self.command("docker", "run", "-d", "--name", container, "--network", network,
                             "--network-alias", "haven-authentik-server" if role == "server" else "haven-authentik-worker",
                             "--env-file", str(worker_env if role == "worker" else env),
                             "--mount", setup.mount(root / "media", "/media"),
                             "--mount", setup.mount(root / "templates", "/templates"),
                             setup.AUTHENTIK, role)
                self.addCleanup(self.cleanup_docker, "rm", "-f", container)
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                statuses = [self.command("docker", "inspect", "-f", "{{.State.Health.Status}}", container)
                            for container in (server, worker)]
                if statuses == ["healthy", "healthy"]:
                    break
                time.sleep(5)
            self.assertEqual(statuses, ["healthy", "healthy"])
            for container in (postgres, server, worker):
                self.assertEqual(self.command("docker", "port", container), "")
            self.command("docker", "stop", worker)
            self.command("docker", "rm", worker)
            self.command("docker", "run", "-d", "--name", worker, "--network", network,
                         "--env-file", str(env), "--mount", setup.mount(root / "media", "/media"),
                         "--mount", setup.mount(root / "templates", "/templates"),
                         setup.AUTHENTIK, "worker")
            worker_env.unlink()
            self.command("docker", "run", "--rm", "--network", network,
                         "-e", "HAVEN_HOSTNAME=test.hvn.nz",
                         "--mount", setup.mount(guest / "first-run.py", "/app/first-run.py", True),
                         "--mount", setup.mount(token_dir, "/run/haven-bootstrap"),
                         setup.PYTHON, "python", "-c",
                         "import importlib.util; s=importlib.util.spec_from_file_location('f','/app/first-run.py'); "
                         "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                         "m.provision_owner({'first_name':'Test','surname':'User','external_email':'test@example.com'},"
                         "'test-owner','disposable-test-password')")
            self.assertFalse((token_dir / "token").exists())
            self.command("docker", "restart", worker)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                if self.command("docker", "inspect", "-f", "{{.State.Health.Status}}", worker) == "healthy":
                    break
                time.sleep(2)
            else:
                self.fail("Authentik worker did not recover after restart")
            login_check = """
import http.client, http.cookies, json, sys
token = sys.stdin.read()
cookies = {}
def request(method, path, body=None, authorization=None):
    headers = {"Host": "auth.test.hvn.nz", "X-Forwarded-Proto": "https",
               "Origin": "https://auth.test.hvn.nz", "Content-Type": "application/json",
               "Cookie": "; ".join(k + "=" + v for k, v in cookies.items())}
    if "authentik_csrf" in cookies:
        headers["X-CSRFToken"] = cookies["authentik_csrf"]
    if authorization:
        headers["Authorization"] = "Bearer " + authorization
    conn = http.client.HTTPConnection("haven-authentik-server", 9000, timeout=30)
    conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    response = conn.getresponse()
    content = response.read()
    for key, value in response.getheaders():
        if key.lower() == "set-cookie":
            jar = http.cookies.SimpleCookie()
            jar.load(value)
            cookies.update({k: v.value for k, v in jar.items()})
    return response.status, json.loads(content) if content else {"location": response.getheader("Location")}
status, _ = request("GET", "/api/v3/core/users/me/", authorization=token)
assert status in (401, 403), status
flow = "/api/v3/flows/executor/default-authentication-flow/"
status, data = request("GET", flow)
assert status == 200 and data["component"] == "ak-stage-identification", (status, data)
status, data = request("POST", flow, {"uid_field": "test-owner"})
identification = (status, data)
if status == 302:
    status, data = request("GET", flow)
assert status == 200 and data["component"] == "ak-stage-password", (status, data)
status, data = request("POST", flow, {"password": "disposable-test-password"})
password_result = (status, data)
assert status in (200, 302), (status, data)
for _ in range(8):
    status, data = request("GET", flow)
    flow_result = (status, data)
    status, data = request("GET", "/api/v3/core/users/me/")
    if status == 200 and data["user"]["username"] == "test-owner":
        break
else:
    raise AssertionError((status, data, identification, password_result, flow_result, list(cookies)))
"""
            try:
                self.command("docker", "run", "--rm", "-i", "--network", network,
                             setup.PYTHON, "python", "-c", login_check, input=token)
            except subprocess.CalledProcessError as error:
                self.fail(error.stderr)


if __name__ == "__main__":
    unittest.main()
