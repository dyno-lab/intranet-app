import io
import json
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook

from app.services.faro_satisfaction_excel import SatisfactionImportError, build_snapshot


HEADER = (
    "Timestamp", "Residencial", "", "¿Cuál fue el tema ofrecido en la actividad?",
    "Áreas de Servicios del Programa Faro de Esperanza", "¿Cómo me sentí con el servicio recibido?",
    "¿Qué tan satisfecho estas con el personal que brindo el servicio?",
    "¿Cómo calificarias tu experiencia general con nuestros servicios?",
    "…Recomendaciones y Sugerencias", "Edad", "Score", "Email Address",
)


def workbook(rows, *, header=HEADER):
    raw = io.BytesIO()
    book = Workbook()
    sheet = book.active
    sheet.title = "Form Responses 1"
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    book.save(raw)
    book.close()
    raw.seek(0)
    return raw


def response(**changes):
    fields = dict(sent=datetime(2026, 3, 10, 11), site="Aristides Chavier", service="2026-02-01",
                  topic="texto privado", area="Servicios Educativos", first="Satisfecho",
                  staff="Poco satisfecho", general="No estoy satisfecho", remark="PRIVATE REMARK",
                  age="5-12 años", score=0, email="private@example.org")
    fields.update(changes)
    return list(fields.values())


class FaroSatisfactionExcelTests(unittest.TestCase):
    def test_month_of_service_and_multi_area_deduplicate_each_submission(self):
        double = "Servicios de Arte,Cultura y Recreación, Servicios Educativos"
        at = datetime(2026, 3, 15, 14, tzinfo=timezone.utc)
        snap = build_snapshot(workbook([
            response(area=double, first="poco Satisfecho"),
            response(area=double, site="Arístides Chavier", first="Satisfecho"),
        ]), imported_at=at)
        mask = (1 << snap["areas"].index("Educación")) | (1 << snap["areas"].index("Arte, cultura y recreación"))
        self.assertEqual(snap["cells"], [["2026-02", snap["sites"].index("Arístides Chavier"), mask,
                                          snap["ages"].index("5-12 años"), 1, 1, 0, 0, 2, 0, 0, 0, 2]])
        self.assertEqual((snap["total"], snap["pending"], snap["latest_submission"]), (2, 0, "2026-03-10"))
        self.assertEqual(datetime.fromisoformat(snap["imported_at"]), at)
        for private_value in ("private@example.org", "PRIVATE REMARK", "texto privado"):
            self.assertNotIn(private_value, json.dumps(snap, ensure_ascii=False))

    def test_reviews_dates_and_keeps_ambiguous_demographics_out_of_labels(self):
        snap = build_snapshot(workbook([
            response(service="03/01/0226", site="PRIVATE NAME", age=""),
            response(service=date(1984, 1, 1), site="", age="19-59 años, 60 años o más"),
            response(service=date(2026, 3, 11), site="Arístides Chavier, El Carmen"),
            response(service="3/10/2026"),
        ]))
        self.assertEqual((snap["total"], snap["pending"]), (4, 3))
        by_site = {snap["sites"][r[1]]: (r[0], snap["ages"][r[3]]) for r in snap["cells"]}
        self.assertEqual(by_site["Por validar"], ("", "Sin informar"))
        self.assertEqual(by_site["Sin informar"], ("", "Más de un rango"))
        self.assertEqual(by_site["Más de un residencial"][0], "")
        self.assertEqual(by_site["Arístides Chavier"][0], "2026-03")
        self.assertNotIn("PRIVATE NAME", json.dumps(snap, ensure_ascii=False))

    def test_unanswered_items_keep_the_submission_and_per_question_denominators(self):
        snapshot = build_snapshot(workbook([
            response(), response(first=None, staff="   ", general=None),
            response(first="Poco satisfecho", staff=None, general=None),
            response(first=None, staff=None, general=None, service=None),
            response(site="Bella Vista"),
        ]))
        self.assertEqual((snapshot["total"], snapshot["pending"]), (5, 1))
        pending, partial, complete = snapshot["cells"]
        self.assertEqual(pending[0], "")
        self.assertEqual(pending[4:], [0] * 9 + [1])
        self.assertEqual(partial[4:], [1, 1, 0, 0, 1, 0, 0, 0, 1, 3])
        self.assertEqual(complete[4:], [1, 0, 0, 0, 1, 0, 0, 0, 1])

    def test_rejects_invalid_schema_empty_or_unrecognized_values(self):
        for document in (
            workbook([]), workbook([response()], header=tuple(reversed(HEADER))),
            workbook([response(general="?")]), workbook([response(staff="Otra opción")]),
            workbook([response(area="Área sin configurar")]), workbook([response(age="No aplica")]),
            workbook([response(sent=None)]), io.BytesIO(b"not an Excel file"),
        ):
            with self.subTest(), self.assertRaises(SatisfactionImportError):
                build_snapshot(document)

    def test_rejects_an_invalid_office_container(self):
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("missing-workbook.txt", "incomplete")
        stream.seek(0)
        with self.assertRaises(SatisfactionImportError):
            build_snapshot(stream)

    def test_rejects_oversize_expanded_workbook(self):
        document = workbook([response()])
        with patch("app.services.faro_satisfaction_excel._MAX_EXPANDED_BYTES", 1024):
            with self.assertRaisesRegex(SatisfactionImportError, "descomprimido"):
                build_snapshot(document)

    def test_seed_matches_approved_figures(self):
        root = Path(__file__).resolve().parents[1]
        snap = json.loads((root / "data/faro_satisfaction/initial.json").read_text(encoding="utf-8"))
        self.assertEqual((snap["total"], snap["pending"], snap["latest_submission"]), (17892, 169, "2026-12-09"))
        self.assertEqual([sum(row[i] for row in snap["cells"]) for i in range(4, 13)],
                         [17684, 187, 21, 17697, 172, 23, 17653, 191, 48])
        self.assertEqual(sum(sum(row[4:7]) for row in snap["cells"] if row[0].startswith("2026-")), 5152)
        chavier = snap["sites"].index("Arístides Chavier")
        self.assertEqual(sum(row[10] for row in snap["cells"] if row[:2] == ["2026-03", chavier]), 36)
