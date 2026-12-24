import copy
import base64
import hashlib
import http.client
import hmac
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from types import SimpleNamespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import common
import haven


REQUEST = json.loads((Path(__file__).parent / "example-request.json").read_text())
CLIENT_CERT = ("-----BEGIN CERTIFICATE-----\n"
               "QUJDRA==\n"
               "-----END CERTIFICATE-----\n")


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
            {"acme_email": "not-an-email"},
            {"acme_email": "admin@example.com\nother"},
            {"guest_bundle": {"url": "http://example.com/guest.tar.gz", "sha256": "a" * 64}},
            {"guest_bundle": {"url": "https://user:pass@example.com/guest.tar.gz", "sha256": "a" * 64}},
            {"guest_bundle": {"url": "https://example.com:bad/guest.tar.gz", "sha256": "a" * 64}},
            {"guest_bundle": {"url": "https://example.com/guest.tar.gz#fragment", "sha256": "a" * 64}},
            {"guest_bundle": {"url": "https://example.com/guest.tar.gz", "sha256": "bad"}},
            {"guest_bundle": {"url": "https://example.com/guest.tar.gz", "sha256": "A" * 64}},
            {"guest_bundle": {"url": "https://example.com/guest.tar.gz"}},
            {"guest_bundle": {"release": "latest"}},
            {"guest_bundle": {"release": "guest-v1.0.0/../x"}},
            {"guest_bundle": {"release": "newest", "url": "https://example.com/guest.tar.gz"}},
            {"disks": {"bootstrap": {"size_gib": 0, "offer_id": 1}}},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                request = copy.deepcopy(REQUEST)
                request.update(changes)
                with self.assertRaises(haven.ControllerError):
                    haven.validate_request(request)


