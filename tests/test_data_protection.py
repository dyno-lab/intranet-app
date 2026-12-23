import os
import unittest
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

for key in ("DB_SERVER", "DB_NAME", "DB_USER", "DB_PASSWORD"):
    os.environ.setdefault(key, "synthetic")
os.environ.setdefault("SESSION_SECRET", "phase-four-synthetic-session-key-for-tests")


class DataProtectionTests(unittest.TestCase):
    def test_encryption_indicators_are_independent_and_read_only(self):
        from app.db.data_protection import encryption_status
        db = MagicMock()
        db.exec_driver_sql.return_value.scalar.side_effect = ["TRUE", 3, "AES_256"]
        self.assertEqual(encryption_status(db), {"connection": True, "database": True, "backup": True})
        for call in db.exec_driver_sql.call_args_list:
            self.assertTrue(call.args[0].lstrip().startswith("SELECT"))
        db.exec_driver_sql.return_value.scalar.side_effect = ["FALSE", 2, "NO_Encryption"]
        self.assertEqual(encryption_status(db), {"connection": False, "database": False, "backup": False})
        db.exec_driver_sql.return_value.scalar.side_effect = [SQLAlchemyError("sensitive"), None, None]
        self.assertEqual(encryption_status(db), {"connection": None, "database": None, "backup": None})

    def test_diagnostic_reports_unknown_and_does_not_expose_errors(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from scripts import check_data_protection as diagnostic
        output = StringIO()
        with (patch.object(diagnostic, "engine") as engine,
              patch.multiple(diagnostic.settings, DB_ENCRYPT="no", DB_TRUST_CERT="yes"),
              redirect_stdout(output), redirect_stderr(output)):
            db = engine.connect.return_value.__enter__.return_value
            db.exec_driver_sql.return_value.scalar.side_effect = [
                "TRUE", SQLAlchemyError("private-diagnostic"), None, "FALSE", 3, "NO_Encryption"
            ]
            self.assertEqual(diagnostic.main(), 0)
            self.assertEqual(diagnostic.main(), 1)
            engine.connect.side_effect = SQLAlchemyError("private-credentials")
            self.assertEqual(diagnostic.main(), 1)
        self.assertNotIn("private-", output.getvalue())
        self.assertIn("sin confirmar", output.getvalue())
        self.assertIn("no exigido", output.getvalue())
        self.assertIn("no activo", output.getvalue())

    def test_https_mode_refuses_http_without_redirect_or_reflection(self):
        from app.core.data_privacy import RequireHTTPS
        app = FastAPI()
        app.add_middleware(RequireHTTPS)
        @app.get("/example")
        def example():
            return {"ok": True}
        with TestClient(app, follow_redirects=False) as client:
            result = client.get("/example?name=private-marker")
            self.assertEqual(result.status_code, 403)
            self.assertNotIn("private-marker", result.text)
            self.assertNotIn("location", result.headers)
            self.assertIn("no-store", result.headers["cache-control"])
            self.assertEqual(client.get("https://testserver/example").status_code, 200)

    def test_validation_errors_omit_input_and_free_form_keys(self):
        from app.main import app
        # Validation is exercised on an unprotected synthetic route with the same app handlers.
        api = FastAPI(exception_handlers=app.exception_handlers)

        @api.post("/test")
        def submit(entries: dict[str, int], month: int):
            return None

        response = TestClient(api).post("/test?month=private-month", json={"private-key": "private-input"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(len(response.json()["detail"]), 2)
        self.assertNotIn("private", response.text)
        self.assertNotIn("input", response.text)
        self.assertIn("month", response.text)

    def test_uncaught_error_has_private_generic_response(self):
        from app.main import app
        api = FastAPI(exception_handlers=app.exception_handlers)

        @api.get("/fail")
        def error():
            raise RuntimeError("private-marker")

        result = TestClient(api, raise_server_exceptions=False).get("/fail")
        self.assertEqual(result.status_code, 500)
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertNotIn("private-marker", result.text)
