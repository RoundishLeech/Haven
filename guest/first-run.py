#!/usr/bin/env python3
"""Disposable pilot owner claim. Run behind the Haven HTTPS proxy only."""

import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
import urllib.parse
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DB = Path("/state/claim.sqlite3")
CLAIM_CODE = Path("/state/claim-code")
CONTROLLER_PROGRESS = Path("/state/controller-progress")
SSH_HOST_KEY = Path("/app/ssh_host_ed25519_key.pub")
DATA = Path("/sacred")
FIELDS = ("first_name", "surname", "preferred_first_name", "external_email", "external_mobile")
LIFETIME = 15 * 60
MAX_ATTEMPTS = 5
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
BOOTSTRAP_TOKEN = Path("/run/haven-bootstrap/token")
APP_ADMIN_TOKEN = Path("/sacred/secrets/haven-app-admin-token")
# Authentik's managed email mapping sends email_verified=false, which some apps reject.
# Created here so haven-app's token never needs to create expression-bearing mappings.
EMAIL_SCOPE_MAPPING = "Haven email without verification status"
HOMEPAGE_FLOWS = ("default-provider-authorization-implicit-consent",
                  "default-provider-invalidation-flow")


def digest(salt, code):
    return hashlib.sha256(salt + code.encode("ascii")).digest()


def connect(path=DB):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", timeout=10, uri=True)
    db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def database(path):
    db = connect(path)
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize(path, console):
    """Create the claim once, retain its code root-only, and disclose it to the VM console."""
    os.umask(0o077)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    code = f"{secrets.randbelow(100000):05d}"
    salt = secrets.token_bytes(32)
    boot_id = BOOT_ID.read_text(encoding="ascii").strip()
    with database(path) as db:
        db.execute("CREATE TABLE claim (status TEXT NOT NULL, salt BLOB NOT NULL, "
                   "digest BLOB NOT NULL, expires REAL NOT NULL, attempts INTEGER NOT NULL, "
                   "boot_id TEXT NOT NULL, monotonic_expires REAL NOT NULL)")
        db.execute("INSERT INTO claim VALUES (?, ?, ?, ?, ?, ?, ?)",
                   ("open", salt, digest(salt, code), time.time() + LIFETIME, 0,
                    boot_id, time.monotonic() + LIFETIME))
    fd = os.open(path.parent / "claim-code", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        output.write(code + "\n")
        output.flush()
        os.fsync(output.fileno())
    with open(console, "w", encoding="ascii") as output:
        output.write(f"Haven FirstRun claim code: {code}\n")
        output.flush()


def remove_claim_code(path=DB):
    (path.parent / "claim-code").unlink(missing_ok=True)


def remove_controller_progress():
    CONTROLLER_PROGRESS.unlink(missing_ok=True)


def expired(expires, boot_id, monotonic_expires):
    return (time.time() >= expires
            or (BOOT_ID.read_text(encoding="ascii").strip() == boot_id
                and time.monotonic() >= monotonic_expires))


def state(path=DB):
    with database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status, expires, boot_id, monotonic_expires FROM claim").fetchone()
        if row is None:
            raise RuntimeError("claim state is missing")
        if row[0] == "open" and expired(*row[1:]):
            db.execute("UPDATE claim SET status = 'expired'")
            remove_claim_code(path)
            remove_controller_progress()
            return "expired"
        if row[0] == "open":
            boot_id = BOOT_ID.read_text(encoding="ascii").strip()
            if boot_id != row[2]:
                db.execute("UPDATE claim SET boot_id = ?, monotonic_expires = ?",
                           (boot_id, time.monotonic() + max(0, row[1] - time.time())))
        else:
            remove_claim_code(path)
            remove_controller_progress()
        return row[0]


def read_host_key():
    fields = SSH_HOST_KEY.read_text(encoding="ascii").split()
    if len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise RuntimeError("SSH host public key is unavailable")
    try:
        key = base64.b64decode(fields[1], validate=True)
    except (ValueError, base64.binascii.Error):
        raise RuntimeError("SSH host public key is invalid") from None
    if len(key) != 32:
        raise RuntimeError("SSH host public key is invalid")
    return {"type": "ssh-ed25519", "key": fields[1]}


def controller_progress():
    try:
        milestone = CONTROLLER_PROGRESS.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        milestone = "https_ready"
    if milestone not in {
            "starting", "storage_verified", "network_ready", "certificate_ready",
            "services_ready", "https_ready", "failed"}:
        raise RuntimeError("controller progress is invalid")
    return milestone


def read_claim_code():
    path = CLAIM_CODE
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="ascii") as source:
        if stat.S_IMODE(os.fstat(source.fileno()).st_mode) != 0o600:
            raise RuntimeError("claim code permissions are invalid")
        code = source.read(7).strip()
    if not re.fullmatch(r"[0-9]{5}", code, re.ASCII):
        raise RuntimeError("claim code is unavailable")
    return code


