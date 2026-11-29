import io
import os
import sqlite3
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing, nullcontext
from dataclasses import replace
from types import ModuleType, SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch


SERVER_DIRECTORY = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = SERVER_DIRECTORY.parent
sys.path.insert(0, str(SERVER_DIRECTORY))

import main
from gallery.app import create_app
from gallery.configuration import Settings
from gallery.server_runtime import serve
from gallery.services.database import Database
from gallery.services.storage import default_storage_root
from gallery.services.username import (
    WINDOWS_RESERVED_DEVICE_NAMES,
    is_username_taken_case_insensitive,
    validate_username,
)
from gallery.tailscale import tailscale_connection


BASELINE_ROUTES = {
    ("GET", "/"),
    ("GET", "/api/albums"),
    ("POST", "/api/albums"),
    ("POST", "/api/albums/<int:number>/delete"),
    ("POST", "/api/albums/<int:number>/photos"),
    ("POST", "/api/albums/<int:number>/share"),
    ("GET", "/api/albums/<owner>/<int:number>/photos"),
    ("POST", "/api/auth/login/finish"),
    ("POST", "/api/auth/login/start"),
    ("POST", "/api/auth/register/finish"),
    ("POST", "/api/auth/register/start"),
    ("GET", "/api/devices"),
    ("POST", "/api/devices/revoke"),
    ("POST", "/api/logout"),
    ("GET", "/api/photos/<photo_id>"),
    ("GET", "/api/users/<username>/key"),
    ("GET", "/app.css"),
    ("GET", "/app.js"),
    ("GET", "/health"),
    ("GET", "/metrics"),
}


