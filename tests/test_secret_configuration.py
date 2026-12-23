"""Only synthetic variables and temporary config files, never the workstation's .env."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pydantic import ValidationError


DB = {
    "DB_SERVER": "db.invalid", "DB_USER": "example", "DB_NAME": "example",
    "DB_PASSWORD": "marker-for-DB;with}symbols",
}


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.file = Path(self.directory.name, "settings.env")
        self.file.write_text("", encoding="utf-8")
        env = patch.dict(os.environ, {**DB, "FARO_ENV_FILE": str(self.file)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        from app.core import config
        self.config = config

    def test_redaction_in_repr_serialization_and_validation_errors(self):
        keys = ("SESSION_SECRET", "SECRET_KEY", "AUTOMATION_API_KEY", "GOOGLE_CLIENT_SECRET",
                "FARO_INSTITUTIONAL_REPORT_PIN", "PLATFORM_SETTINGS_BOOTSTRAP_PASSWORD")
        secret = "private-marker-should-never-be-printed"
        values = {key: secret for key in keys}
        settings = self.config.Settings(_env_file=None, **values)
        for rendered in (str(settings), repr(settings), str(settings.DB_PASSWORD),
                         str(settings.model_dump()), settings.model_dump_json()):
            self.assertNotIn(secret, rendered)
            self.assertNotIn(DB["DB_PASSWORD"], rendered)
        for key in keys:
            self.assertNotIn(secret, str(getattr(settings, key)))
        with self.assertRaises(ValidationError) as caught:
            self.config.Settings(_env_file=None, SESSION_MAX_HOURS=secret, **values)
        self.assertNotIn(secret, str(caught.exception))

    def test_external_file_is_explicit_preserves_env_precedence_and_bom(self):
        self.file.write_text("DB_PASSWORD=from-file\nSESSION_IDLE_MINUTES=35\n", encoding="utf-8-sig")
        values = self.config.load_settings()
        self.assertEqual(values.SESSION_IDLE_MINUTES, 35)
        self.assertEqual(values.DB_PASSWORD.get_secret_value(), DB["DB_PASSWORD"])
        del os.environ["DB_PASSWORD"]
        self.assertEqual(self.config.load_settings().DB_PASSWORD.get_secret_value(), "from-file")

    def test_missing_or_relative_external_file_never_falls_back(self):
        for path in ("relative.env", str(self.file.with_suffix(".missing")), str(self.file.parent)):
            with self.subTest(path=path), patch.dict(os.environ, {"FARO_ENV_FILE": path}):
                with self.assertRaisesRegex(RuntimeError, "FARO_ENV_FILE"):
                    self.config.load_settings()

    def test_no_implicit_defaults_for_secret_credentials(self):
        values = self.config.Settings(_env_file=None)
        self.assertIsNone(values.SECRET_KEY)
        for field in ("DB_SERVER", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_DRIVER"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.config.Settings(_env_file=None, **{field: "  "})
        for field in ("DB_ENCRYPT", "DB_TRUST_CERT"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.config.Settings(_env_file=None, **{field: "yes;unexpected=option"})

    def test_trust_is_explicit_and_legacy_values_remain_supported(self):
        values = self.config.Settings(_env_file=None)
        self.assertEqual((values.DB_ENCRYPT, values.DB_TRUST_CERT), ("yes", "no"))
        legacy = self.config.Settings(_env_file=None, DB_TRUST_CERT="Yes")
        self.assertEqual(legacy.DB_TRUST_CERT, "yes")

    def test_session_signing_rejects_obvious_placeholders(self):
        for value in ("x" * 32, "0123456789abcdef" * 2, "change-me" * 5):
            with patch.object(self.config.settings, "SESSION_SECRET", value):
                with self.assertRaisesRegex(RuntimeError, "SESSION_SECRET"):
                    self.config.require_session_secret()

    def test_session_and_automation_keys_are_only_unwrapped_for_use(self):
        from app.api.routes.automation_reports import require_automation_token
        signing = "synthetic-sample-credential-for-testing-only"
        with patch.multiple(self.config.settings, SESSION_SECRET=signing, AUTOMATION_API_KEY="mock-token"):
            self.assertEqual(self.config.require_session_secret(), signing)
            require_automation_token("mock-token")

    def test_google_configuration_and_callback(self):
        from app.core.google_oauth import GoogleOAuthConfigurationError, get_google_oauth_configuration
        with patch.multiple(self.config.settings, GOOGLE_CLIENT_ID="test-id",
                            GOOGLE_CLIENT_SECRET="oauth-client-marker",
                            GOOGLE_REDIRECT_URI="https://portal.example.org/auth/google/callback"):
            cfg = get_google_oauth_configuration()
            self.assertNotIn("oauth-client-marker", repr(cfg))
            self.assertEqual(cfg.client_secret, "oauth-client-marker")
            for bad in ("http://example.org/auth/google/callback", "https:///auth/google/callback",
                        "https://test:pass@example.org/auth/google/callback",
                        "https://example.org/auth/google/callback?code=marker",
                        "https://example.org:invalid/auth/google/callback",
                        "https://example.org/auth/google/callback#marker"):
                with patch.object(self.config.settings, "GOOGLE_REDIRECT_URI", bad):
                    with self.assertRaises(GoogleOAuthConfigurationError):
                        get_google_oauth_configuration()

    def test_db_check_does_not_print_database_names_or_driver_messages(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from sqlalchemy.exc import SQLAlchemyError
        from scripts import test_db
        output = StringIO()
        with patch("app.db.session.engine") as engine, redirect_stdout(output), redirect_stderr(output):
            connection = engine.connect.return_value.__enter__.return_value
            connection.exec_driver_sql.return_value.scalar_one.return_value = 1
            self.assertEqual(test_db.main(), 0)
            connection.exec_driver_sql.assert_called_once_with("SELECT 1")
            engine.connect.side_effect = SQLAlchemyError("private-error-marker")
            self.assertEqual(test_db.main(), 1)
        self.assertNotIn("private-error-marker", output.getvalue())

    def test_bootstrap_requires_explicit_settings_and_only_runs_for_first_assignment(self):
        from scripts import bootstrap_platform_settings as bootstrap
        with (patch.object(bootstrap, "SessionLocal") as session,
              patch.object(bootstrap, "bootstrap_platform_settings_user") as create,
              patch.multiple(self.config.settings, PLATFORM_SETTINGS_BOOTSTRAP_EMAIL="",
                             PLATFORM_SETTINGS_BOOTSTRAP_PASSWORD="test-only-credential",
                             GOOGLE_ALLOWED_DOMAIN="example.org")):
            with self.assertRaisesRegex(SystemExit, "correo"):
                bootstrap.main()
            session.begin.assert_not_called()
            self.config.settings.PLATFORM_SETTINGS_BOOTSTRAP_EMAIL = "admin@example.org"
            db = session.begin.return_value.__enter__.return_value
            db.scalar.side_effect = [3, 7, 3, None]
            with self.assertRaisesRegex(SystemExit, "Ya existe"):
                bootstrap.main()
            create.assert_not_called()
            with patch("builtins.print"):
                self.assertEqual(bootstrap.main(), 0)
            create.assert_called_once_with(db, email="admin@example.org", password="test-only-credential")
