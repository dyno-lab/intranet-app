import io
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DB_SERVER", "test-server")
os.environ.setdefault("DB_NAME", "test-db")
os.environ.setdefault("DB_USER", "test-user")
os.environ.setdefault("DB_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "local-test-session-secret-at-least-32-characters")

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from openpyxl import Workbook
from starlette.middleware.sessions import SessionMiddleware

from app import main
from app.api.deps import get_db
from app.api.routes import faro_satisfaction as routes
from app.api.routes import institutional_reports
from app.core.platform_permissions import ACCESS_FARO, ACCESS_INSTITUTIONAL_REPORTS
from app.services import faro_satisfaction_store as store


def sample_excel():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Form Responses 1"
    sheet.append(["Timestamp", "Residencial", None, "¿Cual fue el tema ofrecido en la actividad?",
                  "Áreas de Servicios del Programa Faro de Esperanza", "¿Cómo me sentí con el servicio recibido?",
                  "¿Qué tan satisfecho estas con el personal que brindo el servicio?",
                  "¿Cómo calificarias tu experiencia general con nuestros servicios?",
                  "…Recomendaciones y Sugerencias", "Edad", "Score", "Email Address"])
    sheet.append([datetime(2026, 4, 1, 9), "Aristides Chavier", datetime(2026, 3, 31),
                  "Tema privado de prueba", "Servicios Educativos", "Satisfecho", "Poco satisfecho",
                  "No estoy satisfecho", "Comentario privado de prueba", "13-18 años", 0, "prueba@example.com"])
    content = io.BytesIO()
    workbook.save(content)
    workbook.close()
    return content.getvalue()


class SatisfactionReportRoutesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.current_path = Path(directory.name) / "satisfaction" / "current.json"
        self.enterContext(patch.object(store, "CURRENT_SNAPSHOT", self.current_path))
        self.user = SimpleNamespace(user_id=7, role="admin", is_active=True, session_version=1)
        self.permissions = {ACCESS_INSTITUTIONAL_REPORTS, ACCESS_FARO}
        db = SimpleNamespace(
            get=lambda model, key: self.user if key == 7 else None,
            execute=lambda statement: SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.permissions)),
        )
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="local-survey-test-session-secret")
        app.mount("/static", StaticFiles(directory="app/static"), name="static")
        app.include_router(routes.router, dependencies=main.institutional_report_dependencies)
        app.include_router(institutional_reports.router, dependencies=main.institutional_report_dependencies)
        app.dependency_overrides[get_db] = lambda: db

        @app.get("/_test/session")
        def test_session(request: Request):
            request.session.update(user_id=7, session_version=1)
            return {"ok": True}

        self.client = TestClient(app, base_url="https://testserver", follow_redirects=False)
        self.addCleanup(self.client.close)

    def login(self):
        self.client.get("/_test/session")

    def upload(self, token, content, name="respuestas.xlsx"):
        return self.client.post(routes.REPORT_PATH + "/importar", data={"csrf_token": token}, files={"file": (name, content)})

    def test_catalog_navigation_and_initial_data_on_a_fresh_install(self):
        self.login()
        self.assertEqual(str(main.app.url_path_for("satisfaction_report")), routes.REPORT_PATH)
        self.assertIn('href="' + routes.REPORT_PATH + '"', self.client.get("/reporteinstitucionales").text)
        response = self.client.get(routes.REPORT_PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("Satisfacción de servicios", response.text)
        data = response.context["snapshot"]
        self.assertEqual((data["total"], data["pending"]), (17892, 169))
        march_site = data["sites"].index("Arístides Chavier")
        march = [row for row in data["cells"] if row[0] == "2026-03" and row[1] == march_site]
        self.assertEqual(sum(row[10] for row in march), 36)
        self.assertEqual(sum((row[13] if len(row) > 13 else sum(row[10:13])) for row in march
                             if data["ages"][row[3]] == "13-18 años"), 20)
        march_topics = {}
        for month, site, _, _, topic, count in data["topic_counts"]:
            if month == "2026-03" and site == march_site:
                label = data["topics"][topic]
                march_topics[label] = march_topics.get(label, 0) + count
        self.assertEqual(sorted(march_topics.values()), [10, 10, 16])
        self.assertEqual(march_topics["Tutorías"], 10)
        self.assertEqual(sum(row[10] for row in data["cells"] if row[0].startswith("2026-")), 5114)
        self.assertEqual(sum(sum(row[10:13]) for row in data["cells"] if row[0].startswith("2026-")), 5152)
        self.assertTrue(response.context["can_import"])
        self.assertIn('name="csrf_token"', response.text)

    def test_report_permission_and_admin_only_replacement(self):
        self.assertEqual(self.client.get(routes.REPORT_PATH).status_code, 303)
        self.login()
        self.permissions.remove(ACCESS_INSTITUTIONAL_REPORTS)
        self.assertEqual(self.client.get(routes.REPORT_PATH).status_code, 403)
        self.assertEqual(self.upload("unused", b"x").status_code, 403)
        self.permissions.add(ACCESS_INSTITUTIONAL_REPORTS)
        for role in ["viewer", "supervisor", "user"]:
            self.user.role = role
            response = self.client.get(routes.REPORT_PATH)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.context["can_import"])
            self.assertNotIn('name="csrf_token"', response.text)
            self.assertEqual(self.upload("unused", b"x").status_code, 403)
        self.user.role = "admin"
        self.permissions.remove(ACCESS_FARO)
        self.assertFalse(self.client.get(routes.REPORT_PATH).context["can_import"])
        self.assertEqual(self.upload("unused", b"x").status_code, 403)
        self.user.is_active = False
        self.assertEqual(self.client.get(routes.REPORT_PATH).status_code, 303)
        self.assertFalse(self.current_path.exists())

    def test_previously_uploaded_report_keeps_its_own_data_until_reimport(self):
        self.login()
        seed = store.load_snapshot()
        self.assertTrue(seed.get("topic_counts"))
        self.assertTrue(seed.get("topics"))
        # Even an identical cube of ratings cannot identify the original free-text topics.
        legacy = {key: seed[key] for key in (
            "sites", "areas", "ages", "cells", "total", "pending", "latest_submission", "imported_at",
        )}
        store.replace_snapshot(legacy)
        before = self.current_path.read_bytes()
        page = self.client.get(routes.REPORT_PATH)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["snapshot"], legacy)
        self.assertEqual(self.current_path.read_bytes(), before)

        response = self.upload(page.context["csrf_token"], sample_excel())
        self.assertEqual(response.status_code, 303)
        updated = self.client.get(response.headers["location"]).context["snapshot"]
        self.assertEqual(updated["total"], 1)
        self.assertIn("topic_counts", updated)

    def test_refresh_replaces_the_export_and_keeps_only_aggregates(self):
        self.login()
        token = self.client.get(routes.REPORT_PATH).context["csrf_token"]
        content = sample_excel()
        self.assertEqual(self.upload("wrong", content).status_code, 403)
        self.assertFalse(self.current_path.exists())
        for _ in range(2):
            response = self.upload(token, content)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], routes.REPORT_PATH)
            page = self.client.get(routes.REPORT_PATH)
            self.assertTrue(page.context["import_success"])
            data = page.context["snapshot"]
            self.assertEqual((data["total"], data["latest_submission"]), (1, "2026-04-01"))
            self.assertEqual(data["cells"][0][0], "2026-03")
            self.assertEqual(data["cells"][0][4:], [1, 0, 0, 0, 1, 0, 0, 0, 1])
        for private_value in ("Comentario privado", "Tema privado", "prueba@example.com"):
            self.assertNotIn(private_value, self.current_path.read_text(encoding="utf-8"))
            self.assertNotIn(private_value, page.text)
        previous = self.current_path.read_bytes()
        for name in ("corrupto.xlsx", "encuesta.csv"):
            error_page = self.upload(token, b"not a spreadsheet", name)
            self.assertEqual(error_page.status_code, 422)
            self.assertTrue(error_page.context["import_error"])
            self.assertEqual(self.current_path.read_bytes(), previous)
        with patch.object(routes, "MAX_FILE_BYTES", 16):
            self.assertEqual(self.upload(token, content).status_code, 413)
        with patch.object(store.os, "replace", side_effect=OSError("disk busy")):
            with self.assertLogs(routes.logger, level="ERROR"):
                self.assertEqual(self.upload(token, content).status_code, 503)
        self.assertEqual(self.current_path.read_bytes(), previous)
        self.assertEqual(list(self.current_path.parent.iterdir()), [self.current_path])
