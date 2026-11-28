import copy
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import haven
from inventory import Inventory, InventoryError


REQUEST = json.loads((Path(__file__).parent / "example-request.json").read_text())


def catalog():
    plan_ref = [{"id": 39}]
    location_ref = [{"id": 1}]
    return {
        "/projects": [{"id": 1}],
        "/projects/1/plans": [{
            "id": 39, "is_visible": True, "available_locations": location_ref,
            "available_os_image_versions": [{"id": 59}],
            "limits": {"additional_disks_number": {"is_enabled": True, "limit": 7}},
        }],
        "/locations": [{"id": 1, "is_visible": True, "available_plans": plan_ref}],
        "/os_images": [{
            "name": "Debian", "is_visible": True, "versions": [{
                "id": 59, "version": "13", "is_visible": True,
                "is_deprecated": False, "is_ssh_keys_supported": True,
                "available_plans": plan_ref,
            }],
        }],
        "/offers": [{
            "id": 1, "type": "additional_disk", "is_visible": True,
            "available_plans": plan_ref, "available_locations": location_ref,
            "parameters": {"max_size": {"is_enabled": False, "limit": 20, "unit": "GiB"}},
        }],
    }


class FakeClient:
    def __init__(self):
        self.catalog = catalog()

    def list_all(self, path):
        return self.catalog[path]


