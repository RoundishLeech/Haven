"""Opt-in local container integration test; no public ports or real credentials."""

import importlib.util
import json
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
haven_app = load("haven_app_integration", "haven-app.py")


@unittest.skipUnless(os.environ.get("HAVEN_CONTAINER_TESTS") == "1", "container integration is opt-in")
class ContainerIntegrationTests(unittest.TestCase):
    def command(self, *args, **kwargs):
        return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout.strip()

    def cleanup_docker(self, *args):
        subprocess.run(["docker", *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def test_https_claim_http_redirect_and_missing_upstream(self):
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
                         "subjectAltName=DNS:" + hostname + ",DNS:*." + hostname)
            (root / "nginx.conf").write_text(setup.nginx_config(hostname))
            state, data = root / "state", root / "data"
            state.mkdir(mode=0o755)
            data.mkdir()
            self.command("docker", "run", "-d", "--name", nginx, "--network", network,
                         "--mount", setup.mount(root / "nginx.conf", "/etc/nginx/nginx.conf", True),
                         "--mount", setup.mount(state, "/var/www/claim", True),
                         "--mount", setup.mount(root / "letsencrypt", "/etc/letsencrypt", True),
                         setup.NGINX)
            self.addCleanup(self.cleanup_docker, "rm", "-f", nginx)
            plain = ["docker", "exec", nginx, "curl", "--silent", "--noproxy", "*", "-o", "/dev/null",
                     "-w", "%{http_code} %{redirect_url}"]
            self.assertEqual(self.command(*plain, "-H", "Host: app." + hostname, "http://127.0.0.1/x?y=1"),
                             f"301 https://app.{hostname}/x?y=1")
            self.assertEqual(self.command(*plain, "-H", "Host: other.example", "http://127.0.0.1/"), "404")
            curl = ["docker", "exec", nginx, "curl", "--silent", "--show-error", "--noproxy", "*",
                    "--cacert", f"/etc/letsencrypt/live/{hostname}/fullchain.pem",
                    "--resolve", f"{hostname}:443:127.0.0.1"]
            url = f"https://{hostname}/"
            auth_curl = ["docker", "exec", nginx, "curl", "--silent", "--show-error", "--noproxy", "*",
                         "--cacert", f"/etc/letsencrypt/live/{hostname}/fullchain.pem",
                         "--resolve", f"auth.{hostname}:443:127.0.0.1"]
            auth_url = f"https://auth.{hostname}/"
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
            self.assertEqual(self.command(*curl, "-o", "/dev/null", "-w", "%{http_code}", url), "500")
            self.assertIn(self.command(*auth_curl, "--max-time", "15", "-o", "/dev/null", "-w",
                                       "%{http_code}", auth_url), ("502", "504"))
            auth_stub = """
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204 if 'authorized=yes' in self.headers.get('Cookie', '') else 401)
        self.end_headers()
HTTPServer(('0.0.0.0', 9000), Handler).serve_forever()
"""
            auth, homepage = name + "-auth", name + "-homepage"
            self.command("docker", "run", "-d", "--name", auth, "--network", network,
                         "--network-alias", "haven-authentik-server", setup.PYTHON, "python", "-c", auth_stub)
            self.addCleanup(self.cleanup_docker, "rm", "-f", auth)
            config = root / "homepage"
            config.mkdir(mode=0o700)
            os.chown(config, 1000, 1000)
            self.command("docker", "run", "-d", "--name", homepage, "--network", network,
                         "--network-alias", "haven-homepage", "--user", "1000:1000",
                         "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                         "-e", "HOMEPAGE_ALLOWED_HOSTS=" + hostname,
                         "--mount", setup.mount(config, "/app/config"), setup.HOMEPAGE)
            self.addCleanup(self.cleanup_docker, "rm", "-f", homepage)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                status = self.command("docker", "inspect", "-f", "{{.State.Health.Status}}", homepage)
                if status == "healthy":
                    break
                time.sleep(2)
            self.assertEqual(status, "healthy")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                status = self.command(*curl, "-o", "/dev/null", "-w", "%{http_code}", url)
                if status == "302":
                    break
                time.sleep(1)
            self.assertEqual(status, "302")
            self.assertEqual(self.command(*curl, "-b", "authorized=yes", "-o", "/dev/null",
                                          "-w", "%{http_code}", url), "200")

    def test_app_routes_require_sign_in_and_forward_trusted_identity(self):
        name = "haven-test-" + uuid.uuid4().hex[:12]
        network, nginx, auth = name + "-net", name + "-nginx", name + "-auth"
        hostname = "test.hvn.nz"
        auth_stub = """
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        authorized = 'authorized=yes' in self.headers.get('Cookie', '')
        self.send_response(200 if authorized else 401)
        if authorized:
            self.send_header('X-Authentik-Email', 'owner@example.com')
            self.send_header('X-Authentik-Name', 'Pilot Owner')
        self.end_headers()
HTTPServer(('0.0.0.0', 9000), Handler).serve_forever()
"""
        echo = """
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({k.lower(): v for k, v in self.headers.items()}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)
HTTPServer(('0.0.0.0', %d), Handler).serve_forever()
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.command("docker", "network", "create", network)
            self.addCleanup(self.cleanup_docker, "network", "rm", network)
            certdir = root / "letsencrypt/live" / hostname
            certdir.mkdir(parents=True)
            self.command("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                         "-keyout", str(certdir / "privkey.pem"), "-out", str(certdir / "fullchain.pem"),
                         "-subj", "/CN=" + hostname, "-addext",
                         "subjectAltName=DNS:" + hostname + ",DNS:*." + hostname)
            (root / "nginx.conf").write_text(setup.nginx_config(hostname))
            (root / "claim").mkdir(mode=0o755)
            first_run.write_completed(root / "claim")
            apps = root / "apps"
            apps.mkdir()
            for app in ("filestash", "hermes", "openwebui"):
                with patch.object(haven_app, "RECIPES", guest / "apps"):
                    data = haven_app.recipe(app)
                (apps / f"{app}.conf").write_text(haven_app.nginx_route(app, data, hostname))
                upstream = data["upstream"]
                container = f"{name}-{app}"
                self.command("docker", "run", "-d", "--name", container, "--network", network,
                             "--network-alias", upstream["container"], setup.PYTHON,
                             "python", "-c", echo % upstream["port"])
                self.addCleanup(self.cleanup_docker, "rm", "-f", container)
            self.command("docker", "run", "-d", "--name", auth, "--network", network,
                         "--network-alias", "haven-authentik-server", setup.PYTHON, "python", "-c", auth_stub)
            self.addCleanup(self.cleanup_docker, "rm", "-f", auth)
            self.command("docker", "run", "-d", "--name", nginx, "--network", network,
                         "--mount", setup.mount(root / "nginx.conf", "/etc/nginx/nginx.conf", True),
                         "--mount", setup.mount(apps, "/etc/nginx/apps", True),
                         "--mount", setup.mount(root / "claim", "/var/www/claim", True),
                         "--mount", setup.mount(root / "letsencrypt", "/etc/letsencrypt", True),
                         setup.NGINX)
            self.addCleanup(self.cleanup_docker, "rm", "-f", nginx)
            self.command("docker", "exec", nginx, "nginx", "-t")

            def fetch(app, path="/", *extra):
                return self.command("docker", "exec", nginx, "curl", "--silent", "--noproxy", "*",
                                    "--max-time", "10", "--cacert",
                                    f"/etc/letsencrypt/live/{hostname}/fullchain.pem",
                                    "--resolve", f"{app}.{hostname}:443:127.0.0.1",
                                    *extra, f"https://{app}.{hostname}{path}")

            status = ["-o", "/dev/null", "-w", "%{http_code} %{redirect_url}"]
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                result = fetch("openwebui", "/", *status)
                if result.startswith("302"):
                    break
                time.sleep(1)
            self.assertTrue(result.startswith(
                f"302 https://openwebui.{hostname}/outpost.goauthentik.io/start?"), result)
            self.assertTrue(fetch("filestash", "/", *status).startswith("302"))
            self.assertTrue(fetch("hermes", "/", *status).startswith(
                f"302 https://hermes.{hostname}/outpost.goauthentik.io/start?"))
            self.assertEqual(fetch("filestash", "/admin/", *status).strip(), "403")
            self.assertEqual(fetch("filestash", "/admin", "-b", "authorized=yes", *status).strip(), "403")
            headers = json.loads(fetch("openwebui", "/", "-b", "authorized=yes",
                                       "-H", "X-Haven-Email: attacker@example.com"))
            self.assertEqual(headers["x-haven-email"], "owner@example.com")
            self.assertEqual(headers["x-haven-name"], "Pilot Owner")
            headers = json.loads(fetch("filestash", "/", "-b", "authorized=yes"))
            self.assertNotIn("x-haven-email", headers)

    def test_authentik_and_postgresql_start_without_published_ports(self):
        name = "haven-test-" + uuid.uuid4().hex[:12]
        network, postgres, server, worker = (name + "-net", name + "-db", name + "-server", name + "-worker")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in ("postgres", "media", "templates", "app-secrets"):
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
            try:
                self.command("docker", "run", "--rm", "--network", network,
                             "-e", "HAVEN_HOSTNAME=test.hvn.nz",
                             "--mount", setup.mount(guest / "first-run.py", "/app/first-run.py", True),
                             "--mount", setup.mount(token_dir, "/run/haven-bootstrap"),
                             "--mount", setup.mount(root / "app-secrets", "/sacred/secrets"),
                             setup.PYTHON, "python", "-c",
                             "import importlib.util; s=importlib.util.spec_from_file_location('f','/app/first-run.py'); "
                             "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                             "m.wait_for_authentik_resources(); "
                             "m.provision_owner({'first_name':'Test','surname':'User','external_email':'test@example.com'},"
                             "'test-owner','disposable-test-password')")
            except subprocess.CalledProcessError as error:
                logs = subprocess.run(["docker", "logs", server], text=True, capture_output=True)
                self.fail(error.stdout + error.stderr + logs.stdout + logs.stderr)
            self.assertFalse((token_dir / "token").exists())
            app_admin_token = root / "app-secrets/haven-app-admin-token"
            self.assertTrue(app_admin_token.is_file())
            self.assertEqual(app_admin_token.stat().st_mode & 0o777, 0o600)
            app_admin_check = """
import http.client, json, sys
token = sys.stdin.read().strip()
for path in ("/api/v3/core/users/me/", "/api/v3/core/applications/",
             "/api/v3/providers/proxy/",
             "/api/v3/outposts/instances/?managed__iexact=goauthentik.io%2Foutposts%2Fembedded"):
    conn = http.client.HTTPConnection("haven-authentik-server", 9000, timeout=30)
    conn.request("GET", path, headers={"Host": "auth.test.hvn.nz",
                 "X-Forwarded-Proto": "https", "Authorization": "Bearer " + token})
    response = conn.getresponse()
    content = response.read()
    assert response.status == 200, (path, response.status, content)
    if path == "/api/v3/core/users/me/":
        user = json.loads(content)["user"]
        assert user["type"] == "service_account" and not user["is_superuser"], user
"""
            try:
                self.command("docker", "run", "--rm", "-i", "--network", network,
                             setup.PYTHON, "python", "-c", app_admin_check,
                             input=app_admin_token.read_text())
            except subprocess.CalledProcessError as error:
                self.fail(error.stderr)
            record, private = {}, {"oidc_client_id": "haven-immich-test", "oidc_client_secret": "s" * 64}
            with patch.multiple(haven_app, AUTHENTIK=server, PILOT_NETWORK=network,
                                APP_ADMIN_TOKEN=app_admin_token, RECIPES=guest / "apps"), \
                    patch.object(haven_app, "hostname", return_value="test.hvn.nz"), \
                    patch.object(haven_app, "save_record"):
                data = haven_app.recipe("immich")
                haven_app.provision_authentik("immich", data, "test.hvn.nz", record, private)
                haven_app.provision_authentik("immich", data, "test.hvn.nz", record, private)
                self.assertIn(record["proxy_provider"], haven_app.embedded_outpost()["providers"])
                discovery = haven_app.authentik(
                    "GET", "/application/o/haven-immich-oidc/.well-known/openid-configuration")
                self.assertEqual(discovery["issuer"], "https://auth.test.hvn.nz/application/o/haven-immich-oidc/")
                self.assertIn("HS256", discovery["id_token_signing_alg_values_supported"])
                haven_app.deprovision_authentik("immich", record)
                self.assertEqual(record, {})
                self.assertIsNone(haven_app.authentik("GET", "/api/v3/core/applications/haven-immich/",
                                                      missing_ok=True))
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
            hostname = "test.hvn.nz"
            for directory in ("homepage", "claim"):
                (root / directory).mkdir(mode=0o755)
            os.chown(root / "homepage", 1000, 1000)
            first_run.write_completed(root / "claim")
            certdir = root / "letsencrypt/live" / hostname
            certdir.mkdir(parents=True)
            self.command("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                         "-keyout", str(certdir / "privkey.pem"), "-out", str(certdir / "fullchain.pem"),
                         "-subj", "/CN=" + hostname, "-addext",
                         "subjectAltName=DNS:" + hostname + ",DNS:*." + hostname)
            (root / "nginx.conf").write_text(setup.nginx_config(hostname))
            homepage, nginx = name + "-homepage", name + "-nginx"
            self.command("docker", "run", "-d", "--name", homepage, "--network", network,
                         "--network-alias", "haven-homepage", "--user", "1000:1000",
                         "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                         "-e", "HOMEPAGE_ALLOWED_HOSTS=" + hostname,
                         "--mount", setup.mount(root / "homepage", "/app/config"), setup.HOMEPAGE)
            self.addCleanup(self.cleanup_docker, "rm", "-f", homepage)
            self.command("docker", "run", "-d", "--name", nginx, "--network", network,
                         "--mount", setup.mount(root / "nginx.conf", "/etc/nginx/nginx.conf", True),
                         "--mount", setup.mount(root / "claim", "/var/www/claim", True),
                         "--mount", setup.mount(root / "letsencrypt", "/etc/letsencrypt", True),
                         setup.NGINX)
            self.addCleanup(self.cleanup_docker, "rm", "-f", nginx)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                status = self.command("docker", "inspect", "-f", "{{.State.Health.Status}}", homepage)
                if status == "healthy":
                    break
                time.sleep(2)
            self.assertEqual(status, "healthy")
            curl = ["docker", "exec", nginx, "curl", "--silent", "--show-error", "--noproxy", "*",
                    "--cacert", f"/etc/letsencrypt/live/{hostname}/fullchain.pem",
                    "--resolve", f"{hostname}:443:127.0.0.1"]
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                response = self.command(*curl, "-i", f"https://{hostname}/")
                if response.startswith(("HTTP/1.1 302", "HTTP/1.1 401")):
                    break
                time.sleep(2)
            self.assertTrue(response.startswith("HTTP/1.1 302"), response)
            self.assertIn("/outpost.goauthentik.io/start?", response)
            response = self.command(*curl, "-i", f"https://{hostname}/outpost.goauthentik.io/start")
            self.assertTrue(response.startswith("HTTP/1.1 302"), response)
            self.assertIn("https://auth." + hostname, response)


if __name__ == "__main__":
    unittest.main()
