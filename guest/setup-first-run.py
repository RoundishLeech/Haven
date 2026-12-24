#!/usr/bin/env python3
"""Install and operate the disposable pilot's guest First Run Process."""

import base64
import grp
import importlib.util
import ipaddress
import json
import os
import pwd
import re
import secrets
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

BOOTSTRAP = Path("/srv/haven/bootstrap")
SACRED = Path("/srv/haven/sacred")
BASE = BOOTSTRAP / "first-run"
DNS = BOOTSTRAP / "dns"
KNOT_CONF = Path("/etc/knot/knot.conf")
TSIG_KEY = "haven-acme"
STATE = Path("/var/lib/haven")
SCRIPTS = Path("/usr/local/lib/haven")
SYSTEMD = Path("/etc/systemd/system")
HAVEN_APP_LINK = Path("/usr/local/sbin/haven-app")
INSTANCE = Path("/etc/haven/instance.json")
RESOLV_CONF = Path("/etc/resolv.conf")
NETWORK = "haven-pilot"
# Shared private bridge for optional apps; NGINX holds a fixed address so apps can reach it by IP.
APPS_NETWORK = "haven-apps"
APPS_SUBNET = "10.249.0.0/24"
APPS_NGINX_IP = "10.249.0.254"
NGINX = "nginx:1.30@sha256:755983e0e0e568e4c86297cc91485d7a6f9fb73e42d8a19cdba3eac9e8b8cfc9"
PYTHON = "python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
POSTGRES = "postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d"
AUTHENTIK = "ghcr.io/goauthentik/server:2026.11.0@sha256:2621c13c611ef730d1c8bbc807bd4d7e2e786738347352f1c9cc05dcbd005398"
HOMEPAGE = "ghcr.io/gethomepage/homepage:v2.9.1@sha256:62d91aa40aaa6ce04facb0d378d683f0b1e1b55c5d529153ecf589d87e5fd35e"
CONTAINERS = ("haven-nginx", "haven-first-run", "haven-authentik-server",
              "haven-authentik-worker", "haven-postgresql", "haven-homepage")
PILOT_APPS = ("filestash", "immich", "openwebui", "hermes")
# Inbound IPv4 the guest serves: SSH, authoritative DNS, HTTP redirect and HTTPS. IPv6 is not published.
FIREWALL_ALLOW = (("tcp", "22"), ("udp", "53"), ("tcp", "53"), ("tcp", "80"), ("tcp", "443"))
CONSOLE = Path("/dev/console")
SSH_HOST_KEY = Path("/etc/ssh/ssh_host_ed25519_key.pub")
CONTROLLER_MILESTONES = {
    "starting", "storage_verified", "network_ready", "certificate_ready",
    "services_ready", "https_ready", "failed",
}
FALCO_VERSION = "0.45.2"
# Fingerprint 478B2FBBC75F4237B731DA4365106822B35B1B1F, published in Falco's 2026 key rotation.
FALCO_KEY = "falcosecurity-B35B1B1F.asc"
KEYRINGS = Path("/usr/share/keyrings")
APT_SOURCES = Path("/etc/apt/sources.list.d")
# sshd keeps the first value it reads, and drop-ins are read in name order before sshd_config.
SSHD_DROP_IN = Path("/etc/ssh/sshd_config.d/00-haven.conf")


def progress(message):
    line = f"[Haven] {message}"
    print(line, flush=True)
    with CONSOLE.open("a", encoding="ascii") as console:
        console.write(line + "\n")


