import base64
import copy
import io
import json
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import haven
import vultr


REQUEST = json.loads((Path(__file__).parent / "example-vultr-request.json").read_text())
INSTANCE = "11111111-1111-4111-8111-111111111111"
BLOCKS = ["22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333"]
KEY = REQUEST["sshkey_ids"][0]
GROUP = REQUEST["firewall_group_id"]


def public_rules():
    return [{"ip_type": "v4", "action": "accept", "protocol": protocol, "port": port,
             "subnet": "0.0.0.0", "subnet_size": 0, "source": ""}
            for protocol, port in sorted(vultr.PUBLIC_PORTS)] + [
        {"ip_type": "v4", "action": "accept", "protocol": "tcp", "port": "22",
         "subnet": "203.0.113.7", "subnet_size": 32, "source": ""}]


class FakeVultr:
    def __init__(self):
        self.log = []
        self.regions = [{"id": "syd", "options": ["block_storage_high_perf"]}]
        self.available = ["vhp-4c-8gb-amd"]
        self.os = [{"id": 2625, "name": "Debian 13 x64 (trixie)", "family": "debian"}]
        self.rules = public_rules()
        self.instances = []
        self.blocks = []
        self.fail = {}

    def maybe_fail(self, name):
        if name in self.fail:
            raise self.fail[name]

    def list_all(self, path, key):
        return copy.deepcopy({
            "/regions": self.regions, "/os": self.os, "/instances": self.instances,
            "/blocks": self.blocks, f"/firewalls/{GROUP}/rules": self.rules,
        }[path])

    def call(self, method, path, query=None, payload=None, expected=(200,)):
        assert (method, path) == ("GET", "/regions/syd/availability")
        return {"available_plans": self.available}

    def get(self, path, key):
        kind, identifier = path.strip("/").split("/")
        if kind == "ssh-keys":
            return {"id": identifier if identifier == KEY else "other"}
        if kind == "firewalls":
            return {"id": identifier if identifier == GROUP else "other"}
        items = self.instances if kind == "instances" else self.blocks
        return copy.deepcopy(next(item for item in items if item["id"] == identifier))

    def create_block(self, request, role):
        self.maybe_fail("block")
        block_id = BLOCKS[len(self.blocks)]
        self.log.append(("create-block", role))
        self.blocks.append({"id": block_id, "label": vultr.block_label(request, role), "status": "active",
                            "size_gb": request["disks"][role]["size_gb"], "block_type": "high_perf",
                            "attached_to_instance": "", "mount_id": f"syd-{role}"})
        return block_id

    def create_instance(self, request, user_data):
        self.maybe_fail("instance")
        self.log.append(("create-instance",))
        self.user_data = user_data
        self.instances.append({"id": INSTANCE, "label": request["hostname"], "hostname": request["hostname"],
                               "status": "active", "power_status": "running", "server_status": "ok",
                               "main_ip": "8.8.8.8", "region": "syd", "plan": request["plan"]})
        return INSTANCE

    def attach_block(self, block_id, instance_id):
        self.maybe_fail("attach")
        self.log.append(("attach", block_id))
        next(item for item in self.blocks if item["id"] == block_id)["attached_to_instance"] = instance_id

    def delete_instance(self, instance_id):
        self.maybe_fail("delete-instance")
        self.log.append(("delete-instance", instance_id))
        self.instances = [item for item in self.instances if item["id"] != instance_id]
        for block in self.blocks:
            block["attached_to_instance"] = ""

    def delete_block(self, block_id):
        self.log.append(("delete-block", block_id))
        self.blocks = [item for item in self.blocks if item["id"] != block_id]


class FakeAzure:
    def __init__(self, log):
        self.log = log
        self.records = []

    def authenticate(self):
        pass

    def verify_zone(self):
        pass

    def check_available(self, label):
        self.log.append(("dns-check", label))

    def create_delegation(self, label, address):
        self.log.append(("dns-create", label, address))
        self.records = [{"type": "NS", "name": label, "etag": "n"}, {"type": "A", "name": "ns-" + label, "etag": "a"}]
        return [f"A ns-{label}.hvn.nz", f"NS {label}.hvn.nz"]

    def teardown_records(self, label, address):
        return [dict(item) for item in self.records]

    def delete_records(self, records):
        self.log.append(("dns-delete",))
        self.records = []


