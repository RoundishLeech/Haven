#!/usr/bin/env python3
"""Install and operate the Haven pilot's optional apps from inside the VM."""

import argparse
import fcntl
import json
import os
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS = Path("/usr/local/lib/haven")
RECIPES = SCRIPTS / "apps"
SACRED = Path("/srv/haven/sacred")
BASE = Path("/srv/haven/bootstrap/first-run")
NGINX_APPS = BASE / "config/apps"
HOMEPAGE_SERVICES = BASE / "config/homepage/services.yaml"
CLAIM_COMPLETE = BASE / "state/claim/complete.html"
APP_ADMIN_TOKEN = SACRED / "secrets/haven-app-admin-token"
OWNER = SACRED / "first-run/owner.json"
INSTANCE = Path("/etc/haven/instance.json")
LOCK = Path("/run/haven-app.lock")
NGINX = "haven-nginx"
AUTHENTIK = "haven-authentik-server"
PILOT_NETWORK = "haven-pilot"
APPS_NETWORK = "haven-apps"
HOMEPAGE_UID = 1000
APPS = ("filestash", "immich", "openwebui")
FLOWS = ("default-provider-authorization-implicit-consent", "default-provider-invalidation-flow")
SCOPES = ("openid", "email", "profile")
HEALTH_TIMEOUT = 900
AUTH_TIMEOUT = 180


class AppError(RuntimeError):
    pass


def log(message):
    print(f"[haven-app] {message}", flush=True)


def run(*args, capture=False, input=None, check=True):
    return subprocess.run(args, check=check, text=True, input=input,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)


def verify_disks():
    for flag in ("--verify-mount", "--verify-sacred-mount"):
        run("/usr/bin/python3", str(SCRIPTS / "setup-runtime.py"), flag)


def hostname():
    value = json.loads(INSTANCE.read_text(encoding="utf-8"))["hostname"]
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if not isinstance(value, str) or not re.fullmatch(rf"{label}\.hvn\.nz", value):
        raise AppError("invalid guest hostname")
    return value


def recipe(app):
    if app not in APPS:
        raise AppError(f"unknown app {app!r}; choose one of: {', '.join(APPS)}")
    data = json.loads((RECIPES / app / "recipe.json").read_text(encoding="utf-8"))
    if data.get("auth") not in ("forward", "forward-header"):
        raise AppError(f"{app} recipe has an unsupported auth mode")
    for path in data.get("blocked_paths", []):
        if not re.fullmatch(r"/[a-z0-9-]+", path):
            raise AppError(f"{app} recipe has an invalid blocked path")
    if not re.fullmatch(r"[0-9]+[kmg]", data["client_max_body_size"]):
        raise AppError(f"{app} recipe has an invalid upload size")
    upstream = data["upstream"]
    if (not re.fullmatch(r"haven-app-[a-z0-9-]+", upstream["container"])
            or type(upstream["port"]) is not int or not upstream["health"].startswith("/")):
        raise AppError(f"{app} recipe has an invalid upstream")
    return data


def paths(app):
    return {
        "config": SACRED / "config" / app,
        "secrets": SACRED / "secrets" / app,
        "state": SACRED / "state" / app,
        "files": SACRED / "files",
        "photos": SACRED / "files/photos",
    }


def account(app):
    return pwd.getpwnam(f"haven-{app}")


