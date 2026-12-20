"""Vultr API v2 backend for the operator-run Haven pilot controller."""

import base64
import http.client
import ipaddress
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from azure_dns import TTL as DNS_TTL, AzureError
from common import (ControllerError, NoRedirect, dns_label, exact_fields, first_boot_user_data,
                    http_error, positive_integer, validate_common)

API = "https://api.vultr.com/v2"
FIELDS = ("version", "provider", "hostname", "region", "plan", "os_id",
          "sshkey_ids", "firewall_group_id", "disks")
ROLES = ("bootstrap", "sacred")
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
SLUG = r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?"
# Vultr exposes an attached volume at /dev/disk/by-id/virtio-<mount_id>; virtio serials are at most 20 bytes.
MOUNT_ID = r"[A-Za-z0-9][A-Za-z0-9-]{0,19}"
BLOCK_SIZES = {"high_perf": (10, 10000), "storage_opt": (40, 40000)}
PUBLIC_PORTS = {("udp", "53"), ("tcp", "53"), ("tcp", "80"), ("tcp", "443")}
DNS_CACHE_WAIT = DNS_TTL + 30


class VultrConnectionError(ControllerError):
    pass


def uuid(value, name):
    if not isinstance(value, str) or not re.fullmatch(UUID, value):
        raise ControllerError(f"{name} must be a lowercase Vultr UUID")
    return value


def validate_request(value):
    validate_common(value, FIELDS)
    for field in ("region", "plan"):
        if not isinstance(value[field], str) or not re.fullmatch(SLUG, value[field]):
            raise ControllerError(f"{field} must be a lowercase Vultr identifier")
    positive_integer(value["os_id"], "os_id")
    keys = value["sshkey_ids"]
    if not isinstance(keys, list) or not keys:
        raise ControllerError("sshkey_ids must be a non-empty list")
    for key in keys:
        uuid(key, "SSH key ID")
    if len(set(keys)) != len(keys):
        raise ControllerError("sshkey_ids must not contain duplicates")
    uuid(value["firewall_group_id"], "firewall_group_id")
    exact_fields(value["disks"], ROLES, "disks")
    for role, disk in value["disks"].items():
        exact_fields(disk, ("size_gb", "block_type"), f"disks.{role}")
        if disk["block_type"] not in BLOCK_SIZES:
            raise ControllerError(f"disks.{role}.block_type must be high_perf or storage_opt")
        positive_integer(disk["size_gb"], f"disks.{role}.size_gb")
        low, high = BLOCK_SIZES[disk["block_type"]]
        if not low <= disk["size_gb"] <= high:
            raise ControllerError(f"disks.{role}.size_gb must be {low}-{high} for {disk['block_type']}")
    return value


def server_id(value):
    return uuid(value, "Vultr instance ID")


def block_label(request, role):
    return f'{request["hostname"]} {role}'


def guest_disks(request, mount_ids):
    return {role: {"size_gb": request["disks"][role]["size_gb"],
                   "device": f"/dev/disk/by-id/virtio-{mount_ids[role]}"} for role in ROLES}


def public_ipv4(value):
    if value in (None, "", "0.0.0.0"):
        return None
    try:
        address = ipaddress.IPv4Address(value)
    except (ValueError, TypeError):
        raise ControllerError("Vultr returned an invalid main IPv4 address") from None
    if not address.is_global:
        raise ControllerError("Vultr main IPv4 address is not public")
    return str(address)


