"""Provider-neutral helpers shared by the Haven pilot controller backends."""

import hashlib
import base64
import http.client
import ipaddress
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class ControllerError(Exception):
    pass


LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
GUEST_REPO = "RoundishLeech/Haven"
GUEST_RELEASES = f"https://api.github.com/repos/{GUEST_REPO}/releases?per_page=50"
GUEST_BUNDLE = "haven-guest.tar.gz"
GUEST_TAG = re.compile(r"guest-v[0-9]+\.[0-9]+\.[0-9]+(?:-pilot\.[0-9]+)?")


def positive_integer(value, name):
    if type(value) is not int or value <= 0:
        raise ControllerError(f"{name} must be a positive integer")
    return value


def exact_fields(value, fields, name):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ControllerError(f"{name} must contain exactly: {', '.join(fields)}")


def validate_common(value, fields):
    """Validate the request fields shared by every provider."""
    if (not isinstance(value, dict) or not set(fields).issubset(value)
            or set(value) - set(fields) - {"acme_email", "guest_bundle"}):
        raise ControllerError("request must contain the required fields and optional acme_email, guest_bundle")
    if type(value["version"]) is not int or value["version"] != 1:
        raise ControllerError("version must be 1")
    hostname = value["hostname"]
    if (not isinstance(hostname, str) or len(hostname) > 253
            or not re.fullmatch(rf"{LABEL}(?:\.{LABEL})+", hostname)):
        raise ControllerError("hostname must be a lowercase ASCII FQDN")
    email = value.get("acme_email", "hosting@hvn.nz")
    if (not isinstance(email, str) or len(email) > 254
            or not re.fullmatch(rf"[A-Za-z0-9.!#$%&'*+/=?^_`{{|}}~-]+@{LABEL}(?:\.{LABEL})+", email, re.IGNORECASE)
            or email.startswith(".") or ".." in email.split("@")[0]
            or email.split("@")[0].endswith(".") or len(email.split("@")[0]) > 64):
        raise ControllerError("acme_email must be a valid ASCII email address")
    if "guest_bundle" in value:
        validate_bundle(value["guest_bundle"])