class Base(unittest.TestCase):
    def setUp(self):
        self.client = FakeVultr()
        self.azure = FakeAzure(self.client.log)
        for target in (patch.object(vultr.time, "sleep"), redirect_stdout(io.StringIO())):
            target.__enter__()
            self.addCleanup(target.__exit__, None, None, None)


class RequestTests(unittest.TestCase):
    def test_example_request_is_dispatched_to_vultr(self):
        self.assertEqual(haven.validate_request(copy.deepcopy(REQUEST)), REQUEST)

    def test_rejects_unknown_provider_and_mixed_or_invalid_settings(self):
        cases = [
            {"provider": "aws"}, {"project_id": 1}, {"api_key": "secret"}, {"region": "SYD"},
            {"os_id": "2625"}, {"sshkey_ids": []}, {"sshkey_ids": [KEY, KEY]}, {"sshkey_ids": [1]},
            {"firewall_group_id": "not-a-uuid"},
            {"disks": {"bootstrap": {"size_gb": 50, "block_type": "high_perf"}}},
            {"disks": {"bootstrap": {"size_gb": 50, "block_type": "high_perf", "offer_id": 1},
                       "sacred": {"size_gb": 20, "block_type": "high_perf"}}},
            {"disks": {"bootstrap": {"size_gb": 9, "block_type": "high_perf"},
                       "sacred": {"size_gb": 20, "block_type": "high_perf"}}},
            {"disks": {"bootstrap": {"size_gb": 50, "block_type": "storage_opt"},
                       "sacred": {"size_gb": 20, "block_type": "storage_opt"}}},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                request = copy.deepcopy(REQUEST)
                request.update(changes)
                with self.assertRaises(haven.ControllerError):
                    haven.validate_request(request)

    def test_server_id_must_be_uuid_before_credentials(self):
        path = str(Path(__file__).parent / "example-vultr-request.json")
        for value in ("42", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"):
            with self.subTest(value=value), patch.object(haven, "read_env") as env, \
                    patch.object(haven, "read_token") as token, \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(haven.main(["delete", path, "--env-file", ".env", "--authorize-delete",
                                             "--server-id", value]), 1)
                env.assert_not_called()
                token.assert_not_called()

    def test_status_reads_vultr_key(self):
        path = str(Path(__file__).parent / "example-vultr-request.json")
        with patch.object(haven, "read_env", return_value={"VULTR_API_KEY": "vultr-key"}), \
                patch.object(vultr, "inspect", return_value={}) as inspect, redirect_stdout(io.StringIO()):
            self.assertEqual(haven.main(["status", path, "--env-file", ".env"]), 0)
        self.assertEqual(inspect.call_args.args[1].token, "vultr-key")


class PreflightTests(Base):
    def test_valid_configuration(self):
        vultr.preflight(REQUEST, self.client)

    def test_accepts_live_api_any_source_and_rejects_public_ssh(self):
        for rule in self.client.rules[:-1]:
            rule["source"] = "0.0.0.0/0"
        vultr.preflight(REQUEST, self.client)
        self.client.rules.append({"ip_type": "v4", "action": "accept", "protocol": "tcp", "port": "22",
                                  "subnet": "0.0.0.0", "subnet_size": 0, "source": "0.0.0.0/0"})
        with self.assertRaisesRegex(haven.ControllerError, "tcp 22"):
            vultr.preflight(REQUEST, self.client)

    def test_rejects_incompatible_account_or_catalog(self):
        for change in (
            lambda c: c.regions[0].update(options=["block_storage_storage_opt"]),
            lambda c: setattr(c, "available", ["vc2-4c-8gb"]),
            lambda c: c.os[0].update(name="Debian 12 x64 (bookworm)"),
            lambda c: c.rules.append({"ip_type": "v4", "action": "accept", "protocol": "tcp", "port": "22",
                                      "subnet": "0.0.0.0", "subnet_size": 0, "source": ""}),
            lambda c: c.rules.pop(0),
        ):
            with self.subTest(change=change):
                client = FakeVultr()
                change(client)
                with self.assertRaises(haven.ControllerError):
                    vultr.preflight(REQUEST, client)
        request = copy.deepcopy(REQUEST)
        request["sshkey_ids"] = ["44444444-4444-4444-8444-444444444444"]
        with self.assertRaisesRegex(haven.ControllerError, "SSH key"):
            vultr.preflight(request, self.client)


class ClientTests(unittest.TestCase):
    def test_cursor_pagination_and_invalid_meta(self):
        client = vultr.VultrClient("vultr-key")
        pages = [{"regions": [{"id": "a"}], "meta": {"links": {"next": "c2"}}},
                 {"regions": [{"id": "b"}], "meta": {"links": {"next": ""}}}]
        with patch.object(client, "call", side_effect=pages) as call:
            self.assertEqual(client.list_all("/regions", "regions"), [{"id": "a"}, {"id": "b"}])
        self.assertEqual(call.call_args.args[2], {"per_page": 500, "cursor": "c2"})
        for pages in ([{"regions": []}], [{"regions": [], "meta": {"links": {"next": "c"}}}] * 2):
            with self.subTest(pages=pages), patch.object(client, "call", side_effect=pages):
                with self.assertRaises(haven.ControllerError):
                    client.list_all("/regions", "regions")

    def test_instance_payload_is_non_secret_and_errors_are_redacted(self):
        client = vultr.VultrClient("vultr-key")
        response = io.BytesIO(json.dumps({"instance": {"id": INSTANCE}}).encode())
        response.status = 202
        user_data = vultr.check_user_data(REQUEST)
        with patch.object(client.opener, "open", return_value=response) as send:
            self.assertEqual(client.create_instance(REQUEST, user_data), INSTANCE)
        sent = send.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual(sent.full_url, "https://api.vultr.com/v2/instances")
        self.assertEqual(base64.b64decode(payload["user_data"]).decode(), user_data)
        self.assertEqual((payload["label"], payload["sshkey_id"], payload["firewall_group_id"],
                          payload["enable_ipv6"], payload["backups"]),
                         (REQUEST["hostname"], [KEY], GROUP, False, "disabled"))
        self.assertNotIn("vultr-key", sent.data.decode())
        error = urllib.error.HTTPError(vultr.API, 400, "Bad", {}, io.BytesIO(b'{"error":"bad vultr-key"}'))
        with patch.object(client.opener, "open", side_effect=error):
            with self.assertRaises(haven.ControllerError) as raised:
                client.delete_block(BLOCKS[0])
        self.assertIn("[REDACTED]", str(raised.exception))
        self.assertNotIn("vultr-key", str(raised.exception))


class LifecycleTests(Base):
    def test_deploy_passes_mount_id_links_then_attaches_before_dns(self):
        vultr.deploy(REQUEST, self.client, self.azure)
        self.assertEqual([entry[0] for entry in self.client.log], [
            "dns-check", "create-block", "create-block", "create-instance",
            "attach", "attach", "dns-check", "dns-create"])
        config = json.loads(self.client.user_data.removeprefix("#cloud-config\n"))
        disks = json.loads(config["write_files"][1]["content"])["disks"]
        self.assertEqual(disks, {
            "bootstrap": {"size_gb": 50, "device": "/dev/disk/by-id/virtio-syd-bootstrap"},
            "sacred": {"size_gb": 20, "device": "/dev/disk/by-id/virtio-syd-sacred"}})
        self.assertEqual(self.client.log[-1], ("dns-create", "haven1", "8.8.8.8"))

    def test_deploy_waits_for_unlock_and_previous_attachment(self):
        get = self.client.get
        instance_states = iter(("locked", "ok", "locked", "ok"))
        first_attachment_reads = 0

        def read(path, key):
            nonlocal first_attachment_reads
            result = get(path, key)
            if key == "instance":
                result["server_status"] = next(instance_states)
                self.client.log.append(("instance-status", result["server_status"]))
            if key == "block" and result["id"] == BLOCKS[0] and ("attach", BLOCKS[0]) in self.client.log:
                first_attachment_reads += 1
                if first_attachment_reads == 1:
                    result["attached_to_instance"] = ""
                self.client.log.append(("attachment", result["attached_to_instance"]))
            return result

        with patch.object(self.client, "get", side_effect=read):
            vultr.deploy(REQUEST, self.client, self.azure)

        self.assertEqual(self.client.log[4:12], [
            ("instance-status", "locked"), ("instance-status", "ok"), ("attach", BLOCKS[0]),
            ("attachment", ""), ("attachment", INSTANCE),
            ("instance-status", "locked"), ("instance-status", "ok"), ("attach", BLOCKS[1]),
        ])

    def test_deploy_checks_attachment_after_connection_loss_without_replaying_post(self):
        for attached in (True, False):
            with self.subTest(attached=attached):
                client = FakeVultr()
                azure = FakeAzure(client.log)
                attach = client.attach_block

                def disconnect(block_id, instance_id):
                    if block_id == BLOCKS[0]:
                        if attached:
                            attach(block_id, instance_id)
                        raise vultr.VultrConnectionError("connection failed")
                    attach(block_id, instance_id)

                with patch.object(client, "attach_block", side_effect=disconnect) as send:
                    if attached:
                        vultr.deploy(REQUEST, client, azure)
                    else:
                        with self.assertRaisesRegex(haven.ControllerError,
                                                    "connection failed; could not confirm attachment"):
                            vultr.deploy(REQUEST, client, azure)
                expected = BLOCKS if attached else BLOCKS[:1]
                self.assertEqual([attempt.args for attempt in send.call_args_list],
                                 [(block_id, INSTANCE) for block_id in expected])
                self.assertEqual(bool(azure.records), attached)

    def test_existing_resources_block_creation(self):
        self.client.blocks.append({"id": BLOCKS[0], "label": vultr.block_label(REQUEST, "sacred"),
                                   "attached_to_instance": ""})
        with self.assertRaisesRegex(haven.ControllerError, "already exists"):
            vultr.create(REQUEST, self.client)
        self.assertEqual(self.client.log, [])

    def test_unsupported_mount_id_stops_before_instance(self):
        original = self.client.create_block
        def create_block(request, role):
            block_id = original(request, role)
            self.client.blocks[-1]["mount_id"] = "x" * 21
            return block_id
        self.client.create_block = create_block
        with self.assertRaisesRegex(haven.ControllerError, "no instance was requested"):
            vultr.create(REQUEST, self.client)
        self.assertNotIn(("create-instance",), self.client.log)

    def test_uncertain_mutations_are_not_retried(self):
        for name, message in (("block", "volume create failed"), ("instance", "Instance create failed"),
                              ("attach", "setup did not complete")):
            with self.subTest(name=name):
                self.client = FakeVultr()
                self.client.fail[name] = haven.ControllerError("timeout")
                with self.assertRaisesRegex(haven.ControllerError, f"{message}.*(do not retry|Do not repeat)"):
                    vultr.deploy(REQUEST, self.client, FakeAzure(self.client.log))
                kinds = [entry[0] for entry in self.client.log]
                self.assertLessEqual(kinds.count("create-instance"), 1)
                self.assertNotIn("dns-create", kinds)

    def test_delete_removes_dns_then_instance_then_volumes(self):
        vultr.deploy(REQUEST, self.client, self.azure)
        self.client.log.clear()
        with patch("builtins.input", return_value=f"DELETE {INSTANCE}"):
            vultr.delete(REQUEST, self.client, self.azure, INSTANCE)
        self.assertEqual([entry[0] for entry in self.client.log],
                         ["dns-delete", "delete-instance", "delete-block", "delete-block"])
        self.assertEqual((self.client.instances, self.client.blocks), ([], []))

    def test_delete_refuses_wrong_target_or_confirmation(self):
        vultr.deploy(REQUEST, self.client, self.azure)
        self.client.log.clear()
        with self.assertRaisesRegex(haven.ControllerError, "one matching"):
            vultr.delete(REQUEST, self.client, self.azure, BLOCKS[0])
        with patch("builtins.input", return_value="DELETE"):
            with self.assertRaisesRegex(haven.ControllerError, "not confirmed"):
                vultr.delete(REQUEST, self.client, self.azure, INSTANCE)
        self.client.blocks[0]["attached_to_instance"] = "44444444-4444-4444-8444-444444444444"
        self.assertTrue(vultr.inspect(REQUEST, self.client)["warnings"])
        with self.assertRaisesRegex(haven.ControllerError, "incomplete"):
            vultr.delete(REQUEST, self.client, self.azure, INSTANCE)
        self.assertEqual(self.client.log, [])

    def test_failed_instance_delete_keeps_volumes(self):
        vultr.deploy(REQUEST, self.client, self.azure)
        self.client.fail["delete-instance"] = haven.ControllerError("timeout")
        with patch("builtins.input", return_value=f"DELETE {INSTANCE}"):
            with self.assertRaisesRegex(haven.ControllerError, "uncertain; do not retry"):
                vultr.delete(REQUEST, self.client, self.azure, INSTANCE)
        self.assertEqual(len(self.client.blocks), 2)


if __name__ == "__main__":
    unittest.main()
