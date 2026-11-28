import copy
import json
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import haven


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

    def test_http_errors_do_not_include_body_or_token(self):
        client = haven.VoyagerClient("sensitive-token")
        with patch.object(client.opener, "open", side_effect=urllib.error.HTTPError(
                "https://cloudserver.nz", 403, "sensitive-token", {}, None)):
            with self.assertRaises(haven.ControllerError) as raised:
                client.get_page("/offers", 1)
            self.assertEqual(str(raised.exception), "Voyager /offers: HTTP 403")

    def test_redirect_is_not_followed(self):
        self.assertIsNone(haven.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))


if __name__ == "__main__":
    unittest.main()