class VultrClient:
    def __init__(self, token):
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect())

    def call(self, method, path, query=None, payload=None, expected=(200,)):
        url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        name = f"Vultr {method} {path}"
        try:
            with self.opener.open(request, timeout=30) as response:
                if response.status not in expected:
                    raise http_error(f"{name} returned HTTP {response.status}", response, self.token)
                if response.status == 204:
                    return None
                return json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                raise http_error(f"{name}: HTTP {error.code}", error, self.token) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            raise VultrConnectionError(f"{name}: connection failed") from None
        except (ValueError, UnicodeError):
            raise ControllerError(f"{name}: invalid JSON response") from None

    def get(self, path, key):
        data = self.call("GET", path)
        if not isinstance(data, dict) or not isinstance(data.get(key), dict):
            raise ControllerError(f"Vultr {path}: invalid response")
        return data[key]

    def list_all(self, path, key):
        items, cursor, seen = [], None, set()
        for _ in range(100):
            query = {"per_page": 500}
            if cursor:
                query["cursor"] = cursor
            data = self.call("GET", path, query)
            if not isinstance(data, dict) or not isinstance(data.get(key), list):
                raise ControllerError(f"Vultr {path}: invalid list response")
            items.extend(data[key])
            meta = data.get("meta")
            links = meta.get("links") if isinstance(meta, dict) else None
            cursor = links.get("next") if isinstance(links, dict) else None
            if not isinstance(cursor, str):
                raise ControllerError(f"Vultr {path}: invalid pagination")
            if not cursor:
                return items
            if cursor in seen:
                raise ControllerError(f"Vultr {path}: repeated pagination cursor")
            seen.add(cursor)
        raise ControllerError(f"Vultr {path}: too many pages")

    def create_block(self, request, role):
        disk = request["disks"][role]
        data = self.call("POST", "/blocks", payload={
            "region": request["region"], "size_gb": disk["size_gb"],
            "label": block_label(request, role), "block_type": disk["block_type"],
        }, expected=(201, 202))
        if not isinstance(data, dict) or not isinstance(data.get("block"), dict):
            raise ControllerError("Vultr block create returned an invalid response")
        return uuid(data["block"].get("id"), "returned block ID")

    def create_instance(self, request, user_data):
        data = self.call("POST", "/instances", payload={
            "region": request["region"], "plan": request["plan"], "os_id": request["os_id"],
            "label": request["hostname"], "hostname": request["hostname"],
            "sshkey_id": request["sshkey_ids"], "firewall_group_id": request["firewall_group_id"],
            "user_data": base64.b64encode(user_data.encode("utf-8")).decode("ascii"),
            "enable_ipv6": False, "backups": "disabled", "ddos_protection": False,
            "activation_email": False, "tags": ["haven-pilot"],
        }, expected=(201, 202))
        if not isinstance(data, dict) or not isinstance(data.get("instance"), dict):
            raise ControllerError("Vultr instance create returned an invalid response")
        return uuid(data["instance"].get("id"), "returned instance ID")

    def attach_block(self, block_id, instance_id):
        self.call("POST", f"/blocks/{block_id}/attach",
                  payload={"instance_id": instance_id, "live": True}, expected=(200, 202, 204))

    def delete_instance(self, instance_id):
        self.call("DELETE", f"/instances/{instance_id}", expected=(200, 202, 204))

    def delete_block(self, block_id):
        self.call("DELETE", f"/blocks/{block_id}", expected=(200, 202, 204))


def unique(items, identifier, kind):
    matches = [item for item in items if isinstance(item, dict) and item.get("id") == identifier]
    if len(matches) != 1:
        raise ControllerError(f"{kind} {identifier} not found uniquely in Vultr")
    return matches[0]


def check_firewall(rules):
    required = set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise ControllerError("Vultr returned invalid firewall rules")
        if rule.get("action", "accept") != "accept":
            continue
        # The live API reports "anywhere" rules with source "0.0.0.0/0" rather than "".
        public = (rule.get("source") in (None, "", "0.0.0.0/0", "::/0") and rule.get("subnet_size") == 0)
        if not public:
            continue
        key = (rule.get("protocol"), str(rule.get("port", "")))
        if key in PUBLIC_PORTS:
            if rule.get("ip_type") == "v4":
                required.add(key)
        elif rule.get("protocol") != "icmp":
            raise ControllerError(
                f"firewall group allows {rule.get('protocol')} {rule.get('port')} from any address; "
                "restrict it to the operator's address or remove it")
    missing = sorted(PUBLIC_PORTS - required)
    if missing:
        raise ControllerError("firewall group must allow inbound IPv4 from any address for "
                              + ", ".join(f"{protocol} {port}" for protocol, port in missing))


