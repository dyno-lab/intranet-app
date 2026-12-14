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
        for identifier, birth in ((1, date(2016, 7, 31)), (2, date(2016, 8, 1)), (3, date(2021, 6, 30))):
            f.db.execute(participants.update().where(participants.c.participant_id == identifier)
                         .values(fecha_nacimiento=birth))
        for report, proposal, site, year, month in (
            (1, 1, 1, 2026, 7), (2, 2, 2, 2026, 7), (3, 1, 1, 2026, 6),
            (4, 1, 1, 2025, 7), (5, 3, 1, 2026, 7),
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

    def test_month_end_birthdays_proposals_subject_denominators_and_zero(self):
        notes = self.fixture.build()["notas"]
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
        self.assertEqual(self.fixture.build(proposal_ids=[1])["notas"]["pie_values"], [0, 1, 1, 0, 0])
        june = self.fixture.build(month=6)["notas"]
        self.assertEqual(june["total_row"]["TOTAL"], 1)
        self.assertEqual(next(r for r in june["rows"] if r["age_label"] == "9")["D"], 1)
        self.assertEqual(self.fixture.build(month=8)["notas"]["total_row"]["TOTAL"], 0)

    def test_standalone_report_still_groups_ages(self):
        f = self.fixture
        notes = reports._build_notes_context(f.db, f.user, [1, 2], 7, 2026, 0)
        self.assertEqual(len(notes["rows"]), 5)
        self.assertEqual(notes["rows"][0]["age_label"], "0–5 años")

    def test_leap_year_and_out_of_range_ages_stay_in_the_totals(self):
        f = self.fixture
        self.assertEqual(f.build(month=2, year=2024)["notas"]["age_as_of"], date(2024, 2, 29))
        participants = f.tables["participants"]
        for identifier, birth in ((1, None), (2, date(2005, 7, 31)), (3, date(2022, 1, 1))):
            f.db.execute(participants.update().where(participants.c.participant_id == identifier)
                         .values(fecha_nacimiento=birth))
        f.db.commit()
        notes = f.build()["notas"]
        self.assertEqual({r["age_label"]: r["TOTAL"] for r in notes["rows"] if r["TOTAL"]},
                         {"< 5": 1, "21+": 1, "Sin edad": 1})
        self.assertEqual(sum(notes["pie_values"]), sum(r["total"] for r in notes["residential_chart_rows"]))
        self.assertEqual(notes["total_row"]["TOTAL"], 3)

    def test_large_roster_keeps_the_residentials_on_one_page(self):
        data = self.fixture.build()
        data["residentials"].extend(
            {"residential_id": i, "residential_name": f"Residencial {i}"} for i in range(3, 40)
        )
        pages = PdfReader(BytesIO(renderer.notes_pdf(data))).pages
        self.assertEqual(len(pages), 3)
        self.assertIn("Residencial 39", pages[1].extract_text())
        self.assertIn("Sin promedio", pages[1].extract_text())

    def test_notes_pdf_uses_selected_period_not_today(self):
        data = self.fixture.build()
        pages = PdfReader(BytesIO(renderer.notes_pdf(data))).pages
        self.assertEqual(len(pages), 3)
        for page in pages:
            self.assertIn("Julio 2026", page.extract_text())
        general, sites, subjects = [" ".join(p.extract_text().split()) for p in pages]
        for text in (general, sites, subjects):
            self.assertNotRegex(text, r"Gráfica\s+\d+")
        self.assertIn("3 participantes / 2 con promedio de A a F", general)
        self.assertIn("Porcentaje de cada nota", sites)
        self.assertIn("31/07/2026", general)
        self.assertIn("Firma", general)
        self.assertIn("Residencial 1", sites)
        self.assertIn("Residencial 2", sites)
        self.assertIn("100.00%", subjects)
        self.assertNotIn("Participante 1", general + sites + subjects)
