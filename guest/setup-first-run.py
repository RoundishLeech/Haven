#!/usr/bin/env python3
"""Install and operate the disposable pilot's guest First Run Process."""

import importlib.util
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

BOOTSTRAP = Path("/srv/haven/bootstrap")
SACRED = Path("/srv/haven/sacred")
BASE = BOOTSTRAP / "first-run"
STATE = Path("/var/lib/haven")
SCRIPTS = Path("/usr/local/lib/haven")
SYSTEMD = Path("/etc/systemd/system")
INSTANCE = Path("/etc/haven/instance.json")
NETWORK = "haven-pilot"
NGINX = "nginx:1.30@sha256:755983e0e0e568e4c86297cc91485d7a6f9fb73e42d8a19cdba3eac9e8b8cfc9"
PYTHON = "python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
POSTGRES = "postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d"
AUTHENTIK = "ghcr.io/goauthentik/server:2026.11.0@sha256:2621c13c611ef730d1c8bbc807bd4d7e2e786738347352f1c9cc05dcbd005398"
HOMEPAGE = "ghcr.io/gethomepage/homepage:v2.9.1@sha256:62d91aa40aaa6ce04facb0d378d683f0b1e1b55c5d529153ecf589d87e5fd35e"
CONTAINERS = ("haven-nginx", "haven-first-run", "haven-authentik-server",
              "haven-authentik-worker", "haven-postgresql", "haven-homepage")


def run(*args, capture=False, env=None):
    return subprocess.run(args, check=True, text=True, capture_output=capture, env=env)


def verify_disks():
    run("/usr/bin/python3", str(SCRIPTS / "setup-runtime.py"), "--verify-mount")
    run("/usr/bin/python3", str(SCRIPTS / "setup-runtime.py"), "--verify-sacred-mount")


def instance():
    config = json.loads(INSTANCE.read_text(encoding="utf-8"))
    hostname = config["hostname"]
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if not isinstance(hostname, str) or not re.fullmatch(rf"{label}\.hvn\.nz", hostname):
        raise RuntimeError("invalid guest hostname")
    email = config["acme_email"]
    if not isinstance(email, str) or len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+", email):
        raise RuntimeError("invalid ACME email")
    return hostname, email


def wait_for_dns(hostname, timeout=1800):
    deadline = time.monotonic() + timeout
    names = (hostname, "auth." + hostname, "files." + hostname)
    while time.monotonic() < deadline:
        addresses = json.loads(run("ip", "-j", "-4", "addr", "show", "scope", "global",
                                   capture=True).stdout)
        local = {item["local"] for interface in addresses for item in interface.get("addr_info", [])
                 if item.get("family") == "inet"
                 and ipaddress.IPv4Address(item["local"]).is_global}
        try:
            results = [{entry[4][0] for entry in socket.getaddrinfo(name, 80, socket.AF_INET,
                                                                     socket.SOCK_STREAM)}
                       for name in names]
        except socket.gaierror:
            results = []
        if results and all(len(result) == 1 and result <= local for result in results) \
                and results[0] == results[1] == results[2]:
            return
        time.sleep(15)
    raise RuntimeError("DNS did not resolve all Haven names to the VM's public IPv4 within 30 minutes")


