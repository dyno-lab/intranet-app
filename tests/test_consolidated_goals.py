import unittest
from datetime import date
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import event

from tests import test_full_monthly_report_data as fixtures
from app.services.consolidated_goals import build_goals


class ConsolidatedGoalsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.FullMonthlyReportDataTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db = self.fixture.db
        self.tables = self.fixture.tables
        self.proposals = [SimpleNamespace(proposal_id=i, code=str(i), name=f"Plan {i}") for i in (1, 2)]
        self.months = [date(2026, 7, 1), date(2026, 8, 1)]

    def rows(self, *, proposals=None, institutional_plan=False):
        return build_goals(self.db, self.proposals if proposals is None else proposals,
                           self.months[0], date(2026, 8, 31), self.months, 2,
                           institutional_plan=institutional_plan)

    def goal(self, proposal, monthly=12, period=500, kind="global_fixed"):
        self.fixture.insert("activity_productivity_goals", productivity_goal_id=proposal,
                            proposal_id=proposal, activity_code_id=10, is_active=True,
                            goal_type=kind, goal_value=monthly, period_goal_value=period)

    def test_contract_year_prorates_sql_and_institutional_targets_without_doubling_monthly(self):
        self.goal(1, monthly=60, period=180)
        self.goal(2, monthly=60, period=180)
        contracts = {
            1: dict(start=date(2025, 8, 1), end=date(2026, 7, 1), included=1, duration=12),
            2: dict(start=date(2026, 8, 1), end=date(2027, 7, 1), included=12, duration=12),
        }
        months = [date(2026, m, 1) for m in range(7, 13)] + [date(2027, m, 1) for m in range(1, 8)]
        for institutional in (False, True):
            if institutional:
                self.db.execute(self.tables["activity_codes"].update().values(code="1.a.11"))
            row = build_goals(self.db, self.proposals, months[0], date(2027, 7, 31), months, 2,
                              institutional_plan=institutional, contracts=contracts)[0]
            self.assertEqual((row["monthly_target"], row["period_target"]), (60, 195))
            self.assertEqual((row["period_count"], row["cumulative"], row["period_percent"]), (3, 2, 1.03))
            self.assertEqual((row["counts"][-1], row["participations"][-1]), (0, 0))
        single = self.rows(proposals=self.proposals[:1], institutional_plan=True)[0]
        self.assertEqual((single["cumulative"], single["period_target"]), (2, 180))

    def test_period_only_values_are_added_before_rounding_and_percent_uses_result(self):
        for i in (1, 2):
            self.goal(i, monthly=1, period=None, kind="per_residential_period_fixed")
        contracts = {
            1: dict(start=date(2026, 5, 1), end=date(2026, 7, 1), included=1, duration=3),
            2: dict(start=date(2026, 8, 1), end=date(2026, 10, 1), included=1, duration=3),
        }
        row = build_goals(self.db, self.proposals, self.months[0], date(2026, 8, 31), self.months, 2,
                          contracts=contracts)[0]
        self.assertEqual((row["period_target"], row["period_percent"]), (0.67, 298.51))

    def test_monthly_only_counts_each_covered_month_once_and_omits_gaps(self):
        for i in (1, 2):
            self.goal(i, monthly=3, period=None)
        contracts = {
            1: dict(start=date(2026, 7, 1), end=date(2026, 8, 1), included=2, duration=2),
            2: dict(start=date(2026, 8, 1), end=date(2026, 9, 1), included=2, duration=2),
        }
        months = [date(2026, m, 1) for m in range(6, 11)]
        row = build_goals(self.db, self.proposals, months[0], date(2026, 10, 31), months, 2,
                          contracts=contracts)[0]
        self.assertEqual((row["monthly_target"], row["period_target"]), (3, 9))

    def test_only_explicit_obligations_enter_the_prorated_period(self):
        self.goal(1, period=500)
        contracts = {
            1: dict(start=date(2026, 6, 1), end=date(2026, 7, 1), included=1, duration=2),
            2: dict(start=date(2026, 8, 1), end=date(2026, 8, 1), included=1, duration=1),
        }
        row = build_goals(self.db, self.proposals, self.months[0], date(2026, 8, 31), self.months, 2,
                          contracts=contracts)[0]
        self.assertEqual(row["period_target"], 250)

    def test_monthly_checklist_preserves_confirmed_participations_and_historical_sessions(self):
        self.goal(1, monthly=12, period=None)
        self.goal(2, monthly=12, period=None)
        self.fixture.insert("activity_sessions", session_id=6, proposal_id=1, activity_code_id=10,
                            session_date=date(2026, 8, 31), residential_id=2)
        for identifier, attended in ((7, True), (8, True), (9, False)):
            self.fixture.insert("attendance", attendance_id=identifier, session_id=6, attended=attended)
        row = self.rows()[0]
        self.assertEqual(row["activity_id"], 10)
        self.assertEqual(row["counts"], [3, 1])
        self.assertEqual(row["participations"], [3, 2])
        self.assertEqual((row["cumulative"], row["period_target"]), (4, 36))

    def test_recruitment_history_before_start_and_monthly_union_without_future_sites(self):
        self.db.execute(self.tables["proposal_report_programs"].update().values(code="1A"))
        self.db.execute(self.tables["proposal_population_groups"].update().values(label="Niños"))
        self.fixture.insert("activity_sessions", session_id=6, proposal_id=1, activity_code_id=10,
                            session_date=date(2026, 8, 1), residential_id=4)
        self.fixture.insert("attendance", attendance_id=7, session_id=6, attended=True)
        self.fixture.insert("activity_sessions", session_id=7, proposal_id=2, activity_code_id=10,
                            session_date=date(2026, 6, 15), residential_id=5)
        self.fixture.insert("attendance", attendance_id=8, session_id=7, attended=True)
        row = self.rows(institutional_plan=True)[0]
        self.assertIsNone(row["activity_id"])
        self.assertEqual(row["participations"], [0, 0])
        self.assertEqual(row["counts"], [2, 1])
        self.assertEqual(row["period_count"], 3)
        self.assertEqual(row["cumulative"], 4)
        contracts = {i: dict(start=date(2026, 6, 1), end=date(2026, 9, 1), included=2, duration=4)
                     for i in (1, 2)}
        recruitment, activity = build_goals(
            self.db, self.proposals, self.months[0], date(2026, 8, 31), self.months, 2,
            institutional_plan=True, contracts=contracts)
        self.assertEqual((recruitment["cumulative"], recruitment["period_target"]), (3, 18))
        self.assertEqual((activity["as_needed"], activity["cumulative"]), (True, 3))

    def test_monthly_target_once_and_period_per_proposal_with_historical_attendance(self):
        self.goal(1)
        self.goal(2)
        self.fixture.insert("activity_sessions", session_id=6, proposal_id=2, activity_code_id=10,
                            session_date=date(2026, 9, 1), residential_id=1)
        self.fixture.insert("attendance", attendance_id=7, session_id=6, attended=True)
        row = self.rows(proposals=[*self.proposals, self.proposals[0]])[0]
        self.assertEqual((row["monthly_target"], row["period_target"]), (12, 1000))
        # July includes a session with no attendance. The confirmed history
        # includes June, counts the two attendees of one session once, and ends in August.
        self.assertEqual((row["counts"], row["cumulative"]), ([3, 0], 3))
        self.assertEqual((row["monthly_percentages"], row["period_percent"]), ([25, 0], 0.3))
        self.assertEqual(row["period_count"], 3)
        single = self.rows(proposals=self.proposals[:1])[0]
        self.assertEqual(single["period_count"], 1)
        self.assertEqual((single["counts"], single["cumulative"], single["period_target"]),
                         ([1, 0], 2, 500))

    def test_institutional_pair_and_copies_use_one_monthly_frequency(self):
        self.db.execute(self.tables["activity_codes"].update().values(code="1.a.5"))
        self.goal(1)
        self.goal(2, monthly=100)
        pair = [SimpleNamespace(proposal_id=1, code="005", name="2025-000094-B"),
                SimpleNamespace(proposal_id=2, code="006", name="2025-000094-C")]
        for rows in (self.rows(proposals=pair), self.rows(institutional_plan=True)):
            self.assertEqual((rows[0]["monthly_target"], rows[0]["period_target"]), (12, 72))
            self.assertEqual(rows[0]["counts"], [3, 0])
        single = self.rows(proposals=pair[1:])[0]
        self.assertEqual((single["monthly_target"], single["period_target"]), (12, 36))
        with self.assertRaises(HTTPException) as error:
            self.rows()
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("1.a.5", error.exception.detail)

    def test_as_needed_is_binary_and_separate_from_unconfigured(self):
        row = self.rows(institutional_plan=True)[0]
        self.assertTrue(row["as_needed"])
        self.assertEqual((row["monthly_target"], row["period_target"]), (None, None))
        self.assertEqual((row["monthly_percentages"], row["period_percent"]), ([100, 0], 100))
        plain = self.rows()[0]
        self.assertFalse(plain["as_needed"])
        self.assertEqual((plain["monthly_percentages"], plain["period_percent"]), ([None, None], None))

    def test_recruitment_unites_residentials_and_keeps_months_separate(self):
        self.db.execute(self.tables["proposal_report_programs"].update().values(code="1A"))
        self.db.execute(self.tables["proposal_population_groups"].update().values(label="Niños"))
        self.fixture.insert("activity_sessions", session_id=6, proposal_id=2, activity_code_id=10,
                            session_date=date(2026, 8, 31), residential_id=1)
        self.fixture.insert("attendance", attendance_id=7, session_id=6, attended=True)
        rows = self.rows(institutional_plan=True)
        self.assertEqual([row["code"] for row in rows], ["1.a.1", "1.a.2"])
        row = rows[0]
        self.assertEqual((row["program"], row["population"], row["recruitment"]), ("1A", "Niños", True))
        self.assertEqual((row["counts"], row["cumulative"]), ([2, 1], 2))
        self.assertEqual(row["period_count"], 2)
        self.months = [date(2026, 8, 1)]
        august = self.rows(institutional_plan=True)[0]
        self.assertEqual((august["period_count"], august["cumulative"]), (1, 2))
        self.assertEqual((row["monthly_target"], row["period_target"]), (18, 18))
        self.assertEqual(row["period_percent"], 11.11)

    def test_shared_recruitment_goal_is_fixed_even_for_partial_contracts(self):
        months = [date(2026, m, 1) for m in range(4, 12)]
        contracts = {
            1: dict(start=months[0], end=months[2], included=3, duration=3),
            2: dict(start=months[3], end=date(2026, 12, 1), included=5, duration=6),
        }
        for program, label, code in (
            ("1A", "Niños", "1.a.1"), ("2B", "Jóvenes y Adultos", "2.b.1"),
            ("3C", "Niños", "3.c.1"), ("3C", "Jóvenes", "3.c.9"),
            ("3C", "Adultos", "3.c.19"), ("4D", "Adulto Mayor", "4.d.1"),
        ):
            with self.subTest(code=code):
                self.db.execute(self.tables["proposal_report_programs"].update().values(code=program))
                self.db.execute(self.tables["proposal_population_groups"].update().values(label=label))
                rows = build_goals(self.db, self.proposals, months[0], date(2026, 11, 30), months, 18,
                                   institutional_plan=True, contracts=contracts)
                row = next(r for r in rows if r["recruitment"])
                self.assertEqual((row["code"], row["monthly_target"], row["period_target"]), (code, 18, 18))

    def test_percentages_can_exceed_one_hundred(self):
        self.goal(1, monthly=1, period=1)
        self.goal(2, monthly=1, period=1)
        row = self.rows()[0]
        self.assertEqual((row["monthly_percentages"], row["period_percent"]), ([300, 0], 150))

    def test_monthly_only_goals_follow_calendar_through_empty_months(self):
        for proposal in (1, 2):
            self.goal(proposal, monthly=2, period=None, kind="per_residential_fixed")
        row = self.rows()[0]
        self.assertEqual((row["monthly_target"], row["period_target"]), (4, 12))

    def test_consecutive_proposals_across_year_end_keep_the_monthly_goal(self):
        self.goal(1)
        self.goal(2)
        sessions = self.tables["activity_sessions"]
        self.db.execute(sessions.update().where(sessions.c.proposal_id == 2)
                        .values(session_date=date(2027, 1, 31)))
        months = [date(2026, m, 1) for m in range(7, 13)] + [date(2027, 1, 1)]
        row = build_goals(self.db, self.proposals, months[0], date(2027, 1, 31), months, 2)[0]
        self.assertEqual(row["counts"], [1, 0, 0, 0, 0, 0, 2])
        self.assertEqual(row["participations"], [2, 0, 0, 0, 0, 0, 1])
        self.assertEqual((row["monthly_target"], row["period_target"], row["cumulative"]), (12, 1000, 3))

    def test_conflicting_period_or_type_blocks_the_consolidation(self):
        self.goal(1)
        self.goal(2)
        goals = self.tables["activity_productivity_goals"]
        for kind, period in (("global_fixed", 501), ("per_residential_fixed", 500)):
            with self.subTest(kind=kind, period=period):
                self.db.execute(goals.update().where(goals.c.proposal_id == 2)
                                .values(goal_type=kind, period_goal_value=period))
                with self.assertRaises(HTTPException) as error:
                    self.rows()
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn("1.a.2", error.exception.detail)

    def test_only_existing_period_goals_are_added_even_without_a_program(self):
        self.db.execute(self.tables["proposal_report_programs"].update().values(is_active=False))
        self.goal(1)
        row = self.rows()[0]
        self.assertEqual((row["program"], row["period_target"], row["counts"]), ("Sin programa", 500, [3, 0]))

    def test_configured_recruitment_is_counted_once_using_all_group_activities(self):
        self.db.execute(self.tables["proposal_report_programs"].update().values(code="1A"))
        self.db.execute(self.tables["proposal_population_groups"].update().values(label="Niños"))
        self.fixture.insert("activity_codes", activity_code_id=20, proposal_id=1, code="1.a.1",
                            description="Reclutamiento", is_active=True)
        self.fixture.insert("proposal_report_program_population_activity_codes",
                            program_population_id=1, activity_code_id=20)
        self.fixture.insert("activity_productivity_goals", productivity_goal_id=5, proposal_id=1,
                            activity_code_id=20, is_active=True, goal_type="global_fixed",
                            goal_value=2, period_goal_value=2)
        rows = self.rows()
        self.assertEqual([row["code"] for row in rows], ["1.a.1", "1.a.2"])
        self.assertEqual(rows[0]["activity_id"], 20)
        self.assertEqual((rows[0]["counts"], rows[0]["period_percent"]), ([2, 0], 100))

    def test_legacy_program_and_bounded_read_only_queries(self):
        self.db.execute(self.tables["proposal_report_program_populations"].update().values(is_active=False))
        for identifier in (1, 2):
            self.fixture.insert("proposal_report_program_activities", program_activity_id=identifier,
                                program_id=identifier, code="A", label="Actividad")
            self.fixture.insert("proposal_report_program_activity_codes", program_activity_id=identifier,
                                activity_code_id=10)
        statements = []
        event.listen(self.fixture.engine, "before_cursor_execute",
                     lambda conn, cursor, sql, *args: statements.append(sql))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["program"], rows[0]["counts"]), ("P1", [3, 0]))
        self.assertTrue(all(sql.lstrip().upper().startswith("SELECT") for sql in statements))
        self.assertLessEqual(len(statements), 3)
