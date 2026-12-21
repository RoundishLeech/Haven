"""Provider-neutral helpers shared by the Haven pilot controller backends."""

import hashlib
import http.client
import json
import re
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


def first_boot_user_data(request, disks=None):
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
            "content": json.dumps({"hostname": request["hostname"],
                                   "acme_email": request.get("acme_email", "hosting@hvn.nz")}) + "\n",
        }],
        "runcmd": [["/usr/bin/python3", "/usr/local/sbin/haven-bootstrap.py"]],
        "ssh_pwauth": False,
    }
    user_data = "#cloud-config\n" + json.dumps(config, ensure_ascii=True) + "\n"
    if len(user_data.encode("utf-8")) >= 16384:
        raise ControllerError("bootstrap user data must be smaller than 16 KiB; no create request sent")
    return user_data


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
