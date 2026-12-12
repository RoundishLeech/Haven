import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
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
            self.assertEqual(haven_app.recipe(app)["upstream"]["container"], f"haven-app-{app}")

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


if __name__ == "__main__":
    unittest.main()
