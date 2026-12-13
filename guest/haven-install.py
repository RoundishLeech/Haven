#!/usr/bin/env python3
"""Authenticated install page behind NGINX; execute only existing haven-app recipes or a dev reset."""

import html
import importlib.util
import json
import os
import secrets
import socket
import socketserver
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path

spec = importlib.util.spec_from_file_location("haven_app", Path(__file__).with_name("haven-app.py"))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
JOBS = app.BASE / "state/install-jobs"
SOCKET = "/run/haven-install/http.sock"
RESET = "dev-reset"
RESET_CONFIRMATION = "delete-app-data"


class Installer:
    def __init__(self, directory=JOBS):
        self.directory = directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.active = None
        self.jobs = {}
        # Called after a development reset so systemd restarts the service with the new app list.
        self.restart = None
        for name in (*app.APPS, RESET):
            path = self.directory / f"{name}.json"
            if path.exists():
                job = json.loads(path.read_text(encoding="utf-8"))
                if job["status"] == "running":
                    job["status"] = "interrupted"
                    self.save(name, job)
                self.jobs[name] = job

    def save(self, name, job):
        app.write_file(self.directory / f"{name}.json", json.dumps(job) + "\n")

    def start(self, name):
        if name not in app.APPS:
            raise ValueError("Unknown application.")
        app.require_ready()
        with self.lock:
            if self.active is not None:
                raise ValueError("Another installation is running. Wait for it to finish.")
            if app.record_path(name).exists():
                raise ValueError("This application already has an installation. Use haven-app to manage it.")
            job = {"status": "running"}
            self.save(name, job)
            self.jobs[name] = job
            self.active = name
            worker = threading.Thread(target=self.execute, args=(name,), daemon=True)
            worker.start()

    def start_reset(self):
        app.require_ready()
        with self.lock:
            if self.active is not None:
                raise ValueError("Another job is running. Wait for it to finish.")
            for name in app.APPS:
                (self.directory / f"{name}.json").unlink(missing_ok=True)
                self.jobs.pop(name, None)
            job = {"status": "running"}
            self.save(RESET, job)
            self.jobs[RESET] = job
            self.active = RESET
            worker = threading.Thread(target=self.execute, args=(RESET,), daemon=True)
            worker.start()

    def execute(self, name):
        log = self.directory / f"{name}.log"
        try:
            fd = os.open(log, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                try:
                    result = subprocess.run(
                        ["/usr/bin/python3", str(app.SCRIPTS / "haven-app.py"),
                         *([RESET] if name == RESET else ["install", name])],
                        stdout=output, stderr=subprocess.STDOUT, check=False,
                    )
                    status = "complete" if result.returncode == 0 else "failed"
                except OSError as error:
                    output.write(f"Could not execute haven-app: {error}\n")
                    status = "failed"
        except OSError as error:
            print(f"[haven-install] {name}: could not write installation log: {error}", flush=True)
            status = "failed"
        print(f"[haven-install] {name}: {status}; log: {log}", flush=True)
        with self.lock:
            job = {"status": status}
            self.jobs[name] = job
            self.active = None
            self.save(name, job)
        if name == RESET and self.restart is not None:
            self.restart()

    def page(self):
        cards = []
        with self.lock:
            jobs = dict(self.jobs)
            running = self.active is not None
            resetting = self.active == RESET
        log = html.escape(str(self.directory / (RESET + ".log")))
        if resetting:
            return self.document(
                True, f"<section><h2>Development reset</h2><p>Status: running</p><p>Removing apps, "
                f"downloading the newest release and reinstalling every app. This can take a long "
                f"time. The operator can follow <code>{log}</code>.</p></section>")
        for name in app.APPS:
            data = app.recipe(name)
            record = app.load_json(app.record_path(name))
            status = jobs.get(name, {}).get("status", "not installed")
            if status not in ("running", "failed", "interrupted"):
                status = "not installed"
                if record is not None:
                    status = "installed" if record.get("published") else "incomplete"
            detail = ""
            if status in ("failed", "interrupted", "incomplete"):
                detail = (f"<p>Installation {status}. Ask the operator to inspect "
                          f"<code>{html.escape(str(self.directory / (name + '.log')))}</code>. "
                          "If cleanup is incomplete, use haven-app before retrying. "
                          "User data is preserved.</p>")
            button = ""
            if record is None and not running:
                button = (f'<form method="post" action="/install/">'
                          f'<input type="hidden" name="csrf" value="{self.token}">'
                          f'<input type="hidden" name="app" value="{name}">'
                          f'<button type="submit">Install {html.escape(data["title"])}</button></form>')
            cards.append(f'<section><h2>{html.escape(data["title"])}</h2>'
                         f'<p>{html.escape(data["description"])}</p>'
                         f'<p>Status: {html.escape(status)}</p>{detail}{button}</section>')
        reset_status = jobs.get(RESET, {}).get("status")
        cards.append(
            '<section><h2>Development reset</h2><p><strong>Development only. This permanently '
            'deletes app data.</strong> It removes every optional app (containers, NGINX routes, '
            'Authentik configuration and Homepage entries), deletes each app\'s state and generated '
            'secrets, downloads the newest guest-v* release from GitHub, replaces haven-app and the '
            'app recipes, then installs every app in that release. Personal files are kept. The '
            'release checksum checks download integrity, not authenticity.</p>'
            + (f'<p>Last reset: {html.escape(reset_status)}. Log: <code>{log}</code></p>'
               if reset_status else "")
            + ("" if running else
               f'<form method="post" action="/install/">'
               f'<input type="hidden" name="csrf" value="{self.token}">'
               f'<input type="hidden" name="action" value="{RESET}">'
               f'<label><input type="checkbox" name="confirm" value="{RESET_CONFIRMATION}" required> '
               'I understand that all app data will be deleted</label> '
               '<button type="submit">Reset apps from latest release</button></form>')
            + '</section>')
        return self.document(running, "".join(cards))

    def document(self, running, content):
        refresh = '<meta http-equiv="refresh" content="5">' if running else ""
        return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width, initial-scale=1">{refresh}'
                '<title>Install Haven apps</title></head><body><main>'
                '<h1>Install Haven apps</h1><p>Installation configures storage, containers, '
                'Authentik and NGINX. It may take several minutes. You can leave this page '
                'while installation runs.</p><p><a href="/">Back to Homepage</a></p>'
                + content + '</main></body></html>')


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, format, *args):
        # Do not include user-controlled request paths or form data in the journal.
        print("[haven-install] HTTP request", flush=True)

    def reply(self, code, text, location=None):
        content = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        if location:
            self.send_header("Location", location)
        self.end_headers()
        if content:
            self.wfile.write(content)

    def ready(self):
        if self.headers.get("Host") != self.server.hostname:
            self.reply(400, "Invalid host.")
            return False
        try:
            app.require_ready()
        except app.AppError:
            self.reply(503, "Complete FirstRun before installing applications.")
            return False
        return True

    def do_GET(self):
        if not self.ready():
            return
        if self.path != "/install/":
            self.reply(404, "Not found.")
            return
        try:
            page = self.server.installer.page()
        except (OSError, ValueError, KeyError, app.AppError) as error:
            print(f"[haven-install] could not load installation page: {error}", flush=True)
            self.reply(503, "Could not load applications. Inspect the haven-install service journal.")
            return
        self.reply(200, page)

    def do_POST(self):
        try:
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("Transfer encoding is not supported.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                raise ValueError("Invalid form size.")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete form.")
        except ValueError as error:
            self.reply(400, html.escape(str(error)))
            return
        if not self.ready():
            return
        if self.path != "/install/":
            self.reply(404, "Not found.")
            return
        if self.headers.get("Origin") != "https://" + self.server.hostname:
            self.reply(403, "Invalid origin.")
            return
        try:
            if self.headers.get("Content-Type", "").split(";")[0] != "application/x-www-form-urlencoded":
                raise ValueError("Invalid form encoding.")
            fields = urllib.parse.parse_qs(body.decode("ascii"), strict_parsing=True,
                                          max_num_fields=3)
            if (set(fields) not in ({"csrf", "app"}, {"csrf", "action", "confirm"})
                    or any(len(values) != 1 for values in fields.values())):
                raise ValueError("Invalid form fields.")
            if not secrets.compare_digest(fields["csrf"][0], self.server.installer.token):
                self.reply(403, "Invalid confirmation token.")
                return
            if "app" in fields:
                self.server.installer.start(fields["app"][0])
            elif fields["action"][0] != RESET or fields["confirm"][0] != RESET_CONFIRMATION:
                raise ValueError("Confirm the development reset.")
            else:
                self.server.installer.start_reset()
        except (ValueError, UnicodeError) as error:
            self.reply(400, html.escape(str(error)))
            return
        except (OSError, app.AppError) as error:
            print(f"[haven-install] could not start installation: {error}", flush=True)
            self.reply(503, "Could not start installation. Inspect the haven-install service journal.")
            return
        self.reply(303, "", "/install/")


class Server(socketserver.UnixStreamServer):
    pass


def main():
    os.umask(0o077)
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise RuntimeError("haven-install must be socket-activated by systemd")
    with Server(SOCKET, Handler, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = socket.socket(fileno=3)
        server.hostname = app.hostname()
        server.installer = Installer()
        server.installer.restart = server.shutdown
        server.serve_forever()


if __name__ == "__main__":
    main()
