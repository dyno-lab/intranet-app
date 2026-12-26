from datetime import date
from pathlib import Path
from types import SimpleNamespace
import unittest

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from sqlalchemy import event

from tests import test_full_monthly_report_data as fixtures
from app.services.consolidated_charts import chart_data
from app.services.full_monthly_report_data import _GlobalReportUser


class ConsolidatedChartsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        templates = Path(__file__).resolve().parents[1] / "app" / "templates"
        env = Environment(loader=FileSystemLoader(templates), undefined=StrictUndefined,
                          autoescape=select_autoescape(["html"]))
        cls.partial = env.get_template("ui/reports/_consolidated_charts.html")

    def setUp(self):
        self.fixture = fixtures.FullMonthlyReportDataTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db = self.fixture.db
        self.user = _GlobalReportUser(self.fixture.user)
        self.selection = {
            "sites": [SimpleNamespace(name="Primero", residential_id=1),
                      SimpleNamespace(name="Segundo", residential_id=2)],
            "selected_proposal_ids": [1, 2],
            "start": date(2026, 7, 1), "end": date(2026, 8, 31),
        }

    def render(self, charts):
        return self.partial.render(report={"charts": charts})

    def test_program_denominator_only_includes_positive_numeric_goals(self):
        goals = [
            {"program": "1A", "period_target": 500, "cumulative": 500, "as_needed": False},
            {"program": "1A", "period_target": 25, "cumulative": 24, "as_needed": False},
            {"program": "1A", "period_target": 1, "cumulative": 1000, "as_needed": True},
            {"program": "1A", "period_target": None, "cumulative": 100, "as_needed": False},
            {"program": "2B", "period_target": 2, "cumulative": 5, "as_needed": False},
            {"program": "3C", "period_target": 0, "cumulative": 1, "as_needed": False},
        ]
        charts = chart_data(self.db, self.user, self.selection, goals)
        self.assertEqual(charts["programs"], [
            {"name": "1A", "met": 1, "total": 2, "percent": 50},
            {"name": "2B", "met": 1, "total": 1, "percent": 100},
        ])
        html = self.render(charts)
        self.assertIn("1 de 2", html)
        self.assertIn("50%", html)
        self.assertIn("100%", html)
        self.assertNotIn("3C", html)
        self.assertIn("Según necesidad", html)

    def test_sites_count_people_once_per_site_over_exact_selected_months_and_proposals(self):
        # The same person attends at both sites in July and returns in August.
        for identifier, day, participant in ((6, date(2026, 8, 1), 1),
                                             (7, date(2026, 8, 31), 2),
                                             (8, date(2026, 9, 1), 3)):
            self.fixture.insert("activity_sessions", session_id=identifier, proposal_id=2,
                                activity_code_id=10, residential_id=2, session_date=day, hours=1, employee_id=1)
            self.fixture.insert("attendance", attendance_id=identifier + 10, session_id=identifier,
                                participant_id=participant, attended=True)
        statements = []
        event.listen(self.fixture.engine, "before_cursor_execute",
                     lambda conn, cursor, sql, *args: statements.append(sql))
        charts = chart_data(self.db, self.user, self.selection, [])
        self.assertEqual(charts["sites"], [{"name": "Primero", "unique": 2}, {"name": "Segundo", "unique": 2}])
        selected = {**self.selection, "selected_proposal_ids": [1]}
        self.assertEqual(chart_data(self.db, self.user, selected, [])["sites"][1]["unique"], 0)
        self.assertTrue(statements and all(sql.lstrip().upper().startswith("SELECT") for sql in statements))

    def test_partial_escapes_names_and_displays_zeroes_and_accessible_values(self):
        self.selection["sites"][0].name = "Plaza <Centro> & Sur"
        self.selection["start"] = date(2026, 8, 1)
        charts = chart_data(self.db, self.user, self.selection, [])
        html = self.render(charts)
        self.assertIn("Plaza &lt;Centro&gt; &amp; Sur", html)
        self.assertNotIn("<Centro>", html)
        self.assertIn('/static/css/consolidated-charts.css', html)
        self.assertIn('aria-labelledby="sc-sites-title"', html)
        self.assertIn('scope="row"', html)
        self.assertEqual(html.count('max="1" value="0"'), 2)
        self.assertIn("Sin metas numéricas", html)

    def test_no_sites_or_goals(self):
        charts = chart_data(self.db, self.user, {**self.selection, "sites": []}, [])
        self.assertEqual(charts, {"programs": [], "sites": []})
        html = self.render(charts)
        self.assertIn("Sin metas numéricas", html)
        self.assertIn("Sin residenciales", html)
        self.assertNotIn("<meter", html)
