"""Exercise the real cookie, route dependencies and server-side browser registry."""
import unittest
from unittest.mock import patch

from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests import test_platform_login_log as fixture
from app.api.routes import auth
from app.core.auth import get_current_user
from app.core.config import settings
from app.models.browser_session import BrowserSession
from app.models.platform_login_event import PlatformLoginEvent
from app.models.user import User


class BrowserSessionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.PlatformLoginLogTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client = self.fixture.client
        self.engine = self.fixture.engine
        self.app = self.client.app
        self.clock = patch("app.core.session_security.time", return_value=1_800_000_000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.limits = patch.multiple(settings, SESSION_IDLE_MINUTES=60, SESSION_MAX_HOURS=12)
        self.limits.start()
        self.addCleanup(self.limits.stop)

        def private(user=Depends(get_current_user)):
            return {"id": user.user_id}

        for path in ("/ui/protected", "/ui/notifications", "/community/alerts/feed",
                     "/community/participants/next-number"):
            self.app.get(path)(private)

    def sign_in(self, client=None):
        self.assertEqual(self.fixture.login("manager", "test-password", client).status_code, 303)

    def active_sessions(self):
        with Session(self.engine) as db:
            return db.scalars(select(BrowserSession)).all()

    def test_logout_revokes_only_this_browser_even_with_a_saved_cookie(self):
        with TestClient(self.app, follow_redirects=False) as other:
            self.sign_in()
            self.sign_in(other)
            home = self.client.get("/home")
            token = home.context["request"].session["logout_csrf_token"]
            self.assertIn(f'value="{token}"', home.text)
            self.assertEqual(len(self.active_sessions()), 2)
            saved = self.client.cookies.get("session")
            self.assertEqual(self.client.post("/logout", data={"csrf_token": token}).status_code, 303)
            self.assertEqual(len(self.active_sessions()), 1)
            self.client.cookies.clear()
            self.client.cookies.set("session", saved)
            self.assertEqual(self.client.get("/ui/protected").status_code, 303)
            self.assertEqual(other.get("/ui/protected").status_code, 200)

    def test_polls_do_not_extend_an_hour_but_real_work_does(self):
        self.sign_in()
        start = self.now.return_value
        self.now.return_value = start + 3599
        self.assertEqual(self.client.get("/ui/protected").status_code, 200)
        for offset, path in enumerate(("/ui/notifications", "/community/alerts/feed",
                                       "/community/participants/next-number")):
            self.now.return_value = start + 7196 + offset
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.active_sessions()[0].expires_at, start + 7199)
        self.now.return_value = start + 7199
        self.assertEqual(self.client.get("/ui/protected").status_code, 303)

    def test_no_renewal_past_twelve_hours_and_expired_records_are_pruned(self):
        self.sign_in()
        start = self.now.return_value
        for minutes in range(30, 720, 30):
            self.now.return_value = start + minutes * 60
            self.assertEqual(self.client.get("/ui/protected").status_code, 200)
        self.assertEqual(self.active_sessions()[0].expires_at, start + 43200)
        self.now.return_value = start + 43200
        self.assertEqual(self.client.get("/ui/protected").status_code, 303)
        self.sign_in()
        self.assertEqual(len(self.active_sessions()), 1)

    def test_missing_foreign_or_malformed_form_tokens_are_rejected(self):
        form_token = self.client.get("/login").context["csrf_token"]
        with TestClient(self.app, follow_redirects=False) as visitor:
            foreign = visitor.get("/login").context["csrf_token"]
        for token in ("", foreign, "ñ"):
            response = self.client.post("/login", data={"username": "manager", "password": "test-password",
                                                        "csrf_token": token})
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.active_sessions(), [])
        self.sign_in()
        for token in ("", foreign, form_token):
            self.assertEqual(self.client.post("/logout", data={"csrf_token": token}).status_code, 403)
        self.assertEqual(self.client.get("/ui/protected").status_code, 200)

    def test_local_limit_is_generic_and_returns_a_retry_delay(self):
        with patch.object(settings, "LOCAL_LOGIN_MAX_FAILURES", 2):
            for username in ("manager", "unknown"):
                for _ in range(2):
                    self.assertEqual(self.fixture.login(username, "wrong").status_code, 200)
                with patch.object(auth, "verify_password") as check:
                    result = self.fixture.login(username, "test-password")
                self.assertEqual(result.status_code, 429)
                self.assertIn("Demasiados intentos", result.text)
                self.assertTrue(1 <= int(result.headers["Retry-After"]) <= 900)
                check.assert_not_called()
        with Session(self.engine) as db:
            blocked = db.scalars(select(PlatformLoginEvent).where(PlatformLoginEvent.outcome == "rate_limited")).all()
            self.assertEqual(len(blocked), 2)
        self.assertEqual(self.active_sessions(), [])

    def test_logout_after_idle_expiry_returns_to_the_portal(self):
        self.sign_in()
        token = self.client.get("/home").context["request"].session["logout_csrf_token"]
        self.now.return_value += 3600
        response = self.client.post("/logout", data={"csrf_token": token})
        self.assertEqual((response.status_code, response.headers.get("location")), (303, "/home"))
        self.assertEqual(self.client.get("/ui/protected").status_code, 303)

    def test_untrusted_browser_write_cannot_extend_or_change_a_session(self):
        self.sign_in()
        token = self.client.get("/home").context["request"].session["logout_csrf_token"]
        deadline = self.active_sessions()[0].expires_at
        self.now.return_value += 120
        for site in ("cross-site", "same-site"):
            with self.subTest(site=site):
                response = self.client.post("/logout", data={"csrf_token": token},
                                            headers={"Sec-Fetch-Site": site})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.active_sessions()[0].expires_at, deadline)
        self.assertEqual(self.client.get("/ui/protected").status_code, 200)

    def test_user_version_change_still_invalidates_every_browser(self):
        with TestClient(self.app, follow_redirects=False) as other:
            self.sign_in()
            self.sign_in(other)
            with Session(self.engine) as db:
                db.get(User, self.fixture.manager_id).session_version += 1
                db.commit()
            for client in (self.client, other):
                self.assertEqual(client.get("/ui/protected").status_code, 303)

    def test_deployed_app_applies_session_checks_to_protected_routes(self):
        from app.main import app

        # Do not run the production startup migrations. Only the session and login tables are present.
        client = TestClient(
            app, base_url="https://servicios.csifpr.org", follow_redirects=False,
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        self.addCleanup(client.close)
        with patch.dict(app.dependency_overrides, self.app.dependency_overrides):
            result = self.fixture.login("manager", "test-password", client)
            self.assertEqual(result.status_code, 303)
            self.assertIn("no-store", result.headers.get("cache-control", ""))
            self.assertIn("no-store", client.get("/home").headers.get("cache-control", ""))
            flags = result.headers["set-cookie"].lower()
            for flag in ("httponly", "secure", "samesite=lax", "max-age=43200"):
                self.assertIn(flag, flags)
            self.assertEqual(client.get(self.fixture.log).status_code, 200)
            with patch.object(app.state.rate_limits, "for_user", return_value=7) as check:
                limited = client.get("/ui/farogpt/informe")
                check.assert_called_once_with("GET", "/ui/farogpt/informe", self.active_sessions()[0].user_id)
                self.assertEqual(limited.status_code, 429)
                self.assertEqual(limited.headers["Retry-After"], "7")
                self.assertIn("no-store", limited.headers["Cache-Control"])
            self.now.return_value += 3600
            self.assertEqual(client.get(self.fixture.log).status_code, 303)
