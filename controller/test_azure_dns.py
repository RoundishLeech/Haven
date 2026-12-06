import copy
import io
import json
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import azure_dns
import haven
from test_haven import REQUEST, CreationClient


CONFIG = {
    "AZURE_TENANT_ID": "11111111-1111-4111-8111-111111111111",
    "AZURE_SUBSCRIPTION_ID": "22222222-2222-4222-8222-222222222222",
    "AZURE_CLIENT_ID": "33333333-3333-4333-8333-333333333333",
    "AZURE_RESOURCE_GROUP": "pilot-dns",
    "AZURE_CLIENT_SECRET": "example-secret",
}


class AzureClientTests(unittest.TestCase):
    def setUp(self):
        self.client = azure_dns.AzureDNS(CONFIG)
        self.client.token = "token"

    def test_existing_record_blocks(self):
        responses = [(200, {"name": "hvn.nz"}), (404, None), (200, {})]
        with patch.object(self.client, "get", side_effect=responses):
            with self.assertRaisesRegex(azure_dns.AzureError, "AAAA record .* already exists"):
                self.client.check_available("haven1")

    def test_create_records_uses_conditional_put_and_reports_partial_failure(self):
        seen = []
        def send(method, url, data=None, headers=None, **kwargs):
            seen.append((method, url, json.loads(data), headers))
            if len(seen) == 2:
                raise azure_dns.AzureError("connection failed")
            return 201, {"properties": {"ARecords": [{"ipv4Address": "8.8.8.8"}],
                                        "provisioningState": "Succeeded"}}
        with patch.object(self.client, "request", side_effect=send):
            with self.assertRaisesRegex(azure_dns.AzureError, "haven1.hvn.nz.*inspect|haven1.hvn.nz.*Inspect"):
                self.client.create_records("haven1", "8.8.8.8")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][3]["If-None-Match"], "*")
        self.assertEqual(seen[0][2]["properties"]["ARecords"], [{"ipv4Address": "8.8.8.8"}])

    def test_create_all_records(self):
        response = {"properties": {"ARecords": [{"ipv4Address": "8.8.8.8"}],
                                   "provisioningState": "Succeeded"}}
        with patch.object(self.client, "request", return_value=(201, response)) as send, \
                patch("sys.stdout", new_callable=io.StringIO):
            names = self.client.create_records("haven1", "8.8.8.8")
        self.assertEqual(names, ["haven1.hvn.nz", "auth.haven1.hvn.nz", "files.haven1.hvn.nz"])
        self.assertEqual(send.call_count, 3)
        self.assertTrue(all(call.kwargs["headers"]["If-None-Match"] == "*" for call in send.call_args_list))

    def test_azure_http_errors_do_not_expose_secrets(self):
        error = urllib.error.HTTPError("https://example.invalid", 403, CONFIG["AZURE_CLIENT_SECRET"], {}, io.BytesIO())
        with patch.object(self.client.opener, "open", side_effect=error):
            with self.assertRaises(azure_dns.AzureError) as raised:
                self.client.authenticate()
        self.assertNotIn(CONFIG["AZURE_CLIENT_SECRET"], str(raised.exception))

    def test_rejects_bad_config(self):
        for key in ("AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID", "AZURE_CLIENT_ID",
                    "AZURE_RESOURCE_GROUP", "AZURE_CLIENT_SECRET"):
            config = dict(CONFIG)
            config[key] = ""
            with self.subTest(key=key), self.assertRaises(azure_dns.AzureError):
                azure_dns.AzureDNS(config)


