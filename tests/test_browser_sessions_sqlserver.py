"""Run the additive session schema and lifecycle against a new disposable SQL Server database."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app.core import session_security as sessions
from app.core.config import settings
from app.db.browser_session_schema import BROWSER_SESSIONS_SQL
from app.models.browser_session import BrowserSession
import app.models.residential  # noqa: F401  Register the User relationship in standalone runs.


@unittest.skipUnless(os.environ.get("FARO_MIGRATION_TEST_DSN"), "SQL Server test DSN not set")
class BrowserSessionSQLServerTests(unittest.TestCase):
    def setUp(self):
        import pyodbc

        dsn = os.environ["FARO_MIGRATION_TEST_DSN"]
        name = "Faro_Session_Test_" + uuid4().hex
        admin = pyodbc.connect(dsn, autocommit=True, timeout=10)
        self.addCleanup(admin.close)
        admin.execute(f"CREATE DATABASE [{name}]")

        def remove_test_database():
            admin.execute(f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
            admin.execute(f"DROP DATABASE [{name}]")

        self.addCleanup(remove_test_database)
        self.engine = create_engine(URL.create("mssql+pyodbc", query={"odbc_connect": dsn}))
        self.addCleanup(self.engine.dispose)

        @event.listens_for(self.engine, "connect")
        def select_database(connection, _):
            connection.cursor().execute(f"USE [{name}]; SET NOCOUNT ON")

        with self.engine.begin() as conn:
            conn.exec_driver_sql(BROWSER_SESSIONS_SQL)

    @patch.object(settings, "SESSION_IDLE_MINUTES", 60)
    @patch.object(settings, "SESSION_MAX_HOURS", 12)
    def test_schema_rotation_renewal_and_revocation(self):
        user = SimpleNamespace(user_id=21, session_version=1)
        request = SimpleNamespace(session={}, method="GET", url=SimpleNamespace(path="/ui/"))
        with Session(self.engine) as db, patch.object(sessions, "time", return_value=10000) as clock:
            token = sessions.prepare_browser_session(db, request.session, user.user_id)
            db.commit()
            sessions.establish_authenticated_session(request.session, user, token)
            with self.engine.begin() as conn:
                conn.exec_driver_sql(BROWSER_SESSIONS_SQL)
            clock.return_value = 12300
            sessions.enforce_browser_session(request, db)
            row = db.scalars(select(BrowserSession)).one()
            self.assertEqual(row.expires_at, 15900)
            self.assertEqual(row.absolute_end, 53200)
            self.assertNotEqual(row.token_digest, token)
            replaced = dict(request.session)
            token = sessions.prepare_browser_session(db, request.session, user.user_id)
            db.commit()
            sessions.establish_authenticated_session(request.session, user, token)
            sessions.enforce_browser_session(SimpleNamespace(
                session=replaced, method="GET", url=request.url,
            ), db)
            self.assertEqual(replaced, {})
            sessions.revoke_browser_session(db, request.session)
            sessions.enforce_browser_session(request, db)
            self.assertEqual(request.session, {})
            self.assertEqual(db.scalars(select(BrowserSession)).all(), [])