def report_controller_progress(milestone):
    if milestone not in CONTROLLER_MILESTONES:
        raise RuntimeError("invalid controller progress milestone")
    path = BASE / "state/claim/controller-progress"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        output.write(milestone + "\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


@contextmanager
def stage(message):
    started = time.monotonic()
    progress(f"{message}: starting.")
    stopped = threading.Event()

    def heartbeat():
        while not stopped.wait(30):
            progress(f"{message}: still working ({int(time.monotonic() - started)}s elapsed).")

    worker = threading.Thread(target=heartbeat, daemon=True)
    worker.start()
    completed = False
    try:
        yield
        completed = True
    finally:
        stopped.set()
        worker.join()
        outcome = "complete" if completed else "FAILED; inspect the provisioning journal"
        progress(f"{message}: {outcome} ({int(time.monotonic() - started)}s elapsed).")


def provision(message, operation, *args):
    with stage(message):
        return operation(*args)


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
    egress = config.get("controller_egress_ipv4")
    if egress is not None:
        try:
            address = ipaddress.IPv4Address(egress)
        except (ipaddress.AddressValueError, TypeError):
            raise RuntimeError("invalid controller egress IPv4 address") from None
        if not address.is_global or str(address) != egress:
            raise RuntimeError("invalid controller egress IPv4 address")
        egress = str(address)
    client_certificate = config.get("controller_client_certificate")
    if client_certificate is None and egress is not None:
        raise RuntimeError("controller egress allowlist requires a client certificate")
    if (client_certificate is not None
            and (not isinstance(client_certificate, str) or len(client_certificate) > 8192
                 or not re.fullmatch(
                     r"-----BEGIN CERTIFICATE-----\n(?:[A-Za-z0-9+/]{1,64}={0,2}\n)+"
                     r"-----END CERTIFICATE-----\n?",
                     client_certificate))):
        raise RuntimeError("invalid controller client certificate")
    return hostname, email, egress, client_certificate


def public_ipv4():
    addresses = json.loads(run("ip", "-j", "-4", "addr", "show", "scope", "global", capture=True).stdout)
    local = {item["local"] for interface in addresses for item in interface.get("addr_info", [])
             if item.get("family") == "inet" and ipaddress.IPv4Address(item["local"]).is_global}
    if len(local) != 1:
        raise RuntimeError("guest must have exactly one public IPv4 address on its interfaces")
    return local.pop()


def zone_file(hostname, address):
    nameserver = "ns-" + hostname
    return f"""$ORIGIN {hostname}.
$TTL 300
@ SOA {nameserver}. hostmaster.{hostname}. 1 3600 600 1209600 300
@ NS {nameserver}.
@ A {address}
* A {address}
@ CAA 0 issue "letsencrypt.org"
@ CAA 0 issuewild "letsencrypt.org"
"""


def knot_config(hostname, address, port=53):
    listen = ", ".join(f"{item}@{port}" for item in dict.fromkeys((address, "127.0.0.1")))
    return f"""# Haven pilot authoritative DNS; generated by First Run.
server:
    rundir: "/run/knot"
    user: knot:knot
    listen: [ {listen} ]
    identity: ""
    version: ""
log:
  - target: syslog
    any: info
database:
    storage: "{DNS / 'data'}"
include: "{DNS / 'acme-tsig.conf'}"
acl:
  - id: acme-update
    address: 127.0.0.1
    key: {TSIG_KEY}
    action: update
    update-type: TXT
    update-owner: name
    update-owner-match: equal
    update-owner-name: [ _acme-challenge ]
mod-rrl:
  - id: default
    rate-limit: 50
    slip: 2
template:
  - id: default
    storage: "{DNS / 'data'}"
    file: "%s.zone"
    global-module: mod-rrl/default
zone:
  - domain: {hostname}
    acl: acme-update
"""


def configure_dns(hostname, address):
    if DNS.exists() or DNS.is_symlink():
        raise RuntimeError("DNS directory already exists; refusing to overwrite it")
    knot_uid, knot = pwd.getpwnam("knot").pw_uid, grp.getgrnam("knot").gr_gid
    secret = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    DNS.mkdir(mode=0o750)
    os.chown(DNS, 0, knot)
    (DNS / "data").mkdir(mode=0o700)
    write(DNS / "data" / f"{hostname}.zone", zone_file(hostname, address))
    write(DNS / "acme-tsig.conf",
          f"key:\n  - id: {TSIG_KEY}\n    algorithm: hmac-sha256\n    secret: {secret}\n", 0o640)
    os.chown(DNS / "acme-tsig.conf", 0, knot)
    for path in (DNS / "data", DNS / "data" / f"{hostname}.zone"):
        os.chown(path, knot_uid, knot)
    write(BASE / "secrets/rfc2136.ini",
          f"dns_rfc2136_server = 127.0.0.1\ndns_rfc2136_port = 53\ndns_rfc2136_name = {TSIG_KEY}\n"
          f"dns_rfc2136_secret = {secret}\ndns_rfc2136_algorithm = HMAC-SHA256\n")
    KNOT_CONF.unlink(missing_ok=True)
    write(KNOT_CONF, knot_config(hostname, address), 0o640)
    os.chown(KNOT_CONF, 0, knot)
    write(SYSTEMD / "knot.service.d/haven.conf", """[Unit]
After=srv-haven-bootstrap.mount
RequiresMountsFor=/srv/haven/bootstrap
BindsTo=srv-haven-bootstrap.mount
[Service]
ExecStartPre=+/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-mount
""", 0o644)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "knot.service")
    run("systemctl", "restart", "knot.service")
    for _ in range(30):
        answer = subprocess.run(["kdig", "+short", "+norec", f"@{address}", hostname, "A"],
                                capture_output=True, text=True)
        if answer.returncode == 0 and answer.stdout.split() == [address]:
            return
        time.sleep(1)
    raise RuntimeError("local authoritative DNS did not answer for the Haven zone")


