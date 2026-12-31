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
from app.models.activity_code import ActivityCode
from app.models.notification import FaroAnnouncement
from app.models.work_plan import WorkPlan
from app.services.work_plan_store import read_plan, write_plan


class WorkPlanRouteTests(unittest.TestCase):
    path = "/ui/plan-trabajo"
    month = "?year=2026&month=12"

    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        for table in (WorkPlan.__table__, FaroAnnouncement.__table__, ActivityCode.__table__):
            table.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.db.add(ActivityCode(activity_code_id=101, code="1.a.5", description="Ciencia y tecnología"))
        self.db.commit()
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

    def test_editors_get_all_active_codes_in_numeric_order_across_proposals(self):
        self.db.add_all([
            ActivityCode(code="1.a.10", description="Actividad diez", proposal_id=2),
            ActivityCode(code="1.a.2", description="Actividad dos", proposal_id=1),
            ActivityCode(code="2.f.3", description="Intercesoría laboral"),
            ActivityCode(code="4.b.11", description="Deporte en grupo"),
            ActivityCode(code="3.b.31", description="Arte en grupo"),
            ActivityCode(code="OT-99", description="Actividad local sin grupo"),
            ActivityCode(code="2.c.3", description="Actividad retirada", is_active=False),
        ])
        self.db.commit()
        for role in ("admin", "supervisor"):
            self.actor.role = role
            page = self.client.get(self.path + self.month + "&edit=true").text
            self.assertLess(page.index("Actividad dos"), page.index("Actividad diez"))
            for name in ("Intercesoría laboral", "Deporte en grupo", "Arte en grupo", "Actividad local sin grupo"):
                self.assertIn(name, page)
            self.assertNotIn("Actividad retirada", page)
            self.assertNotIn("1A 4/11", page)
            self.assertNotIn("Otro código o combinación", page)
            self.assertIn("Buscar actividad", page)
        self.actor.role = "user"
        self.assertNotIn("Actividad dos", self.client.get(self.path + self.month).text)

    def test_catalog_snapshot_free_highlight_and_pdf(self):
        activity = ActivityCode(code="2.f.3", description="Orientación para el empleo")
        self.db.add(activity)
        self.db.commit()
        key = activity.activity_code_id
        edit = self.client.get(self.path + self.month + "&edit=true").text
        self.assertIn("Texto libre destacado", edit)
        self.assertNotIn("Día de los Dorados", edit)
        self.assertEqual(self.change("event", 0, kind="golden", day=5, name="   ").status_code, 422)
        self.assertEqual(self.change("event", 0, kind="golden", day=5, name="Día de la familia").status_code, 200)
        self.assertEqual(self.change("event", 1, activity_code_id=key, day=7, name="Empleo").status_code, 200)
        self.assertEqual(self.change("topic", 2, activity_code_id=key, name="Tema laboral").status_code, 200)
        state = read_plan(self.db, 2026, 12)
        self.assertEqual(state.draft["events"][0]["code"], "")
        self.assertEqual(state.draft["events"][1]["code"], "2B 3.f")
        self.assertEqual(state.draft["events"][1]["activity_code_id"], key)
        self.assertEqual(self.change("publish", 3).status_code, 200)
        self.actor.role = "user"
        view = self.client.get(self.path + self.month).text
        self.assertIn("Día de la familia", view)
        self.assertNotIn("Día de los Dorados", view)
        pdf = self.pdf()
        for text in ("Día de la familia", "Empleo", "Tema laboral"):
            self.assertIn(text, pdf)

    def test_no_combined_codes_in_form_or_server_side(self):
        self.db.add_all([ActivityCode(activity_code_id=102, code="1A 4/11"),
                         ActivityCode(activity_code_id=103, code="1.a.9", is_active=False)])
        self.db.commit()
        page = self.client.get(self.path + self.month + "&edit=true")
        self.assertNotIn("1A 4/11", page.text)
        for payload in ({"code": "1A 4/11"}, {"activity_code_id": 102}, {"activity_code_id": 103},
                        {"activity_code_id": 404}, {"activity_code_id": 101, "kind": "golden"}):
            self.assertEqual(self.change("event", 0, day=3, name="Prueba", **payload).status_code, 422)
        self.assertEqual(read_plan(self.db, 2026, 12).revision, 0)

    def test_old_draft_is_split_for_review_and_publication_without_overwriting_history_on_read(self):
        from app.services.work_plan import empty_plan
        plan = empty_plan()
        plan["events"] = [{"day": 3, "kind": "activity", "code": "1A 4/11", "name": "Lectura"}]
        write_plan(self.db, 2026, 12, 0, "save", 1, plan)
        write_plan(self.db, 2026, 12, 1, "publish", 1)
        write_plan(self.db, 2026, 12, 2, "save", 1, {**plan, "value": "Respeto"})
        self.db.commit()
        self.assertIn("1A 4/11", self.pdf())
        self.assertNotIn("1A 4/11", self.pdf(draft=True))
        self.assertIn("1A 11", self.client.get(self.path + self.month + "&edit=true").text)
        self.assertEqual(read_plan(self.db, 2026, 12).published, plan)
        self.assertEqual(read_plan(self.db, 2026, 12).revision, 3)
        self.assertEqual(self.change("publish", 3).status_code, 200)
        saved = read_plan(self.db, 2026, 12)
        self.assertEqual([e["code"] for e in saved.published["events"]], ["1A 4", "1A 11"])
        self.assertIsNone(saved.draft)

    def test_read_only_users_cannot_edit_even_with_a_valid_token(self):
        for role in ("user", "viewer"):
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

    def test_admin_can_copy_edit_discard_and_publish_the_shared_plan(self):
        self.actor.role = "admin"
        self.actor.user_id = 3
        self.client.cookies.clear()
        page = self.client.get(self.path + self.month)
        self.assertIn("Administrador · Consulta", page.text)
        self.assertEqual(self.change("copy", 0).status_code, 403)
        self.token = re.search('data-csrf="([^"]+)"', page.text)[1]
        self.assertEqual(self.change("copy", 0).status_code, 200)
        editor = self.client.get(self.path + self.month + "&edit=true&result=save")
        self.assertEqual(editor.status_code, 200)
        self.assertIn("Administrador · Edición", editor.text)
        self.assertIn("Borrador guardado", editor.text)
        self.assertIn("Guardar borrador", editor.text)
        self.assertIn("Descartar borrador", editor.text)
        self.assertIn("Publicar plan", editor.text)
        self.assertIn("Borrador", self.pdf(draft=True))
        self.assertEqual(self.change("discard", 1).status_code, 200)
        self.assertEqual(self.change("event", 2, day=4, activity_code_id=101, name="Lectura").status_code, 200)
        self.assertEqual(self.change("publish", 3).status_code, 200)
        self.assertIn("Editar plan", self.client.get(self.path + self.month).text)
        self.assertEqual(self.change("event", 4, index=0, day=5, activity_code_id=101, name="Arte").status_code, 200)
        self.assertIn("Publicar enmienda", self.client.get(self.path + self.month + "&edit=true").text)
        self.assertEqual(self.change("publish", 5).status_code, 200)
        self.actor.role = "supervisor"
        self.assertIn("Arte", self.pdf())
        self.assertEqual(self.db.scalar(select(WorkPlan)).published_by_user_id, 3)
        self.assertEqual(self.db.scalar(select(FaroAnnouncement).where(FaroAnnouncement.is_active)).created_by_user_id, 3)

    def test_published_month_is_shared_and_only_saved_edits_are_exposed_to_employees(self):
        self.assertEqual(self.change("event", 0, name="Taller de lectura", activity_code_id=101, day=3).status_code, 200)
        self.assertIn("Borrador", self.pdf(draft=True))
        self.actor.role = "user"
        self.assertNotIn("Taller de lectura", self.client.get(self.path + self.month).text)
        self.assertEqual(self.client.get(self.path + "/pdf" + self.month).status_code, 404)
        self.actor.role = "supervisor"
        self.assertEqual(self.change("publish", 1).status_code, 200)
        self.assertEqual(self.change("event", 2, index=0, day=4, activity_code_id=101, name="Nuevo taller").status_code, 200)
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
        self.assertEqual(self.change("topic", 0, activity_code_id=101, name="<script>hola</script>").status_code, 200)
        self.assertEqual(self.change("settings", 0, pay=[21]).status_code, 409)
        self.assertNotIn("<script>hola</script>", self.client.get(self.path + self.month + "&edit=true").text)
        with patch.object(work_plan, "announce_work_plan", side_effect=HTTPException(503, "Avisos")):
            self.assertEqual(self.change("publish", 1).status_code, 503)
        self.assertIsNone(read_plan(self.db, 2026, 12).published)
        self.assertEqual(self.change("discard", 1).status_code, 200)
        self.assertIsNone(read_plan(self.db, 2026, 12).draft)
        self.assertIsNone(self.db.scalar(select(FaroAnnouncement)))

    def test_december_copy_is_a_preview_not_a_publication(self):
        for role in ("admin", "supervisor"):
            self.actor.role = role
            page = self.client.get(self.path + self.month)
            self.assertIn("Vista previa", page.text)
            self.assertIn("La ciencia de la Navidad", page.text)
            self.assertIn("Usar como borrador", page.text)
            self.assertIn("data-csrf=", page.text)
            response = self.client.get(self.path + "/pdf" + self.month + "&example=true")
            self.assertEqual(response.status_code, 200)
            pages = PdfReader(BytesIO(response.content)).pages
            self.assertEqual(len(pages), 1)
            self.assertIn("Borrador", pages[0].extract_text())
            self.assertEqual(self.client.get(self.path + "/pdf" + self.month).status_code, 404)
        for role in ("user", "viewer"):
            self.actor.role = role
            self.assertNotIn("La ciencia de la Navidad", self.client.get(self.path + self.month).text)
            for suffix in ("", "/pdf"):
                self.assertEqual(self.client.get(self.path + suffix + self.month + "&example=true").status_code, 403)
            self.assertEqual(self.change("copy", 0).status_code, 403)
        self.assertIsNone(self.db.scalar(select(WorkPlan)))
        self.assertIsNone(self.db.scalar(select(FaroAnnouncement)))

    def test_copy_preserves_december_schedule_and_never_replaces_real_work(self):
        self.assertEqual(self.change("copy", 0, month=11).status_code, 422)
        self.assertEqual(self.change("copy", 0, year=2027).status_code, 422)
        self.assertEqual(self.change("copy", 0).status_code, 200)
        plan = read_plan(self.db, 2026, 12).draft
        self.assertEqual((plan["value"], plan["pay"], plan["check"]), ("Todos", [4, 18], [14, 28]))
        self.assertEqual(len(plan["events"]), 90)
        self.assertEqual(len(plan["topics"]), 21)
        self.assertFalse(any("/" in r["code"] for r in plan["events"] + plan["topics"]))
        self.assertEqual([e["code"] for e in plan["events"] if e["day"] == 2 and e["name"].startswith("Tutorías")],
                         ["1A 4", "1A 11"])
        self.assertEqual([e["code"] for e in plan["events"] if e["day"] == 10 and e["name"].startswith("Arte")],
                         ["3C 31", "4D 11"])
        for kind, dates in (("golden", [3, 10, 17]), ("last", [17]), ("closed", [21, 22, 23, 24, 25, 31])):
            self.assertEqual([e["day"] for e in plan["events"] if e["kind"] == kind], dates)
        self.assertIn("Microempresarismo y/o desarrollo de destrezas",
                      [e["name"] for e in plan["events"] if e["day"] == 9 and e["code"] == "2B 6"])
        self.assertEqual(self.change("copy", 0).status_code, 409)
        self.assertEqual(self.change("settings", 1, value="Nuevo valor").status_code, 200)
        self.assertEqual(self.change("copy", 2).status_code, 409)
        self.assertEqual(read_plan(self.db, 2026, 12).draft["value"], "Nuevo valor")
        self.assertIsNone(self.db.scalar(select(FaroAnnouncement)))
        self.assertEqual(self.change("publish", 2).status_code, 200)
        self.assertEqual(self.change("copy", 3).status_code, 409)
        self.assertIn("Nuevo valor", self.client.get(self.path + self.month).text)
        self.assertNotIn("Usar como borrador", self.client.get(self.path + self.month + "&example=true").text)
        self.assertIn("Nuevo valor", self.pdf())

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
