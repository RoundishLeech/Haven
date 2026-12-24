#!/usr/bin/env python3
"""Operator-controlled Haven pilot provisioning."""

import argparse
import base64
import fcntl
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from contextlib import contextmanager
from pathlib import Path

import vultr
from azure_dns import TTL as DNS_TTL, AzureDNS, AzureError
from common import (ControllerError, NoRedirect, dns_label, exact_fields, first_boot_user_data,
                    http_error, pilot_hostname, pilot_https_json, positive_integer, resolve_bundle,
                    validate_claim_code, validate_common, validate_controller_egress_ipv4,
                    validate_pilot_status)

PILOT_CLIENT_KEY_DIR = Path(__file__).resolve().parent.parent / ".haven-controller" / "client-certs"


def validate_request(value):
    if isinstance(value, dict) and value.get("provider") == "vultr":
        return vultr.validate_request(value)
    fields = ("version", "provider", "hostname", "project_id", "plan_id",
              "location_id", "os_image_version_id", "ssh_key_ids", "disks")
    validate_common(value, fields)
    if value["provider"] != "voyager":
        raise ControllerError("provider must be voyager or vultr")
    for field in ("project_id", "plan_id", "location_id", "os_image_version_id"):
        positive_integer(value[field], field)
    keys = value["ssh_key_ids"]
    if not isinstance(keys, list) or not keys:
        raise ControllerError("ssh_key_ids must be a non-empty list")
    for key in keys:
        positive_integer(key, "SSH key ID")
    if len(set(keys)) != len(keys):
        raise ControllerError("ssh_key_ids must not contain duplicates")
    exact_fields(value["disks"], ("bootstrap", "sacred"), "disks")
    for name, disk in value["disks"].items():
        exact_fields(disk, ("size_gib", "offer_id"), f"disks.{name}")
        positive_integer(disk["size_gib"], f"disks.{name}.size_gib")
        positive_integer(disk["offer_id"], f"disks.{name}.offer_id")
    return value


