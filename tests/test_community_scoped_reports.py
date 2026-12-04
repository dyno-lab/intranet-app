"""Report boundaries when a single expediente is served under two program calendars."""
from datetime import date
from io import BytesIO

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pypdf import PdfReader
from starlette.middleware.sessions import SessionMiddleware

from test_community_reports import _ReportFixture
from app.api.deps import get_db
from app.api.routes import community_reports
from app.core.community_access import CommunityContext, require_community_context
from app.models.community import CPFiscalYear
from app.services.community_activity import assign_adm_activity, create_activity, create_adm_service_type
from app.services.community_fiscal import enroll_participant, set_fiscal_status, sync_participants
from app.services.community_operations import create_activity_session, create_grade_report, save_grade_item, set_session_attendance


class ScopedReportTests(_ReportFixture):
    def setUp(self):
        super().setUp()
        self.first, self.last = date(2025, 7, 1), date(2025, 12, 31)
        self.periods = {}
        for program, end, day in ((self.voca, date(2026, 6, 30), 10), (self.tanf, self.last, 11)):
            period = CPFiscalYear(program_id=program.program_id, code='AF-' + program.code,
                                  name='Período de prueba', start_date=self.first, end_date=end)
            self.db.add(period)
            self.db.flush()
            self.periods[program.program_id] = period
            year_id, pid = period.fiscal_year_id, self.person.participant_id
            sync_participants(self.db, year_id, [pid], actor_user_id=self.actor.user_id)
            enroll_participant(self.db, participant_id=pid, program_id=program.program_id,
                               fiscal_year_id=year_id, start_date=self.first, actor_user_id=self.actor.user_id)
            activity = create_activity(self.db, program_id=program.program_id, code='Visita', description='Visita',
                                       fiscal_year_ids=[year_id])
            service = create_adm_service_type(self.db, program_id=program.program_id, fiscal_year_id=year_id, name='Visitas')
            assign_adm_activity(self.db, service_type_id=service.adm_service_type_id, program_id=program.program_id,
                                fiscal_year_id=year_id, activity_id=activity.activity_id)
            session = create_activity_session(self.db, fiscal_year_id=year_id, program_id=program.program_id,
                                              activity_id=activity.activity_id, session_date=date(2025, 8, day),
                                              actor_user_id=self.actor.user_id)
            set_session_attendance(self.db, session_id=session.session_id, present_participant_ids=[pid])
            grade = create_grade_report(self.db, fiscal_year_id=year_id, program_id=program.program_id,
                                        report_year=2025, report_month=8, actor_user_id=self.actor.user_id)
            save_grade_item(self.db, report_id=grade.report_id, participant_id=pid,
                            fields={'grade_level': '8', 'spanish_grade': 88})
        first = self.periods[self.voca.program_id]
        set_fiscal_status(self.db, first.fiscal_year_id, closed=True, actor_user_id=self.actor.user_id)
        self.person.nombre = 'Nombre corregido'
        self.person.pueblo = 'Mayagüez'
        sync_participants(self.db, self.periods[self.tanf.program_id].fiscal_year_id,
                          [self.person.participant_id], actor_user_id=self.actor.user_id)
        self.db.commit()

    def consolidated(self, kind):
        return self.report(kind, fiscal_year_id=None, start_date=self.first, end_date=self.last)

    def test_closed_and_open_periods_keep_independent_report_copies(self):
        for program, expected in ((self.voca, 'Ponce'), (self.tanf, 'Mayagüez')):
            result = self.report('bonafide', fiscal_year_id=self.periods[program.program_id].fiscal_year_id,
                                 program_ids={program.program_id}, start_date=self.first, end_date=self.last)
            self.assertEqual(result['rows'][0][4], expected)
            self.assertEqual((result['unique_count'], result['attendance_count']), (1, 1))
        self.assertEqual(self.consolidated('por-programa')['rows'], [
            ['TANF-M', 1, 1], ['VOCA', 1, 1], ['Total consolidado sin duplicados', 1, 2]])
        self.assertEqual(self.consolidated('bonafide')['rows'][0][4], 'Mayagüez')
        self.assertEqual(sum(row[3] for row in self.consolidated('no-duplicados')['rows']), 1)
        participations = self.consolidated('participaciones')['sections'][0]['rows']
        self.assertEqual([(row[1], row[4].split()[0]) for row in participations], [('VOCA', 'María'), ('TANF-M', 'Nombre')])
        grades = self.consolidated('notas')
        self.assertEqual((grades['unique_count'], grades['attendance_count']), (1, 2))
        self.assertEqual({(r[0], r[3].split()[0]) for r in grades['rows']}, {('VOCA', 'María'), ('TANF-M', 'Nombre')})
        adm = self.consolidated('adm')
        self.assertEqual((adm['unique_count'], adm['attendance_count']), (1, 2))
        self.assertEqual({tuple(row) for row in adm['rows']}, {('VOCA', 'Visitas', 1, 1, 1), ('TANF-M', 'Visitas', 1, 1, 1)})

    def test_route_consolidates_exports_and_checks_scoped_period_visibility(self):
        context = CommunityContext(self.actor, 'supervisor', (self.voca, self.tanf))
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key='reports-scope-tests')
        app.mount('/static', StaticFiles(directory='app/static'), name='static')
        app.include_router(community_reports.router)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[require_community_context] = lambda: context
        params = dict(fiscal_year_id=0, program_ids=[self.voca.program_id, self.tanf.program_id],
                      report_type='por-programa', period_type='custom', start_date=str(self.first), end_date=str(self.last))
        with TestClient(app) as client:
            response = client.get('/community/reports', params=params)
            self.assertEqual(response.status_code, 200, response.text[:300])
            self.assertIn('Total consolidado sin duplicados', response.text)
            excel = client.get('/community/reports', params={**params, 'output': 'excel'})
            workbook = load_workbook(BytesIO(excel.content), read_only=True)
            self.assertEqual((workbook.active['B3'].value, workbook.active['D3'].value), (1, 2))
            workbook.close()
            pdf = client.get('/community/reports', params={**params, 'output': 'pdf'})
            self.assertIn('Consolidado por fecha de servicio', PdfReader(BytesIO(pdf.content)).pages[0].extract_text())
            context = CommunityContext(self.actor, 'user', (self.voca,))
            self.assertEqual(client.get('/community/reports', params=params).status_code, 403)
            own_params = {**params, 'program_ids': [self.voca.program_id]}
            unavailable = self.periods[self.tanf.program_id]
            self.assertEqual(client.get('/community/reports', params={**own_params, 'fiscal_year_id': unavailable.fiscal_year_id}).status_code, 404)
            self.assertNotIn(unavailable.code, client.get('/community/reports').text)
            context = CommunityContext(self.actor, 'viewer', (self.voca,))
            self.assertEqual(client.get('/community/reports', params=own_params).status_code, 403)
