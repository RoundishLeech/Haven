#!/usr/bin/env python3
"""Disposable pilot owner claim. Run behind the Haven HTTPS proxy only."""

import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DB = Path("/state/claim.sqlite3")
DATA = Path("/sacred")
FIELDS = ("first_name", "surname", "preferred_first_name", "external_email", "external_mobile")
LIFETIME = 15 * 60
MAX_ATTEMPTS = 5
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def digest(salt, code):
    return hashlib.sha256(salt + code.encode("ascii")).digest()


def connect(path=DB):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", timeout=10, uri=True)
    db.execute("PRAGMA synchronous=FULL")
    return db


def initialize(path, console):
    """Create the claim once, then disclose its code only to the VM console."""
    os.umask(0o077)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    code = f"{secrets.randbelow(100000):05d}"
    salt = secrets.token_bytes(32)
    boot_id = BOOT_ID.read_text(encoding="ascii").strip()
    with connect(path) as db:
        db.execute("CREATE TABLE claim (status TEXT NOT NULL, salt BLOB NOT NULL, "
                   "digest BLOB NOT NULL, expires REAL NOT NULL, attempts INTEGER NOT NULL, "
                   "boot_id TEXT NOT NULL, monotonic_expires REAL NOT NULL)")
        db.execute("INSERT INTO claim VALUES (?, ?, ?, ?, ?, ?, ?)",
                   ("open", salt, digest(salt, code), time.time() + LIFETIME, 0,
                    boot_id, time.monotonic() + LIFETIME))
    with open(console, "w", encoding="ascii") as output:
        output.write(f"Haven FirstRun claim code: {code}\n")
        output.flush()


def expired(expires, boot_id, monotonic_expires):
    return (time.time() >= expires
            or (BOOT_ID.read_text(encoding="ascii").strip() == boot_id
                and time.monotonic() >= monotonic_expires))


def state(path=DB):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status, expires, boot_id, monotonic_expires FROM claim").fetchone()
        if row is None:
            raise RuntimeError("claim state is missing")
        if row[0] == "open" and expired(*row[1:]):
            db.execute("UPDATE claim SET status = 'expired'")
            return "expired"
        if row[0] == "open":
            boot_id = BOOT_ID.read_text(encoding="ascii").strip()
            if boot_id != row[2]:
                db.execute("UPDATE claim SET boot_id = ?, monotonic_expires = ?",
                           (boot_id, time.monotonic() + max(0, row[1] - time.time())))
        return row[0]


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


def claim(code, fields, path=DB, data=DATA):
    fields = validate_fields(fields)
    with connect(path) as db:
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
            return "unavailable"
        valid = len(code) == 5 and code.isascii() and code.isdigit()
        if not valid or not secrets.compare_digest(digest(salt, code), expected):
            attempts += 1
            db.execute("UPDATE claim SET attempts = ?, status = ?",
                       (attempts, "locked" if attempts >= MAX_ATTEMPTS else "open"))
            return "incorrect"
        # Consume the claim before any writes: interrupted setup cannot be repeated.
        db.execute("UPDATE claim SET status = 'processing'")
    try:
        create_owner_data(data, fields)
    except (OSError, subprocess.CalledProcessError):
        with connect(path) as db:
            db.execute("UPDATE claim SET status = 'failed'")
        raise
    with connect(path) as db:
        db.execute("UPDATE claim SET status = 'completed'")
    write_completed(path.parent)
    return "completed"


def write_completed(directory):
    path = directory / "complete.html"
    if path.exists():
        return
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o644)
        file.write("<!doctype html><title>Haven</title><h1>FirstRun complete</h1>"
                   "<p>Authentik must be configured separately.</p>\n")


def create_owner_data(data, fields):
    os.umask(0o077)
    destination = data / "first-run"
    destination.mkdir(mode=0o700)
    with (destination / "owner.json").open("x", encoding="utf-8") as file:
        json.dump(fields, file, ensure_ascii=True)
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


class Handler(BaseHTTPRequestHandler):
    server_version = "Haven"
    sys_version = ""

    def log_message(self, format, *args):
        pass  # Request paths and form data must not enter access logs.

    def respond(self, status, body):
        content = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def valid_host(self):
        return self.headers.get("Host", "").lower() in (self.server.hostname, self.server.hostname + ":443")

    def do_GET(self):
        if not self.valid_host():
            return self.respond(400, "Invalid host.")
        if self.path == "/health":
            return self.respond(200, "ok")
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
            form = urllib.parse.parse_qs(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=6)
            if set(form) != set(FIELDS) | {"code"} or any(len(values) != 1 for values in form.values()):
                raise ValueError("Invalid form.")
            result = claim(form["code"][0], {key: form[key][0] for key in FIELDS})
        except (UnicodeError, ValueError):
            return self.respond(400, "Invalid form. Check the fields and try again.")
        except (OSError, sqlite3.Error, RuntimeError, subprocess.CalledProcessError):
            print("FirstRun failed; inspect the guest and rebuild the disposable VM.", file=sys.stderr, flush=True)
            return self.respond(500, "FirstRun failed. Inspect the guest and rebuild the disposable VM.")
        if result == "incorrect":
            return self.respond(403, "Incorrect code. Five incorrect attempts lock FirstRun.")
        if result == "unavailable":
            return self.respond(410, "FirstRun is unavailable. Rebuild the pilot.")
        self.respond(200, "FirstRun complete. Authentik must be configured separately.")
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
    elif not sys.argv[1:]:
        hostname = os.environ["HAVEN_HOSTNAME"]
        server = ClaimServer(("0.0.0.0", 8080), Handler)
        server.hostname = hostname
        server.serve_forever()
    else:
        raise RuntimeError("invalid arguments")


if __name__ == "__main__":
    main()