def preflight(request, client):
    region = unique(client.list_all("/regions", "regions"), request["region"], "region")
    options = region.get("options")
    if not isinstance(options, list):
        raise ControllerError("Vultr returned invalid region options")
    for role, disk in request["disks"].items():
        if f'block_storage_{disk["block_type"]}' not in options:
            raise ControllerError(f"{role} block type {disk['block_type']} is not offered in {request['region']}")
    available = client.call("GET", f'/regions/{request["region"]}/availability')
    if not isinstance(available, dict) or not isinstance(available.get("available_plans"), list):
        raise ControllerError("Vultr returned invalid regional plan availability")
    if request["plan"] not in available["available_plans"]:
        raise ControllerError("selected plan is not currently available in the selected region")
    image = unique(client.list_all("/os", "os"), request["os_id"], "operating system")
    if image.get("family") != "debian" or not str(image.get("name", "")).startswith("Debian 13 "):
        raise ControllerError("selected operating system is not Debian 13")
    for key in request["sshkey_ids"]:
        if client.get(f"/ssh-keys/{key}", "ssh_key").get("id") != key:
            raise ControllerError(f"SSH key {key} not found in Vultr")
    group = request["firewall_group_id"]
    if client.get(f"/firewalls/{group}", "firewall_group").get("id") != group:
        raise ControllerError(f"firewall group {group} not found in Vultr")
    check_firewall(client.list_all(f"/firewalls/{group}/rules", "firewall_rules"))


def inventory(request, client):
    instances = client.list_all("/instances", "instances")
    blocks = client.list_all("/blocks", "blocks")
    for item in instances + blocks:
        if not isinstance(item, dict) or not isinstance(item.get("label"), str):
            raise ControllerError("Vultr returned invalid instance or block inventory")
        uuid(item.get("id"), "Vultr resource ID")
    labels = {block_label(request, role) for role in ROLES}
    return ([item for item in instances
             if request["hostname"] in (item["label"], item.get("hostname"))],
            [item for item in blocks if item["label"] in labels])


def inspect(request, client):
    instances, blocks = inventory(request, client)
    ids = {item["id"] for item in instances}
    warnings = []
    for item in instances:
        if any(not isinstance(item.get(field), str) for field in ("status", "power_status", "main_ip")):
            warnings.append(f"Instance {item['id']} status or address information is missing or invalid.")
    for role in ROLES:
        if sum(item["label"] == block_label(request, role) for item in blocks) > 1:
            warnings.append(f"More than one {role} volume matches this hostname.")
    for item in blocks:
        attached = item.get("attached_to_instance")
        if not isinstance(attached, str) or (attached and attached not in ids):
            warnings.append(f"Volume {item['id']} is attached to an unexpected instance.")
    return {
        "provider": "vultr", "hostname": request["hostname"],
        "instances": [{field: item.get(field) for field in (
            "id", "label", "hostname", "region", "plan", "status", "power_status",
            "server_status", "main_ip")} for item in instances],
        "volumes": [{field: item.get(field) for field in (
            "id", "label", "status", "size_gb", "block_type", "attached_to_instance", "mount_id")}
            for item in blocks],
        "warnings": warnings,
        "message": "Provider inventory is not proof of guest readiness.",
    }


def poll(check, attempts, message):
    for attempt in range(attempts):
        result = check()
        if result:
            return result
        if attempt < attempts - 1:
            time.sleep(5)
    raise ControllerError(message)


def wait_for_mount_ids(client, block_ids):
    def ready():
        result = {}
        for role, block_id in block_ids.items():
            block = client.get(f"/blocks/{block_id}", "block")
            if block.get("id") != block_id:
                raise ControllerError("Vultr block identity changed; inspect manually")
            mount_id = block.get("mount_id")
            if block.get("status") != "active" or not mount_id:
                return None
            if not isinstance(mount_id, str) or not re.fullmatch(MOUNT_ID, mount_id):
                raise ControllerError(f"{role} volume mount ID is not a supported guest device identifier")
            result[role] = mount_id
        return result
    return poll(ready, 60, "timed out waiting for Vultr volumes to become active")


