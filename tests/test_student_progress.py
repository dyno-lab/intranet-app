import unittest
from datetime import date
from decimal import Decimal

import os
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import Column, MetaData, Table, create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.middleware.sessions import SessionMiddleware

os.environ.setdefault("DB_SERVER", "test-server")
os.environ.setdefault("DB_NAME", "test-db")
os.environ.setdefault("DB_USER", "test-user")
os.environ.setdefault("DB_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-at-least-32-characters")

from app.api.routes import student_progress as routes
from app.core.residential_scope import require_faro_access
from app.models.user_residential import UserResidential
from app.models.platform_permission import PlatformPermission
from app.models.user_platform_permission import UserPlatformPermission
from app.services import student_progress as progress


class ProgressRulesTests(unittest.TestCase):
    def test_school_year_and_summer(self):
        self.assertEqual(progress.school_year(2026, 8), 2026)
        self.assertEqual(progress.school_year(2027, 5), 2026)
        self.assertIsNone(progress.school_year(2027, 6))
        self.assertIsNone(progress.school_year(2027, 7))
        self.assertEqual(progress.default_year(date(2027, 7, 2)), 2026)
        self.assertEqual(progress.default_year(date(2027, 8, 1)), 2027)

    def test_real_values_only_and_recent_decline(self):
        result = progress.comparison([Decimal("0"), None, Decimal("85.25"), Decimal("83")])
        self.assertEqual(result["change"], 83)
        self.assertEqual(result["recent"], Decimal("-2.25"))
        self.assertIsNone(progress.comparison([None, 85, None])["change"])
        self.assertIsNone(progress.comparison([None])["last"])
        self.assertEqual(progress.comparison([73, None, 73])["trend"], "flat")


class StudentProgressTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        metadata = MetaData()
        models = (progress.Proposal, progress.Residential, progress.Report, progress.Item,
                  progress.Participant, progress.Snapshot, progress.Person, UserResidential, progress.DataValidationIssue,
                  PlatformPermission, UserPlatformPermission)
        tables = {model.__tablename__: Table(model.__tablename__, metadata, *[
            Column(column.name, column.type, primary_key=column.primary_key)
            for column in model.__table__.columns]) for model in models}
        metadata.create_all(self.engine)
        progress.SchoolOutcome.__table__.create(self.engine)
        with self.engine.begin() as conn:
            conn.execute(tables["proposals"].insert(), [
                dict(proposal_id=i, name=f"Propuesta {i}", is_active=True) for i in (1, 2)])
            conn.execute(tables["residentials"].insert(), [
                dict(residential_id=i, name=f"Residencial {i}", is_active=True) for i in (1, 2)])
            conn.execute(tables["user_residentials"].insert(), dict(
                user_id=90, residential_id=1, is_active=True))
            conn.execute(tables["participants"].insert(), [
                dict(participant_id=i, nombre=name, apellido_paterno="Prueba", expediente_num=f"FE-DEMO-{i}",
                     residential_id=site) for i, name, site in ((1, "Camila", 1), (2, "Diego", 2),
                                                               (3, "Luz", 2), (4, "Elena", 1))])
            conn.execute(tables["persons"].insert(), dict(person_id=3, legacy_participant_id=3))
            conn.execute(tables["proposal_participants"].insert(), dict(
                proposal_id=1, person_id=3, residential_id=1, nombre="Luz", apellido_paterno="Anterior",
                expediente_num="FE-HIST-1", valid_until=date(2026, 2, 1)))
            conn.execute(tables["school_grade_reports"].insert(), [
                dict(report_id=i, proposal_id=p, residential_id=r, report_year=y, report_month=m)
                for i, p, r, y, m in ((1, 1, 1, 2025, 8), (2, 1, 1, 2025, 12), (3, 1, 1, 2026, 5),
                                      (4, 2, 2, 2026, 5), (5, 2, 1, 2026, 6), (6, 2, 1, 2026, 10),
                                      (7, 2, 1, 2027, 4), (8, 2, 1, 2025, 12))])
            conn.execute(tables["school_grade_report_items"].insert(), [
                dict(report_item_id=i, report_id=rid, participant_id=pid, grade_level=grade,
                     average_grade=score, math_grade=score, elective_1_grade=elective)
                for i, (rid, pid, grade, score, elective) in enumerate((
                    (1, 1, "5", 70, 99), (2, 1, "5", 80, None), (3, 1, "5", 77, 83),
                    (4, 2, "12", 90, None), (5, 1, "5", 100, None), (6, 1, "6", 82, 75),
                    (7, 1, "6", 12, 15), (1, 3, "4", 85, None), (4, 3, "5", 83, None),
                    (3, 4, "EE", None, None), (8, 1, "5", 82, None)), 1)])
        self.user = SimpleNamespace(role="user", user_id=90, username="pruebas")
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="faro-progress-test")
        app.include_router(routes.router, prefix="/ui/reports", dependencies=[Depends(require_faro_access)])

        def db():
            with Session(self.engine) as session:
                yield session

        app.dependency_overrides[routes.get_db] = db
        for mock in [patch("app.core.residential_scope._FARO_PERMISSION_DEPENDENCY", return_value=self.user),
                     patch.object(routes, "local_today", return_value=date(2026, 12, 15))]:
            mock.start()
            self.addCleanup(mock.stop)

        @app.get("/test/site")
        def active(request: Request):
            request.session["active_residential_id"] = 1

        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def page(self, **params):
        response = self.client.get(routes.PATH, params={"year": 2025, **params})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("no-store", response.headers["cache-control"])
        return response

    def test_late_june_close_compares_across_proposals_without_counting_twice(self):
        from sqlalchemy import text
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE proposals SET name='2025-000094-B' WHERE proposal_id=2"))
            conn.execute(text("UPDATE school_grade_reports SET proposal_id=1 WHERE report_id=6"))
            conn.execute(text("UPDATE school_grade_report_items SET participant_id=4 WHERE report_id=5"))
            conn.execute(text("""INSERT INTO school_grade_report_items
                (report_id,participant_id,grade_level,average_grade,math_grade)
                VALUES (6,4,'1',90,80),(5,1,'5',99,99)"""))
        prior = self.page(participant_id=4)
        self.assertEqual(prior.context["student"]["months"], [5])
        self.assertEqual(prior.context["student"]["metric"]["last"], 100)
        self.assertIsNone(prior.context["student"]["metric"]["change"])
        self.assertIn("junio de 2026", prior.text)
        self.assertEqual(self.page(participant_id=1).context["student"]["metric"]["last"], 77)
        page = self.page(participant_id=4, year=2026, subject="math_grade")
        self.assertEqual(page.context["student"]["annual"]["change"], -20)
        self.assertIsNone(page.context["student"]["metric"]["change"])
        self.assertIn("Comparación entre años", page.text)
        self.assertIn("Revisar grado", page.text)
        self.assertTrue(self.page(year=2026, view="summary").context["annual"])
        self.assertFalse(self.page(year=2026, view="summary", compare="within").context["annual"])
        summary = self.page(year=2026, view="summary", compare="previous")
        self.assertEqual([part[2] for part in summary.context["distribution"]], [1, 1, 0, 0])
        self.assertEqual(self.page(year=2026, participant_id=4, proposal_id=1).context["student"]["annual"]["change"], None)
        self.assertIsNone(self.page(year=2026, participant_id=4, subject="english_grade").context["student"]["annual"]["change"])

    def test_catalog_card_next_to_grades_and_hidden_for_viewers(self):
        from fastapi.templating import Jinja2Templates
        template = Jinja2Templates(directory="app/templates").get_template("ui/reports/index.html")
        context = dict(current_user=self.user, report_options=[dict(value="notas", label="Notas")],
                       request=SimpleNamespace(url=SimpleNamespace(path="/ui/reports/"), session={}))
        rendered = template.render(**context)
        self.assertIn('data-report-card="progreso-estudiantil"', rendered)
        self.assertIn('href="/ui/reports/progreso-estudiantil"', rendered)
        self.assertLess(rendered.index('data-report-card="notas"'), rendered.index('data-report-card="progreso-estudiantil"'))
        self.user.role = "viewer"
        self.assertNotIn('data-report-card="progreso-estudiantil"', template.render(**context))

    def test_residential_restricted_in_query_and_history(self):
        response = self.page(subject="math_grade", proposal_id="", residential_id="")
        self.assertIn("Camila Prueba", response.text)
        self.assertIn("logo-faro-esperanza.png", response.text)
        self.assertNotIn("Diego", response.text)
        self.assertNotIn("Residencial 2", response.text)
        self.assertEqual(self.client.get(routes.PATH + "?residential_id=2").status_code, 403)
        self.assertEqual(self.client.get(routes.PATH + "?year=2025&participant_id=2").status_code, 404)
        past = self.page(participant_id=3)
        self.assertIn("FE-HIST-1", past.text)
        self.assertNotIn("FE-DEMO-3", past.text)
        self.assertEqual(past.context["student"]["metric"]["last"], 85)

    def test_academic_history_actual_months_and_overlapping_proposals(self):
        ctx = self.page(participant_id=1, subject="math_grade").context
        self.assertEqual([row["grade"] for row in ctx["history"]], ["5", "6"])
        self.assertEqual(ctx["student"]["months"], [8, 12, 5])
        self.assertEqual(ctx["student"]["metric"]["marks"], [70, 82, 77])
        self.assertEqual(ctx["student"]["metric"]["change"], 7)
        self.assertEqual(ctx["student"]["metric"]["recent"], -5)
        self.assertEqual(ctx["student"]["status"], "promoted")
        self.assertEqual(ctx["history"][1]["metric"]["marks"], [82])
        self.assertEqual(ctx["history"][1]["status"], "open")
        self.assertEqual(self.page(participant_id=1, proposal_id=1).context["student"]["metric"]["recent"], -3)
        self.assertEqual(self.page(participant_id=1, subject="elective_1_grade").context["student"]["metric"]["change"], -16)
        self.assertIn("Sin notas registradas", self.page(participant_id=4).text)

    def test_promotion_follows_next_year_across_proposals_in_history_and_summary(self):
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE school_grade_report_items SET grade_level='7' WHERE participant_id=1 AND report_id<>6"))
            conn.execute(text("UPDATE school_grade_report_items SET grade_level='8', average_grade=NULL WHERE report_id=6"))
        closing = self.page(participant_id=1, proposal_id=1, subject="science_grade")
        self.assertEqual(closing.context["student"]["status"], "promoted")
        self.assertIn("Pasó de grado · Automático", closing.text)
        self.assertIn("7.º → 8.º", closing.text)
        self.assertIn("Corregir resultado", closing.text)
        history = self.page(participant_id=1, year=2026).context["history"]
        self.assertEqual([r["status"] for r in history], ["promoted", "open"])
        summary = self.page(view="summary").context
        self.assertEqual([part[2] for part in summary["distribution"]], [1, 0, 0, 2])
        self.assertEqual(summary["breakdowns"][1], summary["distribution"])
        with Session(self.engine) as db:
            self.assertEqual(db.query(progress.SchoolOutcome).count(), 0)

    def test_recalculates_without_awarding_unverified_or_nonconsecutive_progress(self):
        for grade, expected, label in (
            ("5", "pending", "Posible repetición"), ("7", "pending", "Verificar promoción por examen"),
            ("4", "pending", "Revisar grado"), ("EE", "pending", "Por confirmar"),
            ("6", "promoted", "Pasó de grado · Automático"), (None, "pending", "Por confirmar"),
        ):
            with self.subTest(grade=grade):
                with self.engine.begin() as conn:
                    conn.execute(text("UPDATE school_grade_report_items SET grade_level=:g WHERE report_id=6"), {"g": grade})
                closing = self.page(participant_id=1)
                self.assertEqual(closing.context["student"]["status"], expected)
                self.assertIn(label, closing.text)
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE school_grade_reports SET report_year=2027 WHERE report_id=6"))
            conn.execute(text("UPDATE school_grade_report_items SET grade_level='6' WHERE report_id=6"))
        with patch.object(routes, "local_today", return_value=date(2028, 1, 5)):
            self.assertEqual(self.page(participant_id=1).context["student"]["status"], "promoted")
            with self.engine.begin() as conn:
                conn.execute(text("DELETE FROM school_grade_report_items WHERE report_id=7"))
            self.assertEqual(self.page(participant_id=1).context["student"]["status"], "pending")

    def test_no_future_grade_before_new_school_year_or_from_an_old_proposal(self):
        with patch.object(routes, "local_today", return_value=date(2026, 7, 31)):
            self.assertEqual(self.page(participant_id=1).context["student"]["status"], "pending")
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE school_grade_report_items SET grade_level='3' WHERE report_id=3 AND participant_id=1"))
        # Filtering to an older proposal must not manufacture a 5 -> 6 promotion after a correction.
        for filters in ({}, {"proposal_id": 2}):
            self.assertEqual(self.page(participant_id=1, **filters).context["student"]["status"], "pending")

    def test_manual_override_and_reopened_closure_take_priority(self):
        page = self.page(participant_id=1)
        self.assertEqual(page.context["student"]["status"], "promoted")
        token = page.context["csrf_token"]
        self.assertEqual(self.post(token, outcome="retained").status_code, 303)
        self.assertEqual(self.page(participant_id=1).context["student"]["status"], "retained")
        self.assertEqual(self.post(token, revision=1, outcome="pending").status_code, 303)
        self.assertEqual(self.page(participant_id=1, year=2026).context["history"][0]["status"], "pending")
        self.assertEqual(self.page(view="summary").context["distribution"][0][2], 0)

    def test_transfer_does_not_reveal_next_grade_to_former_site(self):
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE school_grade_reports SET residential_id=2 WHERE report_id=6"))
            conn.execute(text("UPDATE participants SET residential_id=2 WHERE participant_id=1"))
        local = self.page(participant_id=1)
        self.assertEqual(local.context["student"]["status"], "pending")
        self.assertNotIn("5.º → 6.º", local.text)
        self.user.role = "supervisor"
        self.client.cookies.clear()  # A fresh session has no active residential selection.
        global_view = self.page(view="summary").context
        self.assertEqual(global_view["distribution"][0][2], 1)
        self.assertEqual(global_view["breakdowns"][1][0][2], 1)
        self.assertEqual(global_view["breakdowns"][2][0][2], 0)
        self.assertEqual(self.page(residential_id=1, view="summary").context["distribution"][0][2], 0)

    def test_check_filters_and_return_to_selected_student(self):
        self.user.role = "supervisor"
        params = dict(proposal_id=[1,2], residential_id=[1,2], subject="math_grade", focus=2)
        summary = self.page(**params)
        self.assertIn('type="checkbox" name="proposal_id"', summary.text)
        self.assertIn('type="checkbox" name="residential_id"', summary.text)
        self.assertEqual(summary.text.count('<details class="faro-dropdown" name="faro-report-filters">'), 2)
        self.assertEqual(summary.text.count('class="faro-done"'), 2)
        self.assertEqual(len(summary.context["students"]), 4)
        student = self.page(**params, participant_id=2)
        back = student.context["list_url"]
        self.assertIn("Volver al listado", student.text)
        self.assertTrue(back.endswith("#estudiante-2"))
        self.assertEqual(back.count("proposal_id="), 2)
        self.assertEqual(back.count("residential_id="), 2)
        returned = self.client.get(back)
        self.assertEqual(returned.context["subject"], "math_grade")
        self.assertEqual(returned.context["focus"], 2)
        self.assertIsNone(returned.context["student"])
        self.assertNotIn("https://example.org", self.page(participant_id=2,back="https://example.org").text)
        self.client.get("/test/site")
        self.assertEqual(self.client.get(routes.PATH+"?residential_id=2&residential_id=1").status_code,403)

    def test_return_to_original_filters_after_switching_year_and_saving(self):
        self.user.role = "supervisor"
        summary = self.page(view="summary", year=2026, focus=1, compare="previous", subject="math_grade",
                            proposal_id=[1,2], residential_id=[1,2])
        origin = summary.context["summary_url"]
        student = self.page(view="student", participant_id=1, year=2025, origin=origin)
        result = self.post(student.context["csrf_token"], selected_site=[1,2], proposal_id=[1,2],
                           subject="math_grade", compare="previous", origin=origin)
        self.assertEqual(result.status_code, 303)
        returned = self.client.get(result.headers["location"])
        self.assertEqual(returned.context["list_url"], origin + "#estudiante-1")
        self.assertEqual(returned.context["proposal_ids"], (1,2))
        self.assertEqual(returned.context["site_ids"], (1,2))
        self.assertEqual(self.client.get(returned.context["list_url"]).context["year"], 2026)
        self.assertEqual(self.client.get(routes.PATH+"?required_group=proposal_id").status_code,422)

    def test_supervision_counts_once_and_honors_active_site(self):
        self.user.role = "supervisor"
        ctx = self.page().context
        self.assertIsNone(ctx["student"])
        self.assertEqual(len(ctx["students"]), 4)
        self.assertEqual({r["id"] for r in ctx["groups"][2]}, {2, 3})
        self.assertEqual([part[2] for part in ctx["distribution"]], [1, 0, 0, 3])
        self.assertEqual(self.page(participant_id=3).context["student"]["metric"]["change"], -2)
        self.assertEqual(len(self.page(residential_id=1).context["students"]), 3)
        self.client.get("/test/site")
        self.assertEqual(self.client.get(routes.PATH + "?residential_id=2").status_code, 403)

    def test_viewer_denied_and_invalid_filters(self):
        self.user.role = "viewer"
        self.assertEqual(self.client.get(routes.PATH).status_code, 403)
        self.user.role = "admin"
        for value in ("subject=nombre", "year=2029", "proposal_id=99", "residential_id=99"):
            self.assertEqual(self.client.get(routes.PATH + "?" + value).status_code, 422)
        self.assertIn("Sin estudiantes", self.page(year=2026, residential_id=2).text)
        self.assertIn("Diego", self.page(residential_id=2).text)

    def post(self, token, **changes):
        form = dict(participant_id=1, year=2025, residential_id=1, grade="5", revision=0,
                    outcome="promoted", csrf_token=token, verified="on")
        form.update(changes)
        return self.client.post(routes.PATH + "/resultado", data=form, follow_redirects=False)

    def test_result_audited_and_corrections_restricted(self):
        token = self.page(participant_id=1).context["csrf_token"]
        result = self.post(token)
        self.assertEqual(result.status_code, 303, result.text)
        response = self.client.get(result.headers["location"])
        self.assertEqual(response.context["student"]["status"], "promoted")
        self.assertIn("pruebas", response.text)
        self.assertIn('Guardar corrección', response.text)
        self.assertEqual(self.post(token, outcome="retained").status_code, 409)
        self.assertEqual(self.post(token, outcome="retained", revision=1).status_code, 303)
        self.assertEqual(self.page(participant_id=1).context["student"]["status"], "retained")
        self.user.role = "supervisor"
        self.user.username = "supervision"
        self.assertEqual(self.post(token, outcome="promoted", revision=1).status_code, 409)
        self.assertEqual(self.post(token, outcome="promoted", revision=2).status_code, 303)
        response = self.page(participant_id=1)
        self.assertIn("Historial de confirmaciones", response.text)
        self.assertIn("supervision", response.text)
        self.assertIn("pruebas", response.text)
        self.assertEqual(response.context["distribution"][0][-1], 1)
        self.assertEqual(response.context["student"]["metric"]["marks"], [70, 82, 77])
        self.user.role = "user"
        self.assertEqual(self.post(token, outcome="pending", revision=3).status_code, 303)
        self.assertEqual(self.page(participant_id=1).context["student"]["status"], "pending")

    def test_local_correction_cannot_override_outcome_from_another_residence(self):
        from datetime import datetime
        with Session(self.engine) as db:
            db.add(progress.SchoolOutcome(participant_id=1, school_year=2025, residential_id=2,
                   grade_level="5", revision=1, outcome="promoted", user_id=90,
                   username="otra cuenta", confirmed_at=datetime(2026,6,1)))
            db.commit()
        page = self.page(participant_id=1)
        self.assertNotIn("otra cuenta", page.text)
        self.assertNotIn("Guardar corrección", page.text)
        self.assertEqual(self.post(page.context["csrf_token"], outcome="retained", revision=1).status_code, 403)

    def test_cannot_confirm_before_may_or_outside_scope(self):
        token = self.page().context["csrf_token"]
        self.assertEqual(self.post("invalid").status_code, 403)
        self.assertEqual(self.post(token, verified="off").status_code, 422)
        self.assertEqual(self.post(token, grade="6", year=2026).status_code, 422)
        self.assertEqual(self.post(token, grade="3").status_code, 409)
        self.assertEqual(self.post(token, participant_id=3, grade="4").status_code, 403)
        self.assertEqual(self.post(token, participant_id=2, residential_id=2).status_code, 403)
        self.assertEqual(self.post(token, participant_id=2).status_code, 404)
        self.assertEqual(self.post(token, outcome="graduated").status_code, 422)
        self.assertEqual(self.page(participant_id=1).context["student"]["status"], "promoted")
        self.assertNotIn('id="outcome"', self.page(year=2026).text)
        with patch.object(routes, "local_today", return_value=date(2027, 5, 30)):
            self.assertEqual(self.post(token, grade="6", year=2026).status_code, 422)
        with patch.object(routes, "local_today", return_value=date(2027, 5, 31)):
            self.assertEqual(self.post(token, grade="6", year=2026).status_code, 303)
        self.assertEqual(self.page(year=2025, participant_id=1).context["student"]["status"], "promoted")
        with Session(self.engine) as db:
            self.assertIsNone(db.get(progress.SchoolOutcome, (1, 2025, 1)))

    def test_graduation_separate_from_promotion(self):
        self.user.role = "admin"
        closing = self.page(participant_id=2)
        self.assertIn("Confirmar graduación", closing.text)
        self.assertEqual(closing.context["student"]["status"], "pending")
        token = closing.context["csrf_token"]
        params = dict(participant_id=2, grade="12", residential_id=2)
        self.assertEqual(self.post(token, **params).status_code, 422)
        self.assertEqual(self.post(token, outcome="graduated", **params).status_code, 303)
        self.assertEqual([part[2] for part in self.page().context["distribution"]], [1, 0, 1, 2])
