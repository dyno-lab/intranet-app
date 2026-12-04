from dataclasses import replace
from datetime import date

import test_community_fiscal as fixture
from app.services.community import create_fiscal_year
from app.services.community_alerts import pending_groups
from app.services.community_fiscal import (discharge_participant, enroll_participant, set_fiscal_status,
                                          snapshot_for_participant)
from app.services.community_participants import registration_dashboard


class ProgramSyncTests(fixture._FiscalRouteFixture):

    def scoped_year(self, program, code, start=date(2024, 1, 1), end=date(2024, 12, 31)):
        return create_fiscal_year(self.db, code, code, start, end, program_id=program.program_id)

    def tasks(self):
        return {(task['program'].program_id, task['fiscal_year_id'], task['kind']): task
                for task in pending_groups(self.db, self.context)}

    def test_pending_change_in_one_program_and_missing_copy_in_other(self):
        a, b = self.scoped_year(self.voca, 'A'), self.scoped_year(self.tanf, 'B')
        self.sync(a)
        saved = snapshot_for_participant(self.db, self.person.participant_id, a.fiscal_year_id)
        self.assertEqual(saved['program_ids'], [self.voca.program_id])
        self.person.pueblo = 'Cataño'
        self.db.commit()
        tasks = self.tasks()
        self.assertEqual(set(tasks), {(self.voca.program_id, a.fiscal_year_id, 'sync'),
                                      (self.tanf.program_id, b.fiscal_year_id, 'unassigned')})
        dashboard = registration_dashboard(self.db, self.context)
        self.assertEqual(dashboard['totals'], dict(registered_count=1, assigned_count=1, pending_sync_count=1))
        self.assertEqual([(r['assigned_count'], r['pending_sync_count']) for r in dashboard['program_rows']],
                         [(1, 1), (0, 0)])
        b_page = self.client.get(tasks[self.tanf.program_id, b.fiscal_year_id, 'unassigned']['review_url'])
        self.assertEqual([p['participant'].participant_id for p in b_page.context['available_rows']],
                         [self.person.participant_id])
        set_fiscal_status(self.db, a.fiscal_year_id, closed=True, actor_user_id=self.actor.user_id)
        self.sync(b)
        self.assertFalse(self.tasks())
        self.assertEqual(snapshot_for_participant(self.db, self.person.participant_id, a.fiscal_year_id)['pueblo'], 'Ponce')
        self.assertEqual(snapshot_for_participant(self.db, self.person.participant_id, b.fiscal_year_id)['pueblo'], 'Cataño')

    def test_wrong_period_rejected_for_actions_and_membership(self):
        a = self.scoped_year(self.voca, 'A')
        self.sync(a)
        self.db.commit()
        with self.assertRaisesRegex(ValueError, 'programa seleccionado'):
            enroll_participant(self.db, participant_id=self.person.participant_id, program_id=self.tanf.program_id,
                               fiscal_year_id=a.fiscal_year_id, start_date=date(2024, 3, 1),
                               actor_user_id=self.actor.user_id)
        self.context = replace(self.context, selected_program_id=self.tanf.program_id)
        path = f'/community/fiscal-years/{a.fiscal_year_id}/status'
        token = {'token': 'fiscal-test-token'}
        self.assertEqual(self.client.post(path, data={**token, 'action': 'close'}).status_code, 404)
        self.assertEqual(self.client.post(f'/community/fiscal-years/{self.year.fiscal_year_id}/status', data={
            **token, 'action': 'close'}).status_code, 403)
        self.assertEqual(self.client.get(f'/community/fiscal-participants?fiscal_year_id={a.fiscal_year_id}').status_code, 404)
        self.assertEqual(self.client.post('/community/fiscal-participants/sync', data={
            **token, 'fiscal_year_id': a.fiscal_year_id, 'participant_ids': [self.person.participant_id]}).status_code, 404)
        self.assertEqual(a.status, 'active')

    def test_renewal_reviews_continuing_membership_only(self):
        a = self.scoped_year(self.voca, 'V24')
        b = self.scoped_year(self.tanf, 'T24')
        for year in (a, b):
            self.sync(year)
            enroll_participant(self.db, participant_id=self.person.participant_id, program_id=year.program_id,
                               fiscal_year_id=year.fiscal_year_id, start_date=date(2024, 2, 1),
                               actor_user_id=self.actor.user_id)
        discharge_participant(self.db, participant_id=self.person.participant_id, program_id=b.program_id,
                              fiscal_year_id=b.fiscal_year_id, end_date=date(2024, 12, 31),
                              actor_user_id=self.actor.user_id, reason='Fin')
        for year in (a, b):
            set_fiscal_status(self.db, year.fiscal_year_id, closed=True, actor_user_id=self.actor.user_id)
        renewal = self.scoped_year(self.voca, 'V25', date(2025, 1, 1), date(2025, 12, 31))
        self.scoped_year(self.tanf, 'T25', date(2025, 1, 1), date(2025, 12, 31))
        self.assertEqual(set(self.tasks()), {(self.voca.program_id, renewal.fiscal_year_id, 'unassigned')})
