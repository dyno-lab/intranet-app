from __future__ import annotations

import csv
import io
import os
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.middleware.sessions import SessionMiddleware

os.environ.setdefault("DB_SERVER", "test-server")
os.environ.setdefault("DB_NAME", "test-db")
os.environ.setdefault("DB_USER", "test-user")
os.environ.setdefault("DB_PASSWORD", "test-password")

from app.api.deps import get_db
from app.api.routes import ui
from app.core.auth import get_current_user
from app.models.participant import Participant
from app.models.residential import Residential


class ParticipantExcelTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        Residential.__table__.create(engine)
        Participant.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        stamp = datetime.now(timezone.utc)
        for number, name in enumerate(("Bella Vista", "La Ceiba"), 1):
            self.db.add(Residential(residential_id=number, code=f"R{number}", name=name,
                                    municipality="Ponce", rq_code=str(number), is_active=True,
                                    created_at=stamp))
        for number, age in enumerate((0, 5, 6, 7, 8, 10, 11, 15, 16, 21, 22, 59, 60, 87, None), 1):
            birthday = date(date.today().year - age, 1, 1) if age is not None else None
            self.db.add(Participant(
                participant_id=number, expediente_num=f"FE-2026-R-{number:04d}",
                residential_id=1 if number <= 10 else 2, nombre="=1+1" if number == 1 else "Ejemplo",
                apellido_paterno=f"Persona {number:02d}", fecha_nacimiento=birthday,
                genero=("F" if number % 2 else "M") if age is not None else None,
                is_active=number != 14, is_head_of_household=number in (11, 13),
                edificio="A1", apart="003", created_at=stamp, updated_at=stamp,
            ))
        self.db.commit()
        self.user = SimpleNamespace(role="supervisor")
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="participant-export-test")
        app.include_router(ui.router, prefix="/ui")
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[get_current_user] = lambda: self.user

        @app.get("/test-residential")
        def select_residential(request: Request):
            request.session["active_residential_id"] = 2

        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def export(self, **params):
        result = self.client.get("/ui/new-list/export.xlsx", params=params)
        self.assertEqual(result.status_code, 200, result.content[:100])
        self.assertIn("spreadsheetml.sheet", result.headers["content-type"])
        self.assertIn(".xlsx", result.headers["content-disposition"])
        self.assertIn("no-store", result.headers["cache-control"])
        book = load_workbook(io.BytesIO(result.content), data_only=True)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, ["Participantes", "Perfil demográfico"])
        return book.worksheets

    def test_all_filtered_participants_are_counted_and_csv_is_preserved(self):
        detail, profile = self.export(page=2, per_page=5)
        self.assertEqual(detail.max_row, 16)
        csv_download = self.client.get("/ui/new-list/export.csv")
        old_rows = list(csv.reader(io.StringIO(csv_download.content.decode("utf-8-sig"))))
        self.assertEqual(len(old_rows[0]), 20)
        self.assertEqual([c.value for c in detail[1]], old_rows[0] + ["residencial", "jefe_familia"])
        self.assertEqual(detail["C2"].value, "=1+1")
        self.assertEqual(detail["T2"].value, "003")
        self.assertEqual(detail["U2"].value, "Bella Vista")
        self.assertEqual(detail["V12"].value, "Sí")
        self.assertEqual([profile[k].value for k in ("B6", "G6", "M6", "R6")], [15, 2, 14, 2])
        self.assertEqual([profile[k].value for k in ("T12", "T13", "T14")], [7, 7, 1])
        self.assertEqual([profile[k].value for k in ("F33", "F34", "F35")], [10, 5, 15])
        self.assertEqual([profile.cell(r, 5).value for r in range(39, 47)], [2] * 7 + [1])
        self.assertEqual(len(profile._charts), 3)

    def test_excel_uses_named_legends_and_labels_only_the_bar_values(self):
        _, profile = self.export()
        gender, sites, ages = profile._charts
        for chart, title in ((gender, "Participantes por género"),
                             (sites, "Participantes por residencial"),
                             (ages, "Participantes por edad")):
            with self.subTest(title=title):
                series = chart.series[0]
                self.assertIsNotNone(series.title)
                self.assertEqual(series.title.v, title)
                self.assertEqual(chart.legend.position, "b")
                self.assertIs(chart.legend.overlay, False)
                self.assertIs(chart.varyColors, chart is gender)
                if chart is gender:
                    self.assertEqual([p.v for p in series.cat.strRef.strCache.pt],
                                     ["Femenino", "Masculino", "Sin dato"])
                    continue
                self.assertIs(chart.x_axis.delete, False)
                self.assertEqual(chart.x_axis.tickLblPos, "low")
                self.assertIs(chart.dataLabels.showVal, True)
                # Omitted flags can default to True when desktop Excel opens the file.
                for flag in ("showSerName", "showCatName", "showLegendKey", "showPercent", "showBubbleSize"):
                    self.assertIs(getattr(chart.dataLabels, flag), False, flag)

    def test_age_site_and_expediente_filters_narrow_both_sheets(self):
        detail, profile = self.export(age_range="8_10", residential_id=1)
        self.assertEqual([row[7] for row in list(detail.values)[1:]], [8, 10])
        self.assertEqual(profile["B6"].value, 2)
        detail, profile = self.export(age_min="15", age_max="11", expediente_num="  fe-2026-r-0008  ")
        self.assertEqual(detail.max_row, 2)
        self.assertEqual(profile["B6"].value, 1)
        self.assertEqual(profile["B33"].value, "Bella Vista")

    def test_residential_scope_is_enforced_even_with_another_id_in_the_url(self):
        self.user.role = "user"
        self.assertEqual(self.client.get("/ui/new-list/export.xlsx").status_code, 403)
        self.client.get("/test-residential")
        detail, profile = self.export(residential_id=1)
        self.assertEqual({r[20] for r in list(detail.values)[1:]}, {"La Ceiba"})
        self.assertEqual(profile["B6"].value, 5)
        self.assertEqual(profile["B33"].value, "La Ceiba")
        self.assertNotIn("Bella Vista", str(list(profile.values)))

    def test_empty_results_still_download_both_sheets(self):
        detail, profile = self.export(expediente_num="NO-EXISTE")
        self.assertEqual(detail.max_row, 1)
        self.assertEqual(profile["B6"].value, 0)
        self.assertIn("Sin participantes", str(list(profile.values)))

    def test_no_assignment_counts_toward_people_only_and_long_site_lists_fit(self):
        # Set the timestamp explicitly because SQLite has no SQL Server SYSUTCDATETIME().
        stamp = datetime.now(timezone.utc)
        unassigned = self.db.get(Participant, 15)
        unassigned.residential_id = None
        unassigned.updated_at = stamp
        for number in range(3, 11):
            self.db.add(Residential(residential_id=number, code=f"R{number}", name=f"Residencial {number}",
                                    municipality="Ponce", rq_code=str(number), created_at=stamp))
            participant = self.db.get(Participant, number)
            participant.residential_id = number
            participant.updated_at = stamp
        self.db.commit()
        detail, profile = self.export()
        self.assertEqual(detail.max_row, 16)
        self.assertEqual(profile["G6"].value, 10)
        self.assertEqual(profile["B6"].value, 15)
        self.assertIn("Sin residencial", [cell.value for cell in profile["B"]])
        self.assertEqual(len(profile._charts), 3)
        for chart in profile._charts:
            points = chart.series[0].val.numRef.numCache.pt
            self.assertEqual(sum(point.v for point in points), 15)
