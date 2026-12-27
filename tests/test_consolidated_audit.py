from datetime import date
from unittest import TestCase

from fastapi import HTTPException

from app.services.consolidated_audit import build_audit
from app.services.consolidated_report import build_summary, select_period
from tests import test_full_monthly_report_extension as fixtures


class ConsolidatedAuditTests(TestCase):
    def setUp(self):
        case = fixtures.FullMonthlyReportExtensionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.f = case.fixture
        self.db = self.f.db
        self.db.execute(self.f.tables["activity_codes"].update().values(code="1.a.11"))
        self.db.commit()

    def summary(self, ids=(1, 2)):
        selection = select_period(self.db, ids, "2026-07", "2026-08", values={
            "contract_start_1": "2026-05", "contract_end_1": "2026-07",
            "contract_start_2": "2026-08", "contract_end_2": "2026-10",
        })
        return build_summary(self.db, self.f.user, selection)

    def audit(self, report):
        return build_audit(self.db, self.f.user, report)

    def test_distinct_people_do_not_add_and_sessions_without_attendance_still_exist(self):
        report = self.summary()
        result = self.audit(report)
        self.assertEqual((result["differences"], result["unverified"]), (0, 0))
        self.assertEqual([p["unique"] for p in result["proposals"]], [2, 1])
        self.assertEqual(result["overlap"], 1)
        refs = {row["label"]: row["reference"] for row in result["rows"]}
        self.assertEqual((refs["No duplicados"], refs["Participaciones"], refs["Actividades"]), (2, 3, 3))
        self.assertEqual(refs["1.a.11 · Acumulado"], 2)
        self.assertEqual(refs["1.a.11 · Meta del período"], 120)
        self.assertEqual(refs["1.a.11 · Meta mensual"], 60)
        self.assertEqual(result["without_attendance"], 1)
        self.assertNotIn("Participante 1", str(result))

    def test_independent_of_calculated_counts_targets_and_contract_shares(self):
        report = self.summary()
        report["contracts"][1]["included"] = 3
        report["goals"][0].update(period_target=360, cumulative=8, monthly_target=120)
        report["no_duplicado"]["total_all"] = 1
        report["duplicado"]["total_all"] = 8
        report["activities"] = 5
        report["monthly"][0]["unique"] = 15
        report["goals"][0]["counts"][-1] = 5
        result = self.audit(report)
        errors = {r["label"]: r["difference"] for r in result["rows"] if r["status"] == "difference"}
        self.assertEqual(errors["No duplicados"], -1)
        self.assertEqual(errors["Participaciones"], 5)
        self.assertEqual(errors["Actividades"], 2)
        self.assertEqual(errors["1.a.11 · Acumulado"], 6)
        self.assertEqual(errors["1.a.11 · Meta del período"], 240)
        self.assertEqual(errors["1.a.11 · Meta mensual"], 60)
        self.assertIn(13, errors.values())
        self.assertIn(5, errors.values())

    def test_a_single_proposal_carries_confirmed_history_until_close_only(self):
        self.f.insert("activity_sessions", session_id=6, proposal_id=1, activity_code_id=10,
                      session_date=date(2026, 9, 1), residential_id=2)
        self.f.insert("attendance", attendance_id=7, participant_id=1, session_id=6, attended=True)
        self.db.commit()
        result = self.audit(self.summary([1]))
        self.assertEqual(result["differences"], 0)
        refs = {r["label"]: r["reference"] for r in result["rows"]}
        self.assertEqual((refs["1.a.11 · Acumulado"], refs["1.a.11 · Meta del período"]), (2, 180))
        self.assertEqual(refs["Actividades"], 1)

    def test_recruitment_is_distinct_residential_coverage_and_not_sessions(self):
        self.db.execute(self.f.tables["proposal_report_programs"].update().values(code="1A"))
        self.db.execute(self.f.tables["proposal_population_groups"].update().values(label="Niños"))
        self.f.insert("activity_sessions", session_id=6, proposal_id=2, activity_code_id=10,
                      session_date=date(2026, 8, 31), residential_id=1)
        self.f.insert("attendance", attendance_id=7, participant_id=1, session_id=6, attended=True)
        self.db.commit()
        result = self.audit(self.summary())
        self.assertEqual(result["differences"], 0)
        refs = {r["label"]: r["reference"] for r in result["rows"]}
        self.assertEqual(refs["1.a.1 · Acumulado"], 2)
        self.assertEqual(refs["1.a.11 · Acumulado"], 3)
        self.assertEqual(refs["1.a.1 · Meta del período"], 18)
        # This synthetic fixture contains only two active residentials.
        self.assertEqual(result["coverage_warnings"], [{"code": "1.a.1", "target": 18}])

    def test_missing_row_does_not_pass_silently(self):
        report = self.summary()
        report["goals"].clear()
        result = self.audit(report)
        self.assertGreater(result["unverified"], 0)

    def test_b_and_c_reach_all_18_residentials_once_even_with_a_partial_contract(self):
        from app.services.consolidated_pdf import _checklist

        self.db.execute(self.f.tables["proposal_report_programs"].update().values(code="1A"))
        self.db.execute(self.f.tables["proposal_population_groups"].update().values(label="Niños"))
        for site in range(3, 19):
            self.f.insert("residentials", residential_id=site, code=f"R{site}", name=f"Site {site}", is_active=True)
            self.f.insert("activity_sessions", session_id=100 + site, proposal_id=2, activity_code_id=10,
                          session_date=date(2026, 11, 30), residential_id=site)
            self.f.insert("attendance", attendance_id=100 + site, participant_id=1, session_id=100 + site, attended=True)
        self.db.commit()
        selection = select_period(self.db, [1, 2], "2026-04", "2026-11", values={
            "contract_start_1": "2026-04", "contract_end_1": "2026-06",
            "contract_start_2": "2026-07", "contract_end_2": "2026-12",
        })
        report = build_summary(self.db, self.f.user, selection)
        audit = self.audit(report)
        self.assertEqual((audit["differences"], audit["coverage_warnings"]), (0, []))
        printed = {row["activity_code"]: row for _, entries in _checklist(report)["consolidated_rows"]
                   for _, row in entries if row}
        self.assertEqual(printed["1.a.1"]["cumulative_ratio"], "18/18")
        self.assertEqual(printed["1.a.1"]["percent"], 100)
        self.assertEqual(printed["1.a.1"]["activities_count"], 16)
        self.assertEqual(printed["1.a.11"]["cumulative_ratio"], "19/330")

        report["goals"][0]["period_target"] = 33
        self.assertEqual(self.audit(report)["differences"], 1)

    def test_role_is_enforced_at_service_boundary(self):
        report = self.summary()
        self.f.user.role = "user"
        with self.assertRaises(HTTPException) as exc:
            self.audit(report)
        self.assertEqual(exc.exception.status_code, 403)
