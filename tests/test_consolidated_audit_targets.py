import unittest
from datetime import date
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import event

from tests import test_full_monthly_report_data as fixtures
from app.services.consolidated_audit_targets import reference_targets


def _row(activity_id, code):
    # Deliberately wrong generated values must not influence the reference.
    return {"activity_id": activity_id, "code": code, "monthly_target": 987,
            "period_target": 654, "as_needed": True, "cumulative": 321}


def _expected(monthly=None, period=None, needed=False):
    return {"monthly_target": monthly, "period_target": period, "as_needed": needed}


class ConsolidatedAuditTargetsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.FullMonthlyReportDataTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db = self.fixture.db
        self.report = {
            "selected_proposal_ids": [1, 2],
            "start": date(2026, 7, 1), "end": date(2027, 7, 31),
            "contracts": {
                1: {"start": date(2025, 8, 1), "end": date(2026, 7, 1), "included": 99, "duration": 0},
                2: {"start": date(2026, 8, 1), "end": date(2027, 7, 1), "included": -8, "duration": 1},
            },
            "institutional_plan": False, "months": [], "sites": [],
            "goals": [_row(10, "1.a.11")],
        }

    def goal(self, proposal, activity=10, monthly=60, period=180, kind="global_fixed", active=True):
        self.fixture.insert("activity_productivity_goals", productivity_goal_id=activity * 10 + proposal,
                            proposal_id=proposal, activity_code_id=activity, goal_type=kind,
                            goal_value=monthly, period_goal_value=period, is_active=active)

    def test_institutional_plan_recomputes_contracts_and_synthetic_recruitment(self):
        self.goal(1, monthly=7)
        self.goal(2, monthly=99)
        self.report["plan"] = [SimpleNamespace(code="005", name="2025-000094-B")]
        self.report["goals"] = [_row(10, " 1.A.11 "), _row(None, "1.a.1"), _row(None, "1.a.8"),
                                _row(14, "1.a.2"), _row(16, "4.d.12"), _row(18, "9.a.8")]
        self.assertEqual(reference_targets(self.db, self.report), {
            (10, "1.a.11"): _expected(60, 195),
            (None, "1.a.1"): _expected(18, 18),
            (None, "1.a.8"): _expected(6, 6.5),
            (14, "1.a.2"): _expected(needed=True),
            (16, "4.d.12"): _expected(1, 1.08),
            (18, "9.a.8"): _expected(),
        })

    def test_coverage_is_one_goal_even_when_the_combined_fraction_is_below_one(self):
        self.report["institutional_plan"] = True
        self.report["end"] = date(2026, 8, 31)
        codes = ["1.a.1", "2.b.1", "3.c.1", "3.c.9", "3.c.19", "4.d.1"]
        self.report["goals"] = [_row(i, code) for i, code in enumerate(codes, 1)] + [_row(10, "3.c.14")]
        targets = reference_targets(self.db, self.report)
        for i, code in enumerate(codes, 1):
            self.assertEqual(targets[i, code], _expected(18, 18))
        # The activity 3.c.14 also has an 18-unit target, but counts sessions.
        self.assertEqual(targets[10, "3.c.14"], _expected(6, 3))

    def test_database_goals_ignore_summary_and_outside_or_inactive_obligations(self):
        self.goal(1)
        self.goal(2)
        self.goal(3, monthly=999, period=999)
        self.goal(1, activity=11, monthly=5, period=60)
        self.goal(2, activity=11, monthly=4, period=90, active=False)
        self.goal(2, activity=12, kind="per_residential_min_1")
        self.goal(1, activity=13, kind="none")
        self.report["goals"].extend([_row(11, "2.b.1"), _row(12, "3.c.5"), _row(13, "9.c.1"), _row(None, "1.a.8")])
        self.assertEqual(reference_targets(self.db, self.report), {
            (10, "1.a.11"): _expected(60, 195), (11, "2.b.1"): _expected(5, 5),
            (12, "3.c.5"): _expected(needed=True), (13, "9.c.1"): _expected(),
            (None, "1.a.8"): _expected(),
        })

    def test_monthly_only_covered_months_count_once_and_sites_come_from_catalog(self):
        for proposal in (1, 2):
            self.goal(proposal, monthly=3, period=None, kind="per_residential_fixed")
        self.report["contracts"] = {
            1: {"start": date(2026, 8, 1), "end": date(2026, 10, 1)},
            2: {"start": date(2026, 10, 1), "end": date(2026, 11, 1)},
        }
        self.assertEqual(reference_targets(self.db, self.report)[10, "1.a.11"], _expected(6, 24))

    def test_exact_period_only_proration_rounds_after_sum(self):
        for proposal in (1, 2):
            self.goal(proposal, monthly=1, period=None, kind="per_residential_period_fixed")
        self.report["end"] = date(2026, 8, 31)
        self.report["contracts"] = {
            1: {"start": date(2026, 5, 1), "end": date(2026, 7, 1)},
            2: {"start": date(2026, 8, 1), "end": date(2026, 10, 1)},
        }
        self.assertEqual(reference_targets(self.db, self.report)[10, "1.a.11"], _expected(1, 0.67))

    def test_single_plan_uses_first_confirmed_session_even_before_selected_range(self):
        self.goal(1, monthly=9, period=None)
        self.goal(1, activity=11, monthly=5, period=500)
        self.fixture.insert("activity_sessions", session_id=17, proposal_id=1,
                            session_date=date(2025, 4, 1), activity_code_id=10)
        self.fixture.insert("attendance", attendance_id=20, session_id=17, attended=False)
        self.report.update(selected_proposal_ids=[1], contracts={}, end=date(2026, 8, 31))
        self.report["goals"].append(_row(11, "2.b.1"))
        self.assertEqual(reference_targets(self.db, self.report), {
            (10, "1.a.11"): _expected(9, 27), (11, "2.b.1"): _expected(5, 500),
        })
        self.report["end"] = date(2026, 5, 31)
        self.report["start"] = date(2026, 5, 1)
        self.assertEqual(reference_targets(self.db, self.report)[10, "1.a.11"], _expected(9, 9))

    def test_single_institutional_copy_retains_its_entire_period_goal(self):
        self.report.update(selected_proposal_ids=[2], contracts={}, institutional_plan=True)
        self.assertEqual(reference_targets(self.db, self.report)[10, "1.a.11"], _expected(60, 180))

    def test_incompatible_configuration_is_not_silently_selected(self):
        self.goal(1)
        self.goal(2, monthly=50)
        with self.assertRaises(HTTPException) as raised:
            reference_targets(self.db, self.report)
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("1.a.11", raised.exception.detail)

    def test_read_only_and_queries_do_not_grow_per_activity(self):
        self.goal(1)
        self.report["goals"].extend(_row(i, f"9.a.{i}") for i in range(100, 1200))
        statements = []
        event.listen(self.fixture.engine, "before_cursor_execute",
                     lambda conn, cursor, sql, *args: statements.append(sql))
        self.assertEqual(len(reference_targets(self.db, self.report)), 1101)
        self.assertTrue(statements and all(sql.lstrip().upper().startswith("SELECT") for sql in statements))
        self.assertLessEqual(len(statements), 3)
