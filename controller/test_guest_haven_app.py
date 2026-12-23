import base64
import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


guest = Path(__file__).parent.parent / "guest"
spec = importlib.util.spec_from_file_location("haven_app", guest / "haven-app.py")
haven_app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(haven_app)


class HavenAppTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name in ("sacred/config", "apps", "homepage"):
            (self.root / name).mkdir(parents=True)
        patcher = patch.multiple(haven_app, SACRED=self.root / "sacred", NGINX_APPS=self.root / "apps",
                                 HOMEPAGE_SERVICES=self.root / "homepage/services.yaml",
                                 RECIPES=guest / "apps", HOMEPAGE_UID=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        chown = patch.object(haven_app.os, "fchown")
        chown.start()
        self.addCleanup(chown.stop)

    def install_record(self, app, **record):
        (self.root / "sacred/config" / app).mkdir()
        haven_app.save_record(app, {"app": app, **record})

    def test_recipes_are_valid(self):
        for app in haven_app.APPS:
            self.assertTrue(haven_app.recipe(app)["upstream"]["container"].startswith(f"haven-app-{app}"))

    def test_hermes_recipe_is_pinned_and_limits_its_file_mount(self):
        data = haven_app.recipe("hermes")
        compose = (guest / "apps/hermes/compose.yml").read_text()
        self.assertIn("image: nousresearch/hermes-agent@sha256:", compose)
        self.assertIn('command: ["gateway", "run"]', compose)
        self.assertIn("HERMES_UID:", compose)
        self.assertIn("HERMES_GID:", compose)
        self.assertIn('target: /files, read_only: true', compose)
        self.assertNotIn("/var/run/docker.sock", compose)
        self.assertNotIn("\n    ports:", compose)
        self.assertEqual(data["upstream"]["port"], 9120)
        self.assertEqual(data["health_upstream"]["port"], 8642)
        self.assertEqual(data["oidc"]["client_type"], "public")
        self.assertEqual(haven_app.APP_DEPENDENCIES["openwebui"], ("hermes",))
        route = haven_app.nginx_route("hermes", data, "test.hvn.nz")
        self.assertIn("set $app http://haven-app-hermes:9120;", route)

    def test_hermes_waits_for_gateway_api_health(self):
        data = haven_app.recipe("hermes")
        with patch.object(haven_app, "container_states", return_value={"haven-app-hermes": "running"}), \
                patch.object(haven_app, "nginx_fetch", return_value=SimpleNamespace(returncode=0)) as fetch:
            haven_app.wait_healthy("hermes", data, timeout=1)
        fetch.assert_called_once_with("http://haven-app-hermes:8642/health")

    def test_vscode_is_hardened_and_uses_forward_auth_only(self):
        compose = (guest / "apps/vscode/compose.yml").read_text()
        dockerfile = (guest / "apps/vscode/Dockerfile").read_text()
        self.assertRegex(dockerfile, r"FROM docker\.io/codercom/code-server:\S+@sha256:[0-9a-f]{64}\n")
        self.assertIn("rm -f /etc/sudoers.d/nopasswd", dockerfile)
        self.assertIn('ENTRYPOINT ["dumb-init", "/usr/bin/ssh-agent", "/usr/bin/code-server"]', dockerfile)
        self.assertIn("'StrictHostKeyChecking yes\\n' > /etc/ssh/ssh_config.d/00-haven.conf", dockerfile)
        self.assertIn("image: haven-app-vscode:local", compose)
        self.assertIn("pull_policy: never", compose)
        self.assertIn('"--auth", "none"', compose)
        self.assertIn('"--enable-remote-storage"', compose)
        self.assertIn('"--disable-workspace-trust"', compose)
        self.assertIn("cap_drop: [ALL]", compose)
        self.assertNotIn("docker.sock", compose)
        self.assertNotIn("\n    ports:", compose)
        self.assertEqual(haven_app.recipe("vscode")["auth"], "forward")

    def test_vscode_builds_its_image_instead_of_pulling(self):
        (self.root / "sacred/config/vscode").mkdir()
        user = SimpleNamespace(pw_uid=61206, pw_gid=61207)
        with patch.object(haven_app, "account", return_value=user), \
                patch.object(haven_app, "run") as run, patch.object(haven_app, "compose") as compose, \
                patch.multiple(haven_app, require_network=lambda: None, wait_healthy=lambda *a: None,
                               provision_authentik=lambda *a: None, apply_route=lambda *a: None,
                               check_auth=lambda *a: None, publish_homepage=lambda *a: None):
            haven_app.deploy("vscode", haven_app.recipe("vscode"), "test.hvn.nz", {}, {}, recreate=True)
        run.assert_called_once_with("docker", "build", "--no-cache", "--tag", "haven-app-vscode:local",
                                    "--build-arg", "APP_UID=61206", "--build-arg", "APP_GID=61207",
                                    str(guest / "apps/vscode"))
        self.assertNotIn("pull", [call.args[1] for call in compose.call_args_list])

    def test_vscode_gets_read_write_access_to_owner_files(self):
        root = self.root / "sacred"
        for path in ("state/vscode", "secrets/vscode", "files/photos"):
            (root / path).mkdir(parents=True, exist_ok=True)
        user = SimpleNamespace(pw_uid=61206, pw_gid=61207)
        with patch.object(haven_app, "verify_disks"), patch.object(haven_app, "account", return_value=user), \
                patch.object(haven_app, "run") as run, patch.object(haven_app.os, "chown"):
            haven_app.prepare("vscode", haven_app.recipe("vscode"), "test.hvn.nz")
        run.assert_any_call("setfacl", "-R", "-m", "u:61206:rwX,d:u:61206:rwX", str(root / "files"))
        self.assertTrue((root / "files/code").is_dir())

    def test_openwebui_uses_hermes_api_and_not_openrouter(self):
        compose = (guest / "apps/openwebui/compose.yml").read_text()
        self.assertIn("http://haven-app-hermes:8642/v1", compose)
        self.assertIn('OPENAI_API_KEY: "${HERMES_API_KEY}"', compose)
        self.assertNotIn("openrouter.ai", compose)

    def test_hermes_prepares_vultr_provider_and_authentik_config(self):
        root = self.root / "sacred"
        for path in ("state/hermes", "secrets/hermes", "files/photos"):
            (root / path).mkdir(parents=True, exist_ok=True)
        (root / "secrets/hermes/vultr-inference-api-key").write_text("vultr-test-key")
        user = SimpleNamespace(pw_uid=61204, pw_gid=61204)
        with patch.object(haven_app, "verify_disks"), patch.object(haven_app, "account", return_value=user):
            private = haven_app.prepare("hermes", haven_app.recipe("hermes"), "test.hvn.nz")
        config = (root / "state/hermes/config.yaml").read_text()
        env = (root / "secrets/hermes/app.env").read_text()
        self.assertIn("provider: custom", config)
        self.assertIn("https://api.vultrinference.com/v1", config)
        self.assertIn("${VULTR_INFERENCE_API_KEY}", config)
        self.assertIn("default: deepseek-v4.1-flash-1214", config)
        self.assertIn("backend: local", config)
        self.assertIn("cwd: /files", config)
        self.assertIn("public_url: \"https://hermes.test.hvn.nz\"", config)
        self.assertIn("issuer: \"https://auth.test.hvn.nz/application/o/haven-hermes-oidc/\"", config)
        self.assertIn(private["oidc_client_id"], config)
        self.assertIn("VULTR_INFERENCE_API_KEY=vultr-test-key", env)
        self.assertIn("API_SERVER_ENABLED=true", env)
        self.assertIn("API_SERVER_HOST=0.0.0.0", env)
        self.assertIn("API_SERVER_KEY=", env)

    def test_hermes_requires_vultr_inference_key(self):
        (self.root / "sacred/secrets/hermes").mkdir(parents=True)
        with self.assertRaisesRegex(haven_app.AppError, "Vultr Serverless Inference API key is missing"):
            haven_app.ensure_secrets("hermes")

    def test_openwebui_receives_hermes_key_and_discards_openrouter_key(self):
        root = self.root / "sacred"
        for path in ("state/openwebui", "secrets/openwebui", "secrets/hermes", "files/photos"):
            (root / path).mkdir(parents=True, exist_ok=True)
        (root / "secrets/openwebui/openrouter-api-key").write_text("old-openrouter-key")
        (root / "secrets/openwebui/app.env").write_text("OPENAI_API_KEY=old-openrouter-key\n")
        (root / "secrets/hermes/app.env").write_text("API_SERVER_KEY=hermes-api-test-key\n")
        (root / "secrets/hermes/vultr-inference-api-key").write_text("vultr-test-key\n")
        user = SimpleNamespace(pw_uid=61203, pw_gid=61203)
        with patch.object(haven_app, "verify_disks"), patch.object(haven_app, "account", return_value=user):
            haven_app.prepare("openwebui", haven_app.recipe("openwebui"), "test.hvn.nz")
        compose_env = (root / "config/openwebui/compose.env").read_text()
        compose = (root / "config/openwebui/compose.yml").read_text()
        app_env = (root / "secrets/openwebui/app.env").read_text()
        for setting in (
                "AUDIO_STT_ENGINE: openai",
                "AUDIO_STT_OPENAI_API_BASE_URL: https://api.vultrinference.com/v1",
                "AUDIO_STT_MODEL: whisper-large-v3-turbo",
                "AUDIO_TTS_ENGINE: openai",
                "AUDIO_TTS_OPENAI_API_BASE_URL: https://api.vultrinference.com/v1",
                "AUDIO_TTS_MODEL: qwen3-tts-12hz-1.7b",
                "AUDIO_TTS_VOICE: aiden"):
            self.assertIn(setting, compose)
        self.assertIn("HERMES_API_KEY=hermes-api-test-key", compose_env)
        self.assertNotIn("vultr-test-key", compose_env)
        self.assertNotIn("vultr-test-key", compose)
        self.assertIn("AUDIO_STT_OPENAI_API_KEY=vultr-test-key", app_env)
        self.assertIn("AUDIO_TTS_OPENAI_API_KEY=vultr-test-key", app_env)
        self.assertEqual((root / "secrets/openwebui/app.env").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("OPENAI_API_KEY", haven_app.read_env(root / "secrets/openwebui/app.env"))
        self.assertFalse((root / "secrets/openwebui/openrouter-api-key").exists())

    def test_openwebui_requires_vultr_inference_key(self):
        (self.root / "sacred/secrets/openwebui").mkdir(parents=True)
        (self.root / "sacred/secrets/hermes").mkdir(parents=True)
        with self.assertRaisesRegex(haven_app.AppError, "Vultr Serverless Inference API key is missing"):
            haven_app.ensure_secrets("openwebui")

    def test_bootstrap_module_uses_first_run_helper_when_adjacent_file_is_missing(self):
        scripts = self.root / "sbin"
        scripts.mkdir()
        shutil.copyfile(guest / "bootstrap.py", scripts / "haven-bootstrap.py")
        with patch.object(haven_app, "SCRIPTS", scripts), \
                patch.object(haven_app, "__file__", str(scripts / "haven-app.py")):
            module = haven_app.bootstrap_module()
        self.assertTrue(callable(module.download))

    def test_bootstrap_module_is_found_when_run_through_a_symbolic_link(self):
        scripts = self.root / "lib"
        scripts.mkdir()
        shutil.copyfile(guest / "bootstrap.py", scripts / "bootstrap.py")
        (scripts / "haven-app.py").touch()
        link = self.root / "sbin/haven-app"
        link.parent.mkdir()
        link.symlink_to(scripts / "haven-app.py")
        with patch.object(haven_app, "SCRIPTS", self.root / "missing"), \
                patch.object(haven_app, "__file__", str(link)):
            module = haven_app.bootstrap_module()
        self.assertTrue(callable(module.download))

    def test_replace_code_installs_bootstrap_module_with_app(self):
        source = self.root / "release"
        (source / "apps").mkdir(parents=True)
        (source / "apps/example").mkdir()
        (source / "haven-app.py").write_text("app", encoding="utf-8")
        (source / "bootstrap.py").write_text("bootstrap", encoding="utf-8")
        scripts = self.root / "sbin"
        scripts.mkdir()
        recipes = self.root / "recipes"
        recipes.mkdir()
        (recipes / "old").write_text("old", encoding="utf-8")
        with patch.object(haven_app, "SCRIPTS", scripts), patch.object(haven_app, "RECIPES", recipes):
            haven_app.replace_code(source)
        self.assertEqual((scripts / "bootstrap.py").read_text(encoding="utf-8"), "bootstrap")
        self.assertEqual((scripts / "haven-app.py").read_text(encoding="utf-8"), "app")
        self.assertTrue((recipes / "example").is_dir())
        self.assertFalse((recipes / "old").exists())

    def test_mail_recipe_uses_private_services_and_scoped_jmap_route(self):
        data = haven_app.recipe("mail")
        compose = (guest / "apps/mail/compose.yml").read_text()
        route = haven_app.nginx_route("mail", data, "test.hvn.nz")
        jmap = route.split("# Stalwart JMAP endpoint;", 1)[1]
        jmap_access = jmap.split("location / {", 1)[0]
        self.assertEqual(data["web_host"], "webmail")
        self.assertIn("server_name webmail.test.hvn.nz;", route)
        self.assertIn("server_name mail.test.hvn.nz;", route)
        self.assertIn("auth_request /outpost.goauthentik.io/auth/nginx;", route)
        self.assertNotIn("auth_request", jmap_access)
        self.assertIn('Access-Control-Allow-Origin "https://webmail.test.hvn.nz"', jmap_access)
        self.assertNotIn("Access-Control-Allow-Origin *", jmap_access)
        self.assertNotIn("\n    ports:", compose)
        self.assertIn("name: haven-apps", compose)
        self.assertIn("STALWART_ADMIN_ACCESS: \"auto\"", compose)
        self.assertIn("ADMIN_PASSWORD_LOGIN: \"false\"", compose)

    def test_mail_bootstrap_keeps_oidc_audience_strict_and_disables_remote_mail(self):
        payload = haven_app.mail_bootstrap_payload("test.hvn.nz", "mail-client")
        directory = payload["directory"]
        self.assertEqual(directory["acceptedAudiences"], {"mail-client": True})
        self.assertEqual(directory["unscopedTokens"], "full")
        self.assertFalse(directory["skipAudienceValidation"])
        self.assertFalse(payload["requestTlsCertificate"])
        self.assertFalse(payload["generateDkimKeys"])
        self.assertFalse(payload["publishMx"])
        self.assertEqual(payload["tracer"], {"@type": "Stdout"})

    def test_mail_authentik_uses_public_oidc_and_protects_both_hosts(self):
        data = haven_app.recipe("mail")
        (self.root / "sacred/config/mail").mkdir(parents=True)
        responses = [
            {"pk": 10}, {}, {"pk": 11}, {}, None,
            *({"results": [{"managed": f"goauthentik.io/providers/oauth2/scope-{scope}", "pk": scope}]}
              for scope in ("openid", "email", "profile")),
            {"results": [{"name": "authentik Self-signed Certificate", "pk": "key-id"}]},
            {"pk": 20}, {},
        ]
        record = {"app": "mail"}
        with patch.object(haven_app, "authentik_flows", return_value=[1, 2]), \
                patch.object(haven_app, "embedded_outpost", return_value={"pk": 5, "providers": []}), \
                patch.object(haven_app, "authentik", side_effect=responses) as authentik:
            haven_app.provision_authentik(
                "mail", data, "test.hvn.nz", record, {"oidc_client_id": "mail-client"})
        provider_requests = [call.args[2] for call in authentik.call_args_list
                             if call.args[:2] == ("POST", "/api/v3/providers/proxy/")]
        self.assertEqual([item["external_host"] for item in provider_requests],
                         ["https://webmail.test.hvn.nz", "https://mail.test.hvn.nz"])
        oidc = next(call.args[2] for call in authentik.call_args_list
                    if call.args[:2] == ("POST", "/api/v3/providers/oauth2/"))
        self.assertEqual(oidc["client_type"], "public")
        self.assertEqual(oidc["grant_types"], ["authorization_code"])
        self.assertEqual(oidc["signing_key"], "key-id")
        self.assertNotIn("client_secret", oidc)
        self.assertEqual([item["url"] for item in oidc["redirect_uris"]], [
            "https://webmail.test.hvn.nz/en/auth/callback",
            "https://mail.test.hvn.nz/admin/oauth/callback",
            "https://mail.test.hvn.nz/account/oauth/callback",
        ])
        self.assertEqual(record["additional_proxy_providers"], {"mail": 11})

    def test_immich_confidential_oidc_keeps_default_signing(self):
        data = haven_app.recipe("immich")
        (self.root / "sacred/config/immich").mkdir(parents=True)
        responses = [
            {"pk": 10}, {}, None,
            *({"results": [{"managed": f"goauthentik.io/providers/oauth2/scope-{scope}", "pk": scope}]}
              for scope in ("openid", "email", "profile")),
            {"pk": 20}, {},
        ]
        record = {"app": "immich"}
        with patch.object(haven_app, "authentik_flows", return_value=[1, 2]), \
                patch.object(haven_app, "embedded_outpost", return_value={"pk": 5, "providers": []}), \
                patch.object(haven_app, "authentik", side_effect=responses) as authentik:
            haven_app.provision_authentik(
                "immich", data, "test.hvn.nz", record,
                {"oidc_client_id": "immich-client", "oidc_client_secret": "immich-secret"})
        oidc = next(call.args[2] for call in authentik.call_args_list
                    if call.args[:2] == ("POST", "/api/v3/providers/oauth2/"))
        self.assertEqual(oidc["client_type"], "confidential")
        self.assertEqual(oidc["grant_types"], ["authorization_code"])
        self.assertNotIn("signing_key", oidc)
        self.assertEqual(oidc["client_secret"], "immich-secret")

    def test_vaultwarden_route_lets_client_apis_bypass_forward_auth(self):
        data = haven_app.recipe("vaultwarden")
        route = haven_app.nginx_route("vaultwarden", data, "test.hvn.nz")
        web = route.split("        location / {", 1)[1]
        self.assertIn("server_name vaultwarden.test.hvn.nz;", route)
        self.assertIn("auth_request /outpost.goauthentik.io/auth/nginx;", web)
        for path in ("/api", "/identity", "/notifications", "/events", "/attachments"):
            block = route.split(f"        location ^~ {path}/ {{", 1)[1].split("        }", 1)[0]
            self.assertNotIn("auth_request", block)
            self.assertIn("set $app http://haven-app-vaultwarden:8080;", block)
        self.assertIn("location ~ ^/admin(/|$) { return 403; }", route)
        self.assertIn("location ~ ^/icons(/|$) { return 403; }", route)

    def test_auth_check_waits_for_reloaded_nginx_to_block_paths(self):
        data = haven_app.recipe("vaultwarden")
        start = "302 https://vaultwarden.test.hvn.nz/outpost.goauthentik.io/start?rd=x"
        responses = {"/": [start], "/admin/": ["403 "], "/icons/": ["404 ", "403 "]}
        with patch.object(haven_app, "probe", side_effect=lambda host, name, path="/":
                          responses[path].pop(0)) as probe, \
                patch.object(haven_app.time, "sleep"):
            haven_app.check_auth("vaultwarden", data, "test.hvn.nz")
        self.assertEqual([call.args[2] for call in probe.call_args_list[1:]],
                         ["/admin/", "/icons/", "/icons/"])

    def test_auth_check_fails_when_blocked_path_is_served_or_never_blocked(self):
        data = haven_app.recipe("vaultwarden")
        start = "302 https://vaultwarden.test.hvn.nz/outpost.goauthentik.io/start?rd=x"
        for blocked, timeout in (("200 ", 60), ("404 ", 0.2)):
            with self.subTest(blocked=blocked), \
                    patch.object(haven_app, "probe", side_effect=lambda host, name, path="/":
                                 start if path == "/" else blocked), \
                    patch.object(haven_app.time, "sleep"):
                with self.assertRaisesRegex(haven_app.AppError, "/admin is not blocked"):
                    haven_app.check_auth("vaultwarden", data, "test.hvn.nz", timeout=timeout)

    def test_vaultwarden_compose_is_hardened_and_sso_only(self):
        compose = (guest / "apps/vaultwarden/compose.yml").read_text()
        self.assertRegex(compose, r"image: docker\.io/vaultwarden/server:\S+@sha256:[0-9a-f]{64}\n")
        self.assertIn("cap_drop: [ALL]", compose)
        self.assertNotIn("\n    ports:", compose)
        self.assertNotIn("ADMIN_TOKEN", compose)
        for setting in ("SSO_ENABLED: \"true\"", "SSO_ONLY: \"true\"", "SIGNUPS_ALLOWED: \"false\"",
                        "SENDS_ALLOWED: \"false\"", "SSO_TRUSTED_DEVICE_ENCRYPTION: \"true\"",
                        "SSO_AUTHORITY: \"https://auth.${HAVEN_HOSTNAME}/application/o/haven-vaultwarden-oidc/\""):
            self.assertIn(setting, compose)

    def test_vaultwarden_authentik_uses_rs256_refresh_tokens_and_unverified_email(self):
        data = haven_app.recipe("vaultwarden")
        (self.root / "sacred/config/vaultwarden").mkdir(parents=True)
        responses = [
            {"pk": 10}, {}, None,
            {"results": [{"managed": "goauthentik.io/providers/oauth2/scope-openid", "pk": "openid"}]},
            {"results": [{"name": haven_app.EMAIL_SCOPE_MAPPING, "pk": "email-map"}]},
            *({"results": [{"managed": f"goauthentik.io/providers/oauth2/scope-{scope}", "pk": scope}]}
              for scope in ("profile", "offline_access")),
            {"results": [{"name": "authentik Self-signed Certificate", "pk": "key-id"}]},
            {"pk": 20}, {},
        ]
        record = {"app": "vaultwarden"}
        with patch.object(haven_app, "authentik_flows", return_value=[1, 2]), \
                patch.object(haven_app, "embedded_outpost", return_value={"pk": 5, "providers": []}), \
                patch.object(haven_app, "authentik", side_effect=responses) as authentik:
            haven_app.provision_authentik(
                "vaultwarden", data, "test.hvn.nz", record,
                {"oidc_client_id": "vw-client", "oidc_client_secret": "vw-secret"})
        self.assertFalse(any(call.args[0] != "GET" and "/propertymappings/" in call.args[1]
                             for call in authentik.call_args_list))
        oidc = next(call.args[2] for call in authentik.call_args_list
                    if call.args[:2] == ("POST", "/api/v3/providers/oauth2/"))
        self.assertEqual(oidc["client_type"], "confidential")
        self.assertEqual(oidc["grant_types"], ["authorization_code", "refresh_token"])
        self.assertEqual(oidc["signing_key"], "key-id")
        self.assertEqual(oidc["client_secret"], "vw-secret")
        self.assertEqual(oidc["property_mappings"], ["openid", "email-map", "profile", "offline_access"])
        self.assertEqual([item["url"] for item in oidc["redirect_uris"]],
                         ["https://vaultwarden.test.hvn.nz/identity/connect/oidc-signin"])
        with patch.object(haven_app, "authentik") as authentik:
            haven_app.deprovision_authentik("vaultwarden", record)
        self.assertFalse(any("/propertymappings/" in call.args[1] for call in authentik.call_args_list))

    def test_mailbox_username_maps_only_to_this_haven_domain(self):
        self.assertEqual(haven_app.mailbox_username({"authentik_username": "Test-Owner"}, "test.hvn.nz"),
                         "test-owner")
        self.assertEqual(haven_app.mailbox_username(
            {"authentik_username": "Test-Owner@test.hvn.nz"}, "test.hvn.nz"), "test-owner")
        with self.assertRaisesRegex(haven_app.AppError, "using this Haven's domain"):
            haven_app.mailbox_username({"authentik_username": "test@example.com"}, "test.hvn.nz")

    def test_mail_setup_creates_owner_admin_and_removes_external_smtp_listeners(self):
        state = self.root / "sacred/state/mail"
        (state / "stalwart-config").mkdir(parents=True)
        (state / "stalwart-config/config.json").write_text("{}")
        (self.root / "sacred/secrets/mail").mkdir(parents=True)
        (self.root / "sacred/secrets/mail/stalwart.env").write_text(
            "STALWART_RECOVERY_ADMIN=admin:temporary-test-password\n")
        owner = {"authentik_username": "test-owner", "first_name": "Test", "surname": "User"}
        current = {
            "domains": {"list": [{"id": "domain-id", "name": "test.hvn.nz"}]},
            "listeners": {"list": [
                {"id": "smtp", "bind": ["0.0.0.0:25"]},
                {"id": "http", "bind": ["0.0.0.0:8080"]},
            ]},
            "applications": {"list": [
                {"id": "admin-ui", "urlPrefix": ["/admin"]},
                {"id": "account-ui", "urlPrefix": ["/account"]},
            ]},
            "accounts": {"list": []},
        }
        with patch.object(haven_app, "OWNER", self.root / "owner.json"), \
                patch.object(haven_app, "compose") as compose, \
                patch.object(haven_app, "wait_stalwart"), \
                patch.object(haven_app, "stalwart_jmap",
                             side_effect=[current, {"outbound": {}, "listeners": {},
                                                    "account": {}, "applications": {}}]) as jmap:
            (self.root / "owner.json").write_text(json.dumps(owner))
            haven_app.configure_mail_server("test.hvn.nz", {"oidc_client_id": "mail-client"})
        calls = jmap.call_args_list[-1].args[1]
        payloads = {method: payload for method, payload, _ in calls}
        self.assertEqual(payloads["x:MtaOutboundStrategy/set"]["update"]["singleton"]["route"],
                         {"else": "'local'"})
        self.assertEqual(payloads["x:NetworkListener/set"]["destroy"], ["smtp"])
        account = payloads["x:Account/set"]["create"]["owner"]
        self.assertEqual(account["name"], "test-owner")
        self.assertEqual(account["roles"], {"@type": "Admin"})
        self.assertEqual(payloads["x:Application/set"]["update"]["admin-ui"]["oauthClientId"],
                         "mail-client")
        self.assertEqual((self.root / "sacred/secrets/mail/stalwart.env").read_text(), "")
        self.assertTrue((state / "configured").exists())
        # An interrupted bootstrap leaves config.json behind with Stalwart still in bootstrap mode.
        self.assertIn(("mail", "restart", "stalwart"), [c.args for c in compose.call_args_list])
        self.assertIn("--force-recreate", compose.call_args_list[-1].args)

    def test_failed_mail_setup_keeps_recovery_credential(self):
        state = self.root / "sacred/state/mail"
        (state / "stalwart-config").mkdir(parents=True)
        (state / "stalwart-config/config.json").write_text("{}")
        secrets = self.root / "sacred/secrets/mail"
        secrets.mkdir(parents=True)
        recovery = secrets / "stalwart.env"
        recovery.write_text("STALWART_RECOVERY_ADMIN=admin:temporary-test-password\n")
        owner = {"authentik_username": "test-owner"}
        with patch.object(haven_app, "OWNER", self.root / "owner.json"), \
                patch.object(haven_app, "compose"), patch.object(haven_app, "wait_stalwart"), \
                patch.object(haven_app, "stalwart_jmap", side_effect=haven_app.AppError("API failed")):
            (self.root / "owner.json").write_text(json.dumps(owner))
            with self.assertRaisesRegex(haven_app.AppError, "API failed"):
                haven_app.configure_mail_server("test.hvn.nz", {"oidc_client_id": "mail-client"})
        self.assertFalse((state / "configured").exists())
        self.assertIn("temporary-test-password", recovery.read_text())

    def test_trusted_identity_headers_only_for_header_apps(self):
        route = haven_app.nginx_route("openwebui", haven_app.recipe("openwebui"), "test.hvn.nz")
        self.assertIn("proxy_set_header X-Haven-Email $haven_email;", route)
        route = haven_app.nginx_route("filestash", haven_app.recipe("filestash"), "test.hvn.nz")
        self.assertNotIn("X-Haven-Email", route)
        self.assertIn("location ~ ^/admin(/|$) { return 403; }", route)

    def test_rejected_route_restores_previous_config(self):
        path = self.root / "apps/filestash.conf"
        path.write_text("previous")
        failure = subprocess.CalledProcessError(1, "nginx", stderr="emerg: bad\n")
        with patch.object(haven_app, "reload_nginx", side_effect=failure), \
                patch.object(haven_app.subprocess, "run") as reload:
            with self.assertRaisesRegex(haven_app.AppError, "rolled back: emerg: bad"):
                haven_app.apply_route("filestash", "broken")
        self.assertEqual(path.read_text(), "previous")
        reload.assert_called_once()

    def test_rejected_new_route_is_deleted(self):
        failure = subprocess.CalledProcessError(1, "nginx", stderr="")
        with patch.object(haven_app, "reload_nginx", side_effect=failure), \
                patch.object(haven_app.subprocess, "run"):
            with self.assertRaises(haven_app.AppError):
                haven_app.apply_route("filestash", "broken")
        self.assertFalse((self.root / "apps/filestash.conf").exists())

    def test_homepage_lists_only_published_apps(self):
        self.install_record("filestash", published=True)
        self.install_record("immich", published=False)
        haven_app.publish_homepage("test.hvn.nz")
        services = json.loads((self.root / "homepage/services.yaml").read_text())
        self.assertEqual(services[0]["Haven"][0]["Install apps"]["href"], "https://test.hvn.nz/install/")
        self.assertEqual(list(services[1]["Apps"][0]), ["Filestash"])
        self.assertEqual(services[1]["Apps"][0]["Filestash"]["href"], "https://filestash.test.hvn.nz/")
        self.assertEqual(len(services[1]["Apps"]), 1)

    def test_homepage_keeps_install_link_without_published_apps(self):
        haven_app.publish_homepage("test.hvn.nz")
        services = json.loads((self.root / "homepage/services.yaml").read_text())
        self.assertEqual(services, [haven_app.homepage_entry("test.hvn.nz")])

    def test_secrets_are_preserved_on_reinstall(self):
        (self.root / "sacred/secrets/immich").mkdir(parents=True)
        first = haven_app.ensure_secrets("immich")
        second = haven_app.ensure_secrets("immich")
        self.assertEqual(first, second)
        self.assertEqual(first[0]["DB_PASSWORD"], first[0]["POSTGRES_PASSWORD"])
        self.assertEqual((self.root / "sacred/secrets/immich/app.env").stat().st_mode & 0o777, 0o600)

    def test_filestash_secret_key_meets_health_check_length(self):
        config = haven_app.filestash_config("test.hvn.nz", "secret")
        self.assertEqual(len(config["general"]["secret_key"]), 16)

    def test_remove_keeps_data_and_reports_partial_failure(self):
        self.install_record("filestash", published=True, proxy_provider=7, application="haven-filestash")
        (self.root / "sacred/state/filestash").mkdir(parents=True)
        (self.root / "sacred/config/filestash/compose.yml").write_text("name: test\n")
        with patch.object(haven_app, "hostname", return_value="test.hvn.nz"), \
                patch.object(haven_app, "remove_route"), \
                patch.object(haven_app, "compose", side_effect=subprocess.CalledProcessError(1, "compose")), \
                patch.object(haven_app, "authentik") as authentik:
            with self.assertRaisesRegex(haven_app.AppError, "containers"):
                haven_app.teardown("filestash")
        self.assertEqual(authentik.call_count, 2)
        self.assertTrue((self.root / "sacred/config/filestash/install.json").exists())
        self.assertTrue((self.root / "sacred/state/filestash").exists())
        with patch.object(haven_app, "hostname", return_value="test.hvn.nz"), \
                patch.object(haven_app, "remove_route"), patch.object(haven_app, "compose"), \
                patch.object(haven_app, "authentik"):
            haven_app.teardown("filestash")
        self.assertFalse((self.root / "sacred/config/filestash").exists())
        self.assertTrue((self.root / "sacred/state/filestash").exists())

    def test_mail_removal_deletes_each_authentik_host_application_and_provider(self):
        (self.root / "sacred/config/mail").mkdir()
        record = {
            "app": "mail",
            "additional_applications": {"mail": "haven-mail-mail"},
            "additional_proxy_providers": {"mail": 11},
        }
        with patch.object(haven_app, "authentik") as authentik:
            haven_app.deprovision_authentik("mail", record)
        self.assertEqual(authentik.call_args_list[0].args[:2],
                         ("DELETE", "/api/v3/core/applications/haven-mail-mail/"))
        self.assertEqual(authentik.call_args_list[1].args[:2],
                         ("DELETE", "/api/v3/providers/proxy/11/"))
        self.assertEqual(record["additional_applications"], {})
        self.assertEqual(record["additional_proxy_providers"], {})

    def test_failed_mail_install_removes_recorded_authentik_objects(self):
        (self.root / "sacred/config/mail").mkdir()
        scopes = ({"results": [{"managed": f"goauthentik.io/providers/oauth2/scope-{scope}", "pk": scope}]}
                  for scope in ("openid", "email", "profile"))
        responses = [{"pk": 10}, {}, {"pk": 11}, {}, None, *scopes,
                     haven_app.AppError("Authentik API returned HTTP 403"),
                     None, None, None, None]
        with patch.object(haven_app, "hostname", return_value="test.hvn.nz"), \
                patch.object(haven_app, "prepare", return_value={"oidc_client_id": "mail-client"}), \
                patch.object(haven_app, "compose"), patch.object(haven_app, "require_network"), \
                patch.object(haven_app, "authentik_flows", return_value=[1, 2]), \
                patch.object(haven_app, "embedded_outpost", return_value={"pk": 5, "providers": []}), \
                patch.object(haven_app, "remove_route") as remove_route, \
                patch.object(haven_app, "configure_mail_server") as configure, \
                patch.object(haven_app, "authentik", side_effect=responses) as authentik:
            with self.assertRaisesRegex(haven_app.AppError, "403"):
                haven_app.install("mail")
        configure.assert_not_called()
        remove_route.assert_called_once_with("mail")
        deletes = [call.args[1] for call in authentik.call_args_list if call.args[0] == "DELETE"]
        self.assertEqual(deletes, [
            "/api/v3/core/applications/haven-mail-mail/", "/api/v3/providers/proxy/11/",
            "/api/v3/core/applications/haven-mail/", "/api/v3/providers/proxy/10/",
        ])
        self.assertFalse((self.root / "sacred/config/mail").exists())

    def test_recreate_all_continues_after_failure(self):
        self.install_record("filestash")
        self.install_record("openwebui")
        calls = []

        def recreate(app):
            calls.append(app)
            if app == "filestash":
                raise haven_app.AppError("boom")

        with patch.object(haven_app, "LOCK", self.root / "lock"), \
                patch.object(haven_app, "require_ready"), patch.object(haven_app, "recreate", recreate):
            self.assertEqual(haven_app.main(["recreate", "--all"]), 1)
        self.assertEqual(calls, ["filestash", "openwebui"])

    def reset_layout(self):
        scripts = self.root / "scripts"
        (scripts / "apps/filestash").mkdir(parents=True)
        (scripts / "apps/filestash/recipe.json").write_text("old")
        (scripts / "haven-app.py").write_text("old")
        for app in haven_app.APPS:
            for kind in ("state", "secrets"):
                (self.root / "sacred" / kind / app / "data").mkdir(parents=True)
        (self.root / "sacred/secrets/openwebui/openrouter-api-key").write_text("old-key")
        (self.root / "sacred/secrets/hermes/vultr-inference-api-key").write_text("vultr-key")
        (self.root / "sacred/files/photos").mkdir(parents=True)
        (self.root / "sacred/files/photos/keep.jpg").write_text("photo")
        self.install_record("filestash", published=True)
        archive = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bundle.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            bundle.add(guest, "guest", filter=lambda info: None if "__pycache__" in info.name else info)
        boot = haven_app.bootstrap_module()
        self.enterContext(patch.object(boot, "download", lambda _, target: shutil.copyfile(archive, target)))
        self.enterContext(patch.multiple(haven_app, SCRIPTS=scripts, RECIPES=scripts / "apps",
                                         bootstrap_module=lambda: boot,
                                         latest_release=lambda: ("guest-v9", {})))
        return scripts

    def test_dev_reset_wipes_app_data_and_replaces_code(self):
        scripts = self.reset_layout()
        with patch.object(haven_app, "teardown") as teardown:
            haven_app.dev_reset()
        teardown.assert_called_once_with("filestash")
        for app in haven_app.APPS:
            expected = ["data"] if app in haven_app.PRESERVED_STATE else []
            self.assertEqual([path.name for path in (self.root / "sacred/state" / app).iterdir()], expected)
        self.assertEqual(list((self.root / "sacred/secrets/vscode").iterdir()), [])
        self.assertEqual(list((self.root / "sacred/secrets/openwebui").iterdir()), [])
        self.assertEqual([path.name for path in (self.root / "sacred/secrets/hermes").iterdir()],
                         ["vultr-inference-api-key"])
        self.assertEqual((self.root / "sacred/files/photos/keep.jpg").read_text(), "photo")
        self.assertEqual((scripts / "haven-app.py").read_bytes(), (guest / "haven-app.py").read_bytes())
        self.assertEqual(sorted(path.name for path in (scripts / "apps").iterdir()), sorted(haven_app.APPS))
        self.assertEqual(sorted(path.name for path in scripts.iterdir()),
                         ["apps", "bootstrap.py", "demo", "haven-app.py"])
        self.assertTrue((scripts / "demo/story.json").is_file())

    def test_dev_reset_stops_before_deleting_when_teardown_fails(self):
        scripts = self.reset_layout()
        with patch.object(haven_app, "teardown", side_effect=haven_app.AppError("authentik down")):
            with self.assertRaisesRegex(haven_app.AppError, "no data was deleted.*authentik down"):
                haven_app.dev_reset()
        self.assertTrue((self.root / "sacred/state/filestash/data").exists())
        self.assertEqual((scripts / "haven-app.py").read_text(), "old")

    def test_dev_reset_rejects_release_without_install_all(self):
        self.reset_layout()
        boot = haven_app.bootstrap_module()
        original = boot.unpack

        def unpack(archive, destination):
            source = original(archive, destination)
            (source / "haven-app.py").write_text("old release")
            return source

        with patch.object(boot, "unpack", unpack), patch.object(haven_app, "bootstrap_module", lambda: boot), \
                patch.object(haven_app, "teardown") as teardown:
            with self.assertRaisesRegex(haven_app.AppError, "does not support dev-reset"):
                haven_app.dev_reset()
        teardown.assert_not_called()
        self.assertTrue((self.root / "sacred/state/filestash/data").exists())

    def test_latest_release_includes_prereleases_and_reads_checksum(self):
        digest = "a" * 64
        releases = [
            {"tag_name": "guest-v1", "published_at": "2026-12-01T00:00:00Z", "assets": []},
            {"tag_name": "guest-v2", "published_at": "2026-12-12T00:00:00Z", "prerelease": True,
             "assets": [{"name": "haven-guest.tar.gz", "browser_download_url": "https://x/b"},
                        {"name": "haven-guest.tar.gz.sha256", "browser_download_url": "https://x/s"}]},
            {"tag_name": "guest-v3", "published_at": "2026-12-13T00:00:00Z", "draft": True},
            {"tag_name": "other-v4", "published_at": "2026-12-14T00:00:00Z"},
        ]
        responses = {haven_app.RELEASES: json.dumps(releases).encode(),
                     "https://x/s": f"{digest}  haven-guest.tar.gz\n".encode()}
        with patch.object(haven_app, "fetch", lambda url, limit: responses[url]):
            self.assertEqual(haven_app.latest_release(),
                             ("guest-v2", {"url": "https://x/b", "sha256": digest}))
        responses["https://x/s"] = b"not a checksum"
        with patch.object(haven_app, "fetch", lambda url, limit: responses[url]):
            with self.assertRaisesRegex(haven_app.AppError, "invalid .sha256"):
                haven_app.latest_release()

    def test_dev_reset_installs_all_with_new_code_after_releasing_lock(self):
        def reinstall(*args, check=True):
            with open(self.root / "lock") as lock:
                haven_app.fcntl.flock(lock, haven_app.fcntl.LOCK_EX | haven_app.fcntl.LOCK_NB)
            self.assertEqual(args[1:], (str(self.root / "haven-app.py"), "install-all"))
            return subprocess.CompletedProcess(args, 3)

        with patch.multiple(haven_app, LOCK=self.root / "lock", SCRIPTS=self.root, require_ready=lambda: None,
                            dev_reset=lambda: None, run=reinstall):
            self.assertEqual(haven_app.main(["dev-reset"]), 3)

    def test_install_creates_missing_layout_for_new_apps(self):
        for kind in ("state", "secrets"):
            (self.root / "sacred" / kind).mkdir(parents=True)
        user = haven_app.pwd.struct_passwd(("haven-new", "x", 5000, 5000, "", "/nonexistent", ""))
        with patch.object(haven_app, "account", side_effect=[KeyError("haven-new"), user]), \
                patch.object(haven_app, "run") as run, patch.object(haven_app.os, "chown") as chown:
            self.assertEqual(haven_app.ensure_layout("new"), user)
        self.assertEqual(run.call_args.args[-1], "haven-new")
        chown.assert_called_once_with(self.root / "sacred/state/new", 5000, 5000)
        self.assertTrue((self.root / "sacred/secrets/new").is_dir())

    def demo_story(self):
        self.enterContext(patch.object(haven_app, "SCRIPTS", guest))
        return haven_app.demo_pack()

    def test_demo_story_references_resolve(self):
        story = self.demo_story()
        anchor = datetime.date(2026, 3, 4)
        references = haven_app.demo_references(anchor)
        self.assertEqual(references["repair"].weekday(), 5)
        self.assertGreaterEqual((references["repair"] - anchor).days, 8)
        self.assertEqual(references["agm"].weekday(), 3)
        self.assertGreaterEqual((references["agm"] - anchor).days, 22)
        documents = {item["key"] for item in story["documents"]}
        photos = {item["file"] for item in story["credits"]["photos"]}
        self.assertEqual({item["file"] for item in story["photos"]}, photos)
        self.assertEqual(photos, {path.name for path in (guest / "demo/photos").glob("*.jpg")})
        contacts = {item["key"] for item in story["contacts"]} | {"owner"}
        messages = {item["key"] for item in story["messages"]}
        for message in story["messages"]:
            self.assertLessEqual({key.strip() for key in message["to"].split(",")}, contacts)
            self.assertIn(message["from"], contacts)
            self.assertIn(message.get("reply", next(iter(messages))), messages)
            haven_app.demo_day(message["day"].split()[0], references)
            for attachment in filter(None, message.get("attach", "").replace(" ", "").split(",")):
                kind, _, name = attachment.partition(":")
                self.assertIn(name, documents if kind == "doc" else photos)
        texts = [item["body"] for item in story["messages"]]
        texts += [(guest / "demo" / item["source"]).read_text() for item in story["documents"]]
        for text in texts:
            self.assertNotIn("{", haven_app.demo_text(text, {"first_name": "Sam"}, references))

    def test_demo_files_are_seeded_once_and_reset_keeps_owner_changes(self):
        story = self.demo_story()
        zone = haven_app.zoneinfo.ZoneInfo("Europe/Brussels")
        references = haven_app.demo_references(datetime.date(2026, 3, 4))
        files = self.root / "sacred/files"
        (files / "Demo").mkdir(parents=True)
        (files / "Demo/README.txt").write_text("the owner's own file")
        (self.root / "sacred/state/demo-data").mkdir(parents=True)
        manifest = {"anchor": "2026-03-04", "files": {}}
        haven_app.seed_demo_files(story, {"first_name": "Sam"}, references, zone, manifest)
        self.assertNotIn("Demo/README.txt", manifest["files"])
        report = files / "Demo/Co-op/Q4 production report.pdf"
        self.assertTrue(report.read_bytes().startswith(b"%PDF-1.4"))
        self.assertTrue(report.read_bytes().endswith(b"%%EOF\n"))
        self.assertEqual(datetime.datetime.fromtimestamp(report.stat().st_mtime, zone).date(),
                         datetime.date(2026, 2, 14))
        self.assertEqual(report.stat().st_mode & 0o777, 0o660)
        self.assertEqual((files / "Demo/Co-op").stat().st_mode & 0o777, 0o770)
        self.assertTrue((files / "Pictures/Demo/repair-cafe-busy-session.jpg").is_file())
        before = dict(manifest["files"])
        haven_app.seed_demo_files(story, {"first_name": "Sam"}, references, zone, manifest)
        self.assertEqual(manifest["files"], before)

        rota = files / "Demo/Repair Cafe/Volunteer rota.txt"
        rota.write_text("edited by the owner")
        haven_app.remove_demo_files()
        self.assertEqual(rota.read_text(), "edited by the owner")
        self.assertEqual((files / "Demo/README.txt").read_text(), "the owner's own file")
        self.assertFalse((files / "Demo/Co-op").exists())
        self.assertEqual(list((files / "Pictures").iterdir()), [])
        self.assertFalse(haven_app.demo_manifest_path().exists())

    def test_demo_files_are_not_written_through_symbolic_links(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "sacred/files").mkdir(parents=True)
        (self.root / "sacred/files/Demo").symlink_to(outside)
        manifest = {"files": {}}
        when = datetime.datetime(2026, 3, 4, tzinfo=datetime.timezone.utc)
        with self.assertRaisesRegex(haven_app.AppError, "could not open the folder"):
            haven_app.place_demo_file("Demo/Co-op/report.txt", b"demo", when, manifest)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(manifest["files"], {})

    def test_pdf_escapes_text_and_uses_windows_1252(self):
        document = haven_app.pdf_document("# Café (draft)\nPath C:\\temp and 50% off €5")
        self.assertIn(b"(Caf\xe9 \\(draft\\)) Tj", document)
        self.assertIn(b"C:\\\\temp and 50% off \x805", document)
        self.assertIn(b"/Title (Caf\xe9 \\(draft\\))", document)
        xref = int(document.rsplit(b"startxref\n", 1)[1].split()[0])
        self.assertTrue(document[xref:].startswith(b"xref\n"))

    def fake_stalwart(self, objects):
        """A minimal JMAP server; objects maps a type to its stored ids."""
        requests = []

        def request(container, port, method, path, body=None, *, headers=None, limit=None, timeout=60):
            requests.append((path, headers.get("Authorization")))
            if path == "/jmap/session":
                return {"capabilities": {name: {} for name in haven_app.JMAP_USING},
                        "primaryAccounts": {"urn:ietf:params:jmap:mail": "a1"},
                        "apiUrl": "https://mail.test.hvn.nz/jmap/",
                        "uploadUrl": "https://mail.test.hvn.nz/jmap/upload/{accountId}/"}
            if path == "/jmap/upload/a1/":
                self.assertTrue(body.startswith(b"From: ") or b"\r\nFrom: " in body)
                return {"blobId": f"blob{len(requests)}"}
            name, arguments, call = body["methodCalls"][0]
            kind, _, verb = name.partition("/")
            stored = objects.setdefault(kind, [])
            if verb == "get" and kind == "Mailbox":
                result = {"list": [{"id": "in", "role": "inbox"}, {"id": "out", "role": "sent"}]}
            elif verb == "get" and arguments["ids"] is None:
                result = {"list": [{"id": kind.lower(), "isDefault": True}]}
            elif verb == "get":
                result = {"list": [{"id": item} for item in arguments["ids"] if item in stored]}
            else:
                created = {}
                for key, value in (arguments.get("emails") or arguments["create"]).items():
                    stored.append(f"{kind}-{key}")
                    created[key] = {"id": f"{kind}-{key}"}
                result = {"created": created}
            return {"methodResponses": [[name, result, call]]}
        return request, requests

    def test_demo_mail_imports_once_through_a_closed_recovery_window(self):
        story = self.demo_story()
        self.install_record("mail", published=True)
        state = self.root / "sacred/state/mail"
        state.mkdir(parents=True)
        (state / "configured").write_text("configured\n")
        (self.root / "sacred/secrets/mail").mkdir(parents=True)
        recovery = self.root / "sacred/secrets/mail/stalwart.env"
        objects = {}
        request, requests = self.fake_stalwart(objects)
        zone = haven_app.zoneinfo.ZoneInfo("Europe/Brussels")
        references = haven_app.demo_references(datetime.date(2026, 3, 4))
        owner = {"first_name": "Sam", "surname": "Peeters", "authentik_username": "sam"}
        windows = []
        self.enterContext(patch.object(haven_app, "wait_stalwart",
                                       lambda ready: windows.append(recovery.read_text())))
        self.enterContext(patch.object(haven_app, "compose"))
        self.enterContext(patch.object(haven_app, "container_request", request))
        failed = haven_app.seed_demo_mail(story, owner, references, zone, "test.hvn.nz")
        self.assertEqual(failed, 0)
        self.assertEqual(len(objects["Email"]), len(story["messages"]))
        self.assertEqual(len(objects["CalendarEvent"]), len(story["events"]) + len(story["tasks"]))
        self.assertEqual(len(objects["ContactCard"]), len(story["contacts"]))
        self.assertRegex(windows[0], r"^STALWART_RECOVERY_ADMIN=admin:[A-Za-z0-9_-]{40,}\n$")
        self.assertEqual(recovery.read_text(), "")
        password = windows[0].strip().partition(":")[2]
        login = base64.b64decode(requests[0][1].removeprefix("Basic ")).decode()
        self.assertEqual(login, f"sam@test.hvn.nz%admin:{password}")

        requests.clear()
        self.assertEqual(haven_app.seed_demo_mail(story, owner, references, zone, "test.hvn.nz"), 0)
        self.assertEqual(len(objects["Email"]), len(story["messages"]))
        self.assertNotIn("/jmap/upload/a1/", [path for path, _ in requests])

    def test_demo_mail_clears_recovery_credential_after_failure(self):
        story = self.demo_story()
        self.install_record("mail", published=True)
        state = self.root / "sacred/state/mail"
        state.mkdir(parents=True)
        (state / "configured").write_text("configured\n")
        (self.root / "sacred/secrets/mail").mkdir(parents=True)
        recovery = self.root / "sacred/secrets/mail/stalwart.env"
        self.enterContext(patch.object(haven_app, "wait_stalwart"))
        compose = self.enterContext(patch.object(haven_app, "compose"))
        self.enterContext(patch.object(haven_app, "container_request",
                                       side_effect=haven_app.AppError("session refused")))
        with self.assertRaisesRegex(haven_app.AppError, "session refused"):
            haven_app.seed_demo_mail(story, {"authentik_username": "sam"}, haven_app.demo_references(
                datetime.date(2026, 3, 4)), haven_app.zoneinfo.ZoneInfo("Europe/Brussels"), "test.hvn.nz")
        self.assertEqual(recovery.read_text(), "")
        self.assertEqual(compose.call_count, 2)

    def immich_library_setup(self):
        (self.root / "sacred/secrets/immich").mkdir(parents=True)
        self.install_record("immich")
        owner = self.root / "owner.json"
        owner.write_text(json.dumps({"external_email": " Owner@Example.org "}))
        configs = []
        config = self.root / "sacred/secrets/immich/immich.json"
        self.enterContext(patch.multiple(haven_app, OWNER=owner, compose=lambda *args: None,
                                         account=lambda app: SimpleNamespace(pw_gid=os.getgid()),
                                         wait_healthy=lambda app, data: configs.append(
                                             json.loads(config.read_text()))))
        return config, configs

    def test_immich_pictures_library_is_created_with_temporary_password_login(self):
        config, configs = self.immich_library_setup()
        calls = []

        def request(container, port, method, path, body=None, *, headers=None):
            calls.append((method, path, body))
            return {"/api/auth/login": {"accessToken": "token", "userId": "owner-id"},
                    "/api/libraries": [] if method == "GET" else {"id": "library-id"}}.get(path)
        record = {"app": "immich"}
        with patch.object(haven_app, "container_request", request):
            haven_app.immich_pictures_library("test.hvn.nz", {}, {"oidc_client_id": "c",
                                              "oidc_client_secret": "s", "admin_password": "pw"}, record)
        self.assertEqual([item["passwordLogin"]["enabled"] for item in configs], [True, False])
        self.assertEqual(json.loads(config.read_text())["library"]["scan"]["cronExpression"], "0 0 * * *")
        self.assertEqual(calls[0][2], {"email": "owner@example.org", "password": "pw"})
        self.assertIn(("POST", "/api/libraries", {"ownerId": "owner-id", "name": "Pictures",
                                                  "importPaths": ["/pictures"], "exclusionPatterns": []}),
                      calls)
        self.assertEqual(calls[-2][:2], ("POST", "/api/libraries/library-id/scan"))
        self.assertEqual(calls[-1][:2], ("POST", "/api/auth/logout"))
        self.assertEqual(record["pictures_library"], "library-id")
        compose = (guest / "apps/immich/compose.yml").read_text()
        self.assertIn('source: "${FILES}/Pictures", target: /pictures, read_only: true', compose)

    def test_immich_password_login_is_disabled_again_after_failure(self):
        config, configs = self.immich_library_setup()
        record = {"app": "immich"}
        with patch.object(haven_app, "container_request", side_effect=haven_app.AppError("login refused")):
            with self.assertRaisesRegex(haven_app.AppError, "login refused"):
                haven_app.immich_pictures_library("test.hvn.nz", {}, {"oidc_client_id": "c",
                                                  "oidc_client_secret": "s", "admin_password": "pw"}, record)
        self.assertFalse(json.loads(config.read_text())["passwordLogin"]["enabled"])
        self.assertNotIn("pictures_library", record)


    def test_immich_password_login_is_disabled_when_enabling_it_fails(self):
        config, _ = self.immich_library_setup()
        calls = []

        def wait_healthy(app, data):
            calls.append(json.loads(config.read_text())["passwordLogin"]["enabled"])
            if len(calls) == 1:
                raise haven_app.AppError("immich did not become healthy")

        with patch.object(haven_app, "wait_healthy", wait_healthy):
            with self.assertRaisesRegex(haven_app.AppError, "did not become healthy"):
                haven_app.immich_pictures_library("test.hvn.nz", {}, {"oidc_client_id": "c",
                                                  "oidc_client_secret": "s", "admin_password": "pw"}, {})
        self.assertEqual(calls, [True, False])
        self.assertFalse(json.loads(config.read_text())["passwordLogin"]["enabled"])

if __name__ == "__main__":
    unittest.main()
