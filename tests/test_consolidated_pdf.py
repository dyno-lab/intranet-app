"""Prove the range uses the agency's own book and only one checklist."""
from datetime import date
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from pypdf import PdfReader

from app.services import full_monthly_report_pdf as agency
from app.services.consolidated_pdf import render_pdf, _checklist
from app.services.consolidated_report import build_details, build_summary, select_period
from tests import test_full_monthly_report_extension as fixtures
from tests.test_full_monthly_report_pdf import _one_page


class ConsolidatedDocumentTests(TestCase):
    def setUp(self):
        source = fixtures.FullMonthlyReportExtensionTests()
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.f = source.fixture
        db = self.f.db
        db.execute(self.f.tables["activity_codes"].update().values(code="9.a.99"))
        db.execute(self.f.tables["activity_productivity_goals"].update().values(period_goal_value=180))
        for number in range(60):
            self.f.insert("activity_sessions", session_id=100 + number, proposal_id=1,
                          activity_code_id=10, residential_id=1, employee_id=1,
                          session_date=date(2026, 3 if number < 40 else 4, 1), hours=1)
            self.f.insert("attendance", attendance_id=100 + number, session_id=100 + number,
                          participant_id=1, attended=True)
        db.commit()

    def test_one_proposal_keeps_month_at_close_and_whole_contract_goal(self):
        f = self.f
        selection = select_period(f.db, [1], "2026-03", "2026-04")
        data = build_summary(f.db, f.user, selection)
        self.assertEqual([m["activities"] for m in data["monthly"]], [40, 20])
        self.assertEqual(data["no_duplicado"]["total_all"], 1)
        self.assertEqual(data["duplicado"]["total_all"], 60)
        context = _checklist(data)
        self.assertEqual(context["period_label"], "Abril 2026")
        row = context["consolidated_rows"][0][1][1][1]
        self.assertEqual(row["activities_count"], 20)
        self.assertEqual(row["goal_summary"], "12 Mensual")
        self.assertEqual(row["cumulative_ratio"], "60/180")
        self.assertEqual((row["monthly_percent"], row["percent"]), (100, 33))
        self.assertIn("20 actividades", row["achievement_text"])
        # A lone proposal retains the original history even in a partial query.
        april = build_summary(f.db, f.user, select_period(f.db, [1], "2026-04", "2026-04"))
        self.assertEqual(april["goals"][0]["cumulative"], 60)

    def test_prorated_pdf_reuses_all_agency_sections_and_no_screen_only_charts(self):
        f = self.f
        selection = select_period(f.db, [1, 2], "2026-06", "2027-06", values={
            "contract_start_1": "2025-07", "contract_end_1": "2026-06",
            "contract_start_2": "2026-07", "contract_end_2": "2027-06",
        })
        data = build_summary(f.db, f.user, selection)
        build_details(f.db, f.user, data, "Autorizado")
        self.assertEqual(data["goals"][0]["period_target"], 195)
        self.assertEqual(data["goals"][0]["cumulative"], 3)
        signed = {"content": _one_page("Bonafide de prueba")}
        opts = {"targets": {}, "signed_bonafides": {1: signed}, "authorized_name": "Autorizado",
                "letter_date": "2027-07-01"}
        # Simulate only the external HTML print engine. All 14 sections,
        # cover, letter, charts, notes, checklist and pagination are real.
        with patch.object(agency, "_original", side_effect=lambda name, *_: _one_page(name)) as original, \
                patch.object(agency, "checklist_pdf", wraps=agency.checklist_pdf) as checklist:
            document = PdfReader(BytesIO(render_pdf(data, opts)))
        self.assertEqual(checklist.call_count, 1)
        self.assertEqual(sum(c.args[0] == "bonafide" for c in original.call_args_list), 1)
        self.assertEqual([item.title for item in document.outline], agency.SECTIONS)
        self.assertIn("JUNIO 2026 A JUNIO 2027", document.pages[0].extract_text())
        self.assertIn("Informe Consolidado de Servicios", document.metadata.title)
        vii = document.get_destination_page_number(document.outline[6])
        text = document.pages[vii + 1].extract_text()
        self.assertIn("3/195", text)
        self.assertIn("12 Mensual", text)
        self.assertIn("1 de junio de 2027", text)
        self.assertNotIn("Resumen ejecutivo", document.pages[4].extract_text())
        xiii = document.get_destination_page_number(document.outline[12])
        for page in document.pages[xiii:xiii + 4]:
            self.assertIn("Fuera del período de notas", page.extract_text())
