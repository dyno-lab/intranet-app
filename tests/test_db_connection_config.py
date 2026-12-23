"""Exercise SQL Server configuration without reading .env or contacting a database."""
from pathlib import Path
from runpy import run_path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pydantic import SecretStr
from sqlalchemy.exc import OperationalError


class DBConnectionConfigTests(unittest.TestCase):
    def create_engine(self, **overrides):
        values = dict(
            DB_DRIVER="ODBC Driver 18 for SQL Server",
            DB_SERVER=r"db.invalid\TEST,1444",
            DB_NAME="sandbox",
            DB_USER="test-user",
            DB_PASSWORD=SecretStr("fakeMarker;pa}ss+@/%"),
            DB_ENCRYPT="yes",
            DB_TRUST_CERT="yes",
        )
        config = SimpleNamespace(settings=SimpleNamespace(**(values | overrides)))
        with patch.dict(sys.modules, {"app.core.config": config}):
            path = Path(__file__).resolve().parents[1] / "app/db/session.py"
            engine = run_path(str(path))["engine"]
        self.addCleanup(engine.dispose)
        return engine

    def test_engine_repr_and_url_do_not_disclose_the_password(self):
        engine = self.create_engine()
        for rendered in (str(engine.url), repr(engine.url), repr(engine)):
            self.assertNotIn("fakeMarker", rendered)
        self.assertNotIn("odbc_connect", engine.url.query)
        self.assertFalse(engine.echo)
        self.assertTrue(engine.hide_parameters)

    def test_odbc_delimiters_and_legacy_options(self):
        engine = self.create_engine(DB_USER="test;user", DB_NAME="sandbox;one")
        (odbc,), _ = engine.dialect.create_connect_args(engine.url)
        self.assertEqual(
            odbc,
            r"DRIVER={ODBC Driver 18 for SQL Server};Server=db.invalid\TEST,1444;"
            "Database={sandbox;one};UID={test;user};PWD={fakeMarker;pa}}ss+@/%};"
            "Encrypt=yes;TrustServerCertificate=yes",
        )

    def test_respects_explicit_driver_and_tls_settings(self):
        engine = self.create_engine(
            DB_DRIVER="ODBC Driver 17 for SQL Server",
            DB_PASSWORD=SecretStr("{fakeMarker}"),
            DB_ENCRYPT="no",
            DB_TRUST_CERT="no",
        )
        (odbc,), _ = engine.dialect.create_connect_args(engine.url)
        self.assertIn("DRIVER={ODBC Driver 17 for SQL Server};", odbc)
        self.assertIn("PWD={{fakeMarker}}};Encrypt=no;TrustServerCertificate=no", odbc)

    def test_connection_failure_keeps_diagnostics_without_leaking_credentials(self):
        engine = self.create_engine()
        dbapi = engine.dialect.loaded_dbapi
        (odbc,), _ = engine.dialect.create_connect_args(engine.url)
        for detail in ("fakeMarker;pa}ss+@/%", odbc, "timeout"):
            with self.subTest(detail=detail):
                failure = dbapi.OperationalError("08001", f"Connection failed: {detail}")
                with patch.object(dbapi, "connect", side_effect=failure):
                    with self.assertLogs("sqlalchemy.pool", level="DEBUG") as logs:
                        with self.assertRaises(OperationalError) as caught:
                            engine.connect()
                self.assertEqual(caught.exception.orig.args[0], "08001")
                self.assertNotIn("fakeMarker", str(caught.exception))
                self.assertNotIn("fakeMarker", "".join(logs.output))
                if detail == "timeout":
                    self.assertIn("timeout", str(caught.exception))