def controller_status(hostname):
    claim_state = state()
    return {
        "version": 1,
        "hostname": hostname,
        "host_keys": [read_host_key()],
        "bootstrap_milestone": controller_progress(),
        "first_run_state": claim_state,
    }


def trusted_ipv4(value, *, public=False):
    try:
        address = ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, TypeError):
        return None
    if public and not address.is_global:
        return None
    return str(address)


def validate_fields(fields):
    if set(fields) != set(FIELDS) or any(not isinstance(fields[k], str) for k in FIELDS):
        raise ValueError("Invalid form.")
    fields = {k: v.strip() for k, v in fields.items()}
    if (not fields["first_name"] or not fields["surname"] or not fields["external_email"]
            or any(len(value) > 200 or any(ord(char) < 32 for char in value)
                   for value in fields.values())
            or fields["external_email"].count("@") != 1
            or any(not part for part in fields["external_email"].split("@"))):
        raise ValueError("Enter a first name, surname and valid external email.")
    return fields


def validate_credentials(username, password, confirmation):
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@+-]{0,149}", username)
            or username.lower() == "akadmin" or len(password) < 12 or len(password) > 200
            or password != confirmation or any(ord(char) < 32 for char in password)):
        raise ValueError("Invalid owner credentials.")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def authentik_request(method, path, token, body=None):
    request = urllib.request.Request(
        "http://haven-authentik-server:9000" + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "Host": "auth." + os.environ["HAVEN_HOSTNAME"],
                 "X-Forwarded-Proto": "https"},
        method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=30) as response:
            content = response.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024:
                raise RuntimeError("Authentik response exceeded the size limit")
            return json.loads(content) if content else None
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Authentik {method} {path} returned HTTP {error.code}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Authentik {method} {path} could not be reached") from error


def provision_owner(fields, username, password, token_path=BOOTSTRAP_TOKEN):
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("Authentik bootstrap token is missing")
    groups = authentik_request("GET", "/api/v3/core/groups/?name=authentik%20Admins", token)
    matches = [group for group in groups["results"]
               if group["name"] == "authentik Admins" and group["is_superuser"]]
    if len(matches) != 1:
        raise RuntimeError("Authentik administrator group was not found uniquely")
    owner = authentik_request("POST", "/api/v3/core/users/", token, {
        "username": username, "name": fields["first_name"] + " " + fields["surname"],
        "email": fields["external_email"], "groups": [matches[0]["pk"]],
    })
    user_id = owner["pk"]
    if not isinstance(user_id, int) or user_id < 1:
        raise RuntimeError("Authentik returned an invalid owner ID")
    authentik_request("POST", f"/api/v3/core/users/{user_id}/set_password/", token,
                      {"password": password})
    owner = authentik_request("GET", f"/api/v3/core/users/{user_id}/", token)
    if (owner["username"] != username or not owner["is_active"]
            or not owner["is_superuser"] or owner["password_device"] is None):
        raise RuntimeError("Authentik owner verification failed")
    provision_homepage(token)
    provision_email_scope_mapping(token)
    provision_app_admin(token)
    authentik_request("DELETE", "/api/v3/core/tokens/authentik-bootstrap-token/", token)
    token_path.unlink()


