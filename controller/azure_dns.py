"""Minimal Azure DNS client for the operator-controlled pilot."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid


TTL = 300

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
                content = response.read()
                return response.status, json.loads(content) if content.strip() else None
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
        return self.request("GET", url, headers=self.headers(), allow_not_found=allow_not_found)

    def headers(self, **extra):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json", **extra}

    def verify_zone(self):
        status, zone = self.get(self.zone_url() + "?api-version=2018-05-01")
        if (status != 200 or not isinstance(zone, dict) or not isinstance(zone.get("name"), str)
                or zone["name"].lower() != "hvn.nz"):
            raise AzureError("Azure DNS zone could not be verified")

    def haven_records(self, label):
        """Return record sets at or below the Haven label, plus its nameserver name."""
        url = self.zone_url() + "/recordsets?api-version=2018-05-01"
        records = []
        while url:
            status, body = self.get(url)
            if status != 200 or not isinstance(body, dict) or not isinstance(body.get("value"), list):
                raise AzureError("Azure returned an invalid record set list")
            for item in body["value"]:
                if (not isinstance(item, dict) or not isinstance(item.get("name"), str)
                        or not isinstance(item.get("type"), str) or not isinstance(item.get("etag"), str)
                        or not isinstance(item.get("properties"), dict)):
                    raise AzureError("Azure returned an invalid record set")
                name = item["name"].lower()
                if name in (label, "ns-" + label) or name.endswith("." + label):
                    records.append({"name": name, "type": item["type"].rsplit("/", 1)[-1].upper(),
                                    "etag": item["etag"], "properties": item["properties"]})
            url = body.get("nextLink")
            if url is not None and (not isinstance(url, str)
                                    or not url.startswith(self.zone_url() + "/recordsets?")):
                raise AzureError("Azure returned an unexpected record set page link")
        return records

    def check_available(self, label):
        self.verify_zone()
        existing = self.haven_records(label)
        if existing:
            names = ", ".join(sorted(f"{item['type']} {item['name']}.hvn.nz" for item in existing))
            raise AzureError(f"DNS records already exist for this Haven ({names}); inspect manually")

    def put(self, kind, name, properties, expected):
        url = f"{self.zone_url()}/{kind}/{name}?api-version=2018-05-01"
        body = json.dumps({"properties": {"TTL": TTL, **properties}}).encode()
        status, response = self.request("PUT", url, data=body, headers=self.headers(
            **{"Content-Type": "application/json", "If-None-Match": "*"}))
        result = response.get("properties") if isinstance(response, dict) else None
        if (status != 201 or not isinstance(result, dict) or not expected(result)
                or result.get("provisioningState") != "Succeeded"):
            raise AzureError("Azure did not confirm the requested record")

    def create_delegation(self, label, address):
        nameserver = f"ns-{label}.hvn.nz"
        steps = (
            ("A", "ns-" + label, {"ARecords": [{"ipv4Address": address}]},
             lambda result: result.get("ARecords") == [{"ipv4Address": address}],
             f"A {nameserver} -> {address}"),
            ("NS", label, {"NSRecords": [{"nsdname": nameserver}]},
             lambda result: nameservers(result) == [nameserver],
             f"NS {label}.hvn.nz -> {nameserver}"),
        )
        completed = []
        for kind, name, properties, expected, description in steps:
            try:
                self.put(kind, name, properties, expected)
            except AzureError as error:
                raise AzureError(
                    f"DNS update for {kind} {name}.hvn.nz failed or is uncertain: {error}. "
                    f"Previously confirmed records: {', '.join(completed) or 'none'}. "
                    "Inspect Azure DNS manually before retrying; no automatic rollback."
                ) from None
            completed.append(description)
            print(f"Azure DNS record created: {description}", flush=True)
        return completed

    def teardown_records(self, label, address):
        """Return this Haven's records in deletion order, refusing anything unexpected."""
        records = self.haven_records(label)
        if not records:
            return []
        if address is None:
            raise AzureError("DNS records exist but the VM's primary IPv4 is unknown; inspect manually")
        legacy = {label, f"auth.{label}", f"files.{label}"}
        for item in records:
            if item["type"] == "NS" and item["name"] == label:
                valid = nameservers(item["properties"]) == [f"ns-{label}.hvn.nz"]
            elif item["type"] == "A" and item["name"] in legacy | {"ns-" + label}:
                valid = item["properties"].get("ARecords") == [{"ipv4Address": address}]
            else:
                valid = False
            if not valid:
                raise AzureError(f"unexpected DNS record {item['type']} {item['name']}.hvn.nz; "
                                 "inspect and clean up manually")
        return sorted(records, key=lambda item: (item["type"] != "NS", item["name"]))

    def delete_records(self, records):
        deleted = []
        for item in records:
            url = f"{self.zone_url()}/{item['type']}/{item['name']}?api-version=2018-05-01"
            try:
                status, _ = self.request("DELETE", url, headers=self.headers(**{"If-Match": item["etag"]}))
                if status not in (200, 204):
                    raise AzureError(f"Azure DELETE returned HTTP {status}")
            except AzureError as error:
                raise AzureError(
                    f"DNS deletion of {item['type']} {item['name']}.hvn.nz failed or is uncertain: {error}. "
                    f"Deleted: {', '.join(deleted) or 'none'}. Inspect Azure DNS manually."
                ) from None
            deleted.append(f"{item['type']} {item['name']}.hvn.nz")
            print(f"Azure DNS record deleted: {deleted[-1]}", flush=True)
        return deleted


def nameservers(properties):
    records = properties.get("NSRecords")
    if not isinstance(records, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("nsdname"), str) for item in records):
        return None
    return [item["nsdname"].lower().rstrip(".") for item in records]
