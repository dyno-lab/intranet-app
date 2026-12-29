import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import Depends, Request
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from tests import test_platform_login_log as fixture
from app.api.routes import auth, notifications
from app.core.config import settings
from app.core.platform_permissions import ACCESS_FARO
from app.core.residential_scope import require_faro_access
from app.models.platform_permission import PlatformPermission
from app.models.residential import Residential
from app.models.user import User
from app.models.user_platform_permission import UserPlatformPermission
from app.models.user_residential import UserResidential


class FaroPostcardTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.PlatformLoginLogTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client = self.fixture.client
        self.engine = self.fixture.engine
        app = self.client.app
        app.include_router(notifications.router)
        self.enterContext(patch.object(settings, "FARO_CHRISTMAS_POSTCARD_ENABLED", True))
        self.clock = self.enterContext(patch.object(auth, "datetime"))
        self.instant = datetime(2027, 1, 6, 3, 59, tzinfo=timezone.utc)
        self.clock.now.side_effect = lambda zone: self.instant.astimezone(zone)

        @app.get("/ui/new-list")
        def destination(request: Request, user=Depends(require_faro_access)):
            return auth.templates.TemplateResponse(
                request=request, name="ui/_base.html", context={"current_user": user}
            )

        with Session(self.engine) as db:
            permission = PlatformPermission(key=ACCESS_FARO, name="Faro")
            residential = Residential(name="Residencial de prueba", code="QA", municipality="Ponce", rq_code="1")
            db.add_all([permission, residential])
            db.flush()
            for user in db.scalars(select(User)):
                db.add(UserPlatformPermission(user_id=user.user_id, permission_id=permission.permission_id))
                if user.username == "staff":
                    db.add(UserResidential(user_id=user.user_id, residential_id=residential.residential_id))
            db.commit()

    def login(self, username, client):
        self.assertEqual(self.fixture.login(username, "test-password", client).status_code, 303)

    def enter(self, client, residential_id=None):
        destination = "/ui/new-list?page=2"
        login = client.get("/login", params={"next": destination})
        self.assertNotIn('id="faro-postcard"', login.text)
        data = {"csrf_token": login.context["csrf_token"], "next": destination}
        if residential_id is not None:
            data["residential_id"] = residential_id
        response = client.post("/login/faro", data=data)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], destination)
        page = client.get(destination)
        self.assertEqual(page.status_code, 200)
        return page.text

    def test_one_per_account_across_sessions_and_puerto_rico_midnight(self):
        self.login("manager", self.client)
        self.assertNotIn("faro-postcard", self.client.get("/ui/new-list").text)
        body = self.enter(self.client)
        self.assertIn('id="faro-postcard"', body)
        self.assertLess(body.index("faro-postcard.js"), body.index("notifications.js"))
        self.assertNotIn("faro-postcard", self.client.get("/ui/new-list").text)
        with Session(self.engine) as db:
            self.assertEqual(db.get(User, self.fixture.manager_id).faro_postcard_on, date(2027, 1, 5))
        with TestClient(self.client.app, follow_redirects=False) as other:
            self.login("manager", other)
            self.assertNotIn("faro-postcard", self.enter(other))
            self.login("staff", other)
            staff = self.enter(other)
            self.assertIn("Residencial de prueba", staff)
            self.assertIn('id="faro-postcard"', staff)
        self.instant = datetime(2027, 1, 6, 4, 0, tzinfo=timezone.utc)
        self.assertIn('id="faro-postcard"', self.enter(self.client))
        self.assertNotIn("faro-postcard", self.enter(self.client))

    def test_only_successful_faro_entry_counts_and_art_is_private(self):
        image = "/ui/postal-navidad/portada.png"
        self.assertEqual(self.client.get(image).status_code, 303)
        self.login("manager", self.client)
        csrf = self.client.get("/login").context["csrf_token"]
        response = self.client.post("/login/faro", data={"csrf_token": csrf, "residential_id": 99})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("faro-postcard", self.client.get("/ui/new-list").text)
        body = self.enter(self.client)
        for path in (image, "/ui/postal-navidad/mensaje.png"):
            self.assertIn(path, body)
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "image/png")
            self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual(self.client.get("/ui/postal-navidad/otro.png").status_code, 404)

    def test_can_turn_off_without_using_the_daily_entry(self):
        self.login("manager", self.client)
        with patch.object(settings, "FARO_CHRISTMAS_POSTCARD_ENABLED", False):
            self.assertNotIn("faro-postcard", self.enter(self.client))
            self.assertEqual(self.client.get("/ui/postal-navidad/mensaje.png").status_code, 404)
        self.assertIn('id="faro-postcard"', self.enter(self.client))

    def test_database_error_does_not_block_entry(self):
        db = Mock()
        db.execute.side_effect = SQLAlchemyError()
        request = SimpleNamespace(session={"faro_postcard_user_id": 1})
        with self.assertLogs(auth.__name__, level="WARNING"):
            response = auth._finish_faro_entry(request, db, 1, "/ui/")
        db.rollback.assert_called_once()
        self.assertEqual(response.headers["location"], "/ui/")
        self.assertNotIn("faro_postcard_user_id", request.session)
