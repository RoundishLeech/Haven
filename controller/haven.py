#!/usr/bin/env python3
"""Operator-controlled Haven pilot provisioning."""

import argparse
import getpass
import json
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
import warnings
from pathlib import Path

from inventory import Inventory, InventoryError


class ControllerError(Exception):
    pass


def positive_integer(value, name):
    if type(value) is not int or value <= 0:
        raise ControllerError(f"{name} must be a positive integer")
    return value


def exact_fields(value, fields, name):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ControllerError(f"{name} must contain exactly: {', '.join(fields)}")


def validate_request(value):
    fields = ("version", "provider", "hostname", "project_id", "plan_id",
              "location_id", "os_image_version_id", "ssh_key_ids", "disks")
    exact_fields(value, fields, "request")
    if type(value["version"]) is not int or value["version"] != 1:
        raise ControllerError("version must be 1")
    if value["provider"] != "voyager":
        raise ControllerError("provider must be voyager")
    hostname = value["hostname"]
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (not isinstance(hostname, str) or len(hostname) > 253
            or not re.fullmatch(rf"{label}(?:\.{label})+", hostname)):
        raise ControllerError("hostname must be a lowercase ASCII FQDN")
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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class VoyagerClient:
    def __init__(self, token):
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect())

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
            raise ControllerError(f"Voyager {path}: HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ControllerError(f"Voyager {path}: connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError(f"Voyager {path}: invalid JSON response") from None

    def create_server(self, request):
        path = f'/projects/{request["project_id"]}/servers'
        payload = {
            "name": request["hostname"],
            "plan_id": request["plan_id"],
            "location_id": request["location_id"],
            "os_image_version_id": request["os_image_version_id"],
            "ssh_keys": request["ssh_key_ids"],
            "additional_disks": [
                {"name": name, "size": disk["size_gib"], "offer_id": disk["offer_id"]}
                for name, disk in request["disks"].items()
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
                    raise ControllerError(f"Voyager create returned HTTP {response.status}")
                data = json.load(response)
        except urllib.error.HTTPError as error:
            raise ControllerError(f"Voyager create returned HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ControllerError("Voyager create connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError("Voyager create returned invalid JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            raise ControllerError("Voyager create returned an invalid response")
        return positive_integer(data["data"].get("id"), "returned server ID")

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
            raise ControllerError(f"Voyager {path}: HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ControllerError(f"Voyager {path}: connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError(f"Voyager {path}: invalid JSON response") from None
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ControllerError(f"Voyager {path}: invalid list response")
        if "meta" in data:
            meta = data["meta"]
            if (not isinstance(meta, dict) or meta.get("current_page") != 1
                    or meta.get("last_page") != 1):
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


def create(request, client, inventory):
    # Reserve before any POST. A crash or uncertain response must never be retried automatically.
    preflight(request, client)
    keys = client.list_all(f'/projects/{request["project_id"]}/ssh_keys')
    for key in request["ssh_key_ids"]:
        find(keys, key, "project SSH key")
    if matching_servers(request, client):
        raise ControllerError("a server with this hostname already exists; inspect it before proceeding")
    inventory.reserve(request)
    try:
        server_id = client.create_server(request)
        inventory.record_server(request, server_id)
    except ControllerError as error:
        raise ControllerError(
            f"{error}. Creation outcome is uncertain; do not retry. "
            "Reconcile inventory and inspect Voyager"
        ) from None
    except (InventoryError, OSError, sqlite3.Error):
        raise ControllerError(
            "could not record creation result. Creation outcome is uncertain; do not retry. "
            "Reconcile inventory and inspect Voyager"
        ) from None
    return server_id


def reconcile(request, client, inventory):
    state = inventory.get(request)
    matches = matching_servers(request, client)
    candidates = [{"id": server["id"], "status": server.get("status"),
                   "is_processing": server.get("is_processing")} for server in matches]
    if state["server_id"] is None:
        return {"phase": state["phase"], "candidates": candidates,
                "message": "Creation outcome uncertain; inspect provider inventory manually. No automatic adoption or retry."}
    if len(matches) != 1 or matches[0]["id"] != state["server_id"]:
        raise ControllerError("recorded server does not match project inventory uniquely; inspect manually")
    disks = client.get_disks(state["server_id"])
    ids = {}
    for name in request["disks"]:
        found = [disk for disk in disks if isinstance(disk, dict)
                 and disk.get("name") == name and disk.get("is_primary") is False]
        if len(found) != 1 or type(found[0].get("id")) is not int or found[0]["id"] <= 0:
            raise ControllerError(f"{name} disk not uniquely identifiable; inspect manually")
        ids[name] = found[0]["id"]
    if len(set(ids.values())) != len(ids):
        raise ControllerError("disk IDs are not unique; inspect manually")
    if state["disk_ids"] is not None and state["disk_ids"] != ids:
        raise ControllerError("disk identities changed; inspect manually")
    inventory.record_disks(request, ids)
    return {"phase": state["phase"], "server_id": state["server_id"],
            "server": candidates[0], "disk_ids": ids,
            "message": "IDs recorded; disk size, guest mapping and readiness are not verified."}


def read_token(env_file=None):
    if env_file is not None:
        token = None
        try:
            with env_file.open(encoding="utf-8-sig") as file:
                for line in file:
                    line = line.rstrip("\r\n")
                    if not line.strip() or line.lstrip().startswith("#"):
                        continue
                    key, separator, value = line.partition("=")
                    if key != "VOYAGER_API_TOKEN" or not separator or token is not None:
                        raise ControllerError("env file must contain one VOYAGER_API_TOKEN entry")
                    token = value
        except (OSError, UnicodeError):
            raise ControllerError("could not read env file as UTF-8") from None
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass("Voyager API token: ")
            except getpass.GetPassWarning:
                raise ControllerError("a terminal with hidden input is required") from None
    if (not token or any(not 33 <= ord(char) <= 126 or char in "'\"" for char in token)):
        raise ControllerError("a non-empty, unquoted Voyager API token without whitespace is required")
    return token


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "preflight", "create", "status", "reconcile"))
    parser.add_argument("request", type=Path, help="path to a non-secret JSON request")
    parser.add_argument("--inventory", type=Path, help="canonical operator inventory database")
    parser.add_argument("--authorize-create", action="store_true", help="authorize one billable create")
    parser.add_argument("--env-file", type=Path, help="read Voyager API token from a local env file")
    args = parser.parse_args(argv)
    try:
        with args.request.open(encoding="utf-8") as file:
            request = validate_request(json.load(file))
        if args.command in ("create", "status", "reconcile") and args.inventory is None:
            raise ControllerError("--inventory is required")
        if args.authorize_create and args.command != "create":
            raise ControllerError("--authorize-create is only valid for create")
        if args.command == "create" and not args.authorize_create:
            raise ControllerError("create requires --authorize-create")
        if args.env_file is not None and args.command not in ("preflight", "create", "reconcile"):
            raise ControllerError("--env-file is only valid for preflight, create or reconcile")
        if args.command == "preflight":
            preflight(request, VoyagerClient(read_token(args.env_file)))
            print("Catalog preflight passed. No resources were created.")
            print("SSH keys, quotas, pricing, connectivity and provisioning are not verified.")
        elif args.command == "validate":
            print("Request is valid. No resources were created.")
        else:
            inventory = Inventory(args.inventory, create=args.command == "create")
            try:
                if args.command == "status":
                    result = inventory.get(request)
                elif args.command == "create":
                    result = {"server_id": create(request, VoyagerClient(read_token(args.env_file)), inventory),
                              "message": "Create accepted; run reconcile. Guest setup is not implemented."}
                else:
                    result = reconcile(request, VoyagerClient(read_token(args.env_file)), inventory)
                print(json.dumps(result, indent=2))
            finally:
                inventory.close()
    except (ControllerError, InventoryError, OSError, ValueError, EOFError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