def wait_for_instance(request, client, instance_id):
    def ready():
        instance = client.get(f"/instances/{instance_id}", "instance")
        if instance.get("id") != instance_id or instance.get("label") != request["hostname"]:
            raise ControllerError("Vultr instance identity changed; inspect manually")
        if (instance.get("status"), instance.get("power_status"), instance.get("server_status")) != (
                "active", "running", "ok"):
            return None
        return public_ipv4(instance.get("main_ip"))
    return poll(ready, 120, "timed out waiting for the Vultr instance to be active, running and unlocked "
                "with a public IPv4")


def attach_and_confirm(client, block_id, instance_id):
    def ready():
        block = client.get(f"/blocks/{block_id}", "block")
        if block.get("id") != block_id:
            raise ControllerError("Vultr block identity changed; inspect manually")
        attached = block.get("attached_to_instance")
        if not isinstance(attached, str) or attached not in ("", instance_id):
            raise ControllerError(f"Vultr volume {block_id} has an unexpected attachment; inspect manually")
        return attached == instance_id

    timeout = f"timed out waiting for Vultr to report volume {block_id} attached"
    try:
        client.attach_block(block_id, instance_id)
    except VultrConnectionError as error:
        try:
            poll(ready, 60, timeout)
        except ControllerError as check_error:
            raise ControllerError(f"{error}; could not confirm attachment: {check_error}") from None
        print(f"{error}; Vultr confirmed the attachment without a retry.", flush=True)
    else:
        poll(ready, 60, timeout)


def check_user_data(request):
    """Check the user data fits using the longest supported mount IDs, before any API access."""
    return first_boot_user_data(request, guest_disks(request, {role: "x" * 20 for role in ROLES}))


def create(request, client):
    check_user_data(request)
    preflight(request, client)
    instances, blocks = inventory(request, client)
    if instances or blocks:
        raise ControllerError("an instance or volume with this hostname already exists; inspect it before proceeding")
    block_ids = {}
    for role in ROLES:
        try:
            block_ids[role] = client.create_block(request, role)
        except (ControllerError, KeyboardInterrupt) as error:
            raise ControllerError(
                f"{role} volume create failed or was interrupted ({error}). Created volumes: {block_ids}. "
                "Outcome is uncertain; do not retry. Inspect Vultr and delete unwanted volumes manually"
            ) from None
        print(json.dumps({"volume_id": block_ids[role], "role": role,
                          "message": "Vultr volume create accepted."}), flush=True)
    try:
        mount_ids = wait_for_mount_ids(client, block_ids)
        user_data = first_boot_user_data(request, guest_disks(request, mount_ids))
    except (ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"Volumes {block_ids} were created, but no instance was requested: {error or 'interrupted'}. "
            "Do not repeat create; inspect Vultr and delete the volumes manually"
        ) from None
    try:
        instance_id = client.create_instance(request, user_data)
    except (ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"Instance create failed or was interrupted ({error}). Volumes {block_ids} were created and "
            "instance creation is uncertain; do not retry. Inspect Vultr and resolve the outcome manually"
        ) from None
    print(json.dumps({"instance_id": instance_id, "volume_ids": block_ids,
                      "message": "Vultr instance create accepted; volumes not yet attached."}), flush=True)
    return instance_id, block_ids


def deploy(request, client, azure):
    label = dns_label(request["hostname"])
    if len(label) > 60:
        raise ControllerError("pilot hostname label must be at most 60 characters for its nameserver name")
    azure.authenticate()
    azure.check_available(label)
    instance_id, block_ids = create(request, client)
    try:
        for role in ROLES:
            address = wait_for_instance(request, client, instance_id)
            attach_and_confirm(client, block_ids[role], instance_id)
        azure.check_available(label)
        records = azure.create_delegation(label, address)
    except (AzureError, ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"Instance {instance_id} and volumes {block_ids} were created, but setup did not complete: "
            f"{error or 'interrupted'}. Do not repeat create; inspect Vultr and Azure DNS manually."
        ) from None
    print(json.dumps({"instance_id": instance_id, "volume_ids": block_ids, "ipv4": address,
                      "records": records, "url": f'https://{request["hostname"]}',
                      "message": "Volumes attached and Azure DNS delegation configured; the guest's "
                                 "storage, DNS, TLS and readiness are not verified."}),
          flush=True)