def recursive_resolvers(address):
    """Return configured IPv4 resolvers, excluding loopback and this VM, where Knot would answer itself."""
    resolvers = []
    for line in RESOLV_CONF.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[0] != "nameserver":
            continue
        try:
            server = ipaddress.ip_address(fields[1])
        except ValueError:
            continue
        if (server.version == 4 and not server.is_loopback and not server.is_unspecified
                and str(server) != address and str(server) not in resolvers):
            resolvers.append(str(server))
    if not resolvers:
        raise RuntimeError("no non-loopback IPv4 resolver in /etc/resolv.conf to check public DNS delegation")
    return resolvers


def resolve_ipv4(server, name):
    answer = subprocess.run(["kdig", "+short", "+time=3", "+retry=1", f"@{server}", name, "A"],
                            capture_output=True, text=True)
    return set(answer.stdout.split()) if answer.returncode == 0 else None


def wait_for_dns(hostname, address, timeout=1800):
    # Query DNS directly: /etc/hosts may map the VM's own FQDN to a loopback address.
    resolvers = recursive_resolvers(address)
    deadline = time.monotonic() + timeout
    names = (hostname, "auth." + hostname)
    while time.monotonic() < deadline:
        if any(all(resolve_ipv4(server, name) == {address} for name in names) for server in resolvers):
            return
        time.sleep(15)
    raise RuntimeError("public DNS did not resolve the delegated Haven zone to this VM within 30 minutes")


