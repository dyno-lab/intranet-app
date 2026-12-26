"""Only the shared in-memory SQLite fixture is used."""
from datetime import date
import unittest

from fastapi import HTTPException

from tests import test_full_monthly_report_data as fixtures
from app.models.residential import Residential
from app.services.consolidated_sections import build_sections


class ConsolidatedSectionsTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.FullMonthlyReportDataTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.sites = [self.f.db.get(Residential, site) for site in (1, 2)]

    def build(self, ids=(1, 2), start=date(2026, 7, 1), end=date(2026, 8, 31)):
        months = []
        current = start
        while current <= end:
            months.append(current)
            current = date(current.year + int(current.month == 12), current.month % 12 + 1, 1)
        return build_sections(self.f.db, self.f.user, list(ids), start, end, months, "Firma", self.sites)

    def test_transfer_between_sites_in_one_proposal_uses_last_eligible_site_and_all_flags(self):
        f = self.f
        for table in ("school_dropout_reports", "pregnancy_reports"):
            f.insert(table, report_id=3, proposal_id=1, residential_id=2, report_month=8, report_year=2026)
            f.insert(table, report_id=4, proposal_id=1, residential_id=1, report_month=9, report_year=2026)
        for report in (3, 4):
            f.insert("school_dropout_report_items", report_item_id=report, report_id=report,
                     participant_id=1, current_grade="11" if report == 3 else "12",
                     attended_school=True, report_20_weeks=True, report_40_weeks=report == 4)
        for row_id, report, person, workshop, pregnant in (
            (3, 1, 2, True, True), (4, 3, 2, True, False), (5, 3, 1, True, False),
            (6, 3, 3, False, True), (7, 4, 1, True, True),
        ):
            f.insert("pregnancy_report_items", report_item_id=row_id, report_id=report,
                     participant_id=person, participated_workshops=workshop, is_pregnant=pregnant)
        result = self.build(ids=(1,))
        school = result["desercion"]
        self.assertEqual([(r["residential_id"], r["recruited"]) for r in school["rows"] if r["recruited"]],
                         [(2, 1)])
        self.assertEqual(school["total"]["grades"]["11"], 1)
        self.assertEqual(sum(school["total"]["grades"].values()), 1)
        self.assertEqual([school["total"][key] for key in ("tutoring", "school", "report_20", "report_40")],
                         [1, 1, 1, 0])
        self.assertEqual(school["total"]["tutoring_pct"], 100)
        workshops = result["embarazo"]
        self.assertTrue(workshops["workshops_only"])
        self.assertEqual(workshops["chart_values"], [1, 1])
        self.assertEqual(workshops["total"]["prevention_pct"], 50)
        self.assertEqual(workshops["total"]["pregnant_m"], 1)
        self.assertEqual([(r["residential_id"], r["participation"]) for r in workshops["rows"]
                          if r["participation"]], [(2, 2)])

    def test_repeated_proposals_and_months_keep_events_but_count_each_person_once(self):
        f = self.f
        for report, proposal, site, month in ((3, 2, 2, 8), (4, 1, 2, 9), (5, 3, 1, 8)):
            f.insert("visit_reports", report_id=report, proposal_id=proposal, residential_id=site,
                     report_month=month, report_year=2026)
            f.insert("visit_report_referrals", referral_id=report, report_id=report,
                     referral_type="Externo", agency=f"Agencia {report}", sort_order=0)
        f.insert("activity_sessions", session_id=6, employee_id=1, proposal_id=2, residential_id=2,
                 session_date=date(2026, 8, 31), activity_code_id=10, hours=2)
        f.insert("attendance", attendance_id=7, session_id=6, participant_id=1, attended=True)
        data = self.build(ids=(2, 1, 2))
        self.assertEqual(data["desercion"]["total"]["recruited"], 1)
        self.assertEqual(data["desercion"]["total"]["tutoring"], 1)
        self.assertEqual(data["desercion"]["total"]["school"], 1)
        self.assertEqual(data["visitas"]["referral_count"], 2)
        self.assertEqual([r["agency"] for r in data["visitas"]["referral_rows"]], ["Agencia", "Agencia 3"])
        self.assertEqual(data["visitas"]["summary"], {"visits": 4, "attendances": 4, "hours": 7.5})
        self.assertEqual([r["attendances"] for r in data["visit_certification"]["rows"]], [2, 2])
        self.assertEqual(data["visit_certification"]["total"], 4)
        self.assertEqual(data["adm"]["period_label"], "01/07/2026 al 31/08/2026")

    def test_notes_use_latest_valid_report_in_school_year_through_close(self):
        for report, year, month, average in ((1, 2026, 8, 70), (2, 2026, 10, 95),
                                            (3, 2027, 1, None), (4, 2027, 2, 30)):
            self.f.insert("school_grade_reports", report_id=report, proposal_id=1, residential_id=1,
                          report_month=month, report_year=year)
            self.f.insert("school_grade_report_items", report_item_id=report, report_id=report,
                          participant_id=1, grade_level="4", average_grade=average)
        notes = self.build(start=date(2026, 12, 1), end=date(2027, 1, 31))["notas"]
        self.assertEqual(notes["school_year_start"], date(2026, 8, 1))
        self.assertEqual(notes["age_as_of"], date(2027, 1, 31))
        self.assertEqual(notes["pie_values"], [1, 0, 0, 0, 0])
        for month in (6, 7):
            with self.subTest(month=month):
                outside = self.build(end=date(2027, month, 30 if month == 6 else 31))["notas"]
                self.assertEqual(outside["period_notice"], "Fuera del período de notas")
        self.assertEqual(self.build(end=date(2027, 8, 31))["notas"]["total_row"]["TOTAL"], 0)

    def test_july_parity_and_empty_month(self):
        july = self.build(end=date(2026, 7, 31))
        expected = self.f.build()
        for key in ("embarazo", "desercion"):
            self.assertEqual(july[key]["total"], expected[key]["total"])
        self.assertEqual(july["visit_certification"], expected["visit_certification"])
        self.assertEqual(july["visitas"]["referral_rows"], expected["visitas"]["referral_rows"])
        august = self.build(start=date(2026, 8, 1))
        self.assertEqual(august["embarazo"]["chart_values"], [0, 0])
        self.assertEqual(august["desercion"]["total"]["school_pct"], 0)
        self.assertEqual(august["visitas"]["referral_count"], 0)
        self.assertEqual(august["visit_certification"]["total"], 0)

    def test_historical_stay_drives_gender_even_after_a_later_transfer(self):
        self.f.insert("persons", person_id=5, legacy_participant_id=1)
        for stay, site, gender, month in ((1, 2, "M", 7), (2, 1, "F", 8)):
            self.f.insert("proposal_participants", proposal_participant_id=stay, person_id=5,
                          proposal_id=2, residential_id=site, genero=gender,
                          valid_from=date(2026, month, 1),
                          valid_until=date(2026, 8, 1) if stay == 1 else None)
        data = self.build(ids=(2,))
        for key in ("embarazo", "desercion"):
            self.assertEqual(data[key]["total"]["m"], 1)
            self.assertEqual(data[key]["total"]["f"], 0)
            self.assertEqual(data[key]["rows"][0]["residential_id"], 2)

    def test_visit_certification_preserves_history_and_is_independent_of_chart_mappings(self):
        f = self.f
        f.insert("residentials", residential_id=3, code="R3", name="Anterior", is_active=False)
        f.insert("activity_codes", activity_code_id=11, proposal_id=1, code=" 3.C.20 ", is_active=True)
        for session, site in ((6, 3), (7, None)):
            f.insert("activity_sessions", session_id=session, proposal_id=1, employee_id=1,
                     residential_id=site, activity_code_id=11, session_date=date(2026, 8, 1), hours=1)
            f.insert("attendance", attendance_id=session + 1, session_id=session,
                     participant_id=1, attended=True)
        data = self.build()
        self.assertEqual(data["visit_certification"]["total"], 5)
        self.assertEqual([(r["residential_name"], r["attendances"])
                          for r in data["visit_certification"]["rows"][2:]],
                         [("Anterior", 1), ("Sin residencial", 1)])
        self.assertEqual(data["visitas"]["summary"]["attendances"], 3)

    def test_unauthorized_roles_rejected(self):
        self.f.user.role = "viewer"
        with self.assertRaises(HTTPException) as caught:
            self.build()
        self.assertEqual(caught.exception.status_code, 403)