def validate_bundle(bundle):
    if isinstance(bundle, dict) and set(bundle) == {"release"}:
        release = bundle["release"]
        if not isinstance(release, str) or (release != "newest" and not GUEST_TAG.fullmatch(release)):
            raise ControllerError('guest_bundle.release must be "newest" or a guest-vX.Y.Z[-pilot.N] tag')
        return
    if not isinstance(bundle, dict) or set(bundle) != {"url", "sha256"}:
        raise ControllerError("guest_bundle must contain exactly url and sha256, or only release")
    url = bundle["url"]
    if (not isinstance(url, str) or len(url) > 2048
            or any(ord(char) <= 32 or ord(char) >= 127 for char in url)):
        raise ControllerError("guest_bundle.url must be an ASCII HTTPS URL of at most 2048 characters")
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ControllerError("guest_bundle.url is invalid") from None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment or port == 0):
        raise ControllerError("guest_bundle.url must be HTTPS without credentials or a fragment")
    if not isinstance(bundle["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", bundle["sha256"]):
        raise ControllerError("guest_bundle.sha256 must be 64 lowercase hexadecimal characters")


def first_boot_user_data(request, disks=None, controller_egress_ipv4=None,
                         controller_client_certificate=None):
    """Build non-secret cloud-init user data; ``disks`` overrides the guest disk configuration."""
    if "guest_bundle" not in request:
        raise ControllerError("create requires guest_bundle or --guest-release")
    validate_bundle(request["guest_bundle"])
    if "release" in request["guest_bundle"]:
        raise ControllerError("guest_bundle.release must be resolved before create; no create request sent")
    bootstrap = Path(__file__).resolve().parent.parent / "guest" / "bootstrap.py"
    try:
        script = bootstrap.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ControllerError("could not read guest bootstrap; no create request sent") from None
    if not script.startswith("#!/usr/bin/env python3\n"):
        raise ControllerError("invalid guest bootstrap; no create request sent")
    controller_egress_ipv4 = validate_controller_egress_ipv4(controller_egress_ipv4)
    if controller_egress_ipv4 is not None and controller_client_certificate is None:
        raise ControllerError("controller egress allowlisting requires a client certificate")
    instance = {"hostname": request["hostname"],
                "acme_email": request.get("acme_email", "hosting@hvn.nz")}
    if controller_egress_ipv4 is not None:
        instance["controller_egress_ipv4"] = validate_controller_egress_ipv4(controller_egress_ipv4)
    if controller_client_certificate is not None:
        if (not isinstance(controller_client_certificate, str)
                or len(controller_client_certificate) > 8192
                or not re.fullmatch(
                    r"-----BEGIN CERTIFICATE-----\n(?:[A-Za-z0-9+/]{1,64}={0,2}\n)+"
                    r"-----END CERTIFICATE-----\n?",
                    controller_client_certificate)):
            raise ControllerError("controller client certificate is invalid")
        instance["controller_client_certificate"] = controller_client_certificate
    config = {
        "write_files": [{
            "path": "/usr/local/sbin/haven-bootstrap.py",
            "permissions": "0755",
            "content": script,
        }, {
            "path": "/etc/haven/bootstrap.json",
            "permissions": "0644",
            "content": json.dumps({"guest_bundle": request["guest_bundle"],
                                   "disks": request["disks"] if disks is None else disks}) + "\n",
        }, {
            "path": "/etc/haven/instance.json",
            "permissions": "0644",
            "content": json.dumps(instance) + "\n",
        }],
        "runcmd": [["/usr/bin/python3", "/usr/local/sbin/haven-bootstrap.py"]],
        "ssh_pwauth": False,
    }
    user_data = "#cloud-config\n" + json.dumps(config, ensure_ascii=True) + "\n"
    if len(user_data.encode("utf-8")) >= 16384:
        raise ControllerError("bootstrap user data must be smaller than 16 KiB; no create request sent")
    return user_data


def validate_controller_egress_ipv4(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ControllerError("HAVEN_CONTROLLER_EGRESS_IPV4 must be a public IPv4 address")
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        raise ControllerError("HAVEN_CONTROLLER_EGRESS_IPV4 must be a public IPv4 address") from None
    if not address.is_global:
        raise ControllerError("HAVEN_CONTROLLER_EGRESS_IPV4 must be a public IPv4 address")
    return str(address)


def pilot_https_json(hostname, path, limit, client_certificate=None, client_private_key=None):
    url = f"https://{hostname}{path}"
    request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "haven-controller"})
    context = ssl.create_default_context()
    if (client_certificate is None) != (client_private_key is None):
        raise ControllerError("pilot client certificate and private key must be provided together")
    if client_certificate is not None:
        try:
            context.load_cert_chain(str(client_certificate), str(client_private_key))
        except (OSError, ssl.SSLError):
            raise ControllerError("pilot client certificate could not be loaded") from None
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(),
        urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(request, timeout=10) as response:
            if response.status != 200 or response.geturl() != url:
                raise ControllerError("pilot HTTPS endpoint returned an unexpected response")
            if response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise ControllerError("pilot HTTPS endpoint returned an invalid content type")
            cache_control = {item.strip().lower() for item in
                             response.headers.get("Cache-Control", "").split(",")}
            if "no-store" not in cache_control:
                raise ControllerError("pilot HTTPS endpoint response is cacheable")
            content = response.read(limit + 1)
    except ControllerError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        raise ControllerError("pilot HTTPS endpoint could not be verified") from None
    if len(content) > limit:
        raise ControllerError("pilot HTTPS endpoint response exceeded the size limit")
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise ControllerError("pilot HTTPS endpoint returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise ControllerError("pilot HTTPS endpoint returned an invalid schema")
    return payload


def validate_pilot_status(payload, hostname):
    exact_fields(payload, ("version", "hostname", "host_keys", "bootstrap_milestone", "first_run_state"),
                 "pilot status")
    if type(payload["version"]) is not int or payload["version"] != 1 or payload["hostname"] != hostname:
        raise ControllerError("pilot status does not match the expected hostname or schema version")
    if payload["bootstrap_milestone"] not in {
            "starting", "storage_verified", "network_ready", "certificate_ready",
            "services_ready", "https_ready", "failed"}:
        raise ControllerError("pilot status contains an unknown bootstrap milestone")
    if payload["first_run_state"] not in {
            "pending", "open", "processing", "completed", "expired", "locked", "failed"}:
        raise ControllerError("pilot status contains an unknown FirstRun state")
    keys = payload["host_keys"]
    if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], dict):
        raise ControllerError("pilot status must contain one public SSH host key")
    exact_fields(keys[0], ("type", "key"), "pilot host key")
    encoded = keys[0]["key"]
    if keys[0]["type"] != "ssh-ed25519" or not isinstance(encoded, str):
        raise ControllerError("pilot status contains an unsupported SSH host key")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error):
        raise ControllerError("pilot status contains an invalid SSH host key") from None
    if len(decoded) != 32:
        raise ControllerError("pilot status contains an invalid SSH host key")
    return payload


