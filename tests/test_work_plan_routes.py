import re
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.middleware.sessions import SessionMiddleware

from app.api.deps import get_db
from app.api.routes import work_plan
from app.core.residential_scope import require_faro_access
from app.models.notification import FaroAnnouncement
from app.models.work_plan import WorkPlan
from app.services.work_plan_store import read_plan


class WorkPlanRouteTests(unittest.TestCase):
    path = "/ui/plan-trabajo"
    month = "?year=2026&month=12"

    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        for table in (WorkPlan.__table__, FaroAnnouncement.__table__):
            table.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.actor = SimpleNamespace(role="supervisor", username="Supervisor", user_id=1, _active_residential_id=2)
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="work-plan-test")
        self.app.include_router(work_plan.router)
        self.app.dependency_overrides[get_db] = lambda: self.db
        self.app.dependency_overrides[require_faro_access] = lambda: self.actor
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        page = self.client.get(self.path + self.month + "&edit=true")
        self.assertEqual(page.status_code, 200)
        self.token = re.search('data-csrf="([^"]+)"', page.text)[1]

    def change(self, action, revision, **fields):
        return self.client.post(self.path + "/" + action,
            json={"year": 2026, "month": 12, "revision": revision, **fields},
            headers={"X-CSRF-Token": self.token})

    def pdf(self, draft=False):
        response = self.client.get(self.path + "/pdf" + self.month + ("&draft=true" if draft else ""))
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])
        return PdfReader(BytesIO(response.content)).pages[0].extract_text()

    def test_only_supervisors_even_with_a_valid_token(self):
        for role in ("user", "viewer", "admin"):
            self.actor.role = role
            page = self.client.get(self.path + self.month)
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.text.count('href="/ui/plan-trabajo"'), 2)
            self.assertNotIn("data-csrf=", page.text)
            self.assertNotIn("Guardar borrador", page.text)
            self.assertEqual(self.client.get(self.path + self.month + "&edit=true").status_code, 403)
            self.assertEqual(self.client.get(self.path + "/pdf" + self.month + "&draft=true").status_code, 403)
            for action in ("event", "remove-event", "topic", "remove-topic", "settings", "publish", "discard"):
                self.assertEqual(self.change(action, 0).status_code, 403)
        self.assertIsNone(self.db.scalar(select(WorkPlan)))

    def test_published_month_is_shared_and_only_saved_edits_are_exposed_to_employees(self):
        self.assertEqual(self.change("event", 0, name="Taller de lectura", code="1A 5/12", day=3).status_code, 200)
        self.assertIn("Borrador", self.pdf(draft=True))
        self.actor.role = "user"
        self.assertNotIn("Taller de lectura", self.client.get(self.path + self.month).text)
        self.assertEqual(self.client.get(self.path + "/pdf" + self.month).status_code, 404)
        self.actor.role = "supervisor"
        self.assertEqual(self.change("publish", 1).status_code, 200)
        self.assertEqual(self.change("event", 2, index=0, day=4, code="1A 5/12", name="Nuevo taller").status_code, 200)
        self.assertIn("Nuevo taller", self.pdf(draft=True))
        self.actor.role = "user"
        for rid in (2, 4):
            self.actor._active_residential_id = rid
            html = self.client.get(self.path + self.month).text
            self.assertIn("Taller de lectura", html)
            self.assertNotIn("Nuevo taller", html)
            self.assertNotIn("data-revision", html)
            self.assertIn("Taller de lectura", self.pdf())
        self.actor.role = "supervisor"
        self.assertEqual(self.change("publish", 3).status_code, 200)
        self.assertEqual(self.change("publish", 3).status_code, 409)
        self.actor.role = "user"
        self.assertIn("Nuevo taller", self.client.get(self.path + self.month).text)
        self.assertIn("Enmendado", self.pdf())
        self.assertNotIn("Nuevo taller", self.client.get(self.path + "?month=1&year=2027").text)
        self.assertEqual([a.is_active for a in self.db.scalars(select(FaroAnnouncement).order_by(
            FaroAnnouncement.announcement_id))], [False, True])

    def test_invalid_input_and_failed_notice_never_publish(self):
        self.assertEqual(self.change("event", 0, name="Vacío", day=1).status_code, 422)
        self.assertEqual(self.change("settings", 0, pay=[32]).status_code, 422)
        self.assertEqual(self.change("topic", 0, code="1A 4", name="<script>hola</script>").status_code, 200)
        self.assertEqual(self.change("settings", 0, pay=[21]).status_code, 409)
        self.assertNotIn("<script>hola</script>", self.client.get(self.path + self.month + "&edit=true").text)
        with patch.object(work_plan, "announce_work_plan", side_effect=HTTPException(503, "Avisos")):
            self.assertEqual(self.change("publish", 1).status_code, 503)
        self.assertIsNone(read_plan(self.db, 2026, 12).published)
        self.assertEqual(self.change("discard", 1).status_code, 200)
        self.assertIsNone(read_plan(self.db, 2026, 12).draft)
        self.assertIsNone(self.db.scalar(select(FaroAnnouncement)))

    def test_session_periods_and_program_access(self):
        self.token = "wrong"
        self.assertEqual(self.change("settings", 0, value="Valor").status_code, 403)
        self.assertEqual(self.client.get(self.path + "?year=&month=").status_code, 200)
        self.assertEqual(self.client.get(self.path + "?year=2027&month=13").status_code, 422)
        for month, days in ((2, 28), (8, 31)):
            page = self.client.get(f"{self.path}?year=2026&month={month}&edit=1")
            self.assertEqual(page.text.count('data-date="'), days)
        def denied():
            raise HTTPException(403)
        self.app.dependency_overrides[require_faro_access] = denied
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.assertEqual(self.client.get(self.path + "/pdf" + self.month).status_code, 403)
        self.assertEqual(self.change("publish", 0).status_code, 403)
