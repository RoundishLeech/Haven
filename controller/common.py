"""Provider-neutral helpers shared by the Haven pilot controller backends."""

import http.client
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path


class ControllerError(Exception):
    pass


LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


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
    exact_fields(bundle, ("url", "sha256"), "guest_bundle")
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
        raise ControllerError("create requires guest_bundle with a release URL and SHA-256")
    validate_bundle(request["guest_bundle"])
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