def validate_claim_code(payload, hostname):
    exact_fields(payload, ("version", "hostname", "code"), "claim-code response")
    if (type(payload["version"]) is not int or payload["version"] != 1
            or payload["hostname"] != hostname
            or not isinstance(payload["code"], str)
            or not re.fullmatch(r"[0-9]{5}", payload["code"], re.ASCII)):
        raise ControllerError("pilot claim-code response did not match the expected schema")
    return payload["code"]


def dns_label(hostname):
    match = re.fullmatch(r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.hvn\.nz", hostname)
    if not match:
        raise ControllerError("pilot hostname must be a single valid label under hvn.nz")
    return match.group(1)


def pilot_hostname(value):
    if not isinstance(value, str):
        raise ControllerError("pilot hostname must be a single valid label under hvn.nz")
    hostname = value.strip()
    if "." not in hostname:
        hostname += ".hvn.nz"
    dns_label(hostname)
    return hostname


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise ControllerError("GitHub redirected to a non-HTTPS URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def github_fetch(url, limit):
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "haven-controller"})
    try:
        with urllib.request.build_opener(HTTPSRedirect()).open(request, timeout=60) as response:
            content = response.read(limit + 1)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
        raise ControllerError(f"could not fetch {url}: {error}") from None
    if len(content) > limit:
        raise ControllerError(f"response from {url} exceeded the size limit")
    return content


def resolve_bundle(bundle):
    """Return the release tag (or None) and the url/sha256 bundle, downloading and checking a release."""
    validate_bundle(bundle)
    if "release" not in bundle:
        return None, bundle
    tag = bundle["release"]
    if tag == "newest":
        try:
            releases = json.loads(github_fetch(GUEST_RELEASES, 4 * 1024 * 1024))
        except ValueError:
            raise ControllerError("GitHub returned an invalid release list") from None
        if not isinstance(releases, list):
            raise ControllerError("GitHub returned an invalid release list")
        published = [release for release in releases
                     if isinstance(release, dict) and release.get("draft") is False
                     and isinstance(release.get("published_at"), str)
                     and isinstance(release.get("tag_name"), str) and GUEST_TAG.fullmatch(release["tag_name"])]
        if not published:
            raise ControllerError("no published guest-v* release was found")
        tag = max(published, key=lambda release: release["published_at"])["tag_name"]
    url = f"https://github.com/{GUEST_REPO}/releases/download/{tag}/{GUEST_BUNDLE}"
    checksum = re.fullmatch(rf"([0-9a-f]{{64}})  {re.escape(GUEST_BUNDLE)}\n?",
                            github_fetch(url + ".sha256", 1024).decode("ascii", "replace"))
    if not checksum:
        raise ControllerError(f"release {tag} has an invalid .sha256 file")
    digest = hashlib.sha256(github_fetch(url, 64 * 1024 * 1024)).hexdigest()
    if digest != checksum.group(1):
        raise ControllerError(f"release {tag} bundle does not match its .sha256 file")
    return tag, {"url": url, "sha256": digest}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_error(message, response, token):
    """Return a bounded, credential-redacted error for an HTTP response."""
    limit = 8192
    try:
        body = response.read(limit + 1)
    except (OSError, http.client.HTTPException):
        return ControllerError(f"{message}; response body could not be read")
    if not body:
        return ControllerError(f"{message}; response body is empty")
    text = body.decode("utf-8", errors="replace")
    for secret in (token, json.dumps(token)[1:-1]):
        text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)\bbearer[ \t]+\S+", "Bearer [REDACTED]", text)
    suffix = " [truncated after 8192 bytes]" if len(body) > limit else ""
    return ControllerError(
        f"{message}; response body: {json.dumps(text[:limit], ensure_ascii=True)}{suffix}"
    )