def write(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(content)


def nginx_config(hostname, controller_egress_ipv4=None, client_certificate_configured=False):
    if controller_egress_ipv4 is not None:
        try:
            address = ipaddress.IPv4Address(controller_egress_ipv4)
        except (ipaddress.AddressValueError, TypeError):
            raise RuntimeError("invalid controller egress IPv4 address") from None
        if not address.is_global or str(address) != controller_egress_ipv4:
            raise RuntimeError("invalid controller egress IPv4 address")
        if not client_certificate_configured:
            raise RuntimeError("controller egress allowlist requires a client certificate")
        controller_egress_ipv4 = str(address)
    claim_code_access = (f"        allow {controller_egress_ipv4};\n"
                         if controller_egress_ipv4 is not None else "")
    client_certificate = ("""
        ssl_client_certificate /etc/nginx/pilot-controller-client.crt;
        ssl_verify_client optional;""" if client_certificate_configured else "")
    claim_code_authentication = ("            if ($ssl_client_verify != SUCCESS) { return 403; }\n"
                                 if client_certificate_configured else "")
    https = f"""
    server {{
        listen 443;
        server_name {hostname};
        ssl_certificate /etc/letsencrypt/live/{hostname}/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/{hostname}/privkey.pem;
{client_certificate}
        ssl_protocols TLSv1.2 TLSv1.3;
        recursive_error_pages on;
        proxy_buffers 8 16k;
        proxy_buffer_size 32k;
        location = /_haven/pilot/status {{
            access_log off;
            limit_except GET {{ deny all; }}
            set $first_run http://haven-first-run:8080;
            proxy_pass $first_run;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto https;
        }}
        location = /_haven/pilot/claim-code {{
            access_log off;
{claim_code_authentication.rstrip()}
{claim_code_access}            deny all;
            limit_except GET {{ deny all; }}
            proxy_buffering off;
            set $first_run http://haven-first-run:8080;
            proxy_pass $first_run;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Real-IP $remote_addr;
        }}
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
        location = /install {{
            return 302 /install/;
        }}
        location /install/ {{
            if (!-f /var/www/claim/complete.html) {{ return 404; }}
            auth_request /outpost.goauthentik.io/auth/nginx;
            error_page 401 = @authentik_signin;
            auth_request_set $auth_cookie $upstream_http_set_cookie;
            add_header Set-Cookie $auth_cookie;
            client_max_body_size 1k;
            proxy_pass http://unix:/run/haven-install.sock;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto https;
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
    include /etc/nginx/apps/*.conf;
"""
    # HTTP never forwards owner details; Haven names only redirect to HTTPS.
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
        return 404;
    }}
    server {{
        listen 80;
        server_name {hostname} *.{hostname};
        return 301 https://$host$request_uri;
    }}
{https}
}}
""".replace("listen 443;", "listen 443 ssl;")


def certbot(*args):
    return run("certbot", *args, "--config-dir", str(BASE / "secrets/letsencrypt"),
               "--work-dir", str(BASE / "state/certbot"),
               "--logs-dir", str(BASE / "state/certbot-logs"), "--non-interactive")


def docker_create(name, *args):
    provision(f"Preparing {name} (downloading image if needed)", run,
              "docker", "create", "--name", name, "--label", "org.haven.pilot=true",
              "--restart", "no", "--network", NETWORK, *args)


def mount(source, destination, readonly=False):
    return f"type=bind,src={source},dst={destination}" + (",readonly" if readonly else "")


def install_packages():
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    run("apt-get", "-o", "APT::Update::Error-Mode=any", "update", env=env)
    run("apt-get", "-o", "DPkg::Lock::Timeout=600", "install", "-y", "--no-install-recommends",
        "acl", "certbot", "curl", "docker-compose", "knot", "knot-dnsutils",
        "python3-certbot-dns-rfc2136",
        "systemd-timesyncd", "ufw", env=env)
    run("systemctl", "enable", "--now", "systemd-timesyncd.service")


def install_security_tools():
    """Install ClamAV for scheduled scans and Falco for runtime monitoring on the host."""
    keyring = KEYRINGS / FALCO_KEY
    write(keyring, (SCRIPTS / FALCO_KEY).read_text(encoding="ascii"), 0o644)
    write(APT_SOURCES / "falcosecurity.sources",
          "Types: deb\nURIs: https://download.falco.org/packages/deb\nSuites: stable\n"
          f"Components: main\nSigned-By: {keyring}\n", 0o644)
    env = os.environ.copy()
    # Falco's package enables and starts falco-modern-bpf.service; rule auto-updates stay off.
    env.update(DEBIAN_FRONTEND="noninteractive", FALCO_FRONTEND="noninteractive",
               FALCO_DRIVER_CHOICE="modern_ebpf", FALCOCTL_ENABLED="no")
    run("apt-get", "-o", "APT::Update::Error-Mode=any", "update", env=env)
    run("apt-get", "-o", "DPkg::Lock::Timeout=600", "install", "-y", "--no-install-recommends",
        "clamav", "clamav-freshclam", f"falco={FALCO_VERSION}", env=env)
    run("systemctl", "enable", "--now", "clamav-freshclam.service")
    # Falco only alerts, so a kernel it cannot monitor must not stop the Haven from being set up.
    started = subprocess.run(("systemctl", "enable", "--now", "falco-modern-bpf.service"),
                             check=False).returncode == 0
    # A failing probe makes the unit restart after 15 seconds, so check after that window.
    time.sleep(20)
    status = run("systemctl", "show", "-p", "ActiveState", "-p", "NRestarts", "--value",
                 "falco-modern-bpf.service", capture=True).stdout.split()
    if not started or status != ["active", "0"]:
        print(f"WARNING: Falco runtime monitoring did not start cleanly ({' '.join(status)}); "
              "setup continues without it. See journalctl -u falco-modern-bpf.service.",
              file=sys.stderr, flush=True)


def configure_firewall():
    # Replace whatever firewall the provider image shipped with Haven's own rule set.
    run("ufw", "--force", "reset")
    run("ufw", "default", "deny", "incoming")
    run("ufw", "default", "allow", "outgoing")
    run("ufw", "default", "deny", "routed")
    for protocol, port in FIREWALL_ALLOW:
        run("ufw", "allow", "proto", protocol, "from", "any", "to", "0.0.0.0/0", "port", port)
    # Kernel block logs reach the console and would bury the claim code.
    run("ufw", "logging", "off")
    run("ufw", "--force", "enable")
    run("systemctl", "enable", "ufw.service")
    if "Status: active" not in run("ufw", "status", capture=True).stdout:
        raise RuntimeError("host firewall is not active")


def configure_ssh():
    SSHD_DROP_IN.unlink(missing_ok=True)
    write(SSHD_DROP_IN, "PasswordAuthentication no\nKbdInteractiveAuthentication no\n", 0o644)
    run("sshd", "-t")
    run("systemctl", "reload", "ssh.service")
    effective = run("sshd", "-T", capture=True).stdout.lower().splitlines()
    for setting in ("passwordauthentication no", "kbdinteractiveauthentication no"):
        if setting not in effective:
            raise RuntimeError(f"SSH password login is still enabled ({setting.split()[0]})")


def prepare_app_storage():
    for name in ("config", "secrets", "state", "files", "files/photos"):
        (SACRED / name).mkdir(mode=0o700)

    accounts = {}
    for app in PILOT_APPS:
        name = f"haven-{app}"
        run("useradd", "--system", "--user-group", "--no-create-home",
            "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", name)
        account = accounts[app] = pwd.getpwnam(name)
        state = SACRED / "state" / app
        state.mkdir(mode=0o700)
        os.chown(state, account.pw_uid, account.pw_gid)
        (SACRED / "secrets" / app).mkdir(mode=0o700)

    filestash = accounts["filestash"].pw_uid
    immich = accounts["immich"].pw_uid
    hermes = accounts["hermes"].pw_uid
    run("setfacl", "-m",
        f"u:{filestash}:rwx,u:{immich}:--x,u:{hermes}:rx,"
        f"d:u:{filestash}:rwx,d:u:{hermes}:rx",
        str(SACRED / "files"))
    run("setfacl", "-m",
        f"u:{filestash}:rwx,u:{immich}:rwx,u:{hermes}:rx,"
        f"d:u:{filestash}:rwx,d:u:{immich}:rwx,d:u:{hermes}:rx",
        str(SACRED / "files/photos"))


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


def create_containers(hostname, controller_egress_ipv4, client_certificate_configured=False):
    if not SSH_HOST_KEY.is_file():
        raise RuntimeError("SSH host public key is missing")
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
    docker_create("haven-homepage", "--user", "1000:1000", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges",
                  "--env", f"HOMEPAGE_ALLOWED_HOSTS={hostname}",
                  "--mount", mount(BASE / "config/homepage", "/app/config"), HOMEPAGE)
    client_certificate_mount = (("--mount", mount(BASE / "config/pilot-controller-client.crt",
                                                  "/etc/nginx/pilot-controller-client.crt", True))
                                if client_certificate_configured else ())
    docker_create("haven-nginx", "-p", "0.0.0.0:80:80", "-p", "0.0.0.0:443:443",
                  "--mount", mount("/run/haven-install/http.sock", "/run/haven-install.sock", True),
                  "--mount", mount(BASE / "config/nginx.conf", "/etc/nginx/nginx.conf", True),
                  *client_certificate_mount,
                  "--mount", mount(BASE / "config/apps", "/etc/nginx/apps", True),
                  "--mount", mount(BASE / "state/claim", "/var/www/claim", True),
                  "--mount", mount(BASE / "secrets/letsencrypt", "/etc/letsencrypt", True),
                  NGINX)
    nginx_ip = run("docker", "inspect", "-f",
                   "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                   "haven-nginx", capture=True).stdout.strip()
    try:
        nginx_ip = str(ipaddress.IPv4Address(nginx_ip))
    except ipaddress.AddressValueError:
        raise RuntimeError("NGINX has no valid IPv4 address on the pilot network") from None
    if not ipaddress.IPv4Address(nginx_ip).is_private:
        raise RuntimeError("NGINX must have a private IPv4 address on the pilot network")
    first_run_args = [
        "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--env", f"HAVEN_HOSTNAME={hostname}",
        "--env", f"HAVEN_NGINX_IP={nginx_ip}",
        "--mount", mount(BASE / "state/claim", "/state"),
        "--mount", mount(bootstrap_dir, "/run/haven-bootstrap"),
        "--mount", mount(SSH_HOST_KEY, "/app/ssh_host_ed25519_key.pub", True),
        "--mount", mount(SACRED, "/sacred"),
    ]
    if controller_egress_ipv4 is not None:
        first_run_args.extend(("--env", f"HAVEN_CONTROLLER_EGRESS_IPV4={controller_egress_ipv4}"))
    docker_create("haven-first-run", *first_run_args, "haven-first-run:pilot")


def unit_files():
    service = """[Unit]