def write_file(path, content, mode=0o600, uid=0, gid=0):
    """Atomically replace a file with the given owner and mode."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchown(file.fileno(), uid, gid)
            os.fchmod(file.fileno(), mode)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def read_env(path):
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                key, _, value = line.partition("=")
                values[key] = value
    return values


def load_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def record_path(app):
    return paths(app)["config"] / "install.json"


def save_record(app, record):
    write_file(record_path(app), json.dumps(record, indent=2, sort_keys=True) + "\n")


def installed():
    return [app for app in APPS if record_path(app).exists()]


# Secrets, app configuration and Compose rendering


def ensure_secrets(app):
    """Create missing generated secrets; existing secrets are preserved."""
    directory = paths(app)["secrets"]
    if not directory.is_dir():
        raise AppError(f"{directory} is missing; the sacred layout was not prepared")
    env_path, private_path = directory / "app.env", directory / "haven.json"
    env, private = read_env(env_path), load_json(private_path, {})
    if app == "filestash":
        env.setdefault("LOCAL_BACKEND_SECRET", secrets.token_hex(32))
    elif app == "openwebui":
        env.setdefault("WEBUI_SECRET_KEY", secrets.token_hex(32))
        key_file = directory / "openrouter-api-key"
        if "OPENAI_API_KEY" not in env and key_file.exists():
            key = key_file.read_text(encoding="ascii").strip()
            if not re.fullmatch(r"[!-~]{1,512}", key):
                raise AppError("stored OpenRouter API key is invalid")
            env["OPENAI_API_KEY"] = key
    elif app == "immich":
        env.setdefault("DB_PASSWORD", secrets.token_hex(32))
        env["POSTGRES_PASSWORD"] = env["DB_PASSWORD"]
        private.setdefault("oidc_client_id", "haven-immich-" + secrets.token_hex(8))
        private.setdefault("oidc_client_secret", secrets.token_urlsafe(48))
        private.setdefault("admin_password", secrets.token_urlsafe(32))
    write_file(env_path, "".join(f"{key}={value}\n" for key, value in env.items()))
    write_file(private_path, json.dumps(private, indent=2, sort_keys=True) + "\n")
    return env, private


def filestash_config(host, backend_secret):
    mapping = {"Files": {"type": "local", "password": backend_secret, "path": "/files/"}}
    return {
        "general": {"name": "Haven Files", "host": f"filestash.{host}",
                    "secret_key": secrets.token_hex(8), "force_ssl": False,
                    "upload_button": True},
        "features": {"share": {"enable": False}},
        "log": {"telemetry": False},
        # Not a bcrypt hash, so no password can open the admin console.
        "auth": {"admin": "!locked"},
        "connections": [{"type": "local", "label": "Files"}],
        "middleware": {
            "identity_provider": {"type": "passthrough",
                                  "params": json.dumps({"type": "passthrough", "strategy": "direct"})},
            "attribute_mapping": {"related_backend": "Files", "params": json.dumps(mapping)},
        },
    }


def immich_config(host, private):
    return {
        "oauth": {
            "enabled": True, "issuerUrl": f"https://auth.{host}/application/o/haven-immich-oidc/",
            "clientId": private["oidc_client_id"], "clientSecret": private["oidc_client_secret"],
            "autoLaunch": True, "autoRegister": False, "buttonText": "Sign in with Haven",
            "signingAlgorithm": "HS256", "scope": "openid email profile",
            "mobileOverrideEnabled": False,
        },
        "passwordLogin": {"enabled": False},
        "machineLearning": {"enabled": False},
        "newVersionCheck": {"enabled": False},
        "server": {"externalDomain": f"https://immich.{host}"},
    }


def prepare(app, data, host):
    verify_disks()
    user = account(app)
    location = paths(app)
    for path in (location["state"], location["files"], location["photos"]):
        if not path.is_dir():
            raise AppError(f"{path} is missing; the sacred layout was not prepared")
    for name in data["state_dirs"]:
        directory = location["state"] / name
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(directory, user.pw_uid, user.pw_gid)
    env, private = ensure_secrets(app)
    if app == "filestash":
        config = location["state"] / "state/config/config.json"
        if not config.exists():
            write_file(config, json.dumps(filestash_config(host, env["LOCAL_BACKEND_SECRET"]), indent=2),
                       0o600, user.pw_uid, user.pw_gid)
    elif app == "immich":
        write_file(location["secrets"] / "immich.json", json.dumps(immich_config(host, private), indent=2),
                   0o640, 0, user.pw_gid)
    config = location["config"]
    config.mkdir(mode=0o700, exist_ok=True)
    shutil.copyfile(RECIPES / app / "compose.yml", config / "compose.yml")
    write_file(config / "compose.env", "".join(f"{key}={value}\n" for key, value in {
        "APP_UID": user.pw_uid, "APP_GID": user.pw_gid, "HAVEN_HOSTNAME": host,
        "STATE": location["state"], "SECRETS": location["secrets"],
        "FILES": location["files"], "PHOTOS": location["photos"],
    }.items()))
    return private


def compose(app, *args, capture=False):
    config = paths(app)["config"]
    return run("docker-compose", "--project-directory", str(config), "-f", str(config / "compose.yml"),
               "--env-file", str(config / "compose.env"), *args, capture=capture)


def require_network():
    result = run("docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", NGINX, capture=True)
    if APPS_NETWORK not in json.loads(result.stdout):
        raise AppError(f"{NGINX} is not connected to the {APPS_NETWORK} network")


# NGINX route


def nginx_route(app, data, host):
    upstream = data["upstream"]
    identity = ""
    if data["auth"] == "forward-header":
        # proxy_set_header replaces any client-supplied header with the same name.
        identity = """
            auth_request_set $haven_email $upstream_http_x_authentik_email;
            auth_request_set $haven_name $upstream_http_x_authentik_name;
            proxy_set_header X-Haven-Email $haven_email;
            proxy_set_header X-Haven-Name $haven_name;"""
    blocked = "".join(f"        location ~ ^{path}(/|$) {{ return 403; }}\n"
                      for path in data.get("blocked_paths", []))
    return f"""# Generated by haven-app for {app}; do not edit.
    server {{
        listen 443 ssl;
        server_name {app}.{host};
        ssl_certificate /etc/letsencrypt/live/{host}/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/{host}/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;
        if (!-f /var/www/claim/complete.html) {{ return 404; }}
        client_max_body_size {data["client_max_body_size"]};
        proxy_buffers 8 16k;
        proxy_buffer_size 32k;
{blocked}        location / {{
            auth_request /outpost.goauthentik.io/auth/nginx;
            error_page 401 = @authentik_signin;
            auth_request_set $auth_cookie $upstream_http_set_cookie;
            add_header Set-Cookie $auth_cookie;{identity}
            set $app http://{upstream["container"]}:{upstream["port"]};
            proxy_pass $app;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_request_buffering off;
            proxy_read_timeout 600s;
            proxy_send_timeout 600s;
        }}
        location /outpost.goauthentik.io {{
            set $outpost http://{AUTHENTIK}:9000;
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
"""


def reload_nginx():
    run("docker", "exec", NGINX, "nginx", "-t", capture=True)
    run("docker", "exec", NGINX, "nginx", "-s", "reload", capture=True)


def apply_route(app, content):
    path = NGINX_APPS / f"{app}.conf"
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    write_file(path, content, 0o644)
    try:
        reload_nginx()
    except subprocess.CalledProcessError as error:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            write_file(path, previous, 0o644)
        subprocess.run(["docker", "exec", NGINX, "nginx", "-s", "reload"], capture_output=True)
        detail = (error.stderr or "").strip().splitlines()[-1:] or ["unknown error"]
        raise AppError(f"NGINX rejected the {app} route and it was rolled back: {detail[0]}") from None


def remove_route(app):
    path = NGINX_APPS / f"{app}.conf"
    if path.exists():
        path.unlink()
        reload_nginx()


# Authentik


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def authentik(method, path, body=None, *, missing_ok=False):
    token = APP_ADMIN_TOKEN.read_text(encoding="ascii").strip()
    if not token:
        raise AppError("Authentik app-admin token is missing")
    address = run("docker", "inspect", "-f",
                  "{{(index .NetworkSettings.Networks \"" + PILOT_NETWORK + "\").IPAddress}}",
                  AUTHENTIK, capture=True).stdout.strip()
    request = urllib.request.Request(
        f"http://{address}:9000{path}",
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "Host": "auth." + hostname(), "X-Forwarded-Proto": "https"},
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=30) as response:
            content = response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as error:
        if missing_ok and error.code == 404:
            return None
        raise AppError(f"Authentik {method} {path} returned HTTP {error.code}") from None
    except urllib.error.URLError:
        raise AppError(f"Authentik {method} {path} could not be reached") from None
    if len(content) > 1024 * 1024:
        raise AppError("Authentik response exceeded the size limit")
    return json.loads(content) if content else None


def unique(results, predicate, description):
    matches = [item for item in results if predicate(item)]
    if len(matches) != 1:
        raise AppError(f"Authentik {description} was not found uniquely")
    return matches[0]


def authentik_flows():
    flows = []
    for slug in FLOWS:
        result = authentik("GET", "/api/v3/flows/instances/?slug=" + slug)
        flows.append(unique(result["results"], lambda flow: flow["slug"] == slug, f"flow {slug}")["pk"])
    return flows


def embedded_outpost():
    result = authentik("GET", "/api/v3/outposts/instances/"
                       "?managed__iexact=goauthentik.io%2Foutposts%2Fembedded")
    return unique(result["results"], lambda outpost: outpost["managed"] == "goauthentik.io/outposts/embedded"
                  and outpost["type"] == "proxy", "embedded outpost")


def provision_authentik(app, data, host, record, private):
    authorization, invalidation = authentik_flows()
    if "proxy_provider" not in record:
        provider = authentik("POST", "/api/v3/providers/proxy/", {
            "name": f"Haven {data['title']}", "mode": "forward_single",
            "external_host": f"https://{app}.{host}",
            "authorization_flow": authorization, "invalidation_flow": invalidation,
        })
        record["proxy_provider"] = provider["pk"]
        save_record(app, record)
    if "application" not in record:
        authentik("POST", "/api/v3/core/applications/", {
            "name": data["title"], "slug": f"haven-{app}", "provider": record["proxy_provider"],
            "meta_launch_url": f"https://{app}.{host}/",
        })
        record["application"] = f"haven-{app}"
        save_record(app, record)
    outpost = embedded_outpost()
    if record["proxy_provider"] not in outpost["providers"]:
        authentik("PATCH", f"/api/v3/outposts/instances/{outpost['pk']}/", {
            "providers": outpost["providers"] + [record["proxy_provider"]],
        })
    if "oidc" not in data:
        return
    if "oidc_provider" not in record:
        mappings = []
        for scope in SCOPES:
            managed = f"goauthentik.io/providers/oauth2/scope-{scope}"
            result = authentik("GET", "/api/v3/propertymappings/provider/scope/?managed=" +
                               urllib.request.quote(managed, safe=""))
            mappings.append(unique(result["results"], lambda item: item["managed"] == managed,
                                   f"{scope} scope mapping")["pk"])
        provider = authentik("POST", "/api/v3/providers/oauth2/", {
            "name": f"Haven {data['title']} OIDC", "client_type": "confidential",
            "client_id": private["oidc_client_id"], "client_secret": private["oidc_client_secret"],
            "authorization_flow": authorization, "invalidation_flow": invalidation,
            "redirect_uris": [{"matching_mode": "strict", "url": f"https://{app}.{host}{path}"}
                              for path in data["oidc"]["redirect_paths"]],
            "property_mappings": mappings,
        })
        record["oidc_provider"] = provider["pk"]
        save_record(app, record)
    if "oidc_application" not in record:
        authentik("POST", "/api/v3/core/applications/", {
            "name": f"{data['title']} sign-in", "slug": f"haven-{app}-oidc",
            "provider": record["oidc_provider"], "meta_launch_url": "blank://blank",
        })
        record["oidc_application"] = f"haven-{app}-oidc"
        save_record(app, record)


def deprovision_authentik(app, record):
    for key, path in (("oidc_application", "/api/v3/core/applications/{}/"),
                      ("application", "/api/v3/core/applications/{}/"),
                      ("oidc_provider", "/api/v3/providers/oauth2/{}/"),
                      ("proxy_provider", "/api/v3/providers/proxy/{}/")):
        if key in record:
            authentik("DELETE", path.format(record[key]), missing_ok=True)
            del record[key]
            save_record(app, record)


# Health and authentication checks


def container_states(app):
    result = run("docker", "ps", "-a", "--filter", f"label=org.haven.app={app}",
                 "--format", "{{.Names}}", capture=True)
    states = {}
    for name in sorted(result.stdout.split()):
        states[name] = run("docker", "inspect", "-f",
                           "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                           name, capture=True).stdout.strip()
    return states


def nginx_fetch(url, data=None):
    args = ["docker", "exec", "-i", NGINX, "curl", "--silent", "--show-error", "--noproxy", "*",
            "--max-time", "10", "--fail"]
    if data is not None:
        args += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
    return subprocess.run(args + [url], input=json.dumps(data) if data is not None else None,
                          capture_output=True, text=True)


def wait_healthy(app, data, timeout=HEALTH_TIMEOUT):
    upstream = data["upstream"]
    url = f"http://{upstream['container']}:{upstream['port']}{upstream['health']}"
    deadline = time.monotonic() + timeout
    states = {}
    while time.monotonic() < deadline:
        states = container_states(app)
        if any(state.startswith(("exited", "dead")) for state in states.values()):
            raise AppError(f"{app} containers stopped during startup: {states}")
        if states and all(state in ("running", "running healthy") for state in states.values()):
            if nginx_fetch(url).returncode == 0:
                return
        time.sleep(3)
    raise AppError(f"{app} did not become healthy within {timeout}s: {states}")


def probe(host, name, path="/"):
    result = run("curl", "--silent", "--noproxy", "*", "--max-time", "10", "-o", "/dev/null",
                 "-w", "%{http_code} %{redirect_url}", "--resolve", f"{name}.{host}:443:127.0.0.1",
                 f"https://{name}.{host}{path}", capture=True, check=False)
    return result.stdout.strip()


def check_auth(app, data, host, timeout=AUTH_TIMEOUT):
    """Unauthenticated requests must be redirected to Authentik, never served."""
    expected = f"302 https://{app}.{host}/outpost.goauthentik.io/start?"
    deadline = time.monotonic() + timeout
    result = ""
    while time.monotonic() < deadline:
        result = probe(host, app)
        if result.startswith(expected):
            break
        if result.startswith("200"):
            raise AppError(f"{app} was served without authentication")
        time.sleep(3)
    else:
        raise AppError(f"{app} did not redirect unauthenticated requests to Authentik: {result!r}")
    for path in data.get("blocked_paths", []):
        if not probe(host, app, path + "/").startswith("403"):
            raise AppError(f"{app} path {path} is not blocked")


def immich_admin(private):
    """Create Immich's admin with the owner's email so Authentik sign-in links to it."""
    base = "http://haven-app-immich:2283"
    result = nginx_fetch(base + "/api/server/config")
    if result.returncode != 0:
        raise AppError("could not read Immich server configuration")
    if json.loads(result.stdout).get("isInitialized"):
        return
    owner = json.loads(OWNER.read_text(encoding="utf-8"))
    result = nginx_fetch(base + "/api/auth/admin-sign-up", {
        "email": owner["external_email"].strip().lower(),
        "name": f"{owner['first_name']} {owner['surname']}".strip(),
        "password": private["admin_password"],
    })
    if result.returncode != 0:
        raise AppError("could not create the Immich owner account")


def homepage_entry(host):
    return {"Haven": [{"Install apps": {
        "href": f"https://{host}/install/",
        "description": "Install Haven-configured applications",
        "icon": "mdi-download",
    }}]}


def publish_homepage(host):
    entries = []
    for app in installed():
        record = load_json(record_path(app), {})
        if record.get("published"):
            data = recipe(app)
            entries.append({data["title"]: {"href": f"https://{app}.{host}/",
                                            "description": data["description"],
                                            "icon": data["icon"]}})
    services = [homepage_entry(host)]
    if entries:
        services.append({"Apps": entries})
    write_file(HOMEPAGE_SERVICES, json.dumps(services, indent=2) + "\n", 0o600, HOMEPAGE_UID, HOMEPAGE_UID)


# Lifecycle


def require_ready():
    if os.geteuid() != 0:
        raise AppError("haven-app must run as root")
    if not CLAIM_COMPLETE.exists():
        raise AppError("FirstRun is not complete; complete the owner claim first")
    if not APP_ADMIN_TOKEN.exists():
        raise AppError("Authentik app-admin token is missing")


def deploy(app, data, host, private, record, *, recreate):
    log(f"{app}: pulling pinned images (this can take several minutes).")
    compose(app, "pull", "--quiet")
    log(f"{app}: starting containers.")
    require_network()
    compose(app, "up", "--detach", "--pull", "never", *(["--force-recreate"] if recreate else []))
    log(f"{app}: waiting for health checks.")
    wait_healthy(app, data)
    log(f"{app}: configuring Authentik.")
    provision_authentik(app, data, host, record, private)
    log(f"{app}: configuring the NGINX route.")
    apply_route(app, nginx_route(app, data, host))
    log(f"{app}: checking that sign-in is required.")
    check_auth(app, data, host)
    if app == "immich":
        immich_admin(private)
    record["published"] = True
    save_record(app, record)
    publish_homepage(host)


def install(app):
    data, host = recipe(app), hostname()
    if record_path(app).exists():
        raise AppError(f"{app} is already installed; use recreate or remove")
    log(f"{app}: preparing storage, secrets and configuration.")
    private = prepare(app, data, host)
    record = {"app": app, "published": False}
    save_record(app, record)
    try:
        deploy(app, data, host, private, record, recreate=False)
    except BaseException as error:
        log(f"{app}: install failed ({error}); rolling back without deleting data.")
        try:
            teardown(app)
        except Exception as cleanup:
            log(f"{app}: rollback incomplete ({cleanup}); run 'haven-app remove {app}' to retry.")
        raise
    log(f"{app}: installed at https://{app}.{host}/")


def recreate(app):
    data, host = recipe(app), hostname()
    record = load_json(record_path(app))
    if record is None:
        raise AppError(f"{app} is not installed")
    private = prepare(app, data, host)
    deploy(app, data, host, private, record, recreate=True)
    log(f"{app}: recreated; data was preserved.")


def teardown(app):
    """Remove an app's containers, route and sign-in configuration; keep its data and secrets."""
    record = load_json(record_path(app), {})
    host = hostname()
    errors = []
    steps = (
        ("Homepage entry", lambda: (record.update(published=False), save_record(app, record),
                                    publish_homepage(host))),
        ("NGINX route", lambda: remove_route(app)),
        ("Authentik configuration", lambda: deprovision_authentik(app, record)),
        ("containers", lambda: compose(app, "down") if (paths(app)["config"] / "compose.yml").exists() else None),
    )
    for name, step in steps:
        try:
            step()
        except (OSError, ValueError, KeyError, AppError, subprocess.CalledProcessError) as error:
            errors.append(f"{name}: {error}")
    if errors:
        raise AppError("removal incomplete; " + "; ".join(errors))
    shutil.rmtree(paths(app)["config"])


def remove(app):
    recipe(app)
    if not paths(app)["config"].exists():
        raise AppError(f"{app} is not installed")
    teardown(app)
    location = paths(app)
    log(f"{app}: removed. Data and credentials were kept in {location['state']} and {location['secrets']}.")


def start_all():
    """Start installed apps after verified storage; continue past individual failures."""
    verify_disks()
    failed = []
    for app in installed():
        try:
            require_network()
            compose(app, "up", "--detach", "--pull", "never")
            wait_healthy(app, recipe(app))
            log(f"{app}: running.")
        except (OSError, ValueError, KeyError, AppError, subprocess.CalledProcessError) as error:
            log(f"{app}: FAILED to start: {error}")
            failed.append(app)
    return failed


def stop_all():
    failed = []
    for app in installed():
        try:
            compose(app, "stop")
        except subprocess.CalledProcessError:
            failed.append(app)
    return failed


def status():
    for app in APPS:
        record = load_json(record_path(app)) if record_path(app).exists() else None
        if record is None:
            print(f"{app}: not installed")
            continue
        states = container_states(app)
        summary = ", ".join(f"{name}={state}" for name, state in states.items()) or "no containers"
        print(f"{app}: installed{'' if record.get('published') else ' (incomplete)'}; {summary}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="haven-app", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "remove"):
        commands.add_parser(name).add_argument("app", choices=APPS)
    recreate_parser = commands.add_parser("recreate")
    target = recreate_parser.add_mutually_exclusive_group(required=True)
    target.add_argument("app", nargs="?", choices=APPS)
    target.add_argument("--all", action="store_true")
    for name in ("status", "start-all", "stop-all"):
        commands.add_parser(name)
    args = parser.parse_args(argv)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if args.command == "status":
                status()
                return 0
            if args.command == "stop-all":
                return 1 if stop_all() else 0
            if args.command == "start-all":
                return 1 if start_all() else 0
            require_ready()
            if args.command == "install":
                install(args.app)
            elif args.command == "remove":
                remove(args.app)
            elif args.all:
                failed = []
                for app in installed():
                    try:
                        recreate(app)
                    except (OSError, ValueError, KeyError, AppError, subprocess.CalledProcessError) as error:
                        log(f"{app}: recreate FAILED: {error}")
                        failed.append(app)
                if failed:
                    log("recreate failed for: " + ", ".join(failed))
                    return 1
            else:
                recreate(args.app)
        except (OSError, ValueError, KeyError, AppError, subprocess.CalledProcessError) as error:
            log(f"FAILED: {error}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