def write(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(content)


def nginx_config(hostname, tls):
    https = f"""
    server {{
        listen 443;
        server_name {hostname};
        ssl_certificate /etc/letsencrypt/live/{hostname}/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/{hostname}/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;
        recursive_error_pages on;
        proxy_buffers 8 16k;
        proxy_buffer_size 32k;
        location / {{
            root /var/www/claim;
            error_page 418 = @homepage;
            if (-f /var/www/claim/complete.html) {{ return 418; }}
            try_files /nonexistent @first_run;
        }}
        location @first_run {{
            set $first_run http://haven-first-run:8080;
            proxy_pass $first_run;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto https;
        }}
        location @homepage {{
            auth_request /outpost.goauthentik.io/auth/nginx;
            error_page 401 = @authentik_signin;
            auth_request_set $auth_cookie $upstream_http_set_cookie;
            add_header Set-Cookie $auth_cookie;
            set $homepage http://haven-homepage:3000;
            proxy_pass $homepage;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
        }}
        location /outpost.goauthentik.io {{
            if (!-f /var/www/claim/complete.html) {{ return 404; }}
            set $outpost http://haven-authentik-server:9000;
            proxy_pass $outpost$uri$is_args$args;
            proxy_set_header Host $host;
            proxy_set_header X-Original-URL $scheme://$host$request_uri;
            proxy_set_header X-Forwarded-Proto https;
            proxy_pass_request_body off;
            proxy_set_header Content-Length "";
        }}
        location @authentik_signin {{
            internal;
            add_header Set-Cookie $auth_cookie;
            return 302 /outpost.goauthentik.io/start?rd=$scheme://$host$request_uri;
        }}
    }}
    server {{
        listen 443;
        server_name auth.{hostname};
        ssl_certificate /etc/letsencrypt/live/{hostname}/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/{hostname}/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;
        if (!-f /var/www/claim/complete.html) {{ return 404; }}
        location / {{
            set $authentik http://haven-authentik-server:9000;
            proxy_pass $authentik;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Host $host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
        }}
    }}
    server {{
        listen 443 ssl default_server;
        server_name _;
        ssl_certificate /etc/letsencrypt/live/{hostname}/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/{hostname}/privkey.pem;
        return 404;
    }}
""" if tls else ""
    # HTTP never forwards owner details; it only serves the ACME challenge.
    return f"""error_log /dev/stderr notice;
events {{}}
http {{
    resolver 127.0.0.11 valid=10s ipv6=off;
    resolver_timeout 5s;
    proxy_connect_timeout 5s;
    map $http_upgrade $connection_upgrade {{
        default upgrade;
        '' close;
    }}
    server {{
        listen 80 default_server;
        server_name _;
        location ^~ /.well-known/acme-challenge/ {{ root /var/www/acme; }}
        location / {{ return 404; }}
    }}
{https}
}}
""".replace("listen 443;", "listen 443 ssl;")


def certbot(*args):
    return run("certbot", *args, "--config-dir", str(BASE / "secrets/letsencrypt"),
               "--work-dir", str(BASE / "state/certbot"),
               "--logs-dir", str(BASE / "state/certbot-logs"), "--non-interactive")


def wait_for_acme_webroot(webroot, port=80, timeout=60):
    challenge = webroot / ".well-known/acme-challenge"
    challenge.mkdir(parents=True, mode=0o755, exist_ok=True)
    challenge.parent.chmod(0o755)
    challenge.chmod(0o755)
    probe = challenge / ("haven-readiness-" + secrets.token_hex(16))
    expected = secrets.token_hex(16)
    write(probe, expected, 0o644)
    probe.chmod(0o644)
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            response = subprocess.run(
                ["curl", "--fail", "--silent", "--show-error", "--noproxy", "*",
                 "--max-time", "3", f"http://127.0.0.1:{port}/.well-known/acme-challenge/{probe.name}"],
                capture_output=True, text=True,
            )
            if response.returncode == 0 and response.stdout == expected:
                return
            time.sleep(1)
        raise RuntimeError("NGINX did not serve the ACME challenge webroot within 60 seconds")
    finally:
        probe.unlink()


def docker_create(name, *args):
    run("docker", "create", "--name", name, "--label", "org.haven.pilot=true",
        "--restart", "no", "--network", NETWORK, *args)


def mount(source, destination, readonly=False):
    return f"type=bind,src={source},dst={destination}" + (",readonly" if readonly else "")


def install_packages():
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    run("apt-get", "-o", "APT::Update::Error-Mode=any", "update", env=env)
    run("apt-get", "install", "-y", "--no-install-recommends",
        "certbot", "curl", "systemd-timesyncd", env=env)
    run("systemctl", "enable", "--now", "systemd-timesyncd.service")


def wait_for_clock():
    for _ in range(60):
        if run("timedatectl", "show", "-p", "NTPSynchronized", "--value",
               capture=True).stdout.strip() == "yes":
            return
        time.sleep(2)
    raise RuntimeError("system clock did not synchronize; check guest time synchronization")


def bootstrap_password_hash():
    bootstrap_password = secrets.token_urlsafe(48)
    # The pinned Authentik version uses Django's default PBKDF2 hasher.
    password_hash = subprocess.run(
        ["docker", "run", "--rm", "-i", "--entrypoint", "python", AUTHENTIK, "-c",
         "from django.conf import settings; settings.configure(); "
         "from django.contrib.auth.hashers import make_password; print(make_password(input()))"],
        input=bootstrap_password + "\n", text=True, capture_output=True, check=True,
    ).stdout.strip()
    if not password_hash.startswith(("pbkdf2_sha256$", "argon2$", "bcrypt_sha256$", "scrypt$")):
        raise RuntimeError("Authentik password hashing returned an invalid result")
    return password_hash


def create_containers(hostname):
    envfile = BASE / "secrets/authentik.env"
    password, secret, token = secrets.token_urlsafe(36), secrets.token_urlsafe(64), secrets.token_urlsafe(48)
    password_hash = bootstrap_password_hash()
    write(envfile, f"POSTGRES_USER=authentik\nPOSTGRES_DB=authentik\nPOSTGRES_PASSWORD={password}\n"
          f"AUTHENTIK_POSTGRESQL__HOST=haven-postgresql\nAUTHENTIK_POSTGRESQL__USER=authentik\n"
          f"AUTHENTIK_POSTGRESQL__NAME=authentik\nAUTHENTIK_POSTGRESQL__PASSWORD={password}\n"
          f"AUTHENTIK_SECRET_KEY={secret}\nAUTHENTIK_WEB__BASE_URL=https://auth.{hostname}\n")
    bootstrap_dir = BASE / "secrets/first-run"
    bootstrap_dir.mkdir(mode=0o700)
    write(bootstrap_dir / "token", token)
    worker_env = BASE / "secrets/authentik-worker.env"
    write(worker_env, envfile.read_text(encoding="utf-8")
          + f"AUTHENTIK_BOOTSTRAP_TOKEN={token}\nAUTHENTIK_BOOTSTRAP_PASSWORD_HASH={password_hash}\n")
    write(BASE / "state/bootstrap-worker-pending", "Replace bootstrap worker before claim.\n")
    docker_create("haven-postgresql", "--env-file", str(envfile), "--mount",
                  mount(BASE / "state/postgres", "/var/lib/postgresql/data"), POSTGRES)
    for role in ("server", "worker"):
        docker_create("haven-authentik-" + role, "--env-file", str(worker_env if role == "worker" else envfile),
                      "--mount", mount(BASE / "state/authentik-media", "/media"),
                      "--mount", mount(BASE / "state/authentik-templates", "/templates"),
                      AUTHENTIK, role)
    worker_env.unlink()
    docker_create("haven-first-run", "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
                  "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                  "--env", f"HAVEN_HOSTNAME={hostname}",
                  "--mount", mount(BASE / "state/claim", "/state"),
                  "--mount", mount(bootstrap_dir, "/run/haven-bootstrap"),
                  "--mount", mount(SACRED, "/sacred"), "haven-first-run:pilot")
    docker_create("haven-homepage", "--user", "1000:1000", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges",
                  "--env", f"HOMEPAGE_ALLOWED_HOSTS={hostname}",
                  "--mount", mount(BASE / "config/homepage", "/app/config"), HOMEPAGE)
    docker_create("haven-nginx", "-p", "0.0.0.0:80:80", "-p", "0.0.0.0:443:443",
                  "--mount", mount(BASE / "config/nginx.conf", "/etc/nginx/nginx.conf", True),
                  "--mount", mount(BASE / "webroot", "/var/www/acme", True),
                  "--mount", mount(BASE / "state/claim", "/var/www/claim", True),
                  "--mount", mount(BASE / "secrets/letsencrypt", "/etc/letsencrypt", True),
                  NGINX)


def cleanup_acme():
    names = run("docker", "ps", "-a", "--filter", "label=org.haven.pilot=true",
                "--filter", "name=^/haven-acme$", "--format", "{{.Names}}", capture=True).stdout.splitlines()
    if "haven-acme" in names:
        run("docker", "rm", "-f", "haven-acme")


def unit_files():
    service = """[Unit]
Description=Haven pilot guest services
Requires=docker.service
After=docker.service network-online.target srv-haven-bootstrap.mount srv-haven-sacred.mount
Wants=network-online.target
RequiresMountsFor=/srv/haven/bootstrap /srv/haven/sacred
BindsTo=docker.service srv-haven-bootstrap.mount srv-haven-sacred.mount
[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=2400
ExecStartPre=/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-mount
ExecStartPre=/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-sacred-mount
ExecStart=/usr/bin/python3 /usr/local/lib/haven/setup-first-run.py --start
ExecStopPost=/usr/bin/python3 /usr/local/lib/haven/setup-first-run.py --stop
[Install]
WantedBy=multi-user.target
"""
    renewal = """[Unit]
Description=Renew Haven pilot HTTPS certificate
After=haven-pilot.service
[Service]
Type=oneshot
    ExecStartPre=/usr/bin/systemctl is-active --quiet haven-pilot.service
ExecStart=/usr/bin/python3 /usr/local/lib/haven/setup-first-run.py --renew
"""
    timer = """[Unit]
Description=Check Haven pilot HTTPS certificate renewal
[Timer]
OnCalendar=*-*-* 04,16:00:00
RandomizedDelaySec=1h
Persistent=true
[Install]
WantedBy=timers.target
"""
    write(SYSTEMD / "haven-pilot.service", service, 0o644)
    write(SYSTEMD / "haven-cert-renew.service", renewal, 0o644)
    write(SYSTEMD / "haven-cert-renew.timer", timer, 0o644)


def setup():
    verify_disks()
    hostname, email = instance()
    marker = STATE / "first-run-setup-started"
    write(marker, "First Run Process attempted; do not rerun on this VM.\n")
    if BASE.exists() or BASE.is_symlink():
        raise RuntimeError("first-run directory already exists; refusing to overwrite it")
    BASE.mkdir(mode=0o700)
    for name in ("config", "config/homepage", "secrets", "state", "state/claim", "state/postgres",
                 "state/authentik-media", "state/authentik-templates", "webroot"):
        (BASE / name).mkdir(mode=0o700, parents=True, exist_ok=True)
    (BASE / "webroot").chmod(0o755)
    (BASE / "state/claim").chmod(0o755)
    for name in ("state/authentik-media", "state/authentik-templates", "config/homepage"):
        os.chown(BASE / name, 1000, 1000)
    for name, content in (("settings.yaml", "title: Haven\n"),
                          ("services.yaml", "[]\n"), ("bookmarks.yaml", "[]\n"),
                          ("widgets.yaml", "[]\n"), ("docker.yaml", "{}\n")):
        path = BASE / "config/homepage" / name
        write(path, content)
        os.chown(path, 1000, 1000)
    install_packages()
    verify_disks()
    wait_for_clock()
    run("docker", "network", "create", "--label", "org.haven.pilot=true", NETWORK)
    write(BASE / "config/nginx-http.conf", nginx_config(hostname, False))
    run("docker", "run", "-d", "--name", "haven-acme", "--label", "org.haven.pilot=true",
        "--restart", "no", "--network", NETWORK, "-p", "0.0.0.0:80:80",
        "--mount", mount(BASE / "config/nginx-http.conf", "/etc/nginx/nginx.conf", True),
        "--mount", mount(BASE / "webroot", "/var/www/acme", True), NGINX)
    try:
        wait_for_acme_webroot(BASE / "webroot")
        wait_for_dns(hostname)
        certbot("certonly", "--webroot", "-w", str(BASE / "webroot"), "--agree-tos",
                "--email", email, "-d", hostname, "-d", "auth." + hostname, "-d", "files." + hostname)
    finally:
        cleanup_acme()
    verify_disks()
    write(BASE / "config/nginx.conf", nginx_config(hostname, True))
    write(BASE / "config/Dockerfile", f"""FROM {PYTHON}
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client openssl && rm -rf /var/lib/apt/lists/*
COPY first-run.py /app/first-run.py
CMD ["python", "/app/first-run.py"]
""")
    run("docker", "build", "-t", "haven-first-run:pilot", "-f",
        str(BASE / "config/Dockerfile"), str(SCRIPTS))
    create_containers(hostname)
    unit_files()
    write(STATE / "first-run-configured", "Haven pilot containers configured.\n")
    run("systemctl", "daemon-reload")
    run("systemctl", "start", "haven-pilot.service")
    run("systemctl", "enable", "haven-pilot.service")
    run("systemctl", "enable", "--now", "haven-cert-renew.timer")
    print("Haven First Run Process started; inspect HTTPS and the VM console.", flush=True)


def claim_module():
    spec = importlib.util.spec_from_file_location("haven_first_run", SCRIPTS / "first-run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wait_for_authentik():
    containers = ("haven-authentik-server", "haven-authentik-worker")
    deadline = time.monotonic() + 900
    statuses = []
    while time.monotonic() < deadline:
        statuses = [run("docker", "inspect", "-f",
                        "{{.State.Status}} {{.State.Health.Status}}", name, capture=True).stdout.strip()
                    for name in containers]
        if statuses == ["running healthy", "running healthy"]:
            return
        if any(value.startswith(("exited ", "dead ")) for value in statuses):
            raise RuntimeError(f"Authentik services exited during startup: {statuses}")
        time.sleep(2)
    raise RuntimeError(f"Authentik services did not become healthy within 15 minutes: {statuses}")


def wait_for_homepage():
    deadline = time.monotonic() + 120
    status = ""
    while time.monotonic() < deadline:
        status = run("docker", "inspect", "-f",
                     "{{.State.Status}} {{.State.Health.Status}}", "haven-homepage",
                     capture=True).stdout.strip()
        if status == "running healthy":
            return
        if status.startswith(("exited ", "dead ")):
            raise RuntimeError(f"Homepage exited during startup: {status}")
        time.sleep(2)
    raise RuntimeError(f"Homepage did not become healthy within 2 minutes: {status}")


def retire_bootstrap_worker():
    pending = BASE / "state/bootstrap-worker-pending"
    if not pending.exists():
        return
    run("docker", "stop", "haven-authentik-worker")
    run("docker", "rm", "haven-authentik-worker")
    docker_create("haven-authentik-worker", "--env-file", str(BASE / "secrets/authentik.env"),
                  "--mount", mount(BASE / "state/authentik-media", "/media"),
                  "--mount", mount(BASE / "state/authentik-templates", "/templates"),
                  AUTHENTIK, "worker")
    run("docker", "start", "haven-authentik-worker")
    wait_for_authentik()
    pending.unlink()


def start():
    verify_disks()
    wait_for_clock()
    if not (STATE / "first-run-configured").is_file():
        raise RuntimeError("First Run Process was not fully configured; rebuild the VM")
    hostname, _ = instance()
    claim = BASE / "state/claim/claim.sqlite3"
    module = claim_module()
    claim_state = module.state(claim) if claim.exists() else None
    if claim_state == "completed":
        module.write_completed(claim.parent)
    elif claim_state not in (None, "open"):
        print(f"FirstRun claim is {claim_state}; rebuild the disposable VM.", file=sys.stderr, flush=True)
    run("docker", "start", "haven-postgresql")
    for _ in range(60):
        result = subprocess.run(["docker", "exec", "haven-postgresql", "pg_isready",
                                 "-U", "authentik", "-d", "authentik"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode == 0:
            break
        time.sleep(2)
    else:
        raise RuntimeError("Authentik database did not become ready")
    run("docker", "start", "haven-authentik-server", "haven-authentik-worker")
    wait_for_authentik()
    retire_bootstrap_worker()
    run("docker", "start", "haven-homepage")
    wait_for_homepage()
    if claim_state in (None, "open"):
        run("docker", "start", "haven-first-run")
        run("docker", "exec", "haven-first-run", "python", "/app/first-run.py", "--wait-authentik")
    run("docker", "start", "haven-nginx")
    if claim_state in (None, "open"):
        for _ in range(60):
            probe = subprocess.run(["curl", "--fail", "--silent", "--show-error", "--noproxy", "*",
                                    "--resolve", f"{hostname}:443:127.0.0.1",
                                    f"https://{hostname}/health"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if probe.returncode == 0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("trusted HTTPS FirstRun endpoint did not become ready")
        if claim_state is None:
            module.initialize(claim, Path("/dev/console"))


def stop():
    run("docker", "stop", *CONTAINERS)


def renew(dry_run=False):
    verify_disks()
    run("systemctl", "is-active", "--quiet", "haven-pilot.service")
    certbot("renew", *(["--dry-run"] if dry_run else []))
    if not dry_run:
        run("docker", "exec", "haven-nginx", "nginx", "-s", "reload")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--start"]:
            start()
        elif sys.argv[1:] == ["--stop"]:
            stop()
        elif sys.argv[1:] == ["--renew"]:
            renew()
        elif sys.argv[1:] == ["--renew-dry-run"]:
            renew(dry_run=True)
        elif sys.argv[1:] == ["--cleanup-acme"]:
            cleanup_acme()
        elif not sys.argv[1:]:
            setup()
        else:
            raise RuntimeError("invalid arguments")
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Haven First Run Process failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