def provision_email_scope_mapping(token):
    authentik_request("POST", "/api/v3/propertymappings/provider/scope/", token, {
        "name": EMAIL_SCOPE_MAPPING, "scope_name": "email",
        "expression": 'return {"email": request.user.email}', "description": "Email address",
    })


def provision_app_admin(token, token_path=APP_ADMIN_TOKEN):
    account = authentik_request("POST", "/api/v3/core/users/service_account/", token, {
        "name": "haven-app-admin", "create_group": False, "expiring": False,
    })
    user_id = account.get("user_pk")
    if not isinstance(user_id, int) or user_id < 1:
        raise RuntimeError("Authentik returned an invalid app-admin account ID")
    role = authentik_request("POST", "/api/v3/rbac/roles/", token, {
        "name": "Haven app operator",
    })
    role_id = role.get("pk")
    if not isinstance(role_id, (int, str)) or not role_id:
        raise RuntimeError("Authentik returned an invalid app-admin role ID")
    authentik_request("POST",
                      f"/api/v3/rbac/permissions/assigned_by_roles/{role_id}/assign/", token, {
                          "permissions": [
                              "authentik_core.view_application",
                              "authentik_core.add_application",
                              "authentik_core.change_application",
                              "authentik_core.delete_application",
                              "authentik_providers_proxy.view_proxyprovider",
                              "authentik_providers_proxy.add_proxyprovider",
                              "authentik_providers_proxy.change_proxyprovider",
                              "authentik_providers_proxy.delete_proxyprovider",
                              "authentik_outposts.view_outpost",
                              "authentik_outposts.change_outpost",
                              "authentik_flows.view_flow",
                              "authentik_providers_oauth2.view_oauth2provider",
                              "authentik_providers_oauth2.add_oauth2provider",
                              "authentik_providers_oauth2.change_oauth2provider",
                              "authentik_providers_oauth2.delete_oauth2provider",
                              "authentik_providers_oauth2.view_scopemapping",
                              # Lists keypair metadata to pick a public client's signing key;
                              # certificate and key contents need separate permissions.
                              "authentik_crypto.view_certificatekeypair",
                          ],
                      })
    authentik_request("POST", f"/api/v3/rbac/roles/{role_id}/add_user/", token, {"pk": user_id})
    authentik_request("POST", "/api/v3/core/tokens/", token, {
        "identifier": "haven-app-admin-api", "intent": "api", "user": user_id,
        "expiring": False, "description": "Haven app lifecycle operator",
    })
    result = authentik_request(
        "GET", "/api/v3/core/tokens/haven-app-admin-api/view_key/", token)
    secret = result.get("key")
    if not isinstance(secret, str) or not secret:
        raise RuntimeError("Authentik did not return the app-admin API token")
    fd = os.open(token_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        output.write(secret + "\n")
        output.flush()
        os.fsync(output.fileno())
    authentik_request(
        "DELETE",
        "/api/v3/core/tokens/service-account-haven-app-admin-password/",
        token,
    )


def homepage_resources(token):
    flows = []
    for slug in HOMEPAGE_FLOWS:
        result = authentik_request("GET", "/api/v3/flows/instances/?slug=" + slug, token)
        matches = [flow for flow in result["results"] if flow["slug"] == slug]
        if not matches:
            return None
        if len(matches) != 1:
            raise RuntimeError(f"Authentik flow {slug} is not unique")
        flows.append(matches[0]["pk"])
    result = authentik_request("GET",
                               "/api/v3/outposts/instances/?managed__iexact=goauthentik.io%2Foutposts%2Fembedded",
                               token)
    matches = [outpost for outpost in result["results"]
               if outpost["managed"] == "goauthentik.io/outposts/embedded"
               and outpost["type"] == "proxy"]
    if not matches:
        return None
    if len(matches) != 1:
        raise RuntimeError("Authentik embedded outpost is not unique")
    return flows, matches[0]


def wait_for_authentik_resources(token_path=BOOTSTRAP_TOKEN, timeout=300):
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("Authentik bootstrap token is missing")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if homepage_resources(token) is not None:
            return
        time.sleep(2)
    raise RuntimeError("Authentik Homepage flows and embedded outpost did not become ready")


def provision_homepage(token):
    resources = homepage_resources(token)
    if resources is None:
        raise RuntimeError("Authentik Homepage flows or embedded outpost are not ready")
    flows, outpost = resources
    provider = authentik_request("POST", "/api/v3/providers/proxy/", token, {
        "name": "Haven Homepage", "mode": "forward_single",
        "external_host": "https://" + os.environ["HAVEN_HOSTNAME"],
        "authorization_flow": flows[0], "invalidation_flow": flows[1],
    })
    provider_id = provider["pk"]
    if not isinstance(provider_id, int) or provider_id < 1:
        raise RuntimeError("Authentik returned an invalid Homepage provider ID")
    authentik_request("POST", "/api/v3/core/applications/", token, {
        "name": "Haven Homepage", "slug": "haven-homepage", "provider": provider_id,
    })
    config = outpost["config"]
    config["authentik_host"] = "https://auth." + os.environ["HAVEN_HOSTNAME"]
    authentik_request("PATCH", "/api/v3/outposts/instances/" + str(outpost["pk"]) + "/", token, {
        "type": "proxy", "providers": outpost["providers"] + [provider_id], "config": config,
    })


def claim(code, fields, username, password, confirmation, path=DB, data=DATA,
          *, vultr_inference_key=""):
    fields = validate_fields(fields)
    validate_credentials(username, password, confirmation)
    if not re.fullmatch(r"[!-~]{0,512}", vultr_inference_key):
        raise ValueError("Invalid Vultr Inference API key.")
    with database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status, salt, digest, expires, attempts, boot_id, "
                         "monotonic_expires FROM claim").fetchone()
        if not row:
            raise RuntimeError("claim state is missing")
        status, salt, expected, expires, attempts, boot_id, monotonic_expires = row
        if status != "open":
            return "unavailable"
        if expired(expires, boot_id, monotonic_expires):
            db.execute("UPDATE claim SET status = 'expired'")
            remove_claim_code(path)
            remove_controller_progress()
            return "unavailable"
        valid = len(code) == 5 and code.isascii() and code.isdigit()
        if not valid or not secrets.compare_digest(digest(salt, code), expected):
            attempts += 1
            db.execute("UPDATE claim SET attempts = ?, status = ?",
                       (attempts, "locked" if attempts >= MAX_ATTEMPTS else "open"))
            if attempts >= MAX_ATTEMPTS:
                remove_claim_code(path)
                remove_controller_progress()
            return "incorrect"
        # Consume the claim before any writes: interrupted setup cannot be repeated.
        db.execute("UPDATE claim SET status = 'processing'")
        remove_claim_code(path)
        remove_controller_progress()
    stage = "owner data"
    try:
        create_owner_data(data, fields, username)
        stage = "Authentik account"
        provision_owner(fields, username, password)
        if vultr_inference_key:
            stage = "Vultr Inference key storage"
            store_vultr_inference_key(data, vultr_inference_key)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError) as error:
        with database(path) as db:
            db.execute("UPDATE claim SET status = 'failed'")
        remove_claim_code(path)
        remove_controller_progress()
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"FirstRun {stage} failed: {detail}", file=sys.stderr, flush=True)
        raise RuntimeError("Owner provisioning failed; rebuild the disposable VM") from error
    with database(path) as db:
        db.execute("UPDATE claim SET status = 'completed'")
    remove_claim_code(path)
    remove_controller_progress()
    write_completed(path.parent)
    return "completed"