class RequestTests(unittest.TestCase):
    def test_example_request(self):
        self.assertEqual(haven.validate_request(copy.deepcopy(REQUEST)), REQUEST)

    def test_rejects_secret_fields_and_invalid_values(self):
        cases = [
            {"password": "do-not-store"},
            {"hostname": "bad host.example.com"},
            {"project_id": True},
            {"ssh_key_ids": []},
            {"ssh_key_ids": [1, 1]},
            {"disks": {"bootstrap": {"size_gib": 0, "offer_id": 1}}},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                request = copy.deepcopy(REQUEST)
                request.update(changes)
                with self.assertRaises(haven.ControllerError):
                    haven.validate_request(request)


class TokenTests(unittest.TestCase):
    def test_reads_env_file_and_does_not_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("# local token\n\nVOYAGER_API_TOKEN=token|value==\n", encoding="utf-8-sig")
            with patch.object(haven.getpass, "getpass") as prompt:
                self.assertEqual(haven.read_token(path), "token|value==")
                prompt.assert_not_called()

    def test_missing_or_invalid_env_file_fails_without_exposing_token(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            with self.assertRaises(haven.ControllerError):
                haven.read_token(path)
            for content in (
                "", "VOYAGER_API_TOKEN=\n", "VOYAGER_API_TOKEN=secret \n",
                "VOYAGER_API_TOKEN='secret'\n", "VOYAGER_API_TOKEN=secret\nVOYAGER_API_TOKEN=second\n",
                "OTHER=secret\n", "VOYAGER_API_TOKEN=secret\nOTHER=value\n",
            ):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(haven.ControllerError) as raised:
                        haven.read_token(path)
                    self.assertNotIn("secret", str(raised.exception))

    def test_prompt_is_default(self):
        with patch.object(haven.getpass, "getpass", return_value="token") as prompt:
            self.assertEqual(haven.read_token(), "token")
            prompt.assert_called_once()

    def test_env_file_passed_to_preflight(self):
        path = str(Path(__file__).parent / "example-request.json")
        with patch.object(haven, "read_token", return_value="token") as read_token, \
                patch.object(haven, "preflight") as preflight:
            self.assertEqual(haven.main(["preflight", path, "--env-file", "local.env"]), 0)
            read_token.assert_called_once_with(Path("local.env"))
            self.assertEqual(preflight.call_args.args[1].token, "token")


class PreflightTests(unittest.TestCase):
    def test_valid_catalog_with_disabled_maximum(self):
        haven.preflight(REQUEST, FakeClient())

    def test_rejects_incompatible_catalog(self):
        for path, modify in [
            ("/projects/1/plans", lambda data: data[0]["limits"]["additional_disks_number"].update(limit=1)),
            ("/locations", lambda data: data[0].update(available_plans=[])),
            ("/os_images", lambda data: data[0]["versions"][0].update(is_deprecated=True)),
            ("/offers", lambda data: data[0]["parameters"]["max_size"].update(is_enabled=True, limit=20)),
            ("/offers", lambda data: data[0].update(available_locations=[])),
        ]:
            with self.subTest(path=path):
                client = FakeClient()
                modify(client.catalog[path])
                with self.assertRaises(haven.ControllerError):
                    haven.preflight(REQUEST, client)

    def test_pagination_fetches_all_pages(self):
        client = haven.VoyagerClient("test-token")
        with patch.object(client, "get_page", side_effect=[
            {"data": [{"id": 1}], "meta": {"current_page": 1, "last_page": 2}},
            {"data": [{"id": 2}], "meta": {"current_page": 2, "last_page": 2}},
        ]) as get_page:
            self.assertEqual(client.list_all("/projects"), [{"id": 1}, {"id": 2}])
            self.assertEqual(get_page.call_count, 2)

    def test_rejects_invalid_pagination(self):
        client = haven.VoyagerClient("test-token")
        with patch.object(client, "get_page", return_value={"data": [], "meta": {}}):
            with self.assertRaises(haven.ControllerError):
                client.list_all("/projects")

    def test_project_ssh_keys_accepts_unpaginated_response(self):
        client = haven.VoyagerClient("test-token")
        with patch.object(client, "get_page", return_value={"data": [{"id": 7}]}) as get_page:
            self.assertEqual(client.list_all("/projects/1/ssh_keys"), [{"id": 7}])
            get_page.assert_called_once_with("/projects/1/ssh_keys", 1)

    def test_missing_pagination_is_rejected_except_unpaginated_ssh_keys(self):
        client = haven.VoyagerClient("test-token")
        for path, response in [
            ("/projects/1/servers", {"data": []}),
            ("/projects/1/ssh_keys", {"data": [], "links": {"next": "page2"}}),
            ("/projects/1/ssh_keys", {"data": [], "meta": None}),
        ]:
            with self.subTest(path=path, response=response):
                with patch.object(client, "get_page", return_value=response):
                    with self.assertRaises(haven.ControllerError):
                        client.list_all(path)
        with patch.object(client, "get_page", side_effect=[
            {"data": [], "meta": {"current_page": 1, "last_page": 2}},
            {"data": []},
        ]):
            with self.assertRaises(haven.ControllerError):
                client.list_all("/projects/1/ssh_keys")

    def test_http_errors_do_not_include_body_or_token(self):
        client = haven.VoyagerClient("sensitive-token")
        with patch.object(client.opener, "open", side_effect=urllib.error.HTTPError(
                "https://cloudserver.nz", 403, "sensitive-token", {}, None)):
            with self.assertRaises(haven.ControllerError) as raised:
                client.get_page("/offers", 1)
            self.assertEqual(str(raised.exception), "Voyager /offers: HTTP 403")

    def test_redirect_is_not_followed(self):
        self.assertIsNone(haven.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))

    def test_create_request_contains_only_expected_non_secret_fields(self):
        client = haven.VoyagerClient("test-token")
        response = io.BytesIO(b'{"data":{"id":42}}')
        response.status = 201
        with patch.object(client.opener, "open", return_value=response) as send:
            self.assertEqual(client.create_server(REQUEST), 42)
        http_request = send.call_args.args[0]
        self.assertEqual(http_request.get_method(), "POST")
        self.assertEqual(json.loads(http_request.data), {
            "name": REQUEST["hostname"], "plan_id": 39, "location_id": 1,
            "os_image_version_id": 59, "ssh_keys": [1],
            "additional_disks": [
                {"name": "bootstrap", "size": 50, "offer_id": 1},
                {"name": "sacred", "size": 20, "offer_id": 1},
            ],
        })

    def test_create_requires_authorization_before_prompt(self):
        path = str(Path(__file__).parent / "example-request.json")
        with patch.object(haven, "read_token") as read_token:
            self.assertEqual(haven.main(["create", path, "--inventory", "unused.sqlite"]), 1)
            read_token.assert_not_called()


class CreationClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.catalog["/projects/1/ssh_keys"] = [{"id": 1}]
        self.catalog["/projects/1/servers"] = []
        self.calls = 0
        self.disks = [
            {"id": 101, "name": "bootstrap", "is_primary": False},
            {"id": 102, "name": "sacred", "is_primary": False},
        ]

    def create_server(self, request):
        self.calls += 1
        return 42

    def get_disks(self, server_id):
        return self.disks


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "inventory.sqlite"
        self.inventory = Inventory(self.path, create=True)
        self.addCleanup(self.inventory.close)
        self.client = CreationClient()

    def test_create_record_and_resume_reconcile(self):
        self.assertEqual(haven.create(REQUEST, self.client, self.inventory), 42)
        self.client.catalog["/projects/1/servers"] = [
            {"id": 42, "name": REQUEST["hostname"], "status": "running", "is_processing": False}
        ]
        other_session = Inventory(self.path)
        self.addCleanup(other_session.close)
        result = haven.reconcile(REQUEST, self.client, other_session)
        self.assertEqual(result["disk_ids"], {"bootstrap": 101, "sacred": 102})
        self.assertEqual(self.inventory.get(REQUEST)["disk_ids"], result["disk_ids"])
        haven.reconcile(REQUEST, self.client, other_session)
        with self.assertRaises((haven.ControllerError, InventoryError)):
            haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.client.calls, 1)

    def test_ambiguous_create_never_retries(self):
        def timeout(request):
            self.client.calls += 1
            raise haven.ControllerError("timeout")
        self.client.create_server = timeout
        with self.assertRaisesRegex(haven.ControllerError, "uncertain"):
            haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.inventory.get(REQUEST)["phase"], "create_pending")
        self.assertIn("uncertain", haven.reconcile(REQUEST, self.client, self.inventory)["message"])
        with self.assertRaises(InventoryError):
            haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.client.calls, 1)

    def test_crash_after_reservation_fails_closed(self):
        self.inventory.reserve(REQUEST)
        with self.assertRaises(InventoryError):
            haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.client.calls, 0)

    def test_existing_server_blocks_creation(self):
        self.client.catalog["/projects/1/servers"] = [{"id": 99, "name": REQUEST["hostname"]}]
        with self.assertRaisesRegex(haven.ControllerError, "already exists"):
            haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.client.calls, 0)

    def test_changed_request_rejected(self):
        self.inventory.reserve(REQUEST)
        changed = copy.deepcopy(REQUEST)
        changed["plan_id"] = 30
        with self.assertRaisesRegex(InventoryError, "differs"):
            self.inventory.get(changed)

    def test_missing_ssh_key_blocks_creation(self):
        self.client.catalog["/projects/1/ssh_keys"] = []
        with self.assertRaises(haven.ControllerError):
            haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.client.calls, 0)

    def test_ambiguous_or_changed_disks_are_not_recorded(self):
        haven.create(REQUEST, self.client, self.inventory)
        self.client.catalog["/projects/1/servers"] = [{"id": 42, "name": REQUEST["hostname"]}]
        self.client.disks.append({"id": 103, "name": "bootstrap", "is_primary": False})
        with self.assertRaisesRegex(haven.ControllerError, "uniquely"):
            haven.reconcile(REQUEST, self.client, self.inventory)
        self.assertIsNone(self.inventory.get(REQUEST)["disk_ids"])
        self.client.disks.pop()
        haven.reconcile(REQUEST, self.client, self.inventory)
        self.client.disks[0]["id"] = 104
        with self.assertRaisesRegex(haven.ControllerError, "changed"):
            haven.reconcile(REQUEST, self.client, self.inventory)

    def test_unique_reservation_across_connections(self):
        other_session = Inventory(self.path)
        self.addCleanup(other_session.close)
        self.inventory.reserve(REQUEST)
        with self.assertRaises(InventoryError):
            other_session.reserve(REQUEST)
        self.assertEqual(other_session.get(REQUEST)["phase"], "create_pending")

    def test_record_failure_keeps_pending_intent(self):
        with patch.object(self.inventory, "record_server", side_effect=InventoryError("disk error")):
            with self.assertRaisesRegex(haven.ControllerError, "uncertain"):
                haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.inventory.get(REQUEST)["phase"], "create_pending")
        with self.assertRaises(InventoryError):
            haven.create(REQUEST, self.client, self.inventory)
        self.assertEqual(self.client.calls, 1)

    def test_conflicting_disk_update_is_rejected(self):
        self.inventory.reserve(REQUEST)
        self.inventory.record_server(REQUEST, 42)
        self.inventory.record_disks(REQUEST, {"bootstrap": 101, "sacred": 102})
        with self.assertRaises(InventoryError):
            self.inventory.record_disks(REQUEST, {"bootstrap": 103, "sacred": 102})

if __name__ == "__main__":
    unittest.main()
