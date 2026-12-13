import importlib.util
import json
import shutil
import subprocess
import tarfile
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

    def reset_layout(self):
        scripts = self.root / "scripts"
        (scripts / "apps/filestash").mkdir(parents=True)
        (scripts / "apps/filestash/recipe.json").write_text("old")
        (scripts / "haven-app.py").write_text("old")
        for app in haven_app.APPS:
            for kind in ("state", "secrets"):
                (self.root / "sacred" / kind / app / "data").mkdir(parents=True)
        (self.root / "sacred/secrets/openwebui/openrouter-api-key").write_text("key")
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
            self.assertEqual(list((self.root / "sacred/state" / app).iterdir()), [])
        self.assertEqual([path.name for path in (self.root / "sacred/secrets/openwebui").iterdir()],
                         ["openrouter-api-key"])
        self.assertEqual((self.root / "sacred/files/photos/keep.jpg").read_text(), "photo")
        self.assertEqual((scripts / "haven-app.py").read_bytes(), (guest / "haven-app.py").read_bytes())
        self.assertEqual(sorted(path.name for path in (scripts / "apps").iterdir()), sorted(haven_app.APPS))
        self.assertEqual(sorted(path.name for path in scripts.iterdir()), ["apps", "haven-app.py"])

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


if __name__ == "__main__":
    unittest.main()