def delete(request, client, azure, instance_id):
    inspection = inspect(request, client)
    instances, volumes = inspection["instances"], inspection["volumes"]
    if len(instances) != 1 or instances[0]["id"] != instance_id:
        raise ControllerError("instance ID and hostname do not identify one matching instance; inspect manually")
    if inspection["warnings"]:
        raise ControllerError("instance or volume inventory is incomplete; inspect manually before deletion")
    label = dns_label(request["hostname"])
    address = public_ipv4(instances[0]["main_ip"])
    azure.authenticate()
    azure.verify_zone()
    records = azure.teardown_records(label, address)
    print(json.dumps({"target": instances[0], "volumes_to_delete": volumes,
                      "dns_records_to_delete": [f"{item['type']} {item['name']}.hvn.nz" for item in records],
                      "warning": "This permanently deletes the instance and the listed volumes and their data. "
                                 "DNS records are deleted first."}, indent=2),
          flush=True)
    try:
        confirmation = input(f"Type DELETE {instance_id} to confirm: ")
    except (EOFError, KeyboardInterrupt):
        raise ControllerError("deletion not confirmed; no delete request sent") from None
    if confirmation != f"DELETE {instance_id}":
        raise ControllerError("deletion not confirmed; no delete request sent")
    if inspect(request, client) != inspection:
        raise ControllerError("instance or volume inventory changed; no delete request sent")
    if azure.teardown_records(label, address) != records:
        raise ControllerError("DNS records changed; no delete request sent")
    try:
        azure.delete_records(records)
    except (AzureError, KeyboardInterrupt) as error:
        raise ControllerError(f"{error} The instance was not deleted; resolve DNS before deleting it") from None
    if records:
        print(f"DNS records deleted; waiting {DNS_CACHE_WAIT} seconds for cached delegation to expire "
              "before deleting the instance.", flush=True)
        try:
            time.sleep(DNS_CACHE_WAIT)
            if azure.teardown_records(label, address):
                raise AzureError("Haven DNS records reappeared after deletion.")
            if inspect(request, client) != inspection:
                raise ControllerError("instance or volume inventory changed")
        except (AzureError, ControllerError, KeyboardInterrupt) as error:
            raise ControllerError(f"DNS records were deleted, but the instance was not: {error or 'interrupted'}. "
                                  "Wait at least five minutes, inspect, then rerun delete") from None
    try:
        client.delete_instance(instance_id)
    except (ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"Instance delete failed or was interrupted ({error}). Outcome is uncertain; do not retry. "
            "Inspect Vultr and resolve the outcome before another delete or create"
        ) from None
    print(json.dumps({"deleted_instance": instance_id}), flush=True)
    block_ids = [volume["id"] for volume in volumes]
    try:
        poll(lambda: all(client.get(f"/blocks/{block_id}", "block").get("attached_to_instance") in ("", None)
                         for block_id in block_ids),
             60, "timed out waiting for volumes to detach")
        for block_id in block_ids:
            client.delete_block(block_id)
            print(json.dumps({"deleted_volume": block_id}), flush=True)
    except (ControllerError, KeyboardInterrupt) as error:
        raise ControllerError(
            f"The instance delete was accepted, but volume deletion did not complete ({error or 'interrupted'}). "
            f"Volumes {block_ids} may still exist and be billed; inspect Vultr and delete them manually"
        ) from None
    try:
        remaining = inspect(request, client)
    except ControllerError as error:
        raise ControllerError(f"Deletes were accepted, but inventory inspection failed: {error}. "
                              "Inspect Vultr before another delete or create") from None
    if remaining["instances"] or remaining["volumes"]:
        raise ControllerError(
            f"Deletes were accepted; matching resources still visible: "
            f"{[item['id'] for item in remaining['instances'] + remaining['volumes']]}. "
            "Inspect Vultr before another delete or create")
    print("Vultr no longer lists the instance or volumes. Billing cessation is not verified.", flush=True)
