from datetime import date
import unittest

from sqlalchemy import select
from sqlalchemy.orm import Session

import test_community_routes as fixture
from app.models.community import CPFiscalYear
from app.models.community_activity import CPActivity, CPFiscalActivity
from app.models.community_fiscal import CPFiscalState
from app.services.community import create_fiscal_year


class CommunityCalendarAssignmentTests(unittest.TestCase):
    tearDown = fixture.CommunityRouteTests.tearDown
    token = fixture.CommunityRouteTests.token
    login = fixture.CommunityRouteTests.login

    def setUp(self):
        fixture.CommunityRouteTests.setUp(self)
        self.csrf = self.login()

    def create(self, **data):
        return self.client.post('/community/fiscal-years/program-period', data={'token': self.csrf, **data})

    def test_existing_dates_are_reused_without_sharing_the_close(self):
        first = self.create(program_id=self.voca_id, start_date='2024-07-01', end_date='2025-06-30')
        self.assertNotIn('error=', first.headers['location'])
        with Session(self.engine) as db:
            source = db.scalar(select(CPFiscalYear.fiscal_year_id).where(CPFiscalYear.program_id == self.voca_id))
        second = self.create(program_id=self.tanf_id, calendar_from=source)
        self.assertNotIn('error=', second.headers['location'])
        self.client.post(f'/community/fiscal-years/{source}/status', data={'token': self.csrf, 'action': 'close'})
        with Session(self.engine) as db:
            a = db.get(CPFiscalYear, source)
            b = db.scalar(select(CPFiscalYear).where(CPFiscalYear.program_id == self.tanf_id))
            self.assertEqual((a.start_date, a.end_date), (b.start_date, b.end_date))
            self.assertEqual((a.status, b.status), ('closed', 'active'))
            self.assertTrue(db.get(CPFiscalState, source).snapshots_frozen)
            self.assertIsNone(db.get(CPFiscalState, b.fiscal_year_id))
        page = self.client.get('/community/fiscal-years')
        ranges = [(row.start_date, row.end_date) for row in page.context['calendars']]
        self.assertEqual(ranges, [(date(2024, 7, 1), date(2025, 6, 30))])

    def test_existing_month_first_period_displays_day_first_without_rewriting_its_saved_name(self):
        old_name = 'VOCA · 12/07/2016 al 06/30/2017'
        self.create(program_id=self.voca_id, start_date='2016-12-07', end_date='2017-06-30', name=old_name)
        page = self.client.get('/community/fiscal-years')
        self.assertEqual(page.status_code, 200)
        self.assertIn('VOCA · 07/12/2016 al 30/06/2017', page.text)
        self.assertIn('data-start="2016-12-07" data-end="2017-06-30"', page.text)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(CPFiscalYear.name)), old_name)

    def test_same_program_overlap_is_rejected_even_for_closed_periods(self):
        self.create(program_id=self.voca_id, start_date='2024-07-01', end_date='2024-12-31')
        with Session(self.engine) as db:
            year = db.scalar(select(CPFiscalYear))
            year.status = 'closed'
            db.commit()
        for start, end in [('2024-07-01', '2024-12-31'), ('2024-12-31', '2025-06-30')]:
            with self.subTest(start=start, end=end):
                response = self.create(program_id=self.voca_id, start_date=start, end_date=end)
                self.assertIn('error=', response.headers['location'])
        next_period = self.create(program_id=self.voca_id, start_date='2025-01-01', end_date='2025-06-30')
        self.assertNotIn('error=', next_period.headers['location'])

    def test_visible_program_and_calendar_are_validated_at_submission(self):
        fields = {'start_date': '2024-07-01', 'end_date': '2025-06-30'}
        self.assertEqual(self.create(**fields).status_code, 422)
        self.assertIn('error=', self.create(program_id=self.voca_id, calendar_from=987654).headers['location'])
        self.client.post('/community/context', data={'token': self.csrf, 'program': str(self.voca_id)})
        self.assertEqual(self.create(program_id=self.tanf_id, **fields).status_code, 403)
        with Session(self.engine) as db:
            self.assertIsNone(db.scalar(select(CPFiscalYear)))

    def test_renewal_from_shared_history_copies_only_the_selected_program(self):
        with Session(self.engine) as db:
            shared = create_fiscal_year(db, 'SHARED', 'Histórico', date(2023, 1, 1), date(2023, 12, 31))
            for program in (self.voca_id, self.tanf_id):
                activity = CPActivity(program_id=program, code='Taller', code_key='taller')
                db.add(activity)
                db.flush()
                db.add(CPFiscalActivity(activity_id=activity.activity_id, fiscal_year_id=shared.fiscal_year_id,
                                        program_id=program, goal_type='monthly_fixed', goal_value=10))
            db.commit()
            source = shared.fiscal_year_id
        response = self.create(program_id=self.voca_id, copy_from=source, start_date='2024-01-01',
                               end_date='2024-06-30')
        self.assertNotIn('error=', response.headers['location'])
        with Session(self.engine) as db:
            new = db.scalar(select(CPFiscalYear.fiscal_year_id).where(CPFiscalYear.program_id == self.voca_id))
            self.assertEqual(db.scalars(select(CPFiscalActivity.program_id).where(
                CPFiscalActivity.fiscal_year_id == new)).all(), [self.voca_id])
        incompatible = self.create(program_id=self.tanf_id, copy_from=new, start_date='2024-01-01',
                                   end_date='2024-06-30')
        self.assertIn('error=', incompatible.headers['location'])
        with Session(self.engine) as db:
            self.assertIsNone(db.scalar(select(CPFiscalYear).where(CPFiscalYear.program_id == self.tanf_id)))