def write_completed(directory):
    path = directory / "complete.html"
    if path.exists():
        return
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o644)
        file.write("<!doctype html><title>Haven</title><h1>FirstRun complete</h1>\n")


def create_owner_data(data, fields, username):
    os.umask(0o077)
    destination = data / "first-run"
    destination.mkdir(mode=0o700)
    with (destination / "owner.json").open("x", encoding="utf-8") as file:
        json.dump({**fields, "authentik_username": username}, file, ensure_ascii=True)
        file.write("\n")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                    "-f", str(destination / "ssh-key")],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "ec",
        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-noenc",
        "-keyout", str(destination / "personal-ca.key"),
        "-out", str(destination / "personal-ca.crt"),
        "-days", "365", "-subj", "/CN=Haven Pilot Personal CA",
        "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for path in (destination / "owner.json", destination / "ssh-key", destination / "ssh-key.pub",
                 destination / "personal-ca.key", destination / "personal-ca.crt", destination, data):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def store_vultr_inference_key(data, key):
    directory = os.open(data / "secrets/hermes", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open("vultr-inference-api-key", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600,
                     dir_fd=directory)
        with os.fdopen(fd, "w", encoding="ascii") as file:
            file.write(key)
            file.flush()
            os.fsync(file.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)


class Handler(BaseHTTPRequestHandler):
    server_version = "Haven"
    sys_version = ""

    def log_message(self, format, *args):
        pass  # Request paths and form data must not enter access logs.

    def respond(self, status, body, content_type="text/html; charset=utf-8"):
        content = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def respond_json(self, status, payload):
        return self.respond(status, json.dumps(payload, separators=(",", ":")),
                            "application/json; charset=utf-8")

    def valid_host(self):
        return self.headers.get("Host", "").lower() in (self.server.hostname, self.server.hostname + ":443")

    def do_GET(self):
        if not self.valid_host():
            return self.respond(400, "Invalid host.")
        if self.path == "/health":
            return self.respond(200, "ok")
        if self.path == "/_haven/pilot/status":
            try:
                return self.respond_json(200, controller_status(self.server.hostname))
            except (OSError, sqlite3.Error, RuntimeError, ValueError):
                return self.respond_json(503, {"error": "unavailable"})
        if self.path == "/_haven/pilot/claim-code":
            if (self.server.nginx_ip is None or self.server.controller_egress_ipv4 is None
                    or self.client_address[0] != self.server.nginx_ip):
                return self.respond_json(403, {"error": "denied"})
            source = trusted_ipv4(self.headers.get("X-Real-IP", ""), public=True)
            if source != self.server.controller_egress_ipv4:
                return self.respond_json(403, {"error": "denied"})
            try:
                if state() != "open":
                    return self.respond_json(410, {"error": "unavailable"})
                code = read_claim_code()
            except (OSError, sqlite3.Error, RuntimeError, ValueError):
                return self.respond_json(503, {"error": "unavailable"})
            return self.respond_json(200, {
                "version": 1, "hostname": self.server.hostname, "code": code,
            })
        if self.path != "/":
            return self.respond(404, "Not found.")
        try:
            claim_state = state()
        except (OSError, sqlite3.Error, RuntimeError):
            return self.respond(503, "FirstRun is not ready.")
        if claim_state != "open":
            return self.respond(410, "FirstRun is unavailable. Rebuild the pilot if setup did not complete.")
        self.respond(200, """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Haven FirstRun</title><h1>Haven FirstRun</h1>
<p>Pilot only: enter disposable test details. The disks are not encrypted.</p>
<form method="post" action="/">
<p><label>Console claim code <input name="code" inputmode="numeric" pattern="[0-9]{5}" maxlength="5" required></label></p>
<p><label>First name <input name="first_name" maxlength="200" required></label></p>
<p><label>Surname <input name="surname" maxlength="200" required></label></p>
<p><label>Preferred first name <input name="preferred_first_name" maxlength="200"></label></p>
<p><label>External email <input name="external_email" type="email" maxlength="200" required></label></p>
<p><label>External mobile <input name="external_mobile" maxlength="200"></label></p>
<p><label>Username <input name="username" maxlength="150" required autocomplete="username"></label></p>
<p>Use at least 12 characters for the password.</p>
<p><label>Password <input name="password" type="password" minlength="12" maxlength="200" required autocomplete="new-password"></label></p>
<p><label>Confirm password <input name="confirmation" type="password" minlength="12" maxlength="200" required autocomplete="new-password"></label></p>
<p><label>Vultr Serverless Inference API key for Hermes (optional)
<input name="vultr_inference_key" type="password" maxlength="512" autocomplete="off"></label></p>
<button type="submit">Complete FirstRun</button></form></html>""")

    def do_POST(self):
        if (not self.valid_host() or self.path != "/"
                or self.headers.get("Origin") != "https://" + self.server.hostname
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
            return self.respond(400, "Invalid request.")
        try:
            length = int(self.headers.get("Content-Length", ""))
            if length < 1 or length > 8192:
                raise ValueError("Invalid form.")
            raw = self.rfile.read(length).decode("utf-8")
            form = urllib.parse.parse_qs(raw, keep_blank_values=True, strict_parsing=True,
                                         max_num_fields=len(FIELDS) + 5)
            required = set(FIELDS) | {"code", "username", "password", "confirmation"}
            if (form.keys() - {"vultr_inference_key"} != required
                    or any(len(values) != 1 for values in form.values())):
                raise ValueError("Invalid form.")
            result = claim(form["code"][0], {key: form[key][0] for key in FIELDS},
                           form["username"][0], form["password"][0], form["confirmation"][0],
                           vultr_inference_key=form.get("vultr_inference_key", [""])[0])
        except (UnicodeError, ValueError):
            return self.respond(400, "Invalid form. Check the fields and try again.")
        except (OSError, sqlite3.Error, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError):
            print("FirstRun failed; inspect the guest and rebuild the disposable VM.", file=sys.stderr, flush=True)
            return self.respond(500, "FirstRun failed. Inspect the guest and rebuild the disposable VM.")
        if result == "incorrect":
            return self.respond(403, "Incorrect code. Five incorrect attempts lock FirstRun.")
        if result == "unavailable":
            return self.respond(410, "FirstRun is unavailable. Rebuild the pilot.")
        self.respond(200, '<!doctype html><html lang="en"><meta charset="utf-8">'
                     '<title>Haven FirstRun complete</title><h1>FirstRun complete</h1>'
                     '<p>Your Haven owner account is ready.</p>'
                     '<p><a href="/">Open Homepage and sign in</a></p></html>')
        self.wfile.flush()
        threading.Thread(target=self.server.shutdown, daemon=True).start()


class ClaimServer(HTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--initialize":
        initialize(Path(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1:] == ["--wait-authentik"]:
        wait_for_authentik_resources()
    elif not sys.argv[1:]:
        hostname = os.environ["HAVEN_HOSTNAME"]
        server = ClaimServer(("0.0.0.0", 8080), Handler)
        server.hostname = hostname
        server.nginx_ip = trusted_ipv4(os.environ.get("HAVEN_NGINX_IP"))
        server.controller_egress_ipv4 = trusted_ipv4(
            os.environ.get("HAVEN_CONTROLLER_EGRESS_IPV4", ""), public=True)
        server.serve_forever()
    else:
        raise RuntimeError("invalid arguments")


if __name__ == "__main__":
    main()
