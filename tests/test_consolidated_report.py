from datetime import date
import unittest

from fastapi import HTTPException

from app.api.routes import reports
from app.services.consolidated_report import select_period, build_summary, build_details
from tests import test_full_monthly_report_extension as fixtures


class ConsolidatedReportTests(unittest.TestCase):
    def setUp(self):
        case = fixtures.FullMonthlyReportExtensionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.f = case.fixture

    def summary(self, start="2026-07", end="2026-08", ids=(2, 1, 2)):
        selection = select_period(self.f.db, ids, start, end, values={
            "contract_start_1": "2026-06", "contract_end_1": "2026-07",
            "contract_start_2": "2026-07", "contract_end_2": "2026-09",
        })
        return build_summary(self.f.db, self.f.user, selection)

    def test_counts_are_from_official_report_across_months_and_proposals(self):
        f = self.f
        f.insert("activity_sessions", session_id=6, proposal_id=2, residential_id=2,
                 activity_code_id=10, employee_id=1, session_date=date(2026, 8, 31), hours=4)
        f.insert("attendance", attendance_id=7, session_id=6, participant_id=2, attended=True)
        f.db.commit()
        data = self.summary()
        reference = reports._build_no_duplicado_context(
            f.db, f.user, [1, 2], None, None, 0, period_type="custom",
            start_date=date(2026, 7, 1), end_date=date(2026, 8, 31))
        self.assertEqual(data["no_duplicado"]["rows"], reference["rows"])
        self.assertEqual(data["no_duplicado"]["total_all"], 2)
        self.assertEqual(data["duplicado"]["total_all"], 4)
        self.assertEqual([m["unique"] for m in data["monthly"]], [2, 1])
        self.assertEqual([m["activities"] for m in data["monthly"]], [3, 1])
        self.assertEqual(data["activities"], 4)
        self.assertEqual(len(data["proposals"]), 2)
        build_details(f.db, f.user, data, "Autorizado")
        self.assertEqual(data["target_cumulative"]["total_all"], 3)
        self.assertEqual([r["no_duplicado"]["total_all"] for r in data["residentials"]], [2, 2])
        self.assertEqual(data["visitas"]["referral_count"], 1)
        self.assertEqual(data["hoja_cotejo"]["total_contact_hours"], 9.5)

    def test_cross_year_empty_months_and_leap_year(self):
        data = self.summary("2026-12", "2027-01", (1,))
        self.assertEqual([m["unique"] for m in data["monthly"]], [0, 0])
        self.assertEqual(data["no_duplicado"]["total_all"], 0)
        self.assertEqual(select_period(self.f.db, [1], "2024-02", "2024-02")["end"], date(2024, 2, 29))

    def test_invalid_or_unrelated(self):
        for ids, start, end in [([], "2026-01", "2026-01"), ([999], "2026-01", "2026-01"),
                                ([1, 3], "2026-01", "2026-01"), ([1], "2026-01", "2025-12"),
                                ([1], "2026-13", "2026-01"), ([1], "", "2026-01")]:
            with self.subTest(ids=ids, start=start), self.assertRaises(HTTPException):
                self.summary(start, end, ids)
