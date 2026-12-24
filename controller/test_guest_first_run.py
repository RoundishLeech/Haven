import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


path = Path(__file__).parent.parent / "guest" / "first-run.py"
spec = importlib.util.spec_from_file_location("first_run", path)
first_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(first_run)

FIELDS = {"first_name": "Test", "surname": "User", "preferred_first_name": "",
          "external_email": "test@example.com", "external_mobile": ""}
USERNAME = "test-owner"
PASSWORD = "disposable-test-password"
VULTR_INFERENCE_KEY = "disposable-vultr-inference-test-key"


class FirstRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.db = self.directory / "claim.sqlite3"
        self.console = self.directory / "console"
        self.console.touch()
        self.previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, self.previous_umask)
        with patch.object(first_run.secrets, "randbelow", return_value=123):
            first_run.initialize(self.db, self.console)
        self.provision_patch = patch.object(first_run, "provision_owner")
        self.provision = self.provision_patch.start()
        self.addCleanup(self.provision_patch.stop)

    def claim(self, code, *, vultr_inference_key=""):
        return first_run.claim(code, FIELDS, USERNAME, PASSWORD, PASSWORD, self.db, self.directory,
                               vultr_inference_key=vultr_inference_key)

    def test_code_only_in_console_and_initialize_is_single_use(self):
        self.assertIn("00123", self.console.read_text())
        self.assertNotIn(b"00123", self.db.read_bytes())
        code_file = self.directory / "claim-code"
        self.assertEqual(code_file.read_text(), "00123\n")
        self.assertEqual(code_file.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            first_run.initialize(self.db, self.console)

    def test_five_wrong_attempts_lock_across_connections(self):
        for _ in range(5):
            self.assertEqual(self.claim("99999"), "incorrect")
        self.assertEqual(first_run.state(self.db), "locked")
        self.assertFalse((self.directory / "claim-code").exists())
        self.assertEqual(self.claim("00123"), "unavailable")
        self.assertFalse((self.directory / "first-run").exists())

    def test_expired_code_cannot_claim(self):
        with first_run.connect(self.db) as db:
            db.execute("UPDATE claim SET expires = 0")
        self.assertEqual(first_run.state(self.db), "expired")
        self.assertFalse((self.directory / "claim-code").exists())
        self.assertEqual(self.claim("00123"), "unavailable")

    def test_elapsed_monotonic_deadline_survives_wall_clock_rollback(self):
        with first_run.connect(self.db) as db:
            db.execute("UPDATE claim SET monotonic_expires = 0")
        with patch.object(first_run.time, "time", return_value=0):
            self.assertEqual(first_run.state(self.db), "expired")
            self.assertFalse((self.directory / "claim-code").exists())
        self.assertEqual(self.claim("00123"), "unavailable")

    def test_restart_reanchors_remaining_lifetime_to_monotonic_clock(self):
        boot = self.directory / "boot-id"
        boot.write_text("new-boot")
        with first_run.connect(self.db) as db:
            db.execute("UPDATE claim SET expires = 120, boot_id = 'old-boot'")
        with patch.object(first_run, "BOOT_ID", boot), \
                patch.object(first_run.time, "time", return_value=100), \
                patch.object(first_run.time, "monotonic", return_value=10):
            self.assertEqual(first_run.state(self.db), "open")
        with patch.object(first_run, "BOOT_ID", boot), \
                patch.object(first_run.time, "time", return_value=0), \
                patch.object(first_run.time, "monotonic", return_value=30):
            self.assertEqual(first_run.state(self.db), "expired")

    def test_success_creates_restricted_owner_data_and_local_ca_once(self):
        self.assertEqual(self.claim("00123"), "completed")
        self.provision.assert_called_once_with(FIELDS, USERNAME, PASSWORD)
        owner = self.directory / "first-run"
        self.assertEqual(json.loads((owner / "owner.json").read_text()),
                         {**FIELDS, "authentik_username": USERNAME})
        for filename in ("owner.json", "ssh-key", "personal-ca.key"):
            self.assertEqual((owner / filename).stat().st_mode & 0o077, 0)
        self.assertEqual(owner.stat().st_mode & 0o077, 0)
        cert = subprocess.run(["openssl", "x509", "-in", str(owner / "personal-ca.crt"),
                               "-noout", "-text"], check=True, capture_output=True, text=True).stdout
        self.assertIn("CA:TRUE", cert)
        self.assertEqual(first_run.state(self.db), "completed")
        self.assertFalse((self.directory / "claim-code").exists())
        self.assertIn("FirstRun complete", (self.directory / "complete.html").read_text())
        self.assertFalse((self.directory / "secrets/hermes/vultr-inference-api-key").exists())
        self.assertEqual(self.claim("00123"), "unavailable")

    def test_owner_profile_records_authentik_username(self):
        def fake_key_generation(args, **kwargs):
            if args[0] == "ssh-keygen":
                Path(args[-1]).touch()
                Path(args[-1] + ".pub").touch()
            else:
                Path(args[args.index("-keyout") + 1]).touch()
                Path(args[args.index("-out") + 1]).touch()

        with patch.object(first_run.subprocess, "run", side_effect=fake_key_generation):
            first_run.create_owner_data(self.directory, FIELDS, USERNAME)
        owner = json.loads((self.directory / "first-run/owner.json").read_text())
        self.assertEqual(owner["authentik_username"], USERNAME)

    def test_vultr_inference_key_requires_valid_claim_and_stays_out_of_owner_data(self):
        key = self.directory / "secrets/hermes/vultr-inference-api-key"
        key.parent.mkdir(mode=0o700, parents=True)
        self.assertEqual(self.claim("99999", vultr_inference_key=VULTR_INFERENCE_KEY), "incorrect")
        self.assertFalse(key.exists())
        self.assertEqual(self.claim("00123", vultr_inference_key=VULTR_INFERENCE_KEY), "completed")
        self.assertEqual(key.read_text(), VULTR_INFERENCE_KEY)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(VULTR_INFERENCE_KEY, (self.directory / "first-run/owner.json").read_text())
        self.assertNotIn(VULTR_INFERENCE_KEY.encode(), self.db.read_bytes())
        self.provision.assert_called_once_with(FIELDS, USERNAME, PASSWORD)

    def test_invalid_vultr_inference_key_does_not_consume_claim(self):
        with self.assertRaisesRegex(ValueError, "Invalid Vultr Inference API key"):
            self.claim("00123", vultr_inference_key="test-key\nextra-line")
        self.assertEqual(first_run.state(self.db), "open")
        self.provision.assert_not_called()

    def test_failed_key_generation_consumes_claim(self):
        with patch.object(first_run, "create_owner_data", side_effect=OSError("failure")):
            with self.assertRaises(RuntimeError):
                self.claim("00123")
        self.assertEqual(first_run.state(self.db), "failed")
        self.assertFalse((self.directory / "claim-code").exists())
        self.assertEqual(self.claim("00123"), "unavailable")

    def test_authentik_failure_never_completes_claim(self):
        self.provision.side_effect = RuntimeError("Authentik unavailable")
        with self.assertRaises(RuntimeError):
            self.claim("00123")
        self.assertEqual(first_run.state(self.db), "failed")
        self.assertFalse((self.directory / "claim-code").exists())
        self.assertFalse((self.directory / "complete.html").exists())

    def test_invalid_credentials_do_not_consume_claim(self):
        with self.assertRaises(ValueError):
            first_run.claim("00123", FIELDS, USERNAME, PASSWORD, "different", self.db, self.directory)
        self.assertEqual(first_run.state(self.db), "open")

    def test_successful_post_acknowledges_and_links_homepage(self):
        body = ("code=00123&first_name=Test&surname=User&preferred_first_name="
                "&external_email=test%40example.com&external_mobile=&username=test-owner"
                "&password=disposable-test-password&confirmation=disposable-test-password"
                f"&vultr_inference_key={VULTR_INFERENCE_KEY}").encode()
        handler = object.__new__(first_run.Handler)
        handler.server = SimpleNamespace(hostname="test.hvn.nz", shutdown=unittest.mock.Mock())
        handler.path = "/"
        handler.headers = Message()
        handler.headers["Host"] = "test.hvn.nz"
        handler.headers["Origin"] = "https://test.hvn.nz"
        handler.headers["Content-Type"] = "application/x-www-form-urlencoded"
        handler.headers["Content-Length"] = str(len(body))
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.send_response = unittest.mock.Mock()
        handler.send_header = unittest.mock.Mock()
        handler.end_headers = unittest.mock.Mock()
        with patch.object(first_run, "claim", return_value="completed") as claim, \
                patch.object(first_run.threading, "Thread"):
            handler.do_POST()
        claim.assert_called_once_with("00123", FIELDS, USERNAME, PASSWORD, PASSWORD,
                                      vultr_inference_key=VULTR_INFERENCE_KEY)
        handler.send_response.assert_called_once_with(200)
        self.assertIn(b"FirstRun complete", handler.wfile.getvalue())
        self.assertIn(b'<a href="/">Open Homepage and sign in</a>', handler.wfile.getvalue())
        self.assertNotIn(VULTR_INFERENCE_KEY.encode(), handler.wfile.getvalue())

    def make_get_handler(self, path, client_address=("172.18.0.2", 12345), egress="8.8.8.8"):
        handler = object.__new__(first_run.Handler)
        handler.server = SimpleNamespace(hostname="test.hvn.nz", nginx_ip="172.18.0.2",
                                         controller_egress_ipv4=egress)
        handler.client_address = client_address
        handler.path = path
        handler.headers = Message()
        handler.headers["Host"] = "test.hvn.nz"
        handler.headers["X-Real-IP"] = "8.8.8.8"
        handler.wfile = io.BytesIO()
        handler.send_response = unittest.mock.Mock()
        handler.send_header = unittest.mock.Mock()
        handler.end_headers = unittest.mock.Mock()
        return handler

    def test_status_response_contains_only_fixed_public_state_and_host_key(self):
        payload = {
            "version": 1, "hostname": "test.hvn.nz",
            "host_keys": [{"type": "ssh-ed25519", "key": "A" * 43 + "="}],
            "bootstrap_milestone": "https_ready", "first_run_state": "open",
        }
        handler = self.make_get_handler("/_haven/pilot/status")
        with patch.object(first_run, "controller_status", return_value=payload):
            handler.do_GET()
        self.assertEqual(handler.send_response.call_args.args, (200,))
        self.assertEqual(json.loads(handler.wfile.getvalue()), payload)
        headers = {call.args[0]: call.args[1] for call in handler.send_header.call_args_list}
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(headers["Pragma"], "no-cache")

    def test_claim_code_endpoint_requires_nginx_and_allowlisted_source(self):
        handler = self.make_get_handler("/_haven/pilot/claim-code")
        with patch.object(first_run, "state", return_value="open"), \
                patch.object(first_run, "read_claim_code", return_value="00123"):
            handler.do_GET()
        self.assertEqual(handler.send_response.call_args.args, (200,))
        self.assertEqual(json.loads(handler.wfile.getvalue()), {
            "version": 1, "hostname": "test.hvn.nz", "code": "00123",
        })

        denied = self.make_get_handler("/_haven/pilot/claim-code",
                                       client_address=("172.18.0.3", 12345))
        with patch.object(first_run, "state") as state, \
                patch.object(first_run, "read_claim_code") as read_code:
            denied.do_GET()
        self.assertEqual(denied.send_response.call_args.args, (403,))
        state.assert_not_called()
        read_code.assert_not_called()

        denied = self.make_get_handler("/_haven/pilot/claim-code")
        denied.headers.replace_header("X-Real-IP", "1.1.1.1")
        with patch.object(first_run, "state") as state:
            denied.do_GET()
        self.assertEqual(denied.send_response.call_args.args, (403,))
        state.assert_not_called()

        denied = self.make_get_handler("/_haven/pilot/claim-code", egress=None)
        with patch.object(first_run, "state") as state:
            denied.do_GET()
        self.assertEqual(denied.send_response.call_args.args, (403,))
        state.assert_not_called()

        unavailable = self.make_get_handler("/_haven/pilot/claim-code")
        with patch.object(first_run, "state", return_value="expired") as state, \
                patch.object(first_run, "read_claim_code") as read_code:
            unavailable.do_GET()
        self.assertEqual(unavailable.send_response.call_args.args, (410,))
        state.assert_called_once()
        read_code.assert_not_called()

    def test_claim_code_file_is_not_returned_when_terminal_or_permissions_are_invalid(self):
        with patch.object(first_run, "CLAIM_CODE", self.directory / "claim-code"):
            self.assertEqual(first_run.read_claim_code(), "00123")
            (self.directory / "claim-code").chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "permissions"):
                first_run.read_claim_code()

    def test_owner_api_verifies_admin_and_revokes_bootstrap_token(self):
        self.provision_patch.stop()
        token = self.directory / "token"
        token.write_text("test-token")
        results = [
            {"results": [{"name": "authentik Admins", "is_superuser": True, "pk": "group-id"}]},
            {"pk": 42}, None,
            {"username": USERNAME, "is_active": True, "is_superuser": True, "password_device": 5},
            None,
        ]
        with patch.object(first_run, "authentik_request", side_effect=results) as request, \
                patch.object(first_run, "provision_homepage") as homepage, \
                patch.object(first_run, "provision_email_scope_mapping") as email_mapping, \
                patch.object(first_run, "provision_app_admin") as app_admin:
            first_run.provision_owner(FIELDS, USERNAME, PASSWORD, token)
        homepage.assert_called_once_with("test-token")
        email_mapping.assert_called_once_with("test-token")
        app_admin.assert_called_once_with("test-token")
        self.assertFalse(token.exists())
        self.assertEqual(request.call_args_list[-1].args[:2],
                         ("DELETE", "/api/v3/core/tokens/authentik-bootstrap-token/"))

    def test_email_scope_mapping_omits_email_verified(self):
        with patch.object(first_run, "authentik_request") as request:
            first_run.provision_email_scope_mapping("bootstrap-token")
        method, path, token, mapping = request.call_args.args
        self.assertEqual((method, path, token),
                         ("POST", "/api/v3/propertymappings/provider/scope/", "bootstrap-token"))
        self.assertEqual(mapping["name"], first_run.EMAIL_SCOPE_MAPPING)
        self.assertEqual(mapping["scope_name"], "email")
        self.assertNotIn("email_verified", mapping["expression"])

    def test_app_admin_is_a_limited_service_account_with_root_only_api_token(self):
        responses = [
            {"user_pk": 42}, {"pk": "role-id"}, [], None, {},
            {"key": "root-only-token"}, None,
        ]
        token_path = self.directory / "secrets" / "app-admin-token"
        token_path.parent.mkdir(mode=0o700)
        with patch.object(first_run, "authentik_request", side_effect=responses) as request:
            first_run.provision_app_admin("bootstrap-token", token_path)
        self.assertEqual(token_path.read_text(), "root-only-token\n")
        self.assertEqual(token_path.stat().st_mode & 0o777, 0o600)
        service_account = request.call_args_list[0]
        self.assertEqual(service_account.args[1], "/api/v3/core/users/service_account/")
        self.assertNotIn("is_superuser", service_account.args[3])
        global_permissions = request.call_args_list[2].args[3]["permissions"]
        self.assertIn("authentik_core.add_application", global_permissions)
        self.assertIn("authentik_providers_proxy.add_proxyprovider", global_permissions)
        self.assertIn("authentik_outposts.change_outpost", global_permissions)
        self.assertIn("authentik_crypto.view_certificatekeypair", global_permissions)
        # Scope mapping expressions run as Python inside Authentik; the token may only view them.
        self.assertEqual([permission for permission in global_permissions if "scopemapping" in permission],
                         ["authentik_providers_oauth2.view_scopemapping"])
        self.assertFalse(any(permission.startswith("authentik_crypto.view_certificatekeypair_")
                             for permission in global_permissions))
        self.assertFalse(any("model" in call.args[3] for call in request.call_args_list
                             if len(call.args) > 3 and isinstance(call.args[3], dict)))
        self.assertEqual(request.call_args_list[-1].args[1],
                         "/api/v3/core/tokens/service-account-haven-app-admin-password/")

    def test_owner_api_does_not_revoke_on_failed_verification(self):
        self.provision_patch.stop()
        token = self.directory / "token"
        token.write_text("test-token")
        results = [
            {"results": [{"name": "authentik Admins", "is_superuser": True, "pk": "group-id"}]},
            {"pk": 42}, None,
            {"username": USERNAME, "is_active": True, "is_superuser": False, "password_device": 5},
        ]
        with patch.object(first_run, "authentik_request", side_effect=results):
            with self.assertRaises(RuntimeError):
                first_run.provision_owner(FIELDS, USERNAME, PASSWORD, token)
        self.assertTrue(token.exists())

    def test_owner_api_does_not_revoke_if_homepage_configuration_fails(self):
        self.provision_patch.stop()
        token = self.directory / "token"
        token.write_text("test-token")
        results = [
            {"results": [{"name": "authentik Admins", "is_superuser": True, "pk": "group-id"}]},
            {"pk": 42}, None,
            {"username": USERNAME, "is_active": True, "is_superuser": True, "password_device": 5},
        ]
        with patch.object(first_run, "authentik_request", side_effect=results) as request, \
                patch.object(first_run, "provision_homepage", side_effect=RuntimeError("unavailable")):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                first_run.provision_owner(FIELDS, USERNAME, PASSWORD, token)
        self.assertTrue(token.exists())
        self.assertFalse(any(call.args[0] == "DELETE" for call in request.call_args_list))

    def test_homepage_provisioning_assigns_provider_to_embedded_outpost(self):
        responses = [
            {"results": [{"slug": "default-provider-authorization-implicit-consent", "pk": "auth-flow"}]},
            {"results": [{"slug": "default-provider-invalidation-flow", "pk": "logout-flow"}]},
            {"results": [{"managed": "goauthentik.io/outposts/embedded", "type": "proxy",
                          "pk": "outpost-id", "providers": [7], "config": {}}]},
            {"pk": 42}, {"slug": "haven-homepage"},
            None,
        ]
        with patch.dict(os.environ, {"HAVEN_HOSTNAME": "test.hvn.nz"}), \
                patch.object(first_run, "authentik_request", side_effect=responses) as request:
            first_run.provision_homepage("token")
        provider = request.call_args_list[3].args[3]
        self.assertEqual(provider["mode"], "forward_single")
        self.assertEqual(provider["external_host"], "https://test.hvn.nz")
        outpost = request.call_args_list[-1].args[3]
        self.assertEqual(outpost["providers"], [7, 42])
        self.assertEqual(outpost["config"]["authentik_host"], "https://auth.test.hvn.nz")

    def test_authentik_resources_wait_until_blueprints_are_ready(self):
        token = self.directory / "token"
        token.write_text("test-token")
        with patch.object(first_run, "homepage_resources", side_effect=[None, (["a", "b"], {})]), \
                patch.object(first_run.time, "sleep") as sleep:
            first_run.wait_for_authentik_resources(token)
        sleep.assert_called_once_with(2)

    def test_missing_state_is_not_created_by_read(self):
        missing = self.directory / "missing.sqlite3"
        with self.assertRaises(sqlite3.Error):
            first_run.state(missing)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