class FakeAzure:
    def __init__(self):
        self.calls = []
    def authenticate(self):
        self.calls.append("auth")
    def check_available(self, label):
        self.calls.append(("check", label))
    def create_records(self, label, address):
        self.calls.append(("create", label, address))
        return [label + ".hvn.nz", "auth." + label + ".hvn.nz", "files." + label + ".hvn.nz"]


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.request = copy.deepcopy(REQUEST)
        self.request["hostname"] = "haven1.hvn.nz"
        self.voyager = CreationClient()
        self.azure = FakeAzure()

    def test_interactive_hostname_reaches_voyager_dns_and_guest(self):
        path = str(Path(__file__).parent / "example-request.json")
        with patch("builtins.input", return_value="chosen"), \
                patch.object(haven, "read_env", return_value={}), \
                patch.object(haven, "read_token", return_value="token"), \
                patch.object(haven, "AzureDNS", return_value=self.azure), \
                patch.object(haven, "VoyagerClient", return_value=self.voyager), \
                patch.object(haven, "wait_for_ipv4", return_value="8.8.8.8"), \
                patch.object(self.voyager, "create_server", wraps=self.voyager.create_server) as create, \
                patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(haven.main(["create", path, "--env-file", ".env", "--authorize-create"]), 0)
        request, user_data = create.call_args.args
        self.assertEqual(request["hostname"], "chosen.hvn.nz")
        config = json.loads(user_data.removeprefix("#cloud-config\n"))
        self.assertEqual(json.loads(config["write_files"][-1]["content"])["hostname"], "chosen.hvn.nz")
        self.assertIn(("create", "chosen", "8.8.8.8"), self.azure.calls)

    def test_deploy_waits_for_matching_vm_then_creates_records(self):
        servers = [
            [],
            [{"id": 42, "name": "haven1.hvn.nz", "status": "started", "is_processing": False, "ip_addresses": {
                "ipv4": [{"ip": "8.8.8.8", "is_primary": True}]}}],
        ]
        original = self.voyager.list_all
        def list_all(path):
            if path == "/projects/1/servers":
                return servers.pop(0)
            return original(path)
        self.voyager.list_all = list_all
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            haven.deploy(self.request, self.voyager, self.azure)
        self.assertEqual(self.azure.calls, ["auth", ("check", "haven1"), ("check", "haven1"),
                                             ("create", "haven1", "8.8.8.8")])
        self.assertIn("guest readiness are not verified", output.getvalue())

    def test_dns_failure_reports_created_vm_no_retry(self):
        self.azure.create_records = lambda label, address: (_ for _ in ()).throw(azure_dns.AzureError("failed"))
        with patch.object(haven, "wait_for_ipv4", return_value="8.8.8.8"), \
                patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaisesRegex(haven.ControllerError, "VM 42 was created.*Do not repeat create"):
                haven.deploy(self.request, self.voyager, self.azure)
        self.assertEqual(self.voyager.calls, 1)

    def test_invalid_hostname_or_existing_dns_prevents_create(self):
        self.request["hostname"] = "www.example.com"
        with self.assertRaisesRegex(haven.ControllerError, "under hvn.nz"):
            haven.deploy(self.request, self.voyager, self.azure)
        self.assertEqual(self.voyager.calls, 0)
        self.request["hostname"] = "haven1.hvn.nz"
        self.azure.check_available = lambda label: (_ for _ in ()).throw(azure_dns.AzureError("exists"))
        with self.assertRaisesRegex(azure_dns.AzureError, "exists"):
            haven.deploy(self.request, self.voyager, self.azure)
        self.assertEqual(self.voyager.calls, 0)

    def test_wrong_vm_and_private_ip_stop(self):
        self.voyager.catalog["/projects/1/servers"] = [{"id": 43, "name": "haven1.hvn.nz"}]
        with self.assertRaisesRegex(haven.ControllerError, "identity"):
            haven.wait_for_ipv4(self.request, self.voyager, 42)
        self.voyager.catalog["/projects/1/servers"] = [{
            "id": 42, "name": "haven1.hvn.nz", "status": "started", "is_processing": False,
            "ip_addresses": {"ipv4": [{"ip": "192.168.1.1", "is_primary": True}]}}]
        with self.assertRaisesRegex(haven.ControllerError, "not public"):
            haven.wait_for_ipv4(self.request, self.voyager, 42)

    def test_no_ip_times_out_without_dns_writes(self):
        self.voyager.catalog["/projects/1/servers"] = [{"id": 42, "name": "haven1.hvn.nz"}]
        with patch.object(haven.time, "sleep") as sleep:
            with self.assertRaisesRegex(haven.ControllerError, "timed out"):
                haven.wait_for_ipv4(self.request, self.voyager, 42)
        self.assertEqual(sleep.call_count, 59)

    def test_waits_until_server_finished_processing(self):
        servers = [
            [{"id": 42, "name": "haven1.hvn.nz", "status": "started", "is_processing": True,
              "ip_addresses": {"ipv4": [{"ip": "8.8.8.8", "is_primary": True}]}}],
            [{"id": 42, "name": "haven1.hvn.nz", "status": "started", "is_processing": False,
              "ip_addresses": {"ipv4": [{"ip": "8.8.8.8", "is_primary": True}]}}],
        ]
        with patch.object(self.voyager, "list_all", side_effect=servers), patch.object(haven.time, "sleep") as sleep:
            self.assertEqual(haven.wait_for_ipv4(self.request, self.voyager, 42), "8.8.8.8")
        sleep.assert_called_once_with(5)

    def test_after_create_conflict_never_posts_dns(self):
        def check(label):
            self.azure.calls.append(("check", label))
            if self.azure.calls.count(("check", label)) == 2:
                raise azure_dns.AzureError("exists")
        self.azure.check_available = check
        with patch.object(haven, "wait_for_ipv4", return_value="8.8.8.8"), \
                patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaisesRegex(haven.ControllerError, "VM 42 was created"):
                haven.deploy(self.request, self.voyager, self.azure)
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "create" for call in self.azure.calls))


if __name__ == "__main__":
    unittest.main()