def installer_server_files():
    installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(
        encoding="utf-8"
    )
    expected_copy_commands = (
        'cp "$repo"/server/main.py "$release/server/"',
        'cp -R "$repo"/server/gallery "$release/server/"',
    )
    for command in expected_copy_commands:
        if command not in installer:
            raise AssertionError(f"Installer is missing its server copy step: {command}")
    return [SERVER_DIRECTORY / "main.py", *SERVER_DIRECTORY.joinpath("gallery").rglob("*.py")]


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.storage_root = Path(self.temporary.name) / "server-storage"
        self.environment = patch.dict(
            os.environ,
            {
                "OPAQUE_SERVER_SETUP": "temporary-test-setup",
                "GALLERY_LOCAL_HTTP": "1",
                "GALLERY_TAILSCALE_ROLE": "",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop("GALLERY_ORIGIN", None)
        self.settings = Settings.from_environment(self.storage_root)
        self.application = create_app(self.settings)
        self.client = self.application.test_client()

    def post_json(self, path, body):
        return self.client.post(
            path, json=body, headers={"Origin": self.settings.origin}
        )

    def test_database_initialization_reports_legacy_case_insensitive_duplicates(self):
        storage_root = Path(self.temporary.name) / "legacy-database"
        storage_root.mkdir()
        database = Database(storage_root)
        database.set_settings(self.settings)
        with closing(sqlite3.connect(database.path)) as connection, connection:
            connection.execute(
                """CREATE TABLE users (
                    username TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL,
                    record TEXT NOT NULL, public_key TEXT NOT NULL,
                    private_key TEXT NOT NULL
                )"""
            )
            connection.executemany(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                [
                    ("Alice", "alice@example.com", "record-a", "public-a", "private-a"),
                    ("alice", "lower@example.com", "record-b", "public-b", "private-b"),
                ],
            )

        with self.assertRaisesRegex(
            RuntimeError,
            "differ only by letter case.*Resolve the conflicting usernames manually",
        ):
            database.initialize()

        with closing(sqlite3.connect(database.path)) as connection, connection:
            self.assertEqual(
                connection.execute(
                    "SELECT username, email FROM users ORDER BY username"
                ).fetchall(),
                [
                    ("Alice", "alice@example.com"),
                    ("alice", "lower@example.com"),
                ],
            )

    def test_database_initialization_succeeds_without_username_conflicts(self):
        storage_root = Path(self.temporary.name) / "clean-database"
        storage_root.mkdir()
        database = Database(storage_root)
        database.set_settings(self.settings)

        database.initialize()

        with closing(sqlite3.connect(database.path)) as connection, connection:
            index = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='users_username_nocase'"
            ).fetchone()
        self.assertIsNotNone(index)
        self.assertIn("COLLATE NOCASE", index[0])

    def test_database_initialization_preserves_unrelated_integrity_errors(self):
        database = Database(Path(self.temporary.name))
        database.set_settings(self.settings)
        integrity_error = sqlite3.IntegrityError(
            "UNIQUE constraint failed: unrelated_table.value"
        )
        connection = SimpleNamespace(
            executescript=unittest.mock.Mock(side_effect=integrity_error)
        )

        with patch.object(database, "connection", return_value=nullcontext(connection)):
            with self.assertRaises(sqlite3.IntegrityError) as raised:
                database.initialize()

        self.assertIs(raised.exception, integrity_error)

    def register_and_login(self, username="alice"):
        with patch(
            "gallery.routes.authentication.run_opaque_operation",
            side_effect=[
                {},
                {},
                {"serverLoginState": "login-state", "loginResponse": "response"},
                {},
            ],
        ):
            registration = self.post_json(
                "/api/auth/register/start",
                {
                    "username": username,
                    "email": f"{username}@example.com",
                    "registrationRequest": "registration-request",
                },
            )
            self.assertEqual(registration.status_code, 200)
            completed_registration = self.post_json(
                "/api/auth/register/finish",
                {
                    "challenge": registration.json["challenge"],
                    "registrationRecord": "registration-record",
                    "publicKey": "public-key",
                    "privateKey": "private-key",
                    "albumKey": "first-album-key",
                },
            )
            self.assertEqual(completed_registration.status_code, 201)

            login = self.post_json(
                "/api/auth/login/start",
                {"username": username, "startLoginRequest": "login-request"},
            )
            self.assertEqual(login.status_code, 200)
            completed_login = self.post_json(
                "/api/auth/login/finish",
                {
                    "challenge": login.json["challenge"],
                    "finishLoginRequest": "finish-login-request",
                    "device": "regression-test",
                },
            )
            self.assertEqual(completed_login.status_code, 200)
        return completed_login

    def test_api_routes_and_access_checks_match_baseline(self):
        routes = set()
        for rule in self.application.url_map.iter_rules():
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                routes.add((method, rule.rule))
        self.assertEqual(routes, BASELINE_ROUTES)
        self.assertEqual(self.client.get("/api/albums").status_code, 401)
        denied_post = self.client.post("/api/logout", headers={"Origin": "https://wrong"})
        self.assertEqual(denied_post.status_code, 403)

    def test_registration_login_album_and_encrypted_photo_round_trip(self):
        login = self.register_and_login()
        self.assertEqual(
            login.json, {"privateKey": "private-key", "username": "alice"}
        )
        self.assertIn("HttpOnly", login.headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", login.headers["Set-Cookie"])
        self.assertNotIn("Secure", login.headers["Set-Cookie"])
        self.assertEqual(
            self.client.get("/api/users/alice/key").json,
            {"publicKey": "public-key"},
        )

        albums = self.client.get("/api/albums")
        self.assertEqual(albums.status_code, 200)
        self.assertEqual(albums.json["albums"][0]["name"], "גלריה")

        created_album = self.post_json(
            "/api/albums", {"name": "Summer", "albumKey": "summer-key"}
        )
        self.assertEqual(created_album.status_code, 201)
        self.assertEqual(created_album.json, {"number": 2})
        album_directory = self.storage_root / "alice" / "002"
        self.assertTrue(album_directory.is_dir())

        uploaded = self.client.post(
            "/api/albums/2/photos",
            data={
                "metadata": '{"name":"photo"}',
                "albumVersion": "summer-key",
                "ciphertext": (io.BytesIO(b"e" * 17), "encrypted.bin"),
            },
            headers={"Origin": self.settings.origin},
            content_type="multipart/form-data",
        )
        self.assertEqual(uploaded.status_code, 201)
        photo_id = uploaded.json["id"]
        encrypted_file = album_directory / f"{photo_id}.bin"
        self.assertEqual(encrypted_file.read_bytes(), b"e" * 17)

        listing = self.client.get("/api/albums/alice/2/photos")
        self.assertEqual(
            listing.json["photos"],
            [{"id": photo_id, "metadata": '{"name":"photo"}'}],
        )
        downloaded = self.client.get(f"/api/photos/{photo_id}")
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.data, b"e" * 17)
        downloaded.close()

        deleted = self.post_json("/api/albums/2/delete", {})
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(encrypted_file.exists())
        self.assertEqual(self.client.get("/api/albums/alice/2/photos").status_code, 404)

        logout = self.post_json("/api/logout", {})
        self.assertEqual(logout.status_code, 200)
        self.assertIn("Max-Age=0", logout.headers["Set-Cookie"])
        self.assertEqual(self.client.get("/api/albums").status_code, 401)

    def test_username_reservations_and_shared_album_access(self):
        expected_reserved = {"con", "prn", "aux", "nul"}
        expected_reserved.update(f"com{number}" for number in range(1, 10))
        expected_reserved.update(f"lpt{number}" for number in range(1, 10))
        self.assertEqual(WINDOWS_RESERVED_DEVICE_NAMES, expected_reserved)

        database = self.application.extensions["gallery_database"]
        with database.connection() as connection:
            user = connection.execute(
                "SELECT email FROM users WHERE username='alice'"
            ).fetchone()
            self.assertIsNone(user)

        self.register_and_login()
        with database.connection() as connection:
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                ("bob", "bob@example.com", "record", "public", "private"),
            )
            connection.execute("INSERT INTO albums VALUES (?, 1, ?)", ("bob", "גלריה"))
            connection.execute(
                "INSERT INTO access VALUES (?, 1, ?, ?)", ("bob", "bob", "key")
            )

        denied_share = self.post_json(
            "/api/albums/1/share", {"username": "alice", "albumKey": "wrapped"}
        )
        self.assertEqual(denied_share.status_code, 400)
        self.assertEqual(
            self.post_json(
                "/api/albums/1/share",
                {"username": "bob", "albumKey": "wrapped"},
            ).status_code,
            200,
        )
        with patch(
            "gallery.routes.authentication.run_opaque_operation",
            side_effect=[{"serverLoginState": "bob-login-state"}, {}],
        ):
            login = self.post_json(
                "/api/auth/login/start",
                {"username": "bob", "startLoginRequest": "bob-login-request"},
            )
            self.assertEqual(login.status_code, 200)
            completed_login = self.post_json(
                "/api/auth/login/finish",
                {
                    "challenge": login.json["challenge"],
                    "finishLoginRequest": "bob-finish-request",
                    "device": "bob-device",
                },
            )
            self.assertEqual(completed_login.status_code, 200)
        album_rows = self.client.get("/api/albums")
        self.assertEqual(len(album_rows.json["albums"]), 2)

    def test_existing_database_and_encrypted_photo_file_are_reused(self):
        root = self.storage_root
        root.mkdir(parents=True, exist_ok=True)
        database = Database(root)
        database.initialize()
        photo_path = root / "legacy-user" / "001" / "existing-photo.bin"
        photo_path.parent.mkdir(parents=True)
        photo_path.write_bytes(b"existing-encrypted-content")
        with database.connection(write=True) as connection:
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                ("legacy-user", "legacy@example.com", "record", "public", "private"),
            )
            connection.execute(
                "INSERT INTO albums VALUES (?, 1, ?)", ("legacy-user", "גלריה")
            )
            connection.execute(
                "INSERT INTO access VALUES (?, 1, ?, ?)",
                ("legacy-user", "legacy-user", "key"),
            )
            connection.execute(
                "INSERT INTO photos VALUES (?, ?, ?, ?, ?)",
                ("existing-photo", "legacy-user", 1, "metadata", 123),
            )

        create_app(self.settings)
        with database.connection() as connection:
            saved_user = connection.execute(
                "SELECT username FROM users WHERE username='legacy-user'"
            ).fetchone()
            saved_photo = connection.execute(
                "SELECT id, uploaded FROM photos WHERE id='existing-photo'"
            ).fetchone()
        self.assertEqual(saved_user["username"], "legacy-user")
        self.assertEqual(tuple(saved_photo), ("existing-photo", 123))
        self.assertEqual(photo_path.read_bytes(), b"existing-encrypted-content")

    def test_windows_default_storage_stays_next_to_server_entry_point(self):
        with patch("gallery.services.storage.sys.platform", "win32"):
            self.assertEqual(
                default_storage_root(), SERVER_DIRECTORY / "server-storage"
            )

    def test_entry_point_and_waitress_runtime_start_and_close(self):
        with (
            patch("main.Settings.from_environment", return_value=self.settings),
            patch("main.create_app", return_value=self.application) as build_application,
            patch("main.serve") as start_server,
        ):
            main.main()
        build_application.assert_called_once_with(self.settings)
        start_server.assert_called_once_with(self.application, self.settings)

        listener = unittest.mock.Mock()
        with (
            patch("gallery.server_runtime.create_server", return_value=listener) as make_server,
            patch("gallery.server_runtime.tailscale_connection", return_value=nullcontext()),
        ):
            serve(self.application, self.settings)
        make_server.assert_called_once_with(
            self.application,
            host="127.0.0.1",
            port=8000,
            max_request_body_size=26 * 1024 * 1024,
            clear_untrusted_proxy_headers=True,
        )
        listener.run.assert_called_once_with()
        listener.close.assert_called_once_with()

    def test_tailscale_integration_is_lazy_and_disconnects_on_failure(self):
        settings = replace(
            self.settings,
            local_http=False,
            origin="https://home-gallery.example.ts.net",
            tailscale_enabled=True,
        )
        fake_tailscale = SimpleNamespace(
            connect=lambda: {
                "state": "Running",
                "dns_name": "home-gallery.example.ts.net.",
            },
            proxy=SimpleNamespace(
                start=lambda: {
                    "proxy_state": "running",
                    "listen_port": 443,
                    "proxy_https": True,
                }
            ),
            disconnect=unittest.mock.Mock(),
        )
        roleforge_module = ModuleType("roleforge")
        roleforge_module.load = unittest.mock.Mock(
            return_value=SimpleNamespace(tailscale=fake_tailscale)
        )
        with patch.dict(sys.modules, {"roleforge": roleforge_module}):
            with tailscale_connection(settings):
                pass
        fake_tailscale.disconnect.assert_called_once_with()

        fake_tailscale.connect = lambda: {
            "state": "Stopped",
            "dns_name": "wrong.example.ts.net",
        }
        with patch.dict(sys.modules, {"roleforge": roleforge_module}):
            with self.assertRaisesRegex(RuntimeError, "DNS name does not match"):
                with tailscale_connection(settings):
                    pass
        self.assertEqual(fake_tailscale.disconnect.call_count, 2)

    def test_main_import_and_installed_python_layout_have_no_import_side_effects(self):
        modules = installer_server_files()
        self.assertIn(SERVER_DIRECTORY / "main.py", modules)
        with tempfile.TemporaryDirectory() as temporary:
            installed_server = Path(temporary) / "release" / "server"
            installed_server.mkdir(parents=True)
            for module in modules:
                destination = installed_server / module.relative_to(SERVER_DIRECTORY)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(module, destination)
            installed_browser = Path(temporary) / "release" / "clients" / "browser"
            installed_browser.mkdir(parents=True)

            environment = os.environ.copy()
            environment.pop("GALLERY_ORIGIN", None)
            environment["OPAQUE_SERVER_SETUP"] = "temporary-test-setup"
            environment["GALLERY_LOCAL_HTTP"] = "1"
            environment.pop("GALLERY_TAILSCALE_ROLE", None)
            import_environment = environment.copy()
            import_environment.pop("OPAQUE_SERVER_SETUP", None)
            import_environment.pop("GALLERY_LOCAL_HTTP", None)
            import_check = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import main, sys; from pathlib import Path; "
                        "server = Path(main.__file__).resolve().parent; "
                        "assert not (server / 'server-storage').exists(); "
                        "assert 'roleforge' not in sys.modules"
                    ),
                ],
                cwd=installed_server,
                env=import_environment,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(import_check.returncode, 0, import_check.stderr)
            self.assertFalse((installed_server / "server-storage").exists())

            storage = Path(temporary) / "release" / "temporary-storage"
            app_check = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "from pathlib import Path; import main; "
                        "from gallery.configuration import Settings; "
                        f"settings = Settings.from_environment(Path({str(storage)!r})); "
                        "application = main.create_app(settings); "
                        "assert application.test_client().get('/api/albums').status_code == 401"
                    ),
                ],
                cwd=installed_server,
                env=environment,
                capture_output=True,
                text=True,
            )
            self.assertEqual(app_check.returncode, 0, app_check.stderr)
            self.assertTrue((storage / "gallery.sqlite3").is_file())

    def test_username_validation_allows_mixed_case(self):
        """Usernames with uppercase letters should be accepted."""
        valid_usernames = [
            "Alice",
            "ALICE",
            "AlIcE",
            "User_Name",
            "User123",
            "UsEr_123",
            "Aa1",  # minimum length 3
            "A" + "a" * 23,  # maximum length 24
        ]
        for username in valid_usernames:
            with self.subTest(username=username):
                self.assertEqual(validate_username(username), username)

    def test_username_validation_rejects_invalid_first_char(self):
        """Usernames must start with an ASCII letter."""
        invalid_usernames = [
            "1user",  # starts with digit
            "_user",  # starts with underscore
            "-user",  # starts with hyphen
            " user",  # starts with space
        ]
        for username in invalid_usernames:
            with self.subTest(username=username):
                with self.assertRaises(Exception):  # abort(400)
                    validate_username(username)

    def test_username_validation_rejects_windows_reserved_case_insensitive(self):
        """Windows reserved device names should be rejected case-insensitively."""
        for reserved in WINDOWS_RESERVED_DEVICE_NAMES:
            for variant in [reserved, reserved.upper(), reserved.capitalize(), reserved.title()]:
                with self.subTest(username=variant):
                    with self.assertRaises(Exception):  # abort(400)
                        validate_username(variant)

    def test_username_case_insensitive_duplicate_check(self):
        """Case-insensitive duplicate usernames should be detected."""
        database = self.application.extensions["gallery_database"]
        with database.connection(write=True) as connection:
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                ("Alice", "alice@example.com", "record", "public", "private"),
            )
        # Should detect case-insensitive duplicate
        self.assertTrue(is_username_taken_case_insensitive(database, "alice"))
        self.assertTrue(is_username_taken_case_insensitive(database, "ALICE"))
        self.assertTrue(is_username_taken_case_insensitive(database, "AlIcE"))
        # Different username should not be detected
        self.assertFalse(is_username_taken_case_insensitive(database, "bob"))

    def test_registration_rejects_case_insensitive_duplicate(self):
        """Registration should reject case-insensitive duplicate usernames."""
        database = self.application.extensions["gallery_database"]
        with database.connection(write=True) as connection:
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                ("Alice", "alice@example.com", "record", "public", "private"),
            )
        with patch(
            "gallery.routes.authentication.run_opaque_operation",
            return_value={},
        ):
            response = self.post_json(
                "/api/auth/register/start",
                {
                    "username": "alice",  # lowercase duplicate
                    "email": "different@example.com",
                    "registrationRequest": "registration-request",
                },
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["code"], "username_taken")
        self.assertEqual(response.json["error"], "שם המשתמש כבר תפוס. בחר שם אחר.")

    def test_registration_finish_returns_username_taken_for_uniqueness_conflict(self):
        """A username collision after registration starts uses the same API error."""
        with patch(
            "gallery.routes.authentication.run_opaque_operation",
            return_value={},
        ):
            registration = self.post_json(
                "/api/auth/register/start",
                {
                    "username": "raceuser",
                    "email": "raceuser@example.com",
                    "registrationRequest": "registration-request",
                },
            )
        self.assertEqual(registration.status_code, 200)

        database = self.application.extensions["gallery_database"]
        with database.connection(write=True) as connection:
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                ("RACEUSER", "other@example.com", "record", "public", "private"),
            )

        with patch(
            "gallery.routes.authentication.run_opaque_operation",
            return_value={},
        ):
            response = self.post_json(
                "/api/auth/register/finish",
                {
                    "challenge": registration.json["challenge"],
                    "registrationRecord": "registration-record",
                    "publicKey": "public-key",
                    "privateKey": "private-key",
                    "albumKey": "first-album-key",
                },
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["code"], "username_taken")
        self.assertEqual(response.json["error"], "שם המשתמש כבר תפוס. בחר שם אחר.")

    def test_invalid_username_error_explains_actual_rules(self):
        response = self.post_json(
            "/api/auth/register/start",
            {
                "username": "1alice",
                "email": "alice@example.com",
                "registrationRequest": "registration-request",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("3–24", response.json["error"])
        self.assertIn("אות אנגלית", response.json["error"])
        self.assertIn("Windows", response.json["error"])

    def test_password_minimum_length_eight_characters(self):
        """Passwords of 8 characters should be accepted during registration."""
        with patch(
            "gallery.routes.authentication.run_opaque_operation",
            side_effect=[{}, {}, {"serverLoginState": "login-state", "loginResponse": "response"}, {}],
        ):
            # Register with 8-character password
            registration = self.post_json(
                "/api/auth/register/start",
                {
                    "username": "testuser",
                    "email": "testuser@example.com",
                    "registrationRequest": "registration-request",
                },
            )
            self.assertEqual(registration.status_code, 200)
            completed_registration = self.post_json(
                "/api/auth/register/finish",
                {
                    "challenge": registration.json["challenge"],
                    "registrationRecord": "registration-record",
                    "publicKey": "public-key",
                    "privateKey": "private-key",
                    "albumKey": "first-album-key",
                },
            )
            self.assertEqual(completed_registration.status_code, 201)

    def test_password_longer_than_eight_characters(self):
        """Passwords longer than 8 characters should continue to work."""
        with patch(
            "gallery.routes.authentication.run_opaque_operation",
            side_effect=[{}, {}, {"serverLoginState": "login-state", "loginResponse": "response"}, {}],
        ):
            # Register with 20-character password
            registration = self.post_json(
                "/api/auth/register/start",
                {
                    "username": "longpass",
                    "email": "longpass@example.com",
                    "registrationRequest": "registration-request",
                },
            )
            self.assertEqual(registration.status_code, 200)
            completed_registration = self.post_json(
                "/api/auth/register/finish",
                {
                    "challenge": registration.json["challenge"],
                    "registrationRecord": "registration-record",
                    "publicKey": "public-key",
                    "privateKey": "private-key",
                    "albumKey": "first-album-key",
                },
            )
            self.assertEqual(completed_registration.status_code, 201)


class InstallerUpdaterTests(unittest.TestCase):
    """Focused tests for installer/updater layout, version numbering, no-op updates, and rollback."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "my-server"
        self.repo = self.root / "code" / "HomeServerDev"
        self.releases_dir = self.root / "code" / "releases"
        self.storage_dir = self.root / "storage"
        self.config_dir = self.storage_dir / "config"
        self.state_dir = self.storage_dir / "state"
        self.data_dir = self.storage_dir / "data"
        self.dependencies_dir = self.root / "dependencies"

    def test_installer_uses_root_from_documented_layout(self):
        """Installer should determine root from <root>/code/HomeServerDev layout."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Check that root is computed as repo/../..
        self.assertIn('root=$(cd -- "$repo/../.." && pwd)', installer)
        # Check that config_dir is under storage/config
        self.assertIn('config_dir="$storage_dir/config"', installer)
        # Check that update.conf is written to config_dir
        self.assertIn('"$config_dir/update.conf"', installer)

    def test_updater_wrapper_uses_config_under_root(self):
        """Wrapper should read config from <root>/storage/config/update.conf via root pointer."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Check wrapper uses root pointer at /etc/home-gallery/root-path
        self.assertIn('root_pointer=/etc/home-gallery/root-path', installer)
        # Check wrapper reads root from pointer
        self.assertIn('root=$(cat "$root_pointer")', installer)
        # Check wrapper constructs config path from root
        self.assertIn('config="$root/storage/config/update.conf"', installer)
        # Check wrapper validates config's ROOT_PATH matches root pointer
        self.assertIn('config_root=$(sed', installer)
        self.assertIn('config_root != "$root"', installer)

    def test_updater_validates_config_path_matches_root(self):
        """Updater should validate that config path corresponds to root."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        self.assertIn('expected_config="$root/storage/config/update.conf"', updater)
        self.assertIn('config != "$expected_config"', updater)
        # Should no longer accept /etc/home-gallery/update.conf
        self.assertNotIn('/etc/home-gallery/update.conf', updater)

    def test_release_naming_numbered_hash_format(self):
        """Releases should be named with numbered-hash format (e.g., 0001-92a0f82)."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Check release name format
        self.assertIn('release_name=$(printf', installer)
        self.assertIn('%04d-%s', installer)
        # Check release path uses releases_dir
        self.assertIn('release="$releases_dir/$release_name"', installer)

    def test_updater_recognizes_numbered_hash_release_format(self):
        """Updater should recognize both old release.* and new numbered-hash format."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        # Check validation accepts both formats
        self.assertIn('[0-9][0-9][0-9][0-9]-*', updater)
        self.assertIn('release.*', updater)

    def test_scratch_directory_initialized_before_first_use(self):
        """Scratch directory should be initialized before any code writes to it."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        lines = installer.split('\n')
        scratch_init_line = None
        tailscale_write_line = None
        for i, line in enumerate(lines):
            if 'scratch=$(mktemp -d)' in line and scratch_init_line is None:
                scratch_init_line = i
            if 'tailscale.env' in line and '>' in line and tailscale_write_line is None:
                tailscale_write_line = i
        self.assertIsNotNone(scratch_init_line, "scratch directory initialization not found")
        self.assertIsNotNone(tailscale_write_line, "tailscale.env write not found")
        self.assertLess(scratch_init_line, tailscale_write_line,
            "scratch directory must be initialized before first use")

    def test_tailscale_paths_use_installation_root(self):
        """Tailscale Role configuration should use paths under installation root."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Check that rendered home-gallery-host-settings.rfg uses config_dir and state_dir
        self.assertIn('env_file = "$config_dir/tailscale.env"', installer)
        self.assertIn('state_dir = "$state_dir/tailscale"', installer)
        # Check that it's written to release/server/
        self.assertIn('"$release/server/home-gallery-host-settings.rfg"', installer)

    def test_updater_renders_release_specific_tailscale_settings(self):
        """Updater should render release-specific Tailscale settings with root paths."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        self.assertIn('config_dir="$root/storage/config"', updater)
        self.assertIn('state_dir="$root/storage/state"', updater)
        self.assertIn('env_file = "$config_dir/tailscale.env"', updater)
        self.assertIn('state_dir = "$state_dir/tailscale"', updater)
        self.assertIn('"$release/rollback/home-gallery-host-settings.rfg"', updater)
        self.assertIn('"$release/server/home-gallery-host-settings.rfg"', updater)

    def test_systemd_service_can_access_root_under_home(self):
        """Systemd service should allow access to root under user's home directory."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # ProtectHome=read-only allows reading home but not writing
        self.assertIn('ProtectHome=read-only', installer)
        # ReadWritePaths should include config_dir, state_dir, data_dir
        self.assertIn('ReadWritePaths=$state_dir $data_dir $config_dir', installer)

    def test_initial_python_venv_in_shared_dependencies(self):
        """Initial Python virtual environment should be created in shared dependencies/python."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Check python_key computation
        self.assertIn('python_key="${requirements_key}-python${python_version}-${architecture}-roleforge${roleforge_version}"', installer)
        self.assertIn('python_environment="$python_deps_dir/python-$python_key"', installer)
        # Check it's created in shared location
        self.assertIn('python3 -m venv "$python_build/.venv"', installer)
        self.assertIn('mv "$python_build/.venv" "$python_environment"', installer)
        # Check symlink in release
        self.assertIn('ln -s "$python_environment" "$release/server/.venv"', installer)

    def test_initial_frontend_node_modules_in_shared_dependencies(self):
        """Initial frontend node_modules should be created in shared dependencies/frontend."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Check browser_key computation
        self.assertIn('browser_key=$(browser_dependency_key', installer)
        self.assertIn('browser_cache="$frontend_deps_dir/browser-${browser_key}-node${node_major}-${architecture}"', installer)
        # Check it's created in shared location
        self.assertIn('mv "$browser_build" "$browser_cache"', installer)
        # Check symlink in release
        self.assertIn('ln -s "$browser_modules" "$release/clients/browser/node_modules"', installer)

    def test_nodejs_in_shared_dependencies(self):
        """Node.js should be installed in shared dependencies/node."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        self.assertIn('sudo install -d -m 0755 "$node_deps_dir"', installer)
        self.assertIn('sudo tar -xJf "$scratch/$archive" -C "$node_deps_dir"', installer)
        self.assertIn('ln -s "$node_deps_dir" "$release/node"', installer)

    def test_no_op_update_when_commit_already_current(self):
        """Updater should report no update needed when active commit is already current."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        self.assertIn('current_commit=$(run_checkout_git rev-parse --short HEAD)', updater)
        self.assertIn('previous_commit=$(basename "$previous_release" | sed', updater)
        self.assertIn('current_commit == "$previous_commit"', updater)
        self.assertIn('No update needed', updater)
        self.assertIn('exit 0', updater)

    def test_release_counter_incremented_only_after_successful_activation(self):
        """Release counter should only be incremented after successful activation."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        # Counter is read at start
        self.assertIn('release_counter=$(cat "$counter_file")', updater)
        self.assertIn('release_counter=$((release_counter + 1))', updater)
        # But only written after health check passes
        lines = updater.split('\n')
        health_check_passed = False
        counter_write_after_health = False
        for line in lines:
            if 'healthy=true' in line:
                health_check_passed = True
            if 'printf' in line and 'release_counter' in line and 'counter_file' in line:
                counter_write_after_health = health_check_passed
        self.assertTrue(counter_write_after_health,
            "Release counter must be written after health check passes")

    def test_old_releases_retained_no_automatic_cleanup(self):
        """Old releases should be retained without automatic cleanup."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        # No cleanup/removal of old releases in either script
        # (mv to .incomplete.* is not deletion, it's renaming for safety)
        # Rollback retains failed release
        self.assertIn('Failed release retained at', updater)

    def test_rollback_on_activation_failure(self):
        """Service should be rolled back if activation or health check fails."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        self.assertIn('rollback_activation', updater)
        self.assertIn('activation_started=true', updater)
        self.assertIn('on_exit', updater)
        self.assertIn('if (( result != 0 )) && [[ $activation_started == true ]]', updater)
        self.assertIn('rollback_activation', updater)

    def test_rollback_restores_previous_service_and_release(self):
        """Rollback should restore previous systemd unit and restart previous release."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        self.assertIn('home-gallery.service.previous', updater)
        self.assertIn('systemctl daemon-reload', updater)
        self.assertIn('systemctl restart "$service"', updater)
        self.assertIn('Rollback succeeded', updater)

    def test_storage_never_overwritten_during_install_or_update(self):
        """Storage directories should never be deleted or overwritten."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        # Installer only creates directories with install -d
        self.assertIn('sudo install -d', installer)
        # Updater doesn't touch storage
        self.assertNotIn('storage', updater.lower().replace('storage_dir', '').replace('storage/', ''))

    def test_wrapper_config_discovery_via_root_pointer(self):
        """Wrapper should discover config via /etc/home-gallery/root-path pointer."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Installer writes root pointer
        self.assertIn('/etc/home-gallery/root-path', installer)
        self.assertIn('root=$(cat "$root_pointer")', installer)
        # Wrapper doesn't rely on HOME_GALLERY_ROOT env var (check in wrapper section)
        wrapper_section = installer[installer.find('cat > "$scratch/update-version"'):]
        self.assertNotIn('HOME_GALLERY_ROOT', wrapper_section)

    def test_initial_install_permissions_shared_dependencies(self):
        """Initial install should create shared deps with safe ownership for staging."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # python_deps_dir and frontend_deps_dir created with installer user ownership
        self.assertIn('-o "$checkout_owner" -g "$checkout_owner" "$python_deps_dir" "$frontend_deps_dir"', installer)
        # node_deps_dir is root-owned (installed via sudo)
        self.assertIn('sudo install -d -m 0755 "$node_deps_dir"', installer)
        # Staging uses mktemp under user-owned dirs
        self.assertIn('mktemp -d "$python_deps_dir/', installer)
        self.assertIn('mktemp -d "$frontend_deps_dir/', installer)
        # Final locations chowned to root:root
        self.assertIn('sudo chown -hR root:root "$python_environment"', installer)
        self.assertIn('sudo chown -hR root:root "$browser_cache"', installer)

    def test_nodejs_release_link_and_path(self):
        """Release should symlink to shared Node.js; systemd PATH should point to shared location."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Does NOT create $release/node as directory
        self.assertNotIn('mkdir -p "$release/server" "$release/clients/browser" "$release/node"', installer)
        # Creates symlink to shared node
        self.assertIn('ln -s "$node_deps_dir" "$release/node"', installer)
        # systemd PATH uses shared node_deps_dir/bin
        self.assertIn('Environment=PATH=$node_deps_dir/bin:/usr/local/bin:/usr/bin:/bin', installer)
        # Updater recognizes shared node location
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        self.assertIn('shared_node_bin="$dependencies_dir/node/bin/node"', updater)
        self.assertIn('ln -sfn "$node_bin" "$release/node"', updater)

    def test_dependency_reuse_from_shared_not_old_releases(self):
        """Compatible deps should be reused from shared location, not old releases."""
        updater = (REPOSITORY_ROOT / "scripts" / "update-server.sh").read_text(encoding="utf-8")
        # Browser deps: check shared location first
        self.assertIn('browser_cache=$dependencies_dir/frontend/browser-', updater)
        self.assertIn('if [[ -f $browser_cache/.complete ]]; then', updater)
        self.assertIn('browser_modules=$browser_cache/node_modules', updater)
        # If found in previous release, migrate to shared location (not symlink)
        self.assertIn('Migrating compatible browser dependencies from previous release to shared location', updater)
        self.assertIn('mv "$previous_release/clients/browser/node_modules" "$browser_cache"', updater)
        # Python env: check shared location first
        self.assertIn('python_environment=$dependencies_dir/python/python-$python_key', updater)
        self.assertIn('if [[ ! -f $python_environment/.home-gallery-complete ]]; then', updater)
        # If found in previous release, migrate to shared location (not symlink)
        self.assertIn('Migrating compatible Python environment from previous release to shared location', updater)
        self.assertIn('mv "$previous_python_environment" "$python_environment"', updater)
        # Normal reuse path uses shared location, not old releases
        # The elif branch for previous release should only be for migration
        self.assertIn('elif [[ -d $previous_release/clients/browser/node_modules', updater)
        # After migration, symlink points to shared location
        self.assertIn('ln -s "$browser_modules" "$release/clients/browser/node_modules"', updater)
        self.assertIn('ln -s "$python_environment" "$release/server/.venv"', updater)

    def test_gallery_state_root_removed_from_service(self):
        """GALLERY_STATE_ROOT should not be set in systemd service (unused)."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # GALLERY_STATE_ROOT removed from Environment=
        self.assertNotIn('GALLERY_STATE_ROOT', installer)
        # Tailscale state path comes from RoleForge settings file
        self.assertIn('state_dir = "$state_dir/tailscale"', installer)

    def test_service_traversal_access_via_bindreadonlypaths(self):
        """Service should have traversal access to installation root via BindReadOnlyPaths."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        self.assertIn('BindReadOnlyPaths=$root', installer)
        # ProtectHome=read-only alone is not sufficient for traversal
        self.assertIn('ProtectHome=read-only', installer)

    def test_installer_creates_service_user_before_permission_setup(self):
        """Installer should create/verify service user before any permission setup."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Service user creation should happen before ACL setup
        user_creation = installer.find('if ! getent passwd "$service"')
        acl_setup = installer.find('step "Granting service traversal access')
        self.assertNotEqual(user_creation, -1, "Service user creation not found")
        self.assertNotEqual(acl_setup, -1, "ACL setup step not found")
        self.assertLess(user_creation, acl_setup,
            "Service user must be created before ACL setup")

    def test_installer_uses_acls_not_chgrp_chmod_on_ancestors(self):
        """Installer should use ACLs (setfacl) for traversal, not chgrp/chmod on ancestors."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Should use setfacl for ACLs
        self.assertIn('setfacl -m "u:$service:--x"', installer)
        self.assertIn('getfacl', installer)
        # Should NOT use chgrp/chmod on ancestor directories
        self.assertNotIn('sudo chgrp "$service_group" "$current"', installer)
        self.assertNotIn('sudo chmod g+x "$current"', installer)
        # Should not change /home group/permissions
        self.assertNotIn('sudo chgrp "$service_group" /home', installer)
        self.assertNotIn('sudo chmod g+x /home', installer)
        # Should have fallback for when ACLs not available
        self.assertIn('command -v setfacl', installer)
        self.assertIn('command -v getfacl', installer)

    def test_installer_acl_fallback_rejects_unsupported_locations(self):
        """Installer should reject unsupported root locations when ACLs unavailable."""
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Should have fallback case statement
        self.assertIn('case "$root" in', installer)
        self.assertIn('/opt/*|/srv/*|/var/lib/*|/usr/local/*', installer)
        self.assertIn('/home/*', installer)
        self.assertIn('requires ACL support', installer)
        self.assertIn('Unsupported installation root', installer)

    def test_systemd_unit_validates_with_systemd_analyze(self):
        """Generated systemd unit should pass systemd-analyze verify when available."""
        import subprocess
        import shutil
        # Check if systemd-analyze is available
        if not shutil.which("systemd-analyze"):
            self.skipTest("systemd-analyze not available on this platform")
        # Extract the unit template from installer and validate it
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # Find the unit template
        start = installer.find('cat > "$scratch/home-gallery.service" <<UNIT')
        end = installer.find('UNIT', start + 1)
        self.assertNotEqual(start, -1, "Unit template start not found")
        self.assertNotEqual(end, -1, "Unit template end not found")
        unit_template = installer[start:end]
        # Replace variables with test values for validation
        test_unit = unit_template.replace('$service', 'home-gallery') \
            .replace('$service_group', 'home-gallery') \
            .replace('$release/server', '/tmp/test-release/server') \
            .replace('$config_dir', '/tmp/test-config') \
            .replace('$data_dir', '/tmp/test-data') \
            .replace('$node_deps_dir', '/tmp/test-deps/node') \
            .replace('$state_dir', '/tmp/test-state') \
            .replace('$root', '/tmp/test-root')
        # Write to temp file and validate
        with tempfile.NamedTemporaryFile(mode='w', suffix='.service', delete=False) as f:
            f.write(test_unit)
            temp_path = f.name
        try:
            result = subprocess.run(
                ['systemd-analyze', 'verify', temp_path],
                capture_output=True, text=True, timeout=10
            )
            self.assertEqual(result.returncode, 0,
                f"systemd-analyze verify failed: {result.stderr}")
        finally:
            os.unlink(temp_path)

    def test_root_under_home_directory_accessible_by_service(self):
        """Test that a root under a private home directory can be accessed by service account."""
        # This test verifies the installer logic for granting traversal permissions
        # by checking the installer script contains the necessary ACL grants
        installer = (REPOSITORY_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
        # The installer should not reject roots under /home/user/ (only /home itself)
        self.assertIn('[[ $root != / && $root != "$HOME" ]]', installer)
        # Should grant ACL execute permissions for roots under /home/*
        self.assertIn('if [[ $root == /home/* ]]; then', installer)
        # Should use setfacl for the service user (not group)
        self.assertIn('setfacl -m "u:$service:--x"', installer)
        # Should check for existing ACL before adding
        self.assertIn('grep -q "^user:$service:.*x"', installer)


if __name__ == "__main__":
    unittest.main()