Description=Haven pilot guest services
Requires=docker.service
Requires=haven-install.socket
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
After=haven-pilot.service knot.service
[Service]
Type=oneshot
ExecStartPre=/usr/bin/systemctl is-active --quiet haven-pilot.service
ExecStartPre=/usr/bin/systemctl is-active --quiet knot.service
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
    apps = """[Unit]
Description=Haven pilot optional apps
Requires=haven-pilot.service
After=haven-pilot.service
BindsTo=haven-pilot.service
[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=1800
ExecStart=/usr/bin/python3 /usr/local/lib/haven/haven-app.py start-all
ExecStop=/usr/bin/python3 /usr/local/lib/haven/haven-app.py stop-all
[Install]
WantedBy=haven-pilot.service
"""
    write(SYSTEMD / "haven-pilot.service", service, 0o644)
    write(SYSTEMD / "haven-apps.service", apps, 0o644)
    write(SYSTEMD / "haven-install.socket", """[Unit]
Description=Haven application installer socket
Before=haven-pilot.service
[Socket]
ListenStream=/run/haven-install/http.sock
SocketMode=0666
DirectoryMode=0700
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
""", 0o644)
    write(SYSTEMD / "haven-install.service", """[Unit]
Description=Haven application installer
Requires=docker.service
After=docker.service srv-haven-bootstrap.mount srv-haven-sacred.mount
RequiresMountsFor=/srv/haven/bootstrap /srv/haven/sacred
BindsTo=docker.service srv-haven-bootstrap.mount srv-haven-sacred.mount
[Service]
ExecStartPre=/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-mount
ExecStartPre=/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-sacred-mount
ExecStart=/usr/bin/python3 /usr/local/lib/haven/haven-install.py
UMask=0077
NoNewPrivileges=yes
TimeoutStopSec=30
""", 0o644)
    write(SYSTEMD / "haven-cert-renew.service", renewal, 0o644)
    write(SYSTEMD / "haven-cert-renew.timer", timer, 0o644)
    # Report-only: detections or scan errors fail the unit and are listed in the journal.
    # clamscan parses untrusted files, so it runs unprivileged with read-only filesystem
    # access, no network, and only the capability to read every file.
    write(SYSTEMD / "haven-malware-scan.service", """[Unit]
Description=Haven scheduled malware scan of bootstrap and sacred disks
After=srv-haven-bootstrap.mount srv-haven-sacred.mount
RequiresMountsFor=/srv/haven/bootstrap /srv/haven/sacred
[Service]
Type=oneshot
ExecStartPre=+/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-mount
ExecStartPre=+/usr/bin/python3 /usr/local/lib/haven/setup-runtime.py --verify-sacred-mount
ExecStart=/usr/bin/clamscan --recursive --infected --cross-fs=no /srv/haven/bootstrap /srv/haven/sacred
User=clamav
Group=clamav
AmbientCapabilities=CAP_DAC_READ_SEARCH
CapabilityBoundingSet=CAP_DAC_READ_SEARCH
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
PrivateNetwork=yes
RestrictAddressFamilies=AF_UNIX
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
Nice=19
IOSchedulingClass=idle
CPUSchedulingPolicy=batch
""", 0o644)
    write(SYSTEMD / "haven-malware-scan.timer", """[Unit]
Description=Nightly Haven malware scan
[Timer]
OnCalendar=*-*-* 02:30:00
RandomizedDelaySec=30m
Persistent=true
[Install]
WantedBy=timers.target
""", 0o644)