class VoyagerClient:
    def __init__(self, token):
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect())

    def http_error(self, message, response):
        return http_error(message, response, self.token)

    def get_page(self, path, page):
        query = {"page": page}
        if path == "/offers":
            query["filter[type]"] = "additional_disk"
        url = "https://cloudserver.nz/api/v1" + path + "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                raise self.http_error(f"Voyager {path}: HTTP {error.code}", error) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ControllerError(f"Voyager {path}: connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError(f"Voyager {path}: invalid JSON response") from None

    def create_server(self, request, user_data):
        path = f'/projects/{request["project_id"]}/servers'
        payload = {
            "name": request["hostname"],
            "plan_id": request["plan_id"],
            "location_id": request["location_id"],
            "os_image_version_id": request["os_image_version_id"],
            "ssh_keys": request["ssh_key_ids"],
            "user_data": user_data,
            "additional_disks": [
                {"name": name, "size": request["disks"][name]["size_gib"],
                 "offer_id": request["disks"][name]["offer_id"]}
                for name in ("bootstrap", "sacred")
            ],
        }
        http_request = urllib.request.Request(
            "https://cloudserver.nz/api/v1" + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                     "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener.open(http_request, timeout=30) as response:
                if response.status != 201:
                    raise self.http_error(f"Voyager create returned HTTP {response.status}", response)
                data = json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                raise self.http_error(f"Voyager create returned HTTP {error.code}", error) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ControllerError("Voyager create connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError("Voyager create returned invalid JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            raise ControllerError("Voyager create returned an invalid response")
        return positive_integer(data["data"].get("id"), "returned server ID")

    def delete_server(self, server_id):
        path = f"/servers/{server_id}"
        request = urllib.request.Request(
            "https://cloudserver.nz/api/v1" + path,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
            method="DELETE",
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                if response.status != 200:
                    raise self.http_error(f"Voyager delete returned HTTP {response.status}", response)
                data = json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                raise self.http_error(f"Voyager delete returned HTTP {error.code}", error) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ControllerError("Voyager delete connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError("Voyager delete returned invalid JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            raise ControllerError("Voyager delete returned an invalid task")
        task = data["data"]
        positive_integer(task.get("id"), "returned delete task ID")
        if not isinstance(task.get("status"), str) or not task["status"]:
            raise ControllerError("Voyager delete returned an invalid task status")
        return {"id": task["id"], "status": task["status"]}

    def get_disks(self, server_id):
        path = f"/servers/{server_id}/disks"
        request = urllib.request.Request(
            "https://cloudserver.nz/api/v1" + path,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                data = json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                raise self.http_error(f"Voyager {path}: HTTP {error.code}", error) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ControllerError(f"Voyager {path}: connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError(f"Voyager {path}: invalid JSON response") from None
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ControllerError(f"Voyager {path}: invalid list response")
        if "meta" in data:
            meta = data["meta"]
            if (not isinstance(meta, dict) or type(meta.get("current_page")) is not int
                    or meta["current_page"] != 1 or type(meta.get("last_page")) is not int
                    or meta["last_page"] != 1):
                raise ControllerError(f"Voyager {path}: unsupported disk pagination")
        if "links" in data:
            links = data["links"]
            if not isinstance(links, dict) or links.get("next") is not None:
                raise ControllerError(f"Voyager {path}: unsupported disk pagination")
        return data["data"]

    def list_all(self, path):
        result = []
        page = 1
        while True:
            response = self.get_page(path, page)
            if not isinstance(response, dict) or not isinstance(response.get("data"), list):
                raise ControllerError(f"Voyager {path}: invalid list response")
            if (page == 1 and re.fullmatch(r"/projects/[1-9][0-9]*/ssh_keys", path)
                    and "meta" not in response and "links" not in response):
                return response["data"]
            meta = response.get("meta")
            if (not isinstance(meta, dict) or type(meta.get("current_page")) is not int
                    or meta["current_page"] != page or type(meta.get("last_page")) is not int
                    or meta["last_page"] < page):
                raise ControllerError(f"Voyager {path}: invalid pagination")
            result.extend(response["data"])
            if page == meta["last_page"]:
                return result
            page += 1


def find(items, identifier, kind):
    matches = [item for item in items if isinstance(item, dict) and item.get("id") == identifier]
    if len(matches) != 1:
        raise ControllerError(f"{kind} {identifier} not found uniquely in Voyager catalog")
    return matches[0]


def includes_id(items, identifier):
    return isinstance(items, list) and any(
        isinstance(item, dict) and item.get("id") == identifier for item in items
    )


def mapping(value, name):
    if not isinstance(value, dict):
        raise ControllerError(f"Voyager returned invalid {name}")
    return value


def preflight(request, client):
    find(client.list_all("/projects"), request["project_id"], "project")
    plan = find(client.list_all(f'/projects/{request["project_id"]}/plans'),
                request["plan_id"], "plan")
    if plan.get("is_visible") is not True:
        raise ControllerError("selected plan is not visible")
    if not includes_id(plan.get("available_locations"), request["location_id"]):
        raise ControllerError("selected plan does not list the requested location")
    if not includes_id(plan.get("available_os_image_versions"), request["os_image_version_id"]):
        raise ControllerError("selected plan does not list the requested image version")
    limits = mapping(plan.get("limits"), "plan limits")
    limit = mapping(limits.get("additional_disks_number"), "additional disk limit")
    if (limit.get("is_enabled") is not True or type(limit.get("limit")) is not int
            or limit["limit"] < len(request["disks"])):
        raise ControllerError("selected plan does not confirm capacity for two additional disks")
    location = find(client.list_all("/locations"), request["location_id"], "location")
    if location.get("is_visible") is not True or not includes_id(
            location.get("available_plans"), request["plan_id"]):
        raise ControllerError("selected location does not list the requested plan as available")
    images = client.list_all("/os_images")
    debian = [image for image in images if isinstance(image, dict) and image.get("name") == "Debian"]
    if len(debian) != 1 or debian[0].get("is_visible") is not True:
        raise ControllerError("visible Debian image not found uniquely")
    versions = debian[0].get("versions")
    if not isinstance(versions, list):
        raise ControllerError("Voyager returned invalid image versions")
    image = find(versions, request["os_image_version_id"], "image version")
    if (image.get("version") != "13" or image.get("is_visible") is not True
            or image.get("is_deprecated") is not False
            or image.get("is_ssh_keys_supported") is not True
            or not includes_id(image.get("available_plans"), request["plan_id"])):
        raise ControllerError("selected image is not a visible, supported Debian 13 image for the plan")
    offers = client.list_all("/offers")
    for name, disk in request["disks"].items():
        offer = find(offers, disk["offer_id"], "disk offer")
        if (offer.get("type") != "additional_disk" or offer.get("is_visible") is not True
                or not includes_id(offer.get("available_plans"), request["plan_id"])
                or not includes_id(offer.get("available_locations"), request["location_id"])):
            raise ControllerError(f"{name} disk offer is not available for the selected plan and location")
        parameters = mapping(offer.get("parameters"), "disk offer parameters")
        maximum = mapping(parameters.get("max_size"), "disk offer maximum")
        if maximum.get("is_enabled") is True:
            if (maximum.get("unit") != "GiB" or type(maximum.get("limit")) is not int
                    or disk["size_gib"] > maximum["limit"]):
                raise ControllerError(f"{name} disk exceeds the offer's supported size")
        elif maximum.get("is_enabled") is not False:
            raise ControllerError(f"{name} disk offer has an unknown size limit")


def matching_servers(request, client):
    servers = client.list_all(f'/projects/{request["project_id"]}/servers')
    if any(not isinstance(server, dict) or not isinstance(server.get("name"), str)
           or type(server.get("id")) is not int or server["id"] <= 0 for server in servers):
        raise ControllerError("Voyager returned invalid server inventory")
    return [server for server in servers if server["name"].lower() == request["hostname"]]


def create(request, client, controller_egress_ipv4=None, controller_client_certificate=None):
    if controller_egress_ipv4 is not None and controller_client_certificate is None:
        raise ControllerError("pilot client certificate is required for configured claim-code retrieval")
    user_data = first_boot_user_data(
        request, controller_egress_ipv4=controller_egress_ipv4,
        controller_client_certificate=controller_client_certificate)
    preflight(request, client)
    keys = client.list_all(f'/projects/{request["project_id"]}/ssh_keys')
    for key in request["ssh_key_ids"]:
        find(keys, key, "project SSH key")
    if matching_servers(request, client):
        raise ControllerError("a server with this hostname already exists; inspect it before proceeding")
    try:
        server_id = client.create_server(request, user_data)
    except (ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"Create failed or was interrupted ({error}). Creation outcome is uncertain; do not retry. "
            "Inspect Voyager and resolve the outcome before another create"
        ) from None
    return server_id


def primary_ipv4(addresses):
    if addresses is None:
        return None
    if not isinstance(addresses, dict):
        raise ControllerError("Voyager returned invalid IP addresses")
    ipv4 = addresses.get("ipv4", [])
    if not isinstance(ipv4, list) or any(not isinstance(item, dict) for item in ipv4):
        raise ControllerError("Voyager returned invalid IPv4 inventory")
    primary = [item for item in ipv4 if item.get("is_primary") is True]
    if len(primary) > 1:
        raise ControllerError("Voyager returned multiple primary IPv4 addresses")
    if not primary:
        return None
    try:
        address = ipaddress.IPv4Address(primary[0]["ip"])
    except (KeyError, ValueError, TypeError):
        raise ControllerError("Voyager returned an invalid primary IPv4 address") from None
    if not address.is_global:
        raise ControllerError("Voyager primary IPv4 address is not public")
    return str(address)


def wait_for_ipv4(request, client, server_id):
    for attempt in range(60):
        servers = matching_servers(request, client)
        if len(servers) > 1 or (servers and servers[0]["id"] != server_id):
            raise ControllerError("Voyager server identity is ambiguous or changed; inspect manually")
        if servers:
            server = servers[0]
            if server.get("status") != "started" or server.get("is_processing") is not False:
                if attempt < 59:
                    time.sleep(5)
                continue
            address = primary_ipv4(server.get("ip_addresses"))
            if address:
                return address
        if attempt < 59:
            time.sleep(5)
    raise ControllerError("timed out waiting for Voyager primary IPv4; inspect the VM manually")


def deploy(request, voyager, azure, controller_egress_ipv4=None, controller_client_certificate=None):
    label = dns_label(request["hostname"])
    if len(label) > 60:
        raise ControllerError("pilot hostname label must be at most 60 characters for its nameserver name")
    azure.authenticate()
    azure.check_available(label)
    server_id = create(request, voyager, controller_egress_ipv4, controller_client_certificate)
    print(json.dumps({"server_id": server_id, "message": "Voyager create accepted; DNS not yet configured."}),
          flush=True)
    try:
        address = wait_for_ipv4(request, voyager, server_id)
        azure.check_available(label)
        records = azure.create_delegation(label, address)
    except (AzureError, ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"VM {server_id} was created, but DNS did not complete: {error}. "
            "Do not repeat create; inspect Voyager and Azure DNS manually."
        ) from None
    print(json.dumps({"server_id": server_id, "ipv4": address, "records": records,
                      "url": f'https://{request["hostname"]}',
                      "message": "Azure DNS delegation configured; the guest's DNS, TLS and readiness "
                                 "are not verified."}),
          flush=True)


def inspect(request, client):
    matches = matching_servers(request, client)
    servers = []
    warnings = []
    for server in matches:
        disks = client.get_disks(server["id"])
        if any(not isinstance(disk, dict) or type(disk.get("id")) is not int
               or disk["id"] <= 0 or not isinstance(disk.get("name"), str)
               or type(disk.get("is_primary")) is not bool for disk in disks):
            raise ControllerError("Voyager returned invalid disk inventory")
        if len({disk["id"] for disk in disks}) != len(disks):
            raise ControllerError("Voyager returned duplicate disk IDs")
        if not isinstance(server.get("status"), str) or type(server.get("is_processing")) is not bool:
            warnings.append(f"Server {server['id']} status or processing information is missing or invalid.")
        if not disks:
            warnings.append(f"Server {server['id']} has no disks in the returned inventory.")
        elif any(type(disk.get("size")) is not int for disk in disks):
            warnings.append(f"Server {server['id']} has missing or invalid disk sizes.")
        servers.append({
            "id": server["id"], "name": server["name"],
            "status": server.get("status"), "is_processing": server.get("is_processing"),
            "progress": server.get("progress"), "ip_addresses": server.get("ip_addresses"),
            "disks": [
                {"id": disk["id"], "name": disk["name"],
                 "is_primary": disk["is_primary"], "size": disk.get("size")}
                for disk in disks
            ],
        })
    return {
        "project_id": request["project_id"], "hostname": request["hostname"],
        "servers": servers, "warnings": warnings,
        "message": "Provider inventory is not proof of guest readiness or disk mapping.",
    }


DNS_CACHE_WAIT = DNS_TTL + 30


def delete(request, client, azure, server_id):
    inspection = inspect(request, client)
    servers = inspection["servers"]
    if len(servers) != 1 or servers[0]["id"] != server_id:
        raise ControllerError("server ID and hostname do not identify one matching project server; inspect manually")
    if inspection["warnings"]:
        raise ControllerError("server or disk inventory is incomplete; inspect manually before deletion")
    label = dns_label(request["hostname"])
    address = primary_ipv4(servers[0]["ip_addresses"])
    azure.authenticate()
    azure.verify_zone()
    records = azure.teardown_records(label, address)
    print(json.dumps({"project_id": request["project_id"], "target": servers[0],
                      "dns_records_to_delete": [f"{item['type']} {item['name']}.hvn.nz" for item in records],
                      "warning": "Deleting this server may delete its disks and data. "
                                 "DNS records are deleted first."}, indent=2),
          flush=True)
    try:
        confirmation = input(f"Type DELETE {server_id} to confirm: ")
    except (EOFError, KeyboardInterrupt):
        raise ControllerError("deletion not confirmed; no delete request sent") from None
    if confirmation != f"DELETE {server_id}":
        raise ControllerError("deletion not confirmed; no delete request sent")
    if inspect(request, client)["servers"] != servers:
        raise ControllerError("server or disk inventory changed; no delete request sent")
    if azure.teardown_records(label, address) != records:
        raise ControllerError("DNS records changed; no delete request sent")
    try:
        azure.delete_records(records)
    except (AzureError, KeyboardInterrupt) as error:
        raise ControllerError(f"{error} The VM was not deleted; resolve DNS before deleting it") from None
    if records:
        # Resolvers may still send queries to this IP until cached delegation records expire.
        print(f"DNS records deleted; waiting {DNS_CACHE_WAIT} seconds for cached delegation to expire "
              "before deleting the VM.", flush=True)
        try:
            time.sleep(DNS_CACHE_WAIT)
            if azure.teardown_records(label, address):
                raise AzureError("Haven DNS records reappeared after deletion.")
            if inspect(request, client)["servers"] != servers:
                raise ControllerError("server or disk inventory changed")
        except (AzureError, ControllerError, KeyboardInterrupt) as error:
            raise ControllerError(f"DNS records were deleted, but the VM was not: {error or 'interrupted'}. "
                                  "Wait at least five minutes, inspect, then rerun delete") from None
    try:
        task = client.delete_server(server_id)
    except (ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"Delete failed or was interrupted ({error}). Deletion outcome is uncertain; do not retry. "
            "Inspect Voyager and resolve the outcome before another delete or create"
        ) from None
    print(json.dumps({"delete_task": task}, indent=2), flush=True)
    try:
        matches = matching_servers(request, client)
    except ControllerError as error:
        raise ControllerError(
            f"Delete task {task['id']} was submitted, but inventory inspection failed: {error}. "
            "Deletion is unverified; inspect Voyager before another delete or create"
        ) from None
    remaining = [server["id"] for server in matches]
    raise ControllerError(
        f"Delete task {task['id']} was submitted; matching server IDs now visible: {remaining}. "
        "Deletion and billing cessation are unverified; inspect Voyager before another delete or create"
    )


ENV_KEYS = {"VOYAGER_API_TOKEN", "VULTR_API_KEY", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID",
            "AZURE_RESOURCE_GROUP", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET",
            "HAVEN_CONTROLLER_EGRESS_IPV4"}
CREDENTIALS = {"voyager": ("VOYAGER_API_TOKEN", "Voyager API token"),
               "vultr": ("VULTR_API_KEY", "Vultr API key")}


def read_env(env_file):
    values = {}
    try:
        with env_file.open(encoding="utf-8-sig") as file:
            for line in file:
                line = line.rstrip("\r\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                key, separator, value = line.partition("=")
                if key not in ENV_KEYS or not separator or key in values:
                    raise ControllerError("env file has an unknown or duplicate entry")
                values[key] = value
    except (OSError, UnicodeError):
        raise ControllerError("could not read env file as UTF-8") from None
    if "HAVEN_CONTROLLER_EGRESS_IPV4" in values:
        values["HAVEN_CONTROLLER_EGRESS_IPV4"] = validate_controller_egress_ipv4(
            values["HAVEN_CONTROLLER_EGRESS_IPV4"])
    return values


def read_token(env_file=None, provider="voyager"):
    key, name = CREDENTIALS[provider]
    if env_file is not None:
        token = read_env(env_file).get(key)
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass(f"{name}: ")
            except getpass.GetPassWarning:
                raise ControllerError("a terminal with hidden input is required") from None
    if (not token or any(not 33 <= ord(char) <= 126 or char in "'\"" for char in token)):
        raise ControllerError(f"a non-empty, unquoted {name} without whitespace is required")
    return token


def provider_client(request, env_file):
    if request["provider"] == "vultr":
        return vultr.VultrClient(read_token(env_file, "vultr"))
    return VoyagerClient(read_token(env_file))


def _known_hosts_name_matches(entry, hostname):
    if entry in (hostname, f"[{hostname}]:22"):
        return True
    if not entry.startswith("|"):
        return False
    fields = entry.split("|")
    if len(fields) != 4 or fields[1] != "1":
        raise ControllerError("known_hosts uses an unsupported hashed-host format")
    try:
        salt, expected = (base64.b64decode(value, validate=True) for value in fields[2:])
    except (ValueError, base64.binascii.Error):
        raise ControllerError("known_hosts contains an invalid hashed host entry") from None
    for candidate in (hostname, f"[{hostname}]:22"):
        actual = hmac.new(salt, candidate.encode("ascii"), hashlib.sha1).digest()
        if hmac.compare_digest(actual, expected):
            return True
    return False


@contextmanager
def _lock_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def record_host_key(hostname, host_key, known_hosts=None):
    target = known_hosts or Path.home() / ".ssh" / "known_hosts"
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        raise ControllerError("could not safely open the SSH known_hosts directory") from None
    with _lock_directory(target.parent):
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            contents = b""
        except OSError:
            raise ControllerError("could not safely read the SSH known_hosts file") from None
        else:
            with os.fdopen(fd, "rb") as host_file:
                contents = host_file.read(8 * 1024 * 1024 + 1)
        if len(contents) > 8 * 1024 * 1024:
            raise ControllerError("SSH known_hosts exceeds the size limit")
        key_type, key_data = host_key["type"], host_key["key"]
        kept = []
        existing = []
        for line in contents.splitlines(keepends=True):
            fields = line.split()
            if not fields or fields[0].startswith(b"#"):
                kept.append(line)
                continue
            marker = fields[0].decode("ascii", "replace") if fields[0].startswith(b"@") else ""
            host_index = 1 if marker else 0
            if len(fields) < host_index + 3:
                raise ControllerError("known_hosts contains an invalid entry")
            names = fields[host_index].decode("ascii", "replace").split(",")
            matching = [name for name in names if _known_hosts_name_matches(name, hostname)]
            if not matching or marker:
                kept.append(line)
                continue
            existing.append((fields[host_index + 1], fields[host_index + 2]))
            remaining = [name for name in names if name not in matching]
            if remaining:
                fields[host_index] = ",".join(remaining).encode("ascii")
                ending = b"\n" if line.endswith(b"\n") else b""
                kept.append(b" ".join(fields) + ending)
        if existing == [(key_type.encode("ascii"), key_data.encode("ascii"))]:
            return False
        replacement = b"".join(kept)
        if replacement and not replacement.endswith(b"\n"):
            replacement += b"\n"
        replacement += f"{hostname} {key_type} {key_data}\n".encode("ascii")
        try:
            temporary_fd, temporary_name = tempfile.mkstemp(prefix=".known_hosts.", dir=target.parent)
            try:
                with os.fdopen(temporary_fd, "wb") as temporary:
                    os.fchmod(temporary.fileno(), 0o600)
                    temporary.write(replacement)
                    temporary.flush()
                    os.fsync(temporary.fileno())
                os.replace(temporary_name, target)
            finally:
                Path(temporary_name).unlink(missing_ok=True)
        except OSError:
            raise ControllerError("could not update the SSH known_hosts file") from None
        return True


def pilot_client_paths(hostname, directory=None):
    hostname = pilot_hostname(hostname)
    directory = PILOT_CLIENT_KEY_DIR if directory is None else Path(directory)
    return directory / f"{hostname}.crt", directory / f"{hostname}.key"


def _check_pilot_client_pair(hostname, certificate, private_key, openssl):
    for path in (certificate, private_key):
        try:
            mode = path.lstat().st_mode
        except OSError:
            raise ControllerError("pilot client identity files are unavailable") from None
        if not stat.S_ISREG(mode):
            raise ControllerError("pilot client identity files must be regular files")
    try:
        os.chmod(private_key, 0o600)
        os.chmod(certificate, 0o644)
        subprocess.run((openssl, "x509", "-in", str(certificate), "-noout", "-checkhost", hostname),
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        subprocess.run((openssl, "verify", "-purpose", "sslclient", "-CAfile", str(certificate),
                        str(certificate)), check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10)
        context = ssl.create_default_context()
        context.load_cert_chain(str(certificate), str(private_key))
        return certificate.read_text(encoding="ascii")
    except (OSError, UnicodeError, subprocess.SubprocessError, ssl.SSLError):
        raise ControllerError("pilot client identity is invalid or does not match this hostname") from None


def generate_pilot_client_identity(hostname, directory=None):
    hostname = pilot_hostname(hostname)
    certificate, private_key = pilot_client_paths(hostname, directory)
    directory = certificate.parent
    try:
        directories = ((directory.parent, directory)
                       if directory == PILOT_CLIENT_KEY_DIR else (directory,))
        for path in directories:
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ControllerError("pilot client identity directory is not a safe directory")
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(path, 0o700)
    except OSError:
        raise ControllerError("could not create the pilot client identity directory") from None
    certificate_exists, key_exists = certificate.exists(), private_key.exists()
    if certificate_exists or key_exists:
        if not certificate_exists or not key_exists or certificate.is_symlink() or private_key.is_symlink():
            raise ControllerError("pilot client identity is incomplete; inspect it before retrying")
        openssl = shutil.which("openssl")
        if openssl is None:
            raise ControllerError("OpenSSL is required to validate the pilot client identity")
        return _check_pilot_client_pair(hostname, certificate, private_key, openssl)
    openssl = shutil.which("openssl")
    if openssl is None:
        raise ControllerError("OpenSSL is required to generate the pilot client identity")
    try:
        with tempfile.TemporaryDirectory(prefix=".pilot-client-", dir=directory) as temporary:
            temporary = Path(temporary)
            generated_certificate = temporary / "client.crt"
            generated_key = temporary / "client.key"
            subprocess.run((
                openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-noenc", "-keyout", str(generated_key), "-out", str(generated_certificate),
                "-days", "30", "-subj", "/CN=haven-controller",
                "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext", "keyUsage=critical,digitalSignature,keyCertSign,cRLSign",
                "-addext", "extendedKeyUsage=clientAuth",
                "-addext", f"subjectAltName=DNS:{hostname}",
            ), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            os.chmod(generated_key, 0o600)
            os.chmod(generated_certificate, 0o644)
            _check_pilot_client_pair(hostname, generated_certificate, generated_key, openssl)
            os.link(generated_key, private_key)
            try:
                os.link(generated_certificate, certificate)
            except OSError:
                private_key.unlink(missing_ok=True)
                raise
            return certificate.read_text(encoding="ascii")
    except ControllerError:
        raise
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise ControllerError("could not generate the pilot client identity") from None


def remove_pilot_client_identity(hostname, directory=None):
    certificate, private_key = pilot_client_paths(hostname, directory)
    try:
        certificate.unlink(missing_ok=True)
        private_key.unlink(missing_ok=True)
    except OSError:
        raise ControllerError("could not remove the pilot client identity") from None


def poll_pilot_status(hostname, known_hosts=None, client_directory=None):
    hostname = pilot_hostname(hostname)
    payload = pilot_https_json(hostname, "/_haven/pilot/status", 4096)
    payload = validate_pilot_status(payload, hostname)
    record_host_key(hostname, payload["host_keys"][0], known_hosts)
    if payload["first_run_state"] in ("completed", "expired", "locked", "failed"):
        remove_pilot_client_identity(hostname, client_directory)
    return {
        "hostname": hostname,
        "bootstrap_milestone": payload["bootstrap_milestone"],
        "first_run_state": payload["first_run_state"],
        "host_key_recorded": True,
    }


def retrieve_claim_code(hostname, controller_egress_ipv4, directory=None):
    hostname = pilot_hostname(hostname)
    address = validate_controller_egress_ipv4(controller_egress_ipv4)
    if address is None:
        raise ControllerError("claim-code retrieval requires a verified controller egress IPv4 address")
    certificate, private_key = pilot_client_paths(hostname, directory)
    if not certificate.is_file() or not private_key.is_file():
        raise ControllerError("claim-code retrieval requires the local pilot client identity")
    openssl = shutil.which("openssl")
    if openssl is None:
        raise ControllerError("OpenSSL is required to validate the pilot client identity")
    _check_pilot_client_pair(hostname, certificate, private_key, openssl)
    payload = pilot_https_json(hostname, "/_haven/pilot/claim-code", 1024,
                               certificate, private_key)
    return validate_claim_code(payload, hostname)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "preflight", "create", "status", "delete",
                                            "pilot-status", "claim-code"))
    parser.add_argument("request", type=Path, help="path to a non-secret JSON request")
    parser.add_argument("--authorize-create", action="store_true", help="authorize one billable create")
    parser.add_argument("--authorize-delete", action="store_true", help="authorize one destructive delete")
    parser.add_argument("--server-id", help="exact Voyager server ID or Vultr instance ID to delete")
    parser.add_argument("--env-file", type=Path, help="read provider and Azure credentials from a local env file")
    parser.add_argument("--hostname", help="Haven label or FQDN for create, status, delete or pilot polling")
    parser.add_argument("--guest-release", metavar="TAG",
                        help='guest release tag, or "newest", for create; overrides the request\'s guest_bundle')
    args = parser.parse_args(argv)
    try:
        with args.request.open(encoding="utf-8") as file:
            request = json.load(file)
        if args.authorize_create and args.command != "create":
            raise ControllerError("--authorize-create is only valid for create")
        if args.command == "create" and not args.authorize_create:
            raise ControllerError("create requires --authorize-create")
        if args.authorize_delete and args.command != "delete":
            raise ControllerError("--authorize-delete is only valid for delete")
        if args.server_id is not None and args.command != "delete":
            raise ControllerError("--server-id is only valid for delete")
        if args.command == "delete":
            if not args.authorize_delete:
                raise ControllerError("delete requires --authorize-delete")
            if args.server_id is None:
                raise ControllerError("delete requires --server-id")
        if args.env_file is not None and args.command == "validate":
            raise ControllerError("--env-file is not used by validate")
        if args.hostname is not None and args.command not in (
                "create", "status", "delete", "pilot-status", "claim-code"):
            raise ControllerError("--hostname is only valid for create, status, delete or pilot polling")
        if args.guest_release is not None and args.command != "create":
            raise ControllerError("--guest-release is only valid for create")
        if args.command == "create":
            if args.env_file is None:
                raise ControllerError("create requires --env-file with provider and Azure credentials")
            if not isinstance(request, dict) or "hostname" not in request:
                raise ControllerError("request must contain a hostname")
            if "guest_bundle" not in request and args.guest_release is None:
                raise ControllerError("create requires guest_bundle")
            if args.hostname is None:
                try:
                    selected = input(f"Haven hostname or label [{request['hostname']}]: ")
                except (EOFError, KeyboardInterrupt):
                    raise ControllerError("hostname selection cancelled; no create request sent") from None
                selected = selected.strip() or request["hostname"]
            else:
                selected = args.hostname
            request["hostname"] = pilot_hostname(selected)
            if args.guest_release is not None:
                request["guest_bundle"] = {"release": args.guest_release}
        elif args.hostname is not None:
            if not isinstance(request, dict) or "hostname" not in request:
                raise ControllerError("request must contain a hostname")
            request["hostname"] = pilot_hostname(args.hostname)
        request = validate_request(request)
        backend = vultr if request["provider"] == "vultr" else sys.modules[__name__]
        server_id = None
        controller_egress_ipv4 = None
        controller_client_certificate = None
        if args.command == "delete":
            if request["provider"] == "vultr":
                server_id = vultr.server_id(args.server_id)
            elif not args.server_id.isascii() or not args.server_id.isdigit():
                raise ControllerError("server ID must be a positive integer")
            else:
                server_id = positive_integer(int(args.server_id), "server ID")
        if args.command == "create":
            if "guest_bundle" in request:
                tag, request["guest_bundle"] = resolve_bundle(request["guest_bundle"])
                if tag is not None:
                    print(json.dumps({"guest_release": tag, "guest_bundle": request["guest_bundle"],
                                      "message": "Bundle matches its release .sha256 file."}), flush=True)
            controller_egress_ipv4 = validate_controller_egress_ipv4(
                read_env(args.env_file).get("HAVEN_CONTROLLER_EGRESS_IPV4"))
            if controller_egress_ipv4 is not None:
                controller_client_certificate = generate_pilot_client_identity(request["hostname"])
            if request["provider"] == "vultr":
                vultr.check_user_data(request, controller_egress_ipv4, controller_client_certificate)
            else:
                first_boot_user_data(
                    request, controller_egress_ipv4=controller_egress_ipv4,
                    controller_client_certificate=controller_client_certificate)
        if args.command == "preflight":
            backend.preflight(request, provider_client(request, args.env_file))
            print("Catalog preflight passed. No resources were created.")
            print(("Quotas" if request["provider"] == "vultr" else "SSH keys, quotas")
                  + ", pricing, connectivity and provisioning are not verified.")
        elif args.command == "validate":
            print("Request is valid. No resources were created.")
        elif args.command == "create":
            azure = AzureDNS(read_env(args.env_file))
            backend.deploy(request, provider_client(request, args.env_file), azure,
                           controller_egress_ipv4=controller_egress_ipv4,
                           controller_client_certificate=controller_client_certificate)
        elif args.command == "status":
            print(json.dumps(backend.inspect(request, provider_client(request, args.env_file)), indent=2))
        elif args.command == "pilot-status":
            print(json.dumps(poll_pilot_status(request["hostname"]), indent=2))
        elif args.command == "claim-code":
            if args.env_file is None:
                raise ControllerError("claim-code requires --env-file with the verified controller egress IPv4")
            egress_ipv4 = read_env(args.env_file).get("HAVEN_CONTROLLER_EGRESS_IPV4")
            print(retrieve_claim_code(request["hostname"], egress_ipv4))
        else:
            if args.env_file is None:
                raise ControllerError("delete requires --env-file with provider and Azure credentials")
            azure = AzureDNS(read_env(args.env_file))
            backend.delete(request, provider_client(request, args.env_file), azure, server_id)
            remove_pilot_client_identity(request["hostname"])
    except (ControllerError, AzureError, OSError, ValueError, EOFError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
