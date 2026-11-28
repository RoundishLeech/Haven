#!/usr/bin/env python3
"""Read-only preflight for an operator-controlled Haven pilot."""

import argparse
import getpass
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import warnings
from pathlib import Path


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

    def list_all(self, path):
        result = []
        page = 1
        while True:
            response = self.get_page(path, page)
            if not isinstance(response, dict) or not isinstance(response.get("data"), list):
                raise ControllerError(f"Voyager {path}: invalid list response")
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "preflight"))
    parser.add_argument("request", type=Path, help="path to a non-secret JSON request")
    args = parser.parse_args(argv)
    try:
        with args.request.open(encoding="utf-8") as file:
            request = validate_request(json.load(file))
        if args.command == "preflight":
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                try:
                    token = getpass.getpass("Voyager API token: ")
                except getpass.GetPassWarning:
                    raise ControllerError("a terminal with hidden input is required") from None
            if not token or any(char in token for char in "\r\n"):
                raise ControllerError("a valid Voyager API token is required")
            preflight(request, VoyagerClient(token))
            print("Catalog preflight passed. No resources were created.")
            print("SSH keys, quotas, pricing, connectivity and provisioning are not verified.")
        else:
            print("Request is valid. No resources were created.")
    except (ControllerError, OSError, ValueError, EOFError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