def setup():
    progress("Provisioning started. Progress updates repeat every 30s during long stages; "
             "do not enter owner details until HTTPS is ready.")
    provision("Verifying storage", verify_disks)
    hostname, email, controller_egress_ipv4, controller_client_certificate = instance()
    marker = STATE / "first-run-setup-started"
    write(marker, "First Run Process attempted; do not rerun on this VM.\n")
    if BASE.exists() or BASE.is_symlink():
        raise RuntimeError("first-run directory already exists; refusing to overwrite it")
    BASE.mkdir(mode=0o700)
    for name in ("config", "config/apps", "config/homepage", "secrets", "state", "state/claim",
                 "state/postgres", "state/authentik-media", "state/authentik-templates"):
        (BASE / name).mkdir(mode=0o700, parents=True, exist_ok=True)
    (BASE / "state/claim").chmod(0o755)
    report_controller_progress("starting")
    report_controller_progress("storage_verified")
    for name in ("state/authentik-media", "state/authentik-templates", "config/homepage"):
        os.chown(BASE / name, 1000, 1000)
    spec = importlib.util.spec_from_file_location("haven_app", Path(__file__).with_name("haven-app.py"))
    apps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(apps)
    for name, content in (("settings.yaml", "title: Haven\n"),
                          ("services.yaml", json.dumps([apps.homepage_entry(hostname)]) + "\n"),
                          ("bookmarks.yaml", "[]\n"),
                          ("widgets.yaml", "[]\n"), ("docker.yaml", "{}\n")):
        path = BASE / "config/homepage" / name
        write(path, content)
        os.chown(path, 1000, 1000)
    provision("Installing storage, DNS, certificate and time-sync packages", install_packages)
    provision("Installing ClamAV malware scanning and Falco runtime monitoring", install_security_tools)
    verify_disks()
    provision("Preparing pilot app accounts and sacred storage", prepare_app_storage)
    provision("Waiting for clock synchronization (up to 2 minutes)", wait_for_clock)
    provision("Disabling SSH password login", configure_ssh)
    provision("Configuring host firewall", configure_firewall)
    address = public_ipv4()
    provision("Configuring authoritative DNS", configure_dns, hostname, address)
    provision("Waiting for public DNS delegation (up to 30 minutes)", wait_for_dns, hostname, address)
    report_controller_progress("network_ready")
    provision("Requesting base and wildcard HTTPS certificate", certbot,
              "certonly", "--authenticator", "dns-rfc2136",
              "--dns-rfc2136-credentials", str(BASE / "secrets/rfc2136.ini"),
              "--dns-rfc2136-propagation-seconds", "10", "--agree-tos",
              "--email", email, "-d", hostname, "-d", "*." + hostname)
    report_controller_progress("certificate_ready")
    verify_disks()
    write(BASE / "config/nginx.conf", nginx_config(
        hostname, controller_egress_ipv4, controller_client_certificate is not None))
    if controller_client_certificate is not None:
        write(BASE / "config/pilot-controller-client.crt", controller_client_certificate, 0o644)
    write(BASE / "config/Dockerfile", f"""FROM {PYTHON}
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client openssl && rm -rf /var/lib/apt/lists/*
COPY first-run.py /app/first-run.py
CMD ["python", "/app/first-run.py"]
""")
    provision("Building FirstRun container image", run,
              "docker", "build", "-t", "haven-first-run:pilot", "-f",
              str(BASE / "config/Dockerfile"), str(SCRIPTS))
    run("docker", "network", "create", "--label", "org.haven.pilot=true", NETWORK)
    run("docker", "network", "create", "--label", "org.haven.pilot=true", "--subnet", APPS_SUBNET,
        "--gateway", "10.249.0.1", APPS_NETWORK)
    unit_files()
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", "haven-install.socket")
    create_containers(hostname, controller_egress_ipv4, controller_client_certificate is not None)
    run("docker", "network", "connect", "--ip", APPS_NGINX_IP, APPS_NETWORK, "haven-nginx")
    HAVEN_APP_LINK.unlink(missing_ok=True)
    HAVEN_APP_LINK.symlink_to(SCRIPTS / "haven-app.py")
    write(STATE / "first-run-configured", "Haven pilot containers configured.\n")
    report_controller_progress("services_ready")
    progress("Starting guest services; database and identity initialization may take several minutes.")
    run("systemctl", "start", "haven-pilot.service")
    run("systemctl", "enable", "haven-pilot.service")
    run("systemctl", "enable", "--now", "haven-apps.service")
    run("systemctl", "enable", "--now", "haven-cert-renew.timer")
    run("systemctl", "enable", "--now", "haven-malware-scan.timer")
    progress(f"Provisioning complete. Open https://{hostname}/ and use the claim code on this console.")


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
    provision("Checking service storage", verify_disks)
    provision("Waiting for clock synchronization (up to 2 minutes)", wait_for_clock)
    if not (STATE / "first-run-configured").is_file():
        raise RuntimeError("First Run Process was not fully configured; rebuild the VM")
    hostname, _, _, _ = instance()
    claim = BASE / "state/claim/claim.sqlite3"
    module = claim_module()
    module.remove_claim_code(claim)
    claim_state = module.state(claim) if claim.exists() else None
    if claim_state == "completed":
        module.write_completed(claim.parent)
    elif claim_state not in (None, "open"):
        print(f"FirstRun claim is {claim_state}; rebuild the disposable VM.", file=sys.stderr, flush=True)
    else:
        report_controller_progress("services_ready")
    with stage("Starting database (readiness wait up to 2 minutes)"):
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
    with stage("Starting identity services (health wait up to 15 minutes)"):
        run("docker", "start", "haven-authentik-server", "haven-authentik-worker")
        wait_for_authentik()
    provision("Finalizing identity bootstrap (health wait up to 15 minutes)", retire_bootstrap_worker)
    with stage("Starting Homepage (health wait up to 2 minutes)"):
        run("docker", "start", "haven-homepage")
        wait_for_homepage()
    if claim_state in (None, "open"):
        run("docker", "start", "haven-first-run")
        provision("Waiting for identity flows and SSO (up to 5 minutes)", run,
                  "docker", "exec", "haven-first-run", "python", "/app/first-run.py", "--wait-authentik")
    run("docker", "start", "haven-nginx")
    if claim_state in (None, "open"):
        with stage("Verifying trusted HTTPS (up to 2 minutes)"):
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
        progress(f"HTTPS is ready at https://{hostname}/.")
        report_controller_progress("https_ready")
        if claim_state is None:
            module.initialize(claim, Path("/dev/console"))


def stop():
    run("docker", "stop", *CONTAINERS)


def renew(dry_run=False):
    verify_disks()
    for unit in ("haven-pilot.service", "knot.service"):
        run("systemctl", "is-active", "--quiet", unit)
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
        elif not sys.argv[1:]:
            setup()
        else:
            raise RuntimeError("invalid arguments")
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        if (BASE / "state/claim").is_dir():
            report_controller_progress("failed")
        progress("Guest operation FAILED. Inspect journalctl -u haven-first-boot.service "
                 "-u haven-pilot.service for details; do not rerun provisioning on this VM.")
        print(f"Haven First Run Process failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
