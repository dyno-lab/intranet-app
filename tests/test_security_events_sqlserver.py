"""Exercise security event storage only in a disposable SQL Server database."""
from datetime import datetime
import os
import unittest
from uuid import uuid4

from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.security_event_schema import SECURITY_EVENTS_SQL
from app.models.platform_security_event import PlatformSecurityEvent


@unittest.skipUnless(os.environ.get("FARO_MIGRATION_TEST_DSN"), "SQL Server test DSN not set")
class SecurityEventSQLServerTests(unittest.TestCase):
    def setUp(self):
        import pyodbc

        dsn = os.environ["FARO_MIGRATION_TEST_DSN"]
        name = "Faro_Security_Test_" + uuid4().hex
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
            self.assertEqual(conn.exec_driver_sql("SELECT DB_NAME()").scalar_one(), name)
            conn.exec_driver_sql(SECURITY_EVENTS_SQL)

    def test_reapplying_schema_preserves_rows_and_enforces_unique_buckets(self):
        now = datetime(2026, 10, 13, 12, 23, 30)
        values = dict(bucket=now.replace(second=0), occurred_at=now, category="denied",
                      reason="forbidden", area="faro", status_code=403, count=3)
        with Session(self.engine) as db:
            for user_id in (None, 42):
                db.add(PlatformSecurityEvent(**values, user_id=user_id))
            db.commit()

        with self.engine.begin() as conn:
            conn.exec_driver_sql(SECURITY_EVENTS_SQL)

        with Session(self.engine) as db:
            rows = db.scalars(select(PlatformSecurityEvent)).all()
            self.assertCountEqual([(row.user_id, row.count, row.occurred_at) for row in rows],
                                  [(None, 3, now), (42, 3, now)])
            for user_id in (None, 42):
                with self.subTest(user_id=user_id):
                    db.add(PlatformSecurityEvent(**values, user_id=user_id))
                    with self.assertRaises(IntegrityError):
                        db.flush()
                    db.rollback()

    def test_anonymous_batch_increments_the_same_row(self):
        from app.services.platform_security_log import EventKey, save_batch

        now = datetime(2026, 10, 13, 12, 23, 30)
        key = EventKey(now.replace(second=0), "denied", "forbidden", "faro", 403, None)
        with Session(self.engine) as db:
            for _ in range(2):
                save_batch(db, {key: (now, 1)})
                db.commit()

        with Session(self.engine) as db:
            row = db.scalars(select(PlatformSecurityEvent)).one()
            self.assertIsNone(row.user_id)
            self.assertEqual(row.count, 2)
            self.assertEqual(row.occurred_at, now)
