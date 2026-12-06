"""Minimal Azure DNS client for the operator-controlled pilot."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid


class AzureError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_config(config):
    for key in ("AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID", "AZURE_CLIENT_ID"):
        try:
            uuid.UUID(config[key])
        except (KeyError, ValueError):
            raise AzureError(f"{key} must be a UUID") from None
    group = config.get("AZURE_RESOURCE_GROUP", "")
    if not re.fullmatch(r"[A-Za-z0-9._()\-]{1,90}", group) or group.endswith("."):
        raise AzureError("AZURE_RESOURCE_GROUP is invalid")
    secret = config.get("AZURE_CLIENT_SECRET", "")
    if not secret or any(not 33 <= ord(char) <= 126 or char in "'\"" for char in secret):
        raise AzureError("AZURE_CLIENT_SECRET must be non-empty, unquoted and without whitespace")
    return config


class AzureDNS:
    def __init__(self, config):
        self.config = validate_config(config)
        self.opener = urllib.request.build_opener(NoRedirect())
        self.token = None

    def request(self, method, url, data=None, headers=None, allow_not_found=False):
        request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with self.opener.open(request, timeout=30) as response:
                body = json.load(response)
                return response.status, body
        except urllib.error.HTTPError as error:
            if allow_not_found and error.code == 404:
                return 404, None
            raise AzureError(f"Azure {method} returned HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise AzureError(f"Azure {method} connection failed") from None
        except (ValueError, UnicodeError):
            raise AzureError(f"Azure {method} returned invalid JSON") from None

    def authenticate(self):
        tenant = self.config["AZURE_TENANT_ID"]
        form = urllib.parse.urlencode({
            "client_id": self.config["AZURE_CLIENT_ID"],
            "client_secret": self.config["AZURE_CLIENT_SECRET"],
            "grant_type": "client_credentials",
            "scope": "https://management.azure.com/.default",
        }).encode("utf-8")
        status, body = self.request(
            "POST", f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
            data=form, headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get("access_token"), str) or not body["access_token"]:
            raise AzureError("Azure authentication returned an invalid token response")
        self.token = body["access_token"]

    def zone_url(self):
        subscription = urllib.parse.quote(self.config["AZURE_SUBSCRIPTION_ID"], safe="")
        group = urllib.parse.quote(self.config["AZURE_RESOURCE_GROUP"], safe="")
        return (f"https://management.azure.com/subscriptions/{subscription}/resourceGroups/{group}"
                "/providers/Microsoft.Network/dnsZones/hvn.nz")

    def get(self, url, allow_not_found=False):
        return self.request("GET", url, headers={"Authorization": f"Bearer {self.token}",
                            "Accept": "application/json"}, allow_not_found=allow_not_found)

    def check_available(self, label):
        status, zone = self.get(self.zone_url() + "?api-version=2018-05-01")
        if (status != 200 or not isinstance(zone, dict) or not isinstance(zone.get("name"), str)
                or zone["name"].lower() != "hvn.nz"):
            raise AzureError("Azure DNS zone could not be verified")
        for name in (label, f"auth.{label}", f"files.{label}"):
            for kind in ("A", "AAAA", "CNAME"):
                url = f"{self.zone_url()}/{kind}/{name}?api-version=2018-05-01"
                status, _ = self.get(url, allow_not_found=True)
                if status != 404:
                    raise AzureError(f"DNS {kind} record {name}.hvn.nz already exists; inspect manually")

    def create_records(self, label, address):
        completed = []
        for name in (label, f"auth.{label}", f"files.{label}"):
            url = f"{self.zone_url()}/A/{name}?api-version=2018-05-01"
            body = json.dumps({"properties": {"TTL": 300, "ARecords": [{"ipv4Address": address}]}}).encode()
            try:
                status, response = self.request(
                    "PUT", url, data=body,
                    headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                             "Content-Type": "application/json", "If-None-Match": "*"},
                )
                properties = response.get("properties") if isinstance(response, dict) else None
                if (status != 201 or not isinstance(properties, dict)
                        or properties.get("ARecords") != [{"ipv4Address": address}]
                        or properties.get("provisioningState") != "Succeeded"):
                    raise AzureError("Azure did not confirm the requested record")
            except AzureError as error:
                raise AzureError(
                    f"DNS update for {name}.hvn.nz failed or is uncertain: {error}. "
                    f"Previously confirmed records: {', '.join(completed) or 'none'}. "
                    "Inspect Azure DNS manually before retrying; no automatic rollback."
                ) from None
            completed.append(name + ".hvn.nz")
            print(f"Azure DNS record created: {completed[-1]} -> {address}", flush=True)
        return completed