class GuestReleaseTests(unittest.TestCase):
    ARCHIVE = b"bundle"

    def fetcher(self, releases=(), checksum=None):
        digest = hashlib.sha256(self.ARCHIVE).hexdigest()
        checksum = f"{digest}  haven-guest.tar.gz\n" if checksum is None else checksum
        def fetch(url, limit):
            if url == common.GUEST_RELEASES:
                return json.dumps(list(releases)).encode()
            if url.endswith(".sha256"):
                return checksum.encode()
            return self.ARCHIVE
        return fetch, digest

    def test_newest_resolves_to_latest_published_guest_release(self):
        releases = [
            {"tag_name": "guest-v0.1.0-pilot.19", "draft": False, "published_at": "2026-12-20T00:00:00Z"},
            {"tag_name": "guest-v0.1.0-pilot.20", "draft": False, "published_at": "2026-12-21T00:00:00Z"},
            {"tag_name": "guest-v0.1.0-pilot.21", "draft": True, "published_at": "2026-12-22T00:00:00Z"},
            {"tag_name": "other-v9", "draft": False, "published_at": "2026-12-23T00:00:00Z"},
        ]
        fetch, digest = self.fetcher(releases)
        with patch.object(common, "github_fetch", side_effect=fetch) as fetched:
            tag, bundle = haven.resolve_bundle({"release": "newest"})
        self.assertEqual(tag, "guest-v0.1.0-pilot.20")
        url = "https://github.com/RoundishLeech/Haven/releases/download/guest-v0.1.0-pilot.20/haven-guest.tar.gz"
        self.assertEqual(bundle, {"url": url, "sha256": digest})
        self.assertIn(url, [call.args[0] for call in fetched.call_args_list])

    def test_bundle_not_matching_release_checksum_is_rejected(self):
        fetch, _ = self.fetcher(checksum="f" * 64 + "  haven-guest.tar.gz\n")
        with patch.object(common, "github_fetch", side_effect=fetch):
            with self.assertRaisesRegex(haven.ControllerError, "does not match"):
                haven.resolve_bundle({"release": "guest-v0.1.0-pilot.20"})

    def test_unresolved_release_cannot_build_user_data(self):
        request = copy.deepcopy(REQUEST)
        request["guest_bundle"] = {"release": "newest"}
        with self.assertRaisesRegex(haven.ControllerError, "must be resolved"):
            haven.first_boot_user_data(request)

    def test_guest_release_option_resolves_before_credentials_and_only_for_create(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            request = copy.deepcopy(REQUEST)
            del request["guest_bundle"]
            path.write_text(json.dumps(request))
            fetch, _ = self.fetcher(checksum="bad")
            with patch.object(common, "github_fetch", side_effect=fetch) as fetched, \
                    patch.object(haven, "read_env") as credentials, redirect_stderr(io.StringIO()) as error:
                self.assertEqual(haven.main(["create", str(path), "--env-file", ".env", "--hostname", "haven1",
                                             "--authorize-create", "--guest-release", "guest-v0.1.0-pilot.20"]), 1)
                self.assertEqual(haven.main(["validate", str(path), "--guest-release", "newest"]), 1)
            self.assertIn("invalid .sha256", error.getvalue())
            self.assertIn("only valid for create", error.getvalue())
            self.assertEqual(fetched.call_count, 1)
            credentials.assert_not_called()


class GuestProbeTests(unittest.TestCase):
    def test_guest_probe_creates_success_marker(self):
        source = (Path(__file__).parent.parent / "guest" / "first-boot-probe.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "haven"
            script = source.replace("/var/lib/haven", str(target))
            result = subprocess.run(["/bin/sh", "-eu"], input=script, text=True,
                                    capture_output=True, check=True)
            self.assertIn("Haven first-boot probe completed.", result.stdout)
            self.assertEqual((target / "first-boot-probe").read_text(),
                             "Haven first-boot probe completed. Guest provisioning has not been performed.\n")

    def test_guest_probe_fails_when_status_directory_cannot_be_created(self):
        source = (Path(__file__).parent.parent / "guest" / "first-boot-probe.sh").read_text()
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "haven"
            target.write_text("not a directory")
            script = source.replace("/var/lib/haven", str(target))
            result = subprocess.run(["/bin/sh", "-eu"], input=script, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("probe completed", result.stdout)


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


class PilotEnrollmentTests(unittest.TestCase):
    KEY = base64.b64encode(bytes(range(32))).decode("ascii")
    STATUS = {
        "version": 1, "hostname": "haven1.hvn.nz",
        "host_keys": [{"type": "ssh-ed25519", "key": KEY}],
        "bootstrap_milestone": "https_ready", "first_run_state": "open",
    }

    def test_optional_egress_is_public_ipv4_and_non_secret_user_data(self):
        user_data = common.first_boot_user_data(
            REQUEST, controller_egress_ipv4="8.8.8.8",
            controller_client_certificate=CLIENT_CERT)
        config = json.loads(user_data.removeprefix("#cloud-config\n"))
        instance = json.loads(config["write_files"][-1]["content"])
        self.assertEqual(instance["controller_egress_ipv4"], "8.8.8.8")
        self.assertEqual(instance["controller_client_certificate"], CLIENT_CERT)
        self.assertNotIn("callback_token", user_data)
        self.assertNotIn("ssh_host_ed25519_key", user_data)
        for invalid in ("127.0.0.1", "2001:4860:4860::8888", "not-an-ip"):
            with self.subTest(invalid=invalid), self.assertRaises(common.ControllerError):
                common.first_boot_user_data(
                    REQUEST, controller_egress_ipv4=invalid,
                    controller_client_certificate=CLIENT_CERT)
        with self.assertRaisesRegex(common.ControllerError, "requires a client certificate"):
            common.first_boot_user_data(REQUEST, controller_egress_ipv4="8.8.8.8")

    def test_status_schema_rejects_wrong_host_unknown_values_and_invalid_keys(self):
        common.validate_pilot_status(self.STATUS, "haven1.hvn.nz")
        for changes in (
                {"hostname": "other.hvn.nz"},
                {"bootstrap_milestone": "failed: command output"},
                {"first_run_state": "open; secret"},
                {"host_keys": [{"type": "ssh-rsa", "key": self.KEY}]},
                {"extra": "unexpected"},
        ):
            payload = dict(self.STATUS)
            payload.update(changes)
            with self.subTest(changes=changes), self.assertRaises(common.ControllerError):
                common.validate_pilot_status(payload, "haven1.hvn.nz")

    def test_pilot_https_response_requires_verified_non_cacheable_json(self):
        response = io.BytesIO(json.dumps(self.STATUS).encode())
        response.status = 200
        response.headers = {"Content-Type": "application/json; charset=utf-8",
                            "Cache-Control": "no-store"}
        response.geturl = lambda: "https://haven1.hvn.nz/_haven/pilot/status"
        opener = SimpleNamespace(open=unittest.mock.Mock(return_value=response))
        with patch.object(common.urllib.request, "build_opener", return_value=opener):
            payload = common.pilot_https_json(
                "haven1.hvn.nz", "/_haven/pilot/status", 4096)
        self.assertEqual(payload, self.STATUS)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, response.geturl())
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 10)

        response = io.BytesIO(json.dumps(self.STATUS).encode())
        response.status = 200
        response.headers = {"Content-Type": "application/json", "Cache-Control": "public"}
        response.geturl = lambda: "https://haven1.hvn.nz/_haven/pilot/status"
        opener.open.return_value = response
        with patch.object(common.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(common.ControllerError, "cacheable"):
                common.pilot_https_json("haven1.hvn.nz", "/_haven/pilot/status", 4096)

    def test_pilot_https_json_loads_client_identity_when_supplied(self):
        response = io.BytesIO(json.dumps(self.STATUS).encode())
        response.status = 200
        response.headers = {"Content-Type": "application/json", "Cache-Control": "no-store"}
        response.geturl = lambda: "https://haven1.hvn.nz/_haven/pilot/claim-code"
        context = unittest.mock.Mock()
        opener = SimpleNamespace(open=unittest.mock.Mock(return_value=response))
        with patch.object(common.ssl, "create_default_context", return_value=context), \
                patch.object(common.urllib.request, "build_opener", return_value=opener):
            common.pilot_https_json("haven1.hvn.nz", "/_haven/pilot/claim-code", 1024,
                                    Path("client.crt"), Path("client.key"))
        context.load_cert_chain.assert_called_once_with("client.crt", "client.key")

    def test_controller_replaces_only_exact_hostname_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "known_hosts"
            salt = b"0123456789abcdef"
            hashed = base64.b64encode(hmac.new(salt, b"haven1.hvn.nz", hashlib.sha1).digest()).decode()
            path.write_text(
                f"haven1.hvn.nz ssh-ed25519 {base64.b64encode(b'o' * 32).decode()}\n"
                f"haven1.hvn.nz,peer.hvn.nz ssh-rsa {base64.b64encode(b'p' * 32).decode()}\n"
                f"|1|{base64.b64encode(salt).decode()}|{hashed} ssh-ed25519 "
                f"{base64.b64encode(b'h' * 32).decode()}\n"
                "unrelated.hvn.nz ssh-ed25519 " + base64.b64encode(b'u' * 32).decode() + "\n",
                encoding="ascii")
            self.assertTrue(haven.record_host_key(
                "haven1.hvn.nz", self.STATUS["host_keys"][0], path))
            text = path.read_text(encoding="ascii")
            self.assertIn(f"haven1.hvn.nz ssh-ed25519 {self.KEY}", text)
            self.assertIn(f"peer.hvn.nz ssh-rsa {base64.b64encode(b'p' * 32).decode()}", text)
            self.assertIn(f"unrelated.hvn.nz ssh-ed25519 {base64.b64encode(b'u' * 32).decode()}", text)
            self.assertNotIn(hashed, text)
            self.assertFalse(haven.record_host_key(
                "haven1.hvn.nz", self.STATUS["host_keys"][0], path))

    def test_controller_generates_and_cleans_per_host_client_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            cert = haven.generate_pilot_client_identity("haven1", directory)
            certificate, private_key = haven.pilot_client_paths("haven1", directory)
            self.assertIn("BEGIN CERTIFICATE", cert)
            self.assertEqual(certificate.stat().st_mode & 0o777, 0o644)
            self.assertEqual(private_key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(haven.generate_pilot_client_identity("haven1", directory), cert)
            user_data = common.first_boot_user_data(
                REQUEST, controller_egress_ipv4="8.8.8.8",
                controller_client_certificate=cert)
            self.assertNotIn(private_key.read_text(), user_data)
            haven.remove_pilot_client_identity("haven1", directory)
            self.assertFalse(certificate.exists())
            self.assertFalse(private_key.exists())

    def test_poll_enrolls_after_schema_validation_and_claim_code_requires_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            known_hosts = Path(directory) / "known_hosts"
            with patch.object(haven, "pilot_https_json", return_value=self.STATUS) as fetch:
                status = haven.poll_pilot_status("haven1", known_hosts)
            self.assertEqual(status, {
                "hostname": "haven1.hvn.nz", "bootstrap_milestone": "https_ready",
                "first_run_state": "open", "host_key_recorded": True,
            })
            self.assertEqual(fetch.call_args.args[:2], (
                "haven1.hvn.nz", "/_haven/pilot/status"))
            self.assertIn(self.KEY, known_hosts.read_text())

        with tempfile.TemporaryDirectory() as directory:
            certificate, private_key = haven.pilot_client_paths("haven1", directory)
            haven.generate_pilot_client_identity("haven1", directory)
            with patch.object(haven, "pilot_https_json", return_value={
                    "version": 1, "hostname": "haven1.hvn.nz", "code": "00123"}) as fetch:
                self.assertEqual(haven.retrieve_claim_code("haven1", "8.8.8.8", directory), "00123")
                self.assertEqual(fetch.call_args.args[:2], (
                    "haven1.hvn.nz", "/_haven/pilot/claim-code"))
                self.assertEqual(fetch.call_args.args[3:], (certificate, private_key))
                with self.assertRaisesRegex(haven.ControllerError, "requires a verified"):
                    haven.retrieve_claim_code("haven1", None, directory)
                self.assertEqual(fetch.call_count, 1)

    def test_terminal_pilot_status_cleans_client_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            certificate, private_key = haven.pilot_client_paths("haven1", directory)
            certificate.write_text(CLIENT_CERT)
            private_key.write_text("local-only")
            payload = dict(self.STATUS, first_run_state="completed")
            with patch.object(haven, "pilot_https_json", return_value=payload):
                haven.poll_pilot_status("haven1", Path(directory) / "known_hosts", directory)
            self.assertFalse(certificate.exists())
            self.assertFalse(private_key.exists())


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

    def test_http_errors_report_empty_body_without_token(self):
        client = haven.VoyagerClient("sensitive-token")
        with patch.object(client.opener, "open", side_effect=urllib.error.HTTPError(
                "https://cloudserver.nz", 403, "sensitive-token", {}, None)):
            with self.assertRaises(haven.ControllerError) as raised:
                client.get_page("/offers", 1)
            self.assertEqual(str(raised.exception), "Voyager /offers: HTTP 403; response body is empty")

    def test_http_errors_include_validation_body_for_all_endpoints(self):
        client = haven.VoyagerClient("sensitive-token")
        body = b'{"errors":{"plan_id":["Plan unavailable"]},"token":"sensitive-token"}'
        for call in (
            lambda: client.get_page("/offers", 1),
            lambda: client.create_server(REQUEST, "bootstrap"),
            lambda: client.delete_server(42),
            lambda: client.get_disks(42),
        ):
            with self.subTest(call=call):
                response = io.BytesIO(body)
                error = urllib.error.HTTPError("https://cloudserver.nz", 400, "Bad request", {}, response)
                with patch.object(client.opener, "open", side_effect=error) as send:
                    with self.assertRaises(haven.ControllerError) as raised:
                        call()
                message = str(raised.exception)
                self.assertIn("HTTP 400", message)
                self.assertIn("Plan unavailable", message)
                self.assertIn("[REDACTED]", message)
                self.assertNotIn("sensitive-token", message)
                self.assertTrue(response.closed)
                send.assert_called_once()

    def test_http_body_is_bounded_and_terminal_controls_are_escaped(self):
        client = haven.VoyagerClient("sensitive-token")
        body = b"\x1b[31m\nBearer other-token \xff" + b"x" * 10000
        response = io.BytesIO(body)
        error = urllib.error.HTTPError("https://cloudserver.nz", 400, "Bad request", {}, response)
        with patch.object(client.opener, "open", side_effect=error):
            with self.assertRaises(haven.ControllerError) as raised:
                client.create_server(REQUEST, "bootstrap")
        message = str(raised.exception)
        self.assertIn("truncated after 8192 bytes", message)
        self.assertIn("\\u001b", message)
        self.assertIn("\\ufffd", message)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("\n", message)
        self.assertNotIn("other-token", message)
        self.assertLess(len(message), 8500)

    def test_unreadable_error_body_preserves_http_status(self):
        client = haven.VoyagerClient("test-token")
        for failure in (OSError("sensitive detail"), http.client.IncompleteRead(b"partial body")):
            error = urllib.error.HTTPError("https://cloudserver.nz", 400, "Bad request", {}, io.BytesIO())
            with self.subTest(failure=failure), patch.object(error, "read", side_effect=failure), \
                    patch.object(client.opener, "open", side_effect=error):
                with self.assertRaisesRegex(
                        haven.ControllerError, "HTTP 400; response body could not be read"):
                    client.create_server(REQUEST, "bootstrap")

    def test_unexpected_success_status_includes_response_body(self):
        client = haven.VoyagerClient("test-token")
        for call in (
            lambda: client.create_server(REQUEST, "bootstrap"),
            lambda: client.delete_server(42),
        ):
            response = io.BytesIO(b'{"message":"Unexpected result"}')
            response.status = 202
            with self.subTest(call=call), patch.object(client.opener, "open", return_value=response):
                with self.assertRaisesRegex(haven.ControllerError, "HTTP 202.*Unexpected result"):
                    call()

    def test_redirect_is_not_followed(self):
        self.assertIsNone(haven.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))

    def test_create_request_contains_only_expected_non_secret_fields(self):
        client = haven.VoyagerClient("test-token")
        response = io.BytesIO(b'{"data":{"id":42}}')
        response.status = 201
        user_data = haven.first_boot_user_data(REQUEST)
        request = copy.deepcopy(REQUEST)
        request["disks"] = {"sacred": request["disks"]["sacred"],
                            "bootstrap": request["disks"]["bootstrap"]}
        with patch.object(client.opener, "open", return_value=response) as send:
            self.assertEqual(client.create_server(request, user_data), 42)
        http_request = send.call_args.args[0]
        self.assertEqual(http_request.get_method(), "POST")
        self.assertEqual(json.loads(http_request.data), {
            "name": REQUEST["hostname"], "plan_id": 39, "location_id": 1,
            "os_image_version_id": 59, "ssh_keys": [1],
            "user_data": user_data,
            "additional_disks": [
                {"name": "bootstrap", "size": 50, "offer_id": 1},
                {"name": "sacred", "size": 20, "offer_id": 1},
            ],
        })

    def test_user_data_only_carries_bootstrap_and_non_secret_configuration(self):
        user_data = haven.first_boot_user_data(REQUEST)
        self.assertTrue(user_data.startswith("#cloud-config\n"))
        config = json.loads(user_data.removeprefix("#cloud-config\n"))
        guest = Path(__file__).parent.parent / "guest"
        self.assertEqual(config["write_files"], [
            {"path": "/usr/local/sbin/haven-bootstrap.py", "permissions": "0755",
             "content": (guest / "bootstrap.py").read_text()},
            {"path": "/etc/haven/bootstrap.json", "permissions": "0644",
             "content": json.dumps({"guest_bundle": REQUEST["guest_bundle"], "disks": REQUEST["disks"]}) + "\n"},
            {"path": "/etc/haven/instance.json", "permissions": "0644",
             "content": json.dumps({"hostname": REQUEST["hostname"],
                                    "acme_email": REQUEST["acme_email"]}) + "\n"}])
        self.assertEqual(config["runcmd"], [
            ["/usr/bin/python3", "/usr/local/sbin/haven-bootstrap.py"]
        ])
        self.assertIs(config["ssh_pwauth"], False)
        self.assertLess(len(user_data.encode("utf-8")), 16384)
        self.assertNotIn("VOYAGER_API_TOKEN", user_data)
        self.assertNotIn((guest / "setup-first-run.py").read_text(), user_data)

    def test_oversized_bootstrap_is_rejected(self):
        with patch.object(Path, "read_text", return_value="#!/usr/bin/env python3\n" + "x" * 16384):
            with self.assertRaisesRegex(haven.ControllerError, "smaller than 16 KiB"):
                haven.first_boot_user_data(REQUEST)

    def test_existing_request_without_acme_email_gets_default(self):
        request = copy.deepcopy(REQUEST)
        del request["acme_email"]
        haven.validate_request(request)
        config = json.loads(haven.first_boot_user_data(request).removeprefix("#cloud-config\n"))
        instance = json.loads(config["write_files"][-1]["content"])
        self.assertEqual(instance["acme_email"], "hosting@hvn.nz")

    def test_custom_acme_email_reaches_guest(self):
        request = copy.deepcopy(REQUEST)
        request["acme_email"] = "acme@example.com"
        haven.validate_request(request)
        config = json.loads(haven.first_boot_user_data(request).removeprefix("#cloud-config\n"))
        instance = json.loads(config["write_files"][-1]["content"])
        self.assertEqual(instance["acme_email"], "acme@example.com")

    def test_delete_uses_server_endpoint_and_requires_valid_task(self):
        client = haven.VoyagerClient("test-token")
        response = io.BytesIO(b'{"data":{"id":25,"status":"queued"}}')
        response.status = 200
        with patch.object(client.opener, "open", return_value=response) as send:
            self.assertEqual(client.delete_server(42), {"id": 25, "status": "queued"})
        request = send.call_args.args[0]
        self.assertEqual(request.get_method(), "DELETE")
        self.assertEqual(request.full_url, "https://cloudserver.nz/api/v1/servers/42")
        response = io.BytesIO(b'{"data":{"id":25}}')
        response.status = 200
        with patch.object(client.opener, "open", return_value=response):
            with self.assertRaisesRegex(haven.ControllerError, "task status"):
                client.delete_server(42)

    def test_disk_inventory_rejects_another_page(self):
        client = haven.VoyagerClient("test-token")
        for data in (
            {"data": [], "links": {"next": "page2"}},
            {"data": [], "meta": {"current_page": 1, "last_page": 2}},
        ):
            with self.subTest(data=data), patch.object(
                    client.opener, "open", return_value=io.BytesIO(json.dumps(data).encode())):
                with self.assertRaisesRegex(haven.ControllerError, "pagination"):
                    client.get_disks(42)

    def test_create_requires_authorization_before_prompt(self):
        path = str(Path(__file__).parent / "example-request.json")
        with patch.object(haven, "read_token") as read_token:
            self.assertEqual(haven.main(["create", path]), 1)
            read_token.assert_not_called()


class CreationClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.catalog["/projects/1/ssh_keys"] = [{"id": 1}]
        self.catalog["/projects/1/servers"] = []
        self.calls = 0
        self.delete_calls = 0
        self.disks = [
            {"id": 101, "name": "bootstrap", "is_primary": False, "size": 50},
            {"id": 102, "name": "sacred", "is_primary": False, "size": 20},
        ]

    def create_server(self, request, user_data):
        self.calls += 1
        self.user_data = user_data
        return 42

    def get_disks(self, server_id):
        return self.disks

    def delete_server(self, server_id):
        self.delete_calls += 1
        return {"id": 25, "status": "queued"}

class TeardownAzure:
    def __init__(self, log):
        self.log = log
        self.records = [{"type": "NS", "name": "haven1", "etag": "n1"},
                        {"type": "A", "name": "ns-haven1", "etag": "a1"}]
        self.fail = False
    def authenticate(self):
        pass
    def verify_zone(self):
        pass
    def teardown_records(self, label, address):
        self.log.append(("list", label, address))
        return [dict(item) for item in self.records]
    def delete_records(self, records):
        self.log.append(("dns-delete", [item["name"] for item in records]))
        if self.fail:
            raise haven.AzureError("DNS deletion of A ns-haven1.hvn.nz failed or is uncertain.")
        self.records = []


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.client = CreationClient()
        self.log = []
        self.azure = TeardownAzure(self.log)
        original = self.client.delete_server
        def delete_server(server_id):
            self.log.append(("vm-delete", server_id))
            return original(server_id)
        self.client.delete_server = delete_server
        sleep = patch.object(haven.time, "sleep", side_effect=lambda seconds: self.log.append(("wait", seconds)))
        sleep.start()
        self.addCleanup(sleep.stop)

    def set_server(self):
        self.client.catalog["/projects/1/servers"] = [
            {"id": 42, "name": REQUEST["hostname"], "status": "started", "is_processing": False,
             "ip_addresses": {"ipv4": [{"ip": "8.8.8.8", "is_primary": True}]}}
        ]

    def test_create_prompts_and_uses_selected_hostname_without_changing_request(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            original = json.dumps(REQUEST)
            path.write_text(original)
            with patch("builtins.input", return_value="newhaven") as prompt, \
                    patch.object(haven, "read_env", return_value={}), \
                    patch.object(haven, "read_token", return_value="token"), \
                    patch.object(haven, "AzureDNS"), patch.object(haven, "VoyagerClient"), \
                    patch.object(haven, "deploy") as deploy:
                self.assertEqual(haven.main(["create", str(path), "--env-file", ".env",
                                             "--authorize-create"]), 0)
            self.assertIn(REQUEST["hostname"], prompt.call_args.args[0])
            request = deploy.call_args.args[0]
            self.assertEqual(request["hostname"], "newhaven.hvn.nz")
            config = json.loads(haven.first_boot_user_data(request).removeprefix("#cloud-config\n"))
            self.assertEqual(json.loads(config["write_files"][-1]["content"])["hostname"],
                             "newhaven.hvn.nz")
            self.assertEqual(path.read_text(), original)

    def test_create_blank_prompt_uses_request_hostname(self):
        path = str(Path(__file__).parent / "example-request.json")
        with patch("builtins.input", return_value=""), patch.object(haven, "read_env", return_value={}), \
                patch.object(haven, "read_token", return_value="token"), patch.object(haven, "AzureDNS"), \
                patch.object(haven, "VoyagerClient"), patch.object(haven, "deploy") as deploy:
            self.assertEqual(haven.main(["create", path, "--env-file", ".env", "--authorize-create"]), 0)
        self.assertEqual(deploy.call_args.args[0]["hostname"], REQUEST["hostname"])

    def test_blank_egress_disables_client_identity_generation(self):
        path = str(Path(__file__).parent / "example-request.json")
        with patch.object(haven, "read_env", return_value={"HAVEN_CONTROLLER_EGRESS_IPV4": ""}), \
                patch.object(haven, "read_token", return_value="token"), patch.object(haven, "AzureDNS"), \
                patch.object(haven, "VoyagerClient"), patch.object(haven, "generate_pilot_client_identity") as generate, \
                patch.object(haven, "deploy") as deploy:
            self.assertEqual(haven.main(["create", path, "--env-file", ".env", "--hostname", "haven1",
                                         "--authorize-create"]), 0)
        generate.assert_not_called()
        self.assertIsNone(deploy.call_args.kwargs["controller_egress_ipv4"])
        self.assertIsNone(deploy.call_args.kwargs["controller_client_certificate"])

    def test_invalid_egress_fails_before_client_identity_generation(self):
        path = str(Path(__file__).parent / "example-request.json")
        with patch.object(haven, "read_env", return_value={"HAVEN_CONTROLLER_EGRESS_IPV4": "192.0.2.1"}), \
                patch.object(haven, "generate_pilot_client_identity") as generate, \
                patch.object(haven, "deploy") as deploy, redirect_stderr(io.StringIO()):
            self.assertEqual(haven.main(["create", path, "--env-file", ".env", "--hostname", "haven1",
                                         "--authorize-create"]), 1)
        generate.assert_not_called()
        deploy.assert_not_called()

    def test_create_invalid_or_cancelled_hostname_never_accesses_credentials(self):
        path = str(Path(__file__).parent / "example-request.json")
        for value in ("", "bad..hvn.nz", "UPPER", "-bad", "other.example.com", EOFError, KeyboardInterrupt):
            with self.subTest(value=value), patch.object(haven, "read_env") as read_env, \
                    patch.object(haven, "read_token") as read_token, patch.object(haven, "deploy") as deploy:
                if isinstance(value, str):
                    args = ["create", path, "--env-file", ".env", "--authorize-create", "--hostname=" + value]
                    self.assertEqual(haven.main(args), 1)
                else:
                    with patch("builtins.input", side_effect=value):
                        self.assertEqual(haven.main(["create", path, "--env-file", ".env",
                                                     "--authorize-create"]), 1)
                read_env.assert_not_called()
                read_token.assert_not_called()
                deploy.assert_not_called()

    def test_hostname_option_applies_to_create_status_and_delete(self):
        path = str(Path(__file__).parent / "example-request.json")
        for command in ("create", "status", "delete"):
            args = [command, path, "--env-file", ".env", "--hostname", "chosen.hvn.nz"]
            if command == "create":
                args += ["--authorize-create"]
            elif command == "delete":
                args += ["--authorize-delete", "--server-id", "42"]
            with self.subTest(command=command), patch("builtins.input") as prompt, \
                    patch.object(haven, "read_env", return_value={}), \
                    patch.object(haven, "read_token", return_value="token"), \
                    patch.object(haven, "AzureDNS"), patch.object(haven, "VoyagerClient"), \
                    patch.object(haven, "deploy") as deploy, patch.object(haven, "inspect", return_value={}) as inspect, \
                    patch.object(haven, "delete") as delete, redirect_stdout(io.StringIO()):
                self.assertEqual(haven.main(args), 0)
                self.assertEqual({"create": deploy, "status": inspect, "delete": delete}[command]
                                 .call_args.args[0]["hostname"], "chosen.hvn.nz")
                prompt.assert_not_called()

    def test_create_and_inspect(self):
        self.assertEqual(haven.create(REQUEST, self.client), 42)
        self.assertEqual(self.client.calls, 1)
        self.assertEqual(self.client.user_data, haven.first_boot_user_data(REQUEST))
        self.assertEqual(haven.inspect(REQUEST, self.client)["servers"], [])
        self.set_server()
        server = haven.inspect(REQUEST, self.client)["servers"][0]
        self.assertEqual(server["id"], 42)
        self.assertEqual([disk["id"] for disk in server["disks"]], [101, 102])

    def test_status_command_uses_env_file_without_inventory(self):
        self.set_server()
        path = str(Path(__file__).parent / "example-request.json")
        with patch.object(haven, "read_token", return_value="token") as token, \
                patch.object(haven, "VoyagerClient", return_value=self.client), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(haven.main(["status", path, "--env-file", ".env"]), 0)
        token.assert_called_once_with(Path(".env"))
        self.assertEqual(json.loads(output.getvalue())["servers"][0]["id"], 42)

    def test_ambiguous_create_sends_only_one_request(self):
        def timeout(request, user_data):
            self.client.calls += 1
            raise haven.ControllerError("timeout")
        self.client.create_server = timeout
        with self.assertRaisesRegex(haven.ControllerError, "uncertain; do not retry"):
            haven.create(REQUEST, self.client)
        self.assertEqual(self.client.calls, 1)

    def test_missing_guest_script_stops_before_create(self):
        with patch.object(Path, "read_text", side_effect=OSError("missing")):
            with self.assertRaisesRegex(haven.ControllerError, "no create request sent"):
                haven.create(REQUEST, self.client)
        self.assertEqual(self.client.calls, 0)

    def test_legacy_request_can_be_inspected_but_cannot_create_without_bundle(self):
        request = copy.deepcopy(REQUEST)
        del request["guest_bundle"]
        haven.validate_request(request)
        self.assertEqual(haven.inspect(request, self.client)["servers"], [])
        with self.assertRaisesRegex(haven.ControllerError, "create requires guest_bundle"):
            haven.create(request, self.client)
        self.assertEqual(self.client.calls, 0)

    def test_missing_bundle_stops_before_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            request = copy.deepcopy(REQUEST)
            del request["guest_bundle"]
            path.write_text(json.dumps(request))
            with patch.object(haven, "read_env") as credentials, redirect_stderr(io.StringIO()):
                self.assertEqual(haven.main(["create", str(path), "--env-file", ".env",
                                             "--hostname", "haven1", "--authorize-create"]), 1)
            credentials.assert_not_called()

    def test_existing_server_blocks_creation(self):
        self.client.catalog["/projects/1/servers"] = [{"id": 99, "name": REQUEST["hostname"]}]
        with self.assertRaisesRegex(haven.ControllerError, "already exists"):
            haven.create(REQUEST, self.client)
        self.assertEqual(self.client.calls, 0)

    def test_missing_ssh_key_blocks_creation(self):
        self.client.catalog["/projects/1/ssh_keys"] = []
        with self.assertRaises(haven.ControllerError):
            haven.create(REQUEST, self.client)
        self.assertEqual(self.client.calls, 0)

    def test_multiple_matches_are_visible_and_block_delete(self):
        self.set_server()
        self.client.catalog["/projects/1/servers"].append({"id": 43, "name": REQUEST["hostname"]})
        self.assertEqual(len(haven.inspect(REQUEST, self.client)["servers"]), 2)
        with self.assertRaisesRegex(haven.ControllerError, "one matching"):
            haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 0)

    def test_wrong_id_and_bad_disk_inventory_block_delete(self):
        self.set_server()
        with self.assertRaisesRegex(haven.ControllerError, "one matching"):
            haven.delete(REQUEST, self.client, self.azure, 43)
        self.client.disks[0]["id"] = None
        with self.assertRaisesRegex(haven.ControllerError, "disk inventory"):
            haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 0)

    def test_incomplete_inventory_warns_and_blocks_delete(self):
        self.set_server()
        del self.client.disks[0]["size"]
        self.assertTrue(haven.inspect(REQUEST, self.client)["warnings"])
        with self.assertRaisesRegex(haven.ControllerError, "incomplete"):
            haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 0)

    def test_delete_requires_authorization_and_server_id_before_token(self):
        path = str(Path(__file__).parent / "example-request.json")
        for args in (["delete", path], ["delete", path, "--authorize-delete"],
                     ["delete", path, "--authorize-delete", "--server-id", "0"],
                     ["delete", path, "--authorize-delete", "--server-id", "42"]):
            with self.subTest(args=args), patch.object(haven, "read_token") as token:
                self.assertEqual(haven.main(args), 1)
                token.assert_not_called()

    def test_delete_requires_confirmation(self):
        self.set_server()
        with patch("builtins.input", return_value="no"), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(haven.ControllerError, "no delete request sent"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 0)

    def test_changed_target_after_confirmation_blocks_delete(self):
        self.set_server()
        def confirm(prompt):
            self.client.disks[0]["id"] = 103
            return "DELETE 42"
        with patch("builtins.input", side_effect=confirm), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(haven.ControllerError, "inventory changed"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 0)

    def test_delete_submitted_once_and_completion_unverified(self):
        self.set_server()
        with patch("builtins.input", return_value="DELETE 42"), redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(haven.ControllerError, "Deletion and billing cessation are unverified"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertIn('"id": 101', output.getvalue())
        self.assertIn('"id": 25', output.getvalue())
        self.assertIn("NS haven1.hvn.nz", output.getvalue())
        self.assertEqual(self.client.delete_calls, 1)
        self.assertEqual(self.log, [("list", "haven1", "8.8.8.8"), ("list", "haven1", "8.8.8.8"),
                                    ("dns-delete", ["haven1", "ns-haven1"]), ("wait", 330),
                                    ("list", "haven1", "8.8.8.8"), ("vm-delete", 42)])

    def test_interrupted_dns_cache_wait_keeps_vm(self):
        self.set_server()
        haven.time.sleep.side_effect = KeyboardInterrupt
        with patch("builtins.input", return_value="DELETE 42"), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(haven.ControllerError, "DNS records were deleted, but the VM was not"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 0)

    def test_dns_deletion_failure_keeps_vm(self):
        self.set_server()
        self.azure.fail = True
        with patch("builtins.input", return_value="DELETE 42"), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(haven.ControllerError, "ns-haven1.*VM was not deleted"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 0)

    def test_changed_dns_after_confirmation_blocks_delete(self):
        self.set_server()
        def confirm(prompt):
            self.azure.records[1]["etag"] = "a2"
            return "DELETE 42"
        with patch("builtins.input", side_effect=confirm), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(haven.ControllerError, "DNS records changed"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertNotIn("dns-delete", [entry[0] for entry in self.log])
        self.assertEqual(self.client.delete_calls, 0)

    def test_delete_command_reports_unverified_even_if_server_disappears(self):
        self.set_server()
        path = str(Path(__file__).parent / "example-request.json")
        def accepted(server_id):
            self.client.delete_calls += 1
            self.client.catalog["/projects/1/servers"] = []
            return {"id": 25, "status": "queued"}
        self.client.delete_server = accepted
        with patch.object(haven, "read_token", return_value="token"), \
                patch.object(haven, "read_env", return_value={}), \
                patch.object(haven, "AzureDNS", return_value=self.azure), \
                patch.object(haven, "VoyagerClient", return_value=self.client), \
                patch("builtins.input", return_value="DELETE 42"), \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(haven.main(["delete", path, "--env-file", ".env",
                                         "--server-id", "42", "--authorize-delete"]), 1)
        self.assertIn('"delete_task"', output.getvalue())
        self.assertIn("Deletion and billing cessation are unverified", errors.getvalue())
        self.assertEqual(self.client.delete_calls, 1)

    def test_delete_timeout_is_not_retried(self):
        self.set_server()
        def timeout(server_id):
            self.client.delete_calls += 1
            raise haven.ControllerError("timeout")
        self.client.delete_server = timeout
        with patch("builtins.input", return_value="DELETE 42"), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(haven.ControllerError, "uncertain; do not retry"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 1)

    def test_post_delete_inventory_failure_reports_uncertain(self):
        self.set_server()
        original = self.client.list_all
        reads = 0
        def list_all(path):
            nonlocal reads
            if path == "/projects/1/servers":
                reads += 1
                if reads == 4:
                    raise haven.ControllerError("inventory unavailable")
            return original(path)
        self.client.list_all = list_all
        with patch("builtins.input", return_value="DELETE 42"), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(haven.ControllerError, "task 25 was submitted.*unverified"):
                haven.delete(REQUEST, self.client, self.azure, 42)
        self.assertEqual(self.client.delete_calls, 1)

    def test_server_inventory_failure_blocks_creation(self):
        original = self.client.list_all
        def list_all(path):
            if path == "/projects/1/servers":
                raise haven.ControllerError("inventory unavailable")
            return original(path)
        self.client.list_all = list_all
        with self.assertRaisesRegex(haven.ControllerError, "inventory unavailable"):
            haven.create(REQUEST, self.client)
        self.assertEqual(self.client.calls, 0)

if __name__ == "__main__":
    unittest.main()
