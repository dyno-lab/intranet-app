import calendar
import unittest
from io import BytesIO

from pypdf import PdfReader

from app.services.work_plan_pdf import build_work_plan_pdf


def document(month=11, version=1, **values):
    plan = {"value": "Confianza", "pay": [6, 20], "check": [2, 16], "events": [], "topics": []}
    plan.update(values)
    return PdfReader(BytesIO(build_work_plan_pdf(2026, month, plan, version)))


class WorkPlanPDFTests(unittest.TestCase):
    def test_institutional_calendar_in_legal_landscape_with_five_weeks(self):
        plan = document(
            version=2,
            events=[
                {"day": 5, "code": "", "kind": "golden", "name": "Día de los Dorados"},
                {"day": 5, "code": "3C 31 / 4D 11.a", "kind": "activity", "name": "Arte & deportes"},
                {"day": 20, "code": "", "kind": "closed", "name": "Concedido"},
            ],
            topics=[
                {"code": "2B 3.f", "name": "Entrevista de empleo"},
                {"code": "2B 3.f", "name": "Redes sociales"},
            ],
        )
        self.assertEqual(len(plan.pages), 1)
        page = plan.pages[0]
        self.assertEqual(tuple(page.mediabox), (0, 0, 1008, 612))
        self.assertEqual(len(page.images), 3)
        text = " ".join(page.extract_text().split())
        for label in ("Noviembre 2026", "Enmendado", "Confianza", "Día de los Dorados", "3C 31 / 4D 11.a",
                      "Arte & deportes", "Concedido", "Servicio 2B", "Entrevista de empleo", "Redes sociales",
                      "Días de pago", "6 y 20", "Cuadre de nómina", "2 y 16", "Plan sujeto a cambios"):
            self.assertIn(label, text)

    def test_typical_month_fits_in_one_page(self):
        events = [
            {"day": day, "code": "1A 4/11", "name": f"Tutorías supervisadas {slot}", "kind": "activity"}
            for day in range(1, 31) if calendar.weekday(2026, 11, day) < 5
            for slot in range(5)
        ]
        topics = [{"code": code, "name": f"Seguimiento a padres {i}"} for code in ("1A", "2B", "3C", "4D")
                  for i in range(5)]
        plan = document(events=events, topics=topics)
        self.assertEqual(len(plan.pages), 1)
        text = plan.pages[0].extract_text()
        self.assertEqual(text.count("Tutorías"), len(events))
        self.assertEqual(text.count("Seguimiento"), len(topics))

    def test_weekends_four_and_six_weeks_and_untrusted_markup(self):
        for month, day in ((2, 28), (8, 30)):
            with self.subTest(month=month):
                plan = document(month, version=0, events=[
                    {"day": day, "kind": "notice", "code": "", "name": "Nota <b>literal</b>"}
                ])
                self.assertEqual(len(plan.pages), 1)
                text = " ".join(plan.pages[0].extract_text().split())
                self.assertIn("Borrador", text)
                self.assertIn("Nota <b>literal</b>", text)
                self.assertIn(str(day), text)

    def test_overflow_continues_in_an_annex_without_losing_any_entries(self):
        events = [{"day": 7, "kind": "notice", "code": "", "name": f"Evento-{i:03d}"} for i in range(100)]
        topics = [{"code": "3C 31", "name": f"Tema-{i:03d}"} for i in range(70)]
        plan = document(events=events, topics=topics)
        self.assertGreater(len(plan.pages), 1)
        self.assertIn("anexo", plan.pages[0].extract_text().lower())
        text = " ".join(page.extract_text() for page in plan.pages[1:])
        for item in events + topics:
            self.assertEqual(text.count(item["name"]), 1)
