from datetime import date
from io import BytesIO
import unittest

from pypdf import PdfReader

from tests import test_full_monthly_report_data as fixtures
from app.api.routes import reports
from app.services import full_monthly_report_pdf as renderer


class MonthlyNotesTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixtures.FullMonthlyReportDataTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        participants = f.tables["participants"]
        for identifier, birth in ((1, date(2016, 5, 31)), (2, date(2016, 6, 1)), (3, date(2021, 4, 30))):
            f.db.execute(participants.update().where(participants.c.participant_id == identifier)
                         .values(fecha_nacimiento=birth))
        for report, proposal, site, year, month in (
            (1, 1, 1, 2026, 5), (2, 2, 2, 2026, 5), (3, 1, 1, 2026, 4),
            (4, 1, 1, 2025, 5), (5, 3, 1, 2026, 5),
        ):
            f.insert("school_grade_reports", report_id=report, proposal_id=proposal,
                     residential_id=site, report_year=year, report_month=month)
        for i, (report, person, average) in enumerate(
            ((1, 1, 80), (1, 2, 70), (1, 3, None), (2, 1, 90),
             (3, 1, 60), (4, 2, 50), (5, 1, 50)), 1
        ):
            f.insert("school_grade_report_items", report_item_id=i, report_id=report,
                     participant_id=person, average_grade=average, grade_level="K" if person == 3 else "4",
                     is_content_room=person == 2, spanish_grade=average, english_grade=average,
                     math_grade=average, science_grade=0 if person == 1 else None)
        f.db.commit()

    def _report(self, identifier, month, site, *items, year=2026, proposal=1):
        f = self.fixture
        f.insert("school_grade_reports", report_id=identifier, proposal_id=proposal,
                 residential_id=site, report_year=year, report_month=month)
        for person, grade in items:
            f.insert("school_grade_report_items", report_id=identifier,
                     report_item_id=identifier * 10 + person, participant_id=person,
                     grade_level="4", average_grade=grade, spanish_grade=grade)
        f.db.commit()

    def test_latest_complete_site_report_not_a_mix_of_individual_months(self):
        f = self.fixture
        self._report(10, 10, 1, (1, 85), (3, 80))
        self._report(11, 11, 1, (1, 95))
        self._report(12, 10, 2, (2, 70))
        self._report(13, 12, 2, (2, 50))
        notes = f.build(month=11, proposal_ids=[1])["notas"]
        self.assertEqual(notes["total_row"]["TOTAL"], 2)
        self.assertEqual(notes["pie_values"], [1, 0, 1, 0, 0])
        self.assertEqual(notes["subject_chart"]["Español"], dict(A=1, B=0, C=1, D=0, F=0))
        self.assertEqual([r["total"] for r in notes["residential_chart_rows"]], [1, 1])
        standalone = reports._build_notes_context(f.db, f.user, [1], 11, 2026, 0)
        self.assertEqual(standalone["pie_values"], [1, 0, 0, 0, 0])

    def test_school_year_boundary_calendar_rollover_and_age_at_requested_close(self):
        f = self.fixture
        self._report(10, 8, 1, (1, 85))
        self._report(11, 8, 1, (1, 50), year=2027)
        for year, month in ((2026, 8), (2027, 1), (2027, 5)):
            with self.subTest(year=year, month=month):
                notes = f.build(month=month, year=year)["notas"]
                self.assertEqual(notes["pie_values"], [0, 1, 0, 0, 0])
                expected_age = "11" if month == 5 else "10"
                self.assertEqual(next(r for r in notes["rows"] if r["age_label"] == expected_age)["B"], 1)
        self.assertEqual(f.build(month=8, year=2027)["notas"]["pie_values"], [0, 0, 0, 0, 1])
        self.assertEqual(f.build(month=8, year=2028)["notas"]["total_row"]["TOTAL"], 0)

    def test_june_and_july_exclude_even_current_grades_and_do_not_leak_into_august(self):
        f = self.fixture
        for year in (2027, 2029):
            self._report(year * 10 + 5, 5, 1, (1, 95), year=year)
            self.assertEqual(f.build(month=5, year=year)["notas"]["pie_values"], [1, 0, 0, 0, 0])
            for month in (6, 7):
                with self.subTest(month=month, year=year):
                    self._report(year * 10 + month, month, 1, (2, 65), year=year)
                    data = f.build(month=month, year=year)
                    self.assertEqual(data["notas"]["residential_chart_rows"], [])
                    cover = PdfReader(BytesIO(renderer.section_cover_pdf(12, data))).pages[0]
                    pages = PdfReader(BytesIO(renderer.notes_pdf(data))).pages
                    self.assertEqual(len(pages), 3)
                    self.assertTrue(pages[1].mediabox.width > pages[1].mediabox.height)
                    for page in (cover, *pages):
                        text = page.extract_text()
                        self.assertIn("Fuera del período de notas", text)
                        for marker in ("%", "promedio de A a F", "Sin datos", "Último informe", "notas registradas"):
                            self.assertNotIn(marker, text)
                    standalone = reports._build_notes_context(f.db, f.user, [1], month, year, 0)
                    self.assertEqual(standalone["pie_values"], [0, 0, 0, 1, 0])
            august = f.build(month=8, year=year)
            self.assertEqual(august["notas"]["total_row"]["TOTAL"], 0)
            self.assertIn("Sin notas registradas", PdfReader(BytesIO(renderer.notes_pdf(august))).pages[0].extract_text())

    def test_ignore_empty_headers_and_ungraded_roster_but_keep_zero_and_kindergarten(self):
        f = self.fixture
        self._report(10, 9, 1, (1, 0))
        self._report(11, 10, 1, (1, None))
        self._report(12, 11, 1)
        self._report(13, 10, 2)
        f.insert("school_grade_report_items", report_item_id=132, report_id=13,
                 participant_id=2, grade_level="K")
        f.db.commit()
        notes = f.build(month=11)["notas"]
        self.assertEqual(notes["total_row"]["K"], 1)
        self.assertEqual(notes["total_row"]["TOTAL"], 2)
        self.assertEqual(notes["pie_values"], [0, 0, 0, 0, 1])

    def test_transfer_and_multiple_proposals_keep_only_newest_grade_per_person(self):
        f = self.fixture
        self._report(10, 9, 1, (1, 55), (2, 60))
        self._report(11, 10, 2, (1, 85))
        self._report(12, 11, 1, (3, 95), proposal=2)
        self._report(13, 11, 1, (2, 50), proposal=3)
        single = f.build(month=11, proposal_ids=[1])["notas"]
        self.assertEqual(single["pie_values"], [0, 1, 0, 1, 0])
        data = f.build(month=11)
        self.assertEqual(data["notas"]["pie_values"], [1, 1, 0, 1, 0])
        self.assertEqual(data["notas"]["total_row"]["TOTAL"], 3)
        sites = PdfReader(BytesIO(renderer.notes_pdf(data))).pages[1].extract_text()
        for label in ("Último informe", "Sep. 2026", "Oct. 2026", "Nov. 2026", "año escolar"):
            self.assertIn(label, sites)

    def test_prior_reports_from_historical_and_unassigned_sites_are_retained(self):
        f = self.fixture
        f.insert("residentials", residential_id=3, code="R3", name="Histórico", is_active=False)
        self._report(10, 10, 3, (1, 90))
        self._report(11, 10, None, (2, 80))
        data = f.build(month=11)
        self.assertEqual(data["notas"]["pie_values"], [1, 1, 0, 0, 0])
        self.assertTrue(data["coverage"]["has_unassigned_data"])
        self.assertEqual([r["residential_id"] for r in data["coverage"]["inactive_residentials_with_data"]], [3])
        sites = PdfReader(BytesIO(renderer.notes_pdf(data))).pages[1].extract_text()
        self.assertIn("Histórico", sites)
        self.assertIn("Sin residencial", sites)

    def test_month_end_birthdays_proposals_subject_denominators_and_zero(self):
        notes = self.fixture.build(month=5)["notas"]
        rows = {row["age_label"]: row for row in notes["rows"]}
        self.assertEqual(list(rows), [str(n) for n in range(5, 21)])
        self.assertEqual(rows["10"]["A"], 1)
        self.assertEqual(rows["9"]["C"], 1)
        self.assertEqual(rows["9"]["Especial"], 1)
        self.assertEqual(rows["5"]["K"], 1)
        self.assertEqual(notes["total_row"]["TOTAL"], 3)
        self.assertEqual(notes["pie_values"], [1, 0, 1, 0, 0])
        self.assertEqual([r["total"] for r in notes["residential_chart_rows"]], [1, 1])
        self.assertEqual(notes["residential_chart_rows"][1]["A"], 1)
        cards = {card["subject_name"]: card for card in notes["subject_chart_cards"]}
        self.assertEqual(cards["Ciencias"]["counts"]["F"], 1)
        self.assertEqual(cards["Ciencias"]["segments"][-1]["percentage"], 100)
        self.assertEqual(cards["Español"]["segments"][0]["percentage"], 50)
        self.assertEqual(self.fixture.build(month=5, proposal_ids=[1])["notas"]["pie_values"], [0, 1, 1, 0, 0])
        april = self.fixture.build(month=4)["notas"]
        self.assertEqual(april["total_row"]["TOTAL"], 1)
        self.assertEqual(next(r for r in april["rows"] if r["age_label"] == "9")["D"], 1)
        self.assertEqual(self.fixture.build(month=8)["notas"]["total_row"]["TOTAL"], 0)

    def test_standalone_report_still_groups_ages(self):
        f = self.fixture
        notes = reports._build_notes_context(f.db, f.user, [1, 2], 5, 2026, 0)
        self.assertEqual(len(notes["rows"]), 5)
        self.assertEqual(notes["rows"][0]["age_label"], "0–5 años")

    def test_leap_year_and_out_of_range_ages_stay_in_the_totals(self):
        f = self.fixture
        self.assertEqual(f.build(month=2, year=2024)["notas"]["age_as_of"], date(2024, 2, 29))
        participants = f.tables["participants"]
        for identifier, birth in ((1, None), (2, date(2005, 5, 31)), (3, date(2022, 1, 1))):
            f.db.execute(participants.update().where(participants.c.participant_id == identifier)
                         .values(fecha_nacimiento=birth))
        f.db.commit()
        notes = f.build(month=5)["notas"]
        self.assertEqual({r["age_label"]: r["TOTAL"] for r in notes["rows"] if r["TOTAL"]},
                         {"< 5": 1, "21+": 1, "Sin edad": 1})
        self.assertEqual(sum(notes["pie_values"]), sum(r["total"] for r in notes["residential_chart_rows"]))
        self.assertEqual(notes["total_row"]["TOTAL"], 3)

    def test_large_roster_keeps_the_residentials_on_one_page(self):
        data = self.fixture.build(month=5)
        data["residentials"].extend(
            {"residential_id": i, "residential_name": f"Residencial {i}"} for i in range(3, 40)
        )
        pages = PdfReader(BytesIO(renderer.notes_pdf(data))).pages
        self.assertEqual(len(pages), 3)
        self.assertIn("Residencial 39", pages[1].extract_text())
        self.assertIn("Sin datos", pages[1].extract_text())
        self.assertIn("Sin promedio", pages[1].extract_text())

    def test_notes_pdf_uses_selected_period_not_today(self):
        data = self.fixture.build(month=5)
        pages = PdfReader(BytesIO(renderer.notes_pdf(data))).pages
        self.assertEqual(len(pages), 3)
        for page in pages:
            self.assertIn("Mayo 2026", page.extract_text())
            self.assertNotIn("Fuera del período de notas", page.extract_text())
        general, sites, subjects = [" ".join(p.extract_text().split()) for p in pages]
        for text in (general, sites, subjects):
            self.assertNotRegex(text, r"Gráfica\s+\d+")
        self.assertIn("3 participantes / 2 con promedio de A a F", general)
        self.assertIn("Porcentaje de cada nota", sites)
        self.assertIn("31/05/2026", general)
        self.assertIn("Firma", general)
        self.assertIn("Residencial 1", sites)
        self.assertIn("Residencial 2", sites)
        self.assertIn("100.00%", subjects)
        for subject in ("Español", "Inglés", "Matemáticas", "Ciencias"):
            self.assertIn(subject, subjects)
        self.assertNotIn("Participante 1", general + sites + subjects)
