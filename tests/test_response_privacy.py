"""Response privacy at the HTTP boundary, without startup hooks or a database."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware


class ResponsePrivacyTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = directory / "test.env"
        env.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {
            "FARO_ENV_FILE": str(env), "DB_SERVER": "db.invalid",
            "DB_NAME": "test", "DB_USER": "test", "DB_PASSWORD": "test",
        }):
            from app.api.deps import get_db
            from app.api.routes import automation_reports
            from app.core.config import settings
            from app.core.session_security import SessionCacheControl

        self.enterContext(patch.object(settings, "AUTOMATION_API_KEY", "test-automation"))
        app = FastAPI()
        app.add_middleware(SessionCacheControl)
        app.add_middleware(SessionMiddleware, secret_key="test-session")
        app.dependency_overrides[get_db] = lambda: None
        app.include_router(automation_reports.router, prefix="/api/automation")
        static = directory / "static"
        static.mkdir()
        (static / "style.css").write_text("body {}", encoding="utf-8")
        app.mount("/static", StaticFiles(directory=static))
        report = directory / "report.csv"
        report.write_bytes(b"count\n2\n")

        @app.get("/preview")
        def preview():
            return HTMLResponse("preview", headers={
                "Cache-Control": "public, max-age=3600", "Referrer-Policy": "same-origin",
            })

        @app.get("/download")
        def download():
            return StreamingResponse(
                iter([b"report", b"-data"]), media_type="application/pdf",
                headers={
                    "Content-Disposition": "attachment; filename=report.pdf",
                    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                },
            )

        @app.get("/start")
        def start(request: Request):
            request.session["user_id"] = 1
            return RedirectResponse("/report.csv", status_code=303)

        @app.get("/report.csv")
        def export(request: Request):
            if "user_id" not in request.session:
                raise HTTPException(401)
            return FileResponse(report, filename=report.name)

        @app.get("/unavailable")
        def unavailable():
            raise HTTPException(503, headers={"Retry-After": "60"})

        self.client = self.enterContext(TestClient(app))

    def assert_private(self, response):
        self.assertEqual(response.headers.get("cache-control"), "private, no-store")
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(response.headers.get("referrer-policy"), "no-referrer")

    def test_automation_json_without_a_browser_session(self):
        response = self.client.get("/api/automation/reports", headers={"X-Automation-Token": "test-automation"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("reports", response.json())
        self.assert_private(response)

    def test_anonymous_page_overrides_permissive_headers(self):
        response = self.client.get("/preview")
        self.assertEqual(response.status_code, 200)
        self.assert_private(response)

    def test_stream_keeps_content_and_download_headers(self):
        response = self.client.get("/download")
        self.assertEqual(response.content, b"report-data")
        self.assertEqual(response.headers["content-type"], "application/pdf")
        self.assertEqual(response.headers["content-disposition"], "attachment; filename=report.pdf")
        self.assert_private(response)

    def test_redirect_and_file_download_with_a_browser_session(self):
        response = self.client.get("/start")
        self.assertEqual(response.history[0].status_code, 303)
        self.assert_private(response.history[0])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"count\n2\n")
        self.assert_private(response)

    def test_handled_errors_keep_status_and_retry_headers(self):
        for path, status in (("/api/automation/reports", 401), ("/missing", 404), ("/unavailable", 503)):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, status)
                if status == 503:
                    self.assertEqual(response.headers["retry-after"], "60")
                self.assert_private(response)

    def test_static_asset_can_still_be_revalidated(self):
        response = self.client.get("/static/style.css")
        self.assertEqual(response.status_code, 200)
        for header in ("cache-control", "x-content-type-options", "referrer-policy"):
            self.assertNotIn(header, response.headers)
        cached = self.client.get("/static/style.css", headers={"If-None-Match": response.headers["etag"]})
        self.assertEqual(cached.status_code, 304)
