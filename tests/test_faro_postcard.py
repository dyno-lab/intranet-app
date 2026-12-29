import unittest
from unittest.mock import patch

from fastapi import Depends, Request
from fastapi.testclient import TestClient
from sqlalchemy import event, select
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

    def test_every_successful_entry_but_never_on_reload_or_normal_navigation(self):
        self.login("manager", self.client)
        self.assertNotIn("faro-postcard", self.client.get("/ui/new-list").text)
        for _ in range(3):
            body = self.enter(self.client)
            self.assertEqual(body.count('id="faro-postcard"'), 1)
            self.assertLess(body.index("faro-postcard.js"), body.index("notifications.js"))
            self.assertNotIn("faro-postcard", self.client.get("/ui/new-list?page=2").text)
            self.assertNotIn("faro-postcard", self.client.get("/ui/new-list").text)

    def test_new_browser_and_repeated_residential_entries(self):
        self.login("manager", self.client)
        self.assertIn('id="faro-postcard"', self.enter(self.client))
        with TestClient(self.client.app, follow_redirects=False) as other:
            self.login("manager", other)
            self.assertIn('id="faro-postcard"', self.enter(other))
            self.login("staff", other)
            for _ in range(2):
                staff = self.enter(other)
                self.assertIn("Residencial de prueba", staff)
                self.assertIn('id="faro-postcard"', staff)
                self.assertNotIn("faro-postcard", other.get("/ui/new-list").text)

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

    def test_can_turn_off_and_back_on(self):
        self.login("manager", self.client)
        with patch.object(settings, "FARO_CHRISTMAS_POSTCARD_ENABLED", False):
            self.assertNotIn("faro-postcard", self.enter(self.client))
            self.assertEqual(self.client.get("/ui/postal-navidad/mensaje.png").status_code, 404)
        self.assertIn('id="faro-postcard"', self.enter(self.client))

    def test_entry_does_not_write_to_user_record(self):
        self.login("manager", self.client)
        updates = []

        @event.listens_for(self.engine, "before_cursor_execute")
        def track_updates(conn, cursor, statement, parameters, context, executemany):
            if statement.upper().startswith("UPDATE USERS "):
                updates.append(statement)

        self.assertIn('id="faro-postcard"', self.enter(self.client))
        self.assertEqual(updates, [])
