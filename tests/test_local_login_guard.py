from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.models.platform_login_event import PlatformLoginEvent
from app.models.residential import Residential
from app.models.user import User
from app.services.local_login_guard import local_login_retry_after
from app.services.platform_login_log import OUTCOMES, access_history, record_login_event


class LocalLoginGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 8, 10, 15, tzinfo=timezone.utc)
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def configure_sqlite(connection, _):
            connection.create_function("sysutcdatetime", 0, lambda: self.now.isoformat())

        PlatformLoginEvent.__table__.create(engine)
        Residential.__table__.create(engine)
        User.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)

    def add_event(self, seconds_ago=0, *, username="Test.User", method="local", outcome="invalid_password"):
        self.db.add(PlatformLoginEvent(
            identifier=username, method=method, outcome=outcome,
            occurred_at=self.now - timedelta(seconds=seconds_ago),
        ))
        self.db.commit()

    def wait(self, username="test.user", limit=3):
        with patch("app.services.local_login_guard.datetime") as clock:
            clock.now.return_value = self.now
            return local_login_retry_after(self.db, username, max_failures=limit, window_seconds=60)

    def test_rolling_window_uses_oldest_counted_failure_and_ignores_throttled_retries(self):
        self.add_event(55.6)
        self.add_event(30, username="TEST.USER")
        self.assertEqual(self.wait(), 0)
        self.add_event(15)
        self.assertEqual(self.wait("  TEST.User  "), 5)
        self.add_event(2, outcome="rate_limited")
        self.assertEqual(self.wait(), 5)
        self.now += timedelta(seconds=5)
        self.assertEqual(self.wait(), 0)
        self.assertEqual(len(self.db.scalars(select(PlatformLoginEvent)).all()), 4)

    def test_local_success_resets_failures_even_at_the_same_time(self):
        for _ in range(3):
            self.add_event()
        self.assertEqual(self.wait(), 60)
        self.add_event(outcome="success")
        self.add_event()
        self.add_event()
        self.assertEqual(self.wait(), 0)
        self.add_event()
        self.assertEqual(self.wait(), 60)

    def test_independent_of_google_and_other_accounts(self):
        self.add_event(30)
        self.add_event(20)
        self.add_event(15, method="google", outcome="unknown_account")
        self.assertEqual(self.wait(), 0)
        self.add_event(10, method="google", outcome="success")
        self.add_event(5)
        self.assertEqual(self.wait(), 30)
        self.assertEqual(self.wait("someone-else"), 0)

    def test_all_local_failure_reasons_use_the_same_limit(self):
        for outcome in ("unknown_account", "inactive", "local_disabled", "invalid_password"):
            with self.subTest(outcome=outcome):
                self.add_event(40, username=outcome, outcome=outcome)
                self.assertEqual(self.wait(outcome, limit=1), 20)
                self.now += timedelta(seconds=20)
                self.assertEqual(self.wait(outcome, limit=1), 0)

    def test_invalid_audit_identifier_does_not_alias_a_valid_username(self):
        oversized = "X" * 321
        record_login_event(self.db, "local", "unknown_account", oversized)
        self.assertIsNone(self.db.scalar(select(PlatformLoginEvent)).identifier)
        self.assertEqual(self.wait(oversized, limit=1), 60)
        self.assertEqual(self.wait("other", limit=1), 0)

    def test_busy_transaction_never_allows_the_password_check(self):
        with patch("app.services.local_login_guard._lock_and_get_time", return_value=None):
            self.assertEqual(self.wait(), 1)

    def test_throttle_is_a_denial_without_an_account_association(self):
        record_login_event(self.db, "local", "rate_limited", " Test.User ")
        denied, _ = access_history(self.db, result="denegados", account="test.user", user_id=None, before=None)
        self.assertEqual(len(denied), 1)
        attempt, _ = denied[0]
        self.assertEqual(attempt.identifier, "Test.User")
        self.assertIsNone(attempt.user_id)
        self.assertIn("temporal", OUTCOMES[attempt.outcome])
        self.assertEqual(self.wait(limit=1), 0)
