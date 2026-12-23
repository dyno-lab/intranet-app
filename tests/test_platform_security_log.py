"""Security journal integration with synthetic users and the real browser controls."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from tests import test_platform_login_log as login_fixture
from app.core.config import settings
from app.core.web_security import add_web_protection
from app.models.user import User
from app.models.user_platform_permission import UserPlatformPermission

URL = "/platform/settings/security-log"
HOST = "https://servicios.csifpr.org"


class SecurityLogTests(unittest.TestCase):
    def setUp(self):
        from app.models.platform_security_event import PlatformSecurityEvent
        from app.services.platform_security_log import install_security_log

        self.fixture = login_fixture.PlatformLoginLogTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.engine = self.fixture.engine
        self.model = PlatformSecurityEvent
        self.model.__table__.create(self.engine)
        self.app = self.fixture.client.app
        add_web_protection(self.app, settings.model_copy(update={
            "REQUIRE_HTTPS": True, "LOGIN_REQUESTS_PER_MINUTE": 8,
        }))
        install_security_log(self.app, sessionmaker(bind=self.engine))
        self.log = self.app.state.security_log
        self.client = TestClient(self.app, base_url=HOST, follow_redirects=False,
                                 headers={"Sec-Fetch-Site": "same-origin"})
        self.addCleanup(self.client.close)

    def login(self, username="manager"):
        result = self.fixture.login(username, "test-password", self.client)
        self.assertEqual(result.status_code, 303)

    def events(self):
        self.log.flush()
        with Session(self.engine) as db:
            return db.scalars(select(self.model).order_by(self.model.event_id)).all()

    def test_only_authorized_administrators_can_read_the_log(self):
        self.assertEqual(self.client.get(URL).status_code, 303)
        self.login("staff")
        self.assertEqual(self.client.get(URL).status_code, 403)
        with Session(self.engine) as db:
            staff = db.scalar(select(User).where(User.username == "staff"))
            staff_id = staff.user_id
            staff.role = "admin"
            db.commit()
        self.assertEqual(self.client.get(URL).status_code, 403)  # no settings permission
        with Session(self.engine) as db:
            db.get(User, staff_id).role = "supervisor"
            permission = db.scalar(select(UserPlatformPermission.permission_id))
            db.add(UserPlatformPermission(user_id=staff_id, permission_id=permission))
            db.commit()
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.assertNotIn(URL, self.client.get(self.fixture.log).text)
        self.assertEqual(sum(item.count for item in self.events() if item.user_id == staff_id), 3)
        self.client.cookies.clear()
        self.login()
        self.assertIn(URL, self.client.get("/platform/settings").text)
        self.assertIn(URL, self.client.get(self.fixture.log).text)
        r = self.client.get(URL)
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertIn("Bitácora de seguridad", r.text)
        self.assertIn("staff", r.text)
        self.assertEqual(r.context["totals"], {"denied": 3, "blocked": 0, "limited": 0})

    def test_blocked_requests_are_coalesced_without_sensitive_values(self):
        marker = "synthetic-private-marker"
        self.login()
        for _ in range(3):
            r = self.client.post("/ui/new-list/774411?" + marker,
                                 data={"email": marker}, headers={"Origin": "https://" + marker + ".invalid"})
            self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client.get("/home", headers={"Host": marker + ".invalid"}).status_code, 400)
        self.assertEqual(self.client.get("http://127.0.0.1:8000/home").status_code, 403)
        rows = self.events()
        self.assertEqual(sum(row.count for row in rows), 5)
        self.assertTrue(all(row.category == "blocked" and row.user_id is None for row in rows))
        self.assertNotIn(marker, str([vars(row) for row in rows]))
        self.assertNotIn("774411", str([vars(row) for row in rows]))
        r = self.client.get(URL + "?tipo=blocked&area=faro")
        self.assertEqual(r.context["totals"]["blocked"], 3)
        self.assertNotIn(marker, r.text)
        self.assertNotIn("774411", r.text)

    def test_local_rejection_and_network_limit_are_distinct(self):
        result = self.fixture.login("synthetic-private-marker", "invalid", self.client)
        self.assertEqual(result.status_code, 200)  # login form rendered again
        self.login()
        with patch.object(self.app.state.rate_limits, "for_ip", return_value=19):
            result = self.client.get("/auth/google")
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.headers["Retry-After"], "19")
        events = self.events()
        self.assertEqual(sorted(e.category for e in events), ["denied", "limited"])
        self.assertTrue(all(e.user_id is None for e in events))
        r = self.client.get(URL + "?tipo=limited")
        self.assertEqual(r.context["totals"], {"denied": 0, "blocked": 0, "limited": 1})
        self.assertNotIn("synthetic-private-marker", self.client.get(URL).text)

    def test_verified_account_is_not_inferred_on_login_or_token_rejection(self):
        from fastapi import HTTPException, Request
        from app.core.rate_limits import enforce_user_rate_limit

        @self.app.get("/ui/farogpt/informe")
        async def chat(request: Request):
            await enforce_user_rate_limit(request)
            return {}

        @self.app.get("/api/automation/reports")
        def token_route():
            raise HTTPException(401)

        self.login()
        with patch.object(self.app.state.rate_limits, "for_user", return_value=15):
            r = self.client.get("/ui/farogpt/informe")
            self.assertEqual((r.status_code, r.headers["Retry-After"]), (429, "15"))
        self.assertEqual(self.client.get("/api/automation/reports",
                                        headers={"X-Automation-Token": "synthetic"}).status_code, 401)
        self.assertEqual(self.client.post("/login", data={
            "username": "unverified", "password": "dummy", "csrf_token": "invalid",
        }).status_code, 403)
        with patch("app.api.routes.auth.local_login_retry_after", return_value=42):
            self.assertEqual(self.fixture.login("staff", "dummy", self.client).status_code, 429)
        by_reason = {row.reason: row.user_id for row in self.events()}
        self.assertEqual(by_reason, {"user_limit": self.fixture.manager_id, "unauthorized": None,
                                     "login_csrf": None, "account_limit": None})

    def test_signed_in_program_and_automation_denials_keep_the_real_session(self):
        from app.api.routes.automation_reports import router
        self.app.include_router(router, prefix="/api/automation")
        self.login()
        csrf = self.client.get("/login").context["csrf_token"]
        self.assertEqual(self.client.post("/login/faro", data={"csrf_token": csrf}).status_code, 403)
        self.assertEqual(self.client.get("/api/automation/reports").status_code, 403)
        self.assertEqual(self.client.get("/api/automation/reports", headers={"X-Automation-Token": "dummy"}).status_code, 401)
        expected = {("faro", self.fixture.manager_id, 403), ("automation", self.fixture.manager_id, 403),
                    ("automation", None, 401)}
        self.assertEqual({(e.area, e.user_id, e.status_code) for e in self.events()}, expected)

    def test_google_rejection_is_logged_once_without_the_callback_values(self):
        from tests.test_google_oauth import _enabled_configuration

        with _enabled_configuration():
            r = self.client.get("/auth/google/callback?state=synthetic-private-marker")
        self.assertEqual(r.status_code, 400)
        event, = self.events()
        self.assertEqual((event.area, event.reason, event.count), ("google", "google_failed", 1))
        self.assertNotIn("synthetic-private-marker", str(vars(event)))

    def test_period_filters_and_stable_paging_keep_filtered_totals(self):
        from app.services.platform_security_log import EventKey
        self.login()
        now = datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
        # An interrupted batch can arrive after more recent events.
        for days in (1, 9, 2):
            minute = now - timedelta(days=days)
            self.log.record(EventKey(minute, "denied", "forbidden", "faro", 403, None), minute, 2)
        self.log.flush()
        with patch("app.services.platform_security_log.PAGE_SIZE", 1):
            r = self.client.get(URL + "?tipo=denied&area=faro&periodo=7")
            self.assertEqual(r.context["totals"]["denied"], 4)
            self.assertEqual(len(r.context["rows"]), 1)
            second = self.client.get(URL + "?" + r.context["next_query"])
            self.assertEqual(second.context["totals"]["denied"], 4)
            self.assertGreater(r.context["rows"][0]["occurred_at"], second.context["rows"][0]["occurred_at"])
            self.assertIsNone(second.context["next_query"])
            self.assertIn("area=faro", second.context["first_query"])
        self.assertEqual(self.client.get(URL + "?periodo=todos").context["totals"]["denied"], 6)
        self.assertEqual(self.client.get(URL + "?periodo=&tipo=&area=").status_code, 200)
        for value in ("periodo=999", "tipo=test", "area=test", "antes=-2"):
            self.assertEqual(self.client.get(URL + "?" + value).status_code, 400)

    def test_shutdown_flushes_and_capacity_is_bounded(self):
        from app.services.platform_security_log import EventKey, SecurityLog
        now = datetime(2026, 9, 2, 12, 5)
        log = SecurityLog(sessionmaker(bind=self.engine), capacity=1)
        key = EventKey(now, "denied", "forbidden", "faro", 403, None)
        log.record(key, now)
        with self.assertLogs("app.services.platform_security_log", level="WARNING"):
            log.record(key._replace(user_id=1), now)
        log.record(key, now)
        self.assertTrue(log.incomplete)
        log.start()
        log.stop()
        row, = self.events()
        self.assertEqual(row.count, 2)

    def test_capture_failure_keeps_the_original_block(self):
        with patch.object(self.log, "record", side_effect=RuntimeError("private-value")):
            with self.assertLogs("app.core.security_audit", level="WARNING") as messages:
                response = self.client.get("http://127.0.0.1:8000/home")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.log.incomplete)
        self.assertNotIn("private-value", str(messages.output))

    def test_log_failure_does_not_change_status_or_expose_error(self):
        self.login()
        with patch("app.services.platform_security_log.save_batch", side_effect=RuntimeError("private-value")):
            self.assertEqual(self.client.get("http://127.0.0.1:8000/home").status_code, 403)
            with self.assertLogs("app.services.platform_security_log", level="WARNING") as messages:
                self.log.flush()
            self.assertNotIn("private-value", str(messages.output))
            r = self.client.get(URL)
            self.assertTrue(r.context["log_incomplete"])
            self.assertNotIn("private-value", r.text)
        self.assertEqual(len(self.events()), 1)

    def test_grouping_is_per_user_minute_and_reason_across_batches(self):
        from app.services.platform_security_log import EventKey, save_batch
        now = datetime(2026, 12, 23, 12, 10)
        key = EventKey(now, "denied", "forbidden", "faro", 403, None)
        other = key._replace(user_id=self.fixture.manager_id)
        later = key._replace(bucket=now + timedelta(minutes=1))
        with Session(self.engine) as db, db.begin():
            save_batch(db, {key: (now + timedelta(seconds=10), 2)})
            save_batch(db, {key: (now, 1), other: (now, 1), later: (later.bucket, 1)})
        first, *others = self.events()
        self.assertEqual((first.count, first.occurred_at), (3, now + timedelta(seconds=10)))
        self.assertEqual(len(others), 2)
