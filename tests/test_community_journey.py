"""Exercise the user journey across the real routers with one isolated database."""
import unittest
from datetime import date
from urllib.parse import parse_qs, urlparse

from sqlalchemy import event, func, select
from sqlalchemy.dialects import mssql
from sqlalchemy.orm import Session

import test_community_routes as route_fixture
from app.models.community import CPFiscalYear, CPParticipant
from app.models.community_activity import CPActivity, CPADMServiceType, CPFiscalActivity
from app.models.community_fiscal import CPFiscalParticipant, CPFiscalState
from app.models.community_operations import CPActivitySession, CPGradeReport
from app.services.community_fiscal import is_enrolled_on, snapshot_for_participant


class CommunityJourneyTests(unittest.TestCase):
    def setUp(self):
        route_fixture.CommunityRouteTests.setUp(self)
        self.mssql_selects = []

        def validate_mssql_predicates(state):
            if not state.is_select or state.session.get_bind() is not self.engine:
                return
            # SQLite accepts IS 1, but SQL Server BIT predicates require = 1.
            # Compile the actual SELECTs emitted by this journey, without
            # connecting to SQL Server or changing the isolated storage fixture.
            sql = str(state.statement.compile(dialect=mssql.dialect()))
            self.assertNotRegex(sql, r"\bIS\s+(?:NOT\s+)?(?:[01]\b|TRUE\b|FALSE\b)")
            self.mssql_selects.append(sql)

        event.listen(Session, "do_orm_execute", validate_mssql_predicates)
        self.addCleanup(event.remove, Session, "do_orm_execute", validate_mssql_predicates)

    tearDown = route_fixture.CommunityRouteTests.tearDown
    token = route_fixture.CommunityRouteTests.token
    login = route_fixture.CommunityRouteTests.login
    participant_data = route_fixture.CommunityRouteTests.participant_data

    def post(self, path, **data):
        response = self.client.post(path, data={"token": self.csrf, **data})
        self.assertEqual(response.status_code, 303, response.text)
        self.assertNotIn("error", parse_qs(urlparse(response.headers["location"]).query), response.headers["location"])
        return response

    def test_registration_to_multiyear_reports_preserves_identity_and_history(self):
        self.csrf = self.login()
        self.post("/community/fiscal-years", code="FY24", name="Año de prueba", start_date="2024-01-01", end_date="2024-12-31")
        response = self.post("/community/participants", **self.participant_data(self.csrf, fecha_nacimiento="2010-03-01"))
        record_path = response.headers["location"].split("?")[0]
        with Session(self.engine) as db:
            fiscal_id = db.scalar(select(CPFiscalYear.fiscal_year_id))
            participant = db.scalar(select(CPParticipant))
            pid, original_number = participant.participant_id, participant.expediente_num
        self.post("/community/fiscal-participants/sync", fiscal_year_id=fiscal_id, participant_ids=[pid])
        for path in ("/community/participants", "/community/participants/new", "/community/participants/export.csv"):
            roster = self.client.get(path, params={"program_id": self.voca_id, "age_min": 0, "age_max": 21})
            self.assertEqual(roster.status_code, 200, roster.text[:200])
        fiscal_page = self.client.get("/community/fiscal-participants", params={"fiscal_year_id": fiscal_id})
        self.assertEqual(fiscal_page.status_code, 200, fiscal_page.text)
        membership_page = self.client.get(f"{record_path}/memberships", params={"fiscal_year_id": fiscal_id})
        self.assertEqual(membership_page.status_code, 200, membership_page.text)
        for program_id in (self.voca_id, self.tanf_id):
            selection = {"fiscal_year_id": fiscal_id, "program_id": program_id}
            self.post(f"{record_path}/memberships", **selection, action="enroll", effective_date="2024-01-01", reason="Inscripción")
            self.post("/community/activities", **selection, fiscal_year_ids=[fiscal_id], code="TALLER", description="Taller de prueba")
            self.post("/community/adm/service-types", **selection, name="Orientación")
            with Session(self.engine) as db:
                activity_id = db.scalar(select(CPActivity.activity_id).where(CPActivity.program_id == program_id))
                type_id = db.scalar(select(CPADMServiceType.adm_service_type_id).where(CPADMServiceType.program_id == program_id))
            self.post(f"/community/adm/service-types/{type_id}/activities", **selection, activity_id=activity_id)
            attendance = self.post("/community/attendance", **selection, activity_id=activity_id, session_date="2024-02-10")
            attendance_page = self.client.get("/community/attendance", params=selection)
            self.assertEqual(attendance_page.status_code, 200, attendance_page.text)
            self.post(attendance.headers["location"].split("?")[0], present_participant_ids=[pid])
        report = self.post("/community/school-grades", fiscal_year_id=fiscal_id, program_id=self.voca_id, report_year=2024, report_month=2)
        self.post(report.headers["location"].split("?")[0] + "/participants", participant_id=pid, grade_level="8", spanish_grade="90", english_grade="80")
        params = {"fiscal_year_id": fiscal_id, "program_ids": [self.voca_id, self.tanf_id], "report_type": "por-programa"}
        result = self.client.get("/community/reports", params=params)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIn("<strong>1</strong> participantes no duplicados", result.text)
        self.assertIn("<strong>2</strong> participaciones", result.text)
        record = self.client.get(record_path, params={"fiscal_year_id": fiscal_id, "program_id": self.voca_id,
                                                      "from_date": "2024-02-01", "to_date": "2024-02-29"})
        self.assertEqual(record.status_code, 200, record.text[:200])
        self.assertEqual(record.context["record"]["participation_total"], 2)
        self.assertEqual(record.context["record"]["history_total"], 1)
        self.assertEqual(record.context["record"]["chart_total"], 1)
        self.post(f"{record_path}/memberships", fiscal_year_id=fiscal_id, program_id=self.tanf_id, action="discharge", effective_date="2024-03-01", reason="Baja solo TANF")
        with Session(self.engine) as db:
            self.assertTrue(is_enrolled_on(db, pid, self.voca_id, fiscal_id, date(2024, 3, 2)))
            self.assertFalse(is_enrolled_on(db, pid, self.tanf_id, fiscal_id, date(2024, 3, 2)))
        self.post(f"/community/fiscal-years/{fiscal_id}/status", action="close")
        self.post(f"{record_path}/edit", **self.participant_data(self.csrf, nombre="Nombre actual", pueblo="Mayagüez", fecha_nacimiento="2010-03-01"))
        with Session(self.engine) as db:
            self.assertEqual(snapshot_for_participant(db, pid, fiscal_id)["nombre"], "Ana")
            self.assertTrue(db.get(CPFiscalState, fiscal_id).snapshots_frozen)
        for output in ("pdf", "excel"):
            download = self.client.get("/community/reports", params={**params, "output": output})
            self.assertEqual(download.status_code, 200, download.text[:200] if output == "pdf" else "")
            self.assertGreater(len(download.content), 1000)
        self.post("/community/fiscal-years", code="FY25", name="Siguiente año", start_date="2025-01-01", end_date="2025-12-31", copy_from=fiscal_id)
        with Session(self.engine) as db:
            next_id = db.scalar(select(CPFiscalYear.fiscal_year_id).where(CPFiscalYear.code == "FY25"))
            self.assertEqual(db.scalar(select(func.count()).select_from(CPFiscalActivity).where(CPFiscalActivity.fiscal_year_id == next_id)), 2)
            for model in (CPFiscalParticipant, CPActivitySession, CPGradeReport):
                self.assertEqual(db.scalar(select(func.count()).select_from(model).where(model.fiscal_year_id == next_id)), 0)
            self.assertEqual(db.get(CPParticipant, pid).expediente_num, original_number)
        self.post("/community/fiscal-participants/sync", fiscal_year_id=next_id, participant_ids=[pid])
        self.post(f"{record_path}/memberships", fiscal_year_id=next_id, program_id=self.voca_id, action="enroll", effective_date="2025-01-01", reason="Continuidad")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(CPParticipant)), 1)
            self.assertEqual(snapshot_for_participant(db, pid, next_id)["nombre"], "Nombre actual")
            self.assertEqual(snapshot_for_participant(db, pid, fiscal_id)["nombre"], "Ana")
        self.assertTrue(self.mssql_selects, "The journey must compile its real SELECT statements for SQL Server.")

    def test_activity_setting_controls_detail_for_each_session(self):
        self.csrf = self.login()
        self.post("/community/fiscal-years/program-period", program_id=self.voca_id,
                  start_date="2024-07-01", end_date="2025-06-30")
        with Session(self.engine) as db:
            year_id = db.scalar(select(CPFiscalYear.fiscal_year_id).where(CPFiscalYear.program_id == self.voca_id))
        scope = {"program_id": self.voca_id, "fiscal_year_id": year_id}
        self.post("/community/activities", **scope, fiscal_year_ids=[year_id], code="1.a.2",
                  description="Visita al hogar", allows_session_detail="true")
        self.post("/community/activities", **scope, fiscal_year_ids=[year_id], code="2.b.1", description="Taller")

        options = self.client.get("/community/attendance/activities", params=scope)
        self.assertEqual(options.status_code, 200)
        visit, workshop = sorted(options.json()["activities"], key=lambda row: row["label"])
        self.assertTrue(visit["allows_session_detail"])
        self.assertFalse(workshop["allows_session_detail"])
        purposes = ["Reforzar la unión familiar con recursos psicológicos.", "Dar seguimiento a los acuerdos."]
        paths = []
        for day, purpose in zip(("2024-07-12", "2024-07-18"), purposes):
            response = self.post("/community/attendance", **scope, activity_id=visit["id"],
                                 session_date=day, session_detail=purpose, notes="Nota general")
            paths.append(response.headers["location"].split("?")[0])
        self.post("/community/attendance", **scope, activity_id=visit["id"], session_date="2024-07-19")
        self.post("/community/attendance", **scope, activity_id=workshop["id"], session_date="2024-07-20")

        with Session(self.engine) as db:
            sessions = db.scalars(select(CPActivitySession).order_by(CPActivitySession.session_date)).all()
            self.assertEqual([row.session_detail for row in sessions], [*purposes, None, None])
            self.assertEqual(sessions[0].notes, "Nota general")
            self.assertEqual(db.get(CPActivity, visit["id"]).description, "Visita al hogar")
        self.post(f"/community/activities/{visit['id']}/edit", **scope, code="1.a.2",
                  description="Visita al hogar", active="true", allows_session_detail="false")
        for index, path in enumerate(paths):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertIn(purposes[index], page.text)
            self.assertNotIn(purposes[1 - index], page.text)

    def test_shared_calendar_independent_close_sync_alerts_and_reports(self):
        self.csrf = self.login()
        url = "/community/fiscal-years/program-period"
        self.post(url, program_id=self.voca_id, start_date="2024-07-01", end_date="2025-06-30")
        with Session(self.engine) as db:
            annual = db.scalar(select(CPFiscalYear.fiscal_year_id).where(CPFiscalYear.program_id == self.voca_id))
        self.post(url, program_id=self.tanf_id, calendar_from=annual)
        with Session(self.engine) as db:
            reused = db.scalar(select(CPFiscalYear.fiscal_year_id).where(CPFiscalYear.program_id == self.tanf_id))
            self.assertNotEqual(reused, annual)

        data = self.participant_data(self.csrf, fecha_solicitud="2024-07-01")
        record_path = self.post("/community/participants", **data).headers["location"].split("?")[0]
        with Session(self.engine) as db:
            pid = db.scalar(select(CPParticipant.participant_id))
        for program_id, year_id in [(self.voca_id, annual), (self.tanf_id, reused)]:
            selection = {"program_id": program_id, "fiscal_year_id": year_id}
            self.post("/community/fiscal-participants/sync", fiscal_year_id=year_id, participant_ids=[pid])
            self.post(record_path + "/memberships", **selection, action="enroll", effective_date="2024-07-01", reason="Alta")
            self.post("/community/activities", **selection, fiscal_year_ids=[year_id], code="TALLER")
            with Session(self.engine) as db:
                activity_id = db.scalar(select(CPActivity.activity_id).where(CPActivity.program_id == program_id))
            session = self.post("/community/attendance", **selection, activity_id=activity_id, session_date="2024-07-10")
            self.post(session.headers["location"].split("?")[0], present_participant_ids=[pid])

        def report(year_id, programs, kind):
            response = self.client.get("/community/reports", params={"fiscal_year_id": year_id, "program_ids": programs,
                "report_type": kind, "period_type": "custom", "start_date": "2024-07-01", "end_date": "2024-07-31"})
            self.assertEqual(response.status_code, 200, response.text[:300])
            return response.context["result"]

        original_rows = report(annual, [self.voca_id], "bonafide")["rows"]
        self.post(f"/community/fiscal-years/{annual}/status", action="close")
        self.post(record_path + "/edit", **{**data, "pueblo": "Mayagüez"})
        dashboard = self.client.get("/community/participants/new").context["dashboard"]
        self.assertEqual({r["program_id"]: r["pending_sync_count"] for r in dashboard["program_rows"]},
                         {self.voca_id: 0, self.tanf_id: 1, self.icp_id: 0})
        alert_tasks = self.client.get("/community/alerts").context["items"]
        self.assertEqual([(task["program"].program_id, task["fiscal_year_id"], task["count"]) for task in alert_tasks],
                         [(self.tanf_id, reused, 1)])
        self.post("/community/fiscal-participants/sync", fiscal_year_id=reused, participant_ids=[pid], mode="pending")
        self.assertEqual(self.client.get("/community/alerts").context["items"], [])
        self.assertEqual(report(annual, [self.voca_id], "bonafide")["rows"], original_rows)
        self.assertIn("Mayagüez", report(reused, [self.tanf_id], "bonafide")["rows"][0])
        consolidated = report(0, [self.voca_id, self.tanf_id], "por-programa")
        self.assertEqual((consolidated["unique_count"], consolidated["attendance_count"]), (1, 2))
        self.assertEqual([row[1:] for row in consolidated["rows"]], [[1, 1], [1, 1], [1, 2]])
