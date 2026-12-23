"""Browser and proxy contracts. Only synthetic requests, no database startup."""
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, Response
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

PUBLIC = "https://servicios.csifpr.org"


def setUpModule():
    folder = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    path = Path(folder.name, "test.env")
    path.write_text("")
    env = patch.dict(os.environ, {
        "FARO_ENV_FILE": str(path), "DB_SERVER": "test.invalid", "DB_USER": "test",
        "DB_PASSWORD": "test", "DB_NAME": "test", "SESSION_SECRET": "synthetic-test-session-key-phase-five",
    })
    env.start()
    unittest.addModuleCleanup(env.stop)


class WebSecurityTests(unittest.TestCase):
    def setUp(self):
        from app.core.config import settings
        from app.core.web_security import add_web_protection
        from app.core.data_privacy import unexpected_error

        self.hits = []
        self.app = FastAPI()
        self.app.add_exception_handler(Exception, unexpected_error)

        @self.app.get("/home")
        @self.app.get("/auth/google/callback")
        @self.app.post("/login")
        @self.app.post("/community/change")
        def view():
            self.hits.append(True)
            return HTMLResponse("portal")

        @self.app.get("/document.pdf")
        def pdf():
            return Response(b"test", media_type="application/pdf")

        @self.app.get("/error")
        def fail():
            raise RuntimeError("sensitive detail")

        config = settings.model_copy(update={
            "REQUIRE_HTTPS": True, "HSTS_MAX_AGE_SECONDS": 600,
            "LOGIN_REQUESTS_PER_MINUTE": 2,
        })
        add_web_protection(self.app, config)
        self.client = self.new_client()

    def new_client(self, ip="127.0.0.1"):
        client = TestClient(self.app, base_url=PUBLIC, client=(ip, 10001), raise_server_exceptions=False)
        self.addCleanup(client.close)
        return client

    def test_loopback_stays_403_and_proxy_accepts_only_public_host(self):
        self.assertEqual(self.client.get("http://127.0.0.1:8000/home").status_code, 403)
        for host in ("servicios.csifpr.org", "SERVICIOS.CSIFPR.ORG:443"):
            self.assertEqual(self.client.get("/home", headers={"Host": host}).status_code, 200)
        for host in ("127.0.0.1:8000", "localhost", "other.invalid", "servicios.csifpr.org:9999"):
            self.assertEqual(self.client.get("/home", headers={"Host": host}).status_code, 400)

    def test_proxy_scheme_and_client_are_trusted_only_from_loopback(self):
        proxy = ProxyHeadersMiddleware(self.app, trusted_hosts=["127.0.0.1"])
        headers = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "192.0.2.12", "Origin": PUBLIC}
        for ip, expected in (("192.0.2.1", 403), ("127.0.0.1", 200)):
            with TestClient(proxy, base_url="http://servicios.csifpr.org", client=(ip, 1234)) as client:
                self.assertEqual(client.get("/home", headers=headers).status_code, expected)
                if expected == 200:
                    for status in (200, 200, 429):
                        self.assertEqual(client.post("/login", headers=headers).status_code, status)
                    headers["X-Forwarded-For"] = "192.0.2.13"
                    self.assertEqual(client.post("/login", headers=headers).status_code, 200)

    def test_login_post_and_community_origin_checks_run_before_views(self):
        for headers in (
            {"Origin": "https://other.invalid"}, {"Origin": "https://other.invalid", "Sec-Fetch-Site": "same-origin"},
            {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
            {"Origin": "null"}, {"Referer": "https://other.invalid/path"},
            {"Origin": PUBLIC + ":8000"}, {"Origin": PUBLIC.replace("https:", "http:")},
            {"Cookie": "session=placeholder"},
            [("Origin", PUBLIC), ("Origin", "https://other.invalid")],
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.post("/login", headers=headers).status_code, 403)
                self.assertEqual(self.client.post("/community/change", headers=headers).status_code, 403)
        self.assertEqual(self.hits, [])
        for headers in ({"Origin": PUBLIC}, {"Referer": PUBLIC + "/home"}, {"Sec-Fetch-Site": "same-origin"},
                        {"Origin": "null", "Sec-Fetch-Site": "same-origin"}, {"Origin": PUBLIC + ":443"}):
            self.assertEqual(self.client.post("/community/change", headers=headers).status_code, 200)

    def test_no_cross_origin_api_grant_and_callback_navigation_works(self):
        r = self.client.options("/login", headers={
            "Origin": "https://other.invalid", "Access-Control-Request-Method": "POST",
        })
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("access-control-allow-origin", r.headers)
        r = self.client.get("/auth/google/callback", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("access-control-allow-origin", r.headers)

    def test_headers_on_html_pdf_errors_and_early_denials(self):
        home = self.client.get("/home")
        self.assertIn("frame-ancestors 'self'", home.headers["content-security-policy"])
        self.assertIn("form-action 'self'", home.headers["content-security-policy"])
        self.assertEqual(home.headers["strict-transport-security"], "max-age=600")
        pdf = self.client.get("/document.pdf")
        self.assertEqual(pdf.content, b"test")
        self.assertNotIn("object-src 'none'", pdf.headers.get("content-security-policy", ""))
        http = self.client.get("http://127.0.0.1:8000/home")
        self.assertNotIn("strict-transport-security", http.headers)
        failed = self.client.get("/error")
        self.assertEqual(failed.status_code, 500)
        self.assertNotIn("sensitive", failed.text)
        for response in (home, pdf, failed, http, self.client.get("/missing")):
            self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")
            self.assertIn("camera=()", response.headers["Permissions-Policy"])
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    def test_network_limit_is_bounded_and_does_not_use_raw_forwarding_headers(self):
        for n in range(2):
            r = self.client.post("/login", headers={"Origin": PUBLIC, "X-Forwarded-For": f"192.0.2.{n}"})
            self.assertEqual(r.status_code, 200)
        blocked = self.client.post("/login", headers={"Origin": PUBLIC})
        self.assertEqual(blocked.status_code, 429)
        self.assertIn(int(blocked.headers["Retry-After"]), range(1, 61))
        self.assertIn("no-store", blocked.headers["Cache-Control"])
        self.assertEqual(self.new_client("192.0.2.3").post("/login", headers={"Origin": PUBLIC}).status_code, 200)
        self.assertEqual(self.client.get("/auth/google/callback").status_code, 200)
        self.assertEqual(len(self.hits), 4)


class RateLimitTests(unittest.TestCase):
    def test_sliding_window_retry_and_capacity(self):
        from app.core.rate_limits import SlidingWindow
        times = [1.0]
        limiter = SlidingWindow(2, max_keys=2, clock=lambda: times[0])
        self.assertEqual(limiter.retry_after("a"), 0)
        times[0] = 3.4
        self.assertEqual(limiter.retry_after("a"), 0)
        self.assertEqual(limiter.retry_after("b"), 0)
        self.assertEqual(limiter.retry_after("a"), 58)
        self.assertGreater(limiter.retry_after("c"), 0)
        self.assertEqual(limiter.retry_after("a"), 58)
        times[0] = 61.0
        self.assertEqual(limiter.retry_after("a"), 0)
        self.assertEqual(limiter.retry_after("a"), 3)
        times[0] = 63.4
        self.assertEqual(limiter.retry_after("c"), 0)

    def test_concurrent_requests_respect_the_same_limit(self):
        from app.core.rate_limits import SlidingWindow
        limiter = SlidingWindow(5)
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(limiter.retry_after, [7] * 25))
        self.assertEqual(outcomes.count(0), 5)

    def test_login_limits_are_independent_and_callback_is_exempt(self):
        from app.core.config import settings
        from app.core.rate_limits import RequestLimits
        limits = RequestLimits(settings.model_copy(update={
            "LOGIN_REQUESTS_PER_MINUTE": 1, "GOOGLE_REQUESTS_PER_MINUTE": 1,
        }))
        for method, path in (("POST", "/login"), ("GET", "/auth/google")):
            self.assertEqual(limits.for_ip(method, path, "192.0.2.1"), 0)
            self.assertGreater(limits.for_ip(method, path, "192.0.2.1"), 0)
        for path in ("/auth/google/callback", "/api/automation/reports/monthly-package"):
            self.assertEqual(limits.for_ip("GET", path, "192.0.2.1"), 0)

    def test_user_limits_are_separate_and_polls_do_not_count(self):
        from app.core.config import settings
        from app.core.rate_limits import RequestLimits
        config = settings.model_copy(update={
            "FAROGPT_REQUESTS_PER_MINUTE": 1, "MONTHLY_PDF_REQUESTS_PER_MINUTE": 1,
            "INSTITUTIONAL_REQUESTS_PER_MINUTE": 1,
        })
        limits = RequestLimits(config)
        self.assertEqual(limits.for_user("POST", "/ui/farogpt/consulta", 4), 0)
        self.assertGreater(limits.for_user("GET", "/ui/farogpt/informe", 4), 0)
        self.assertEqual(limits.for_user("POST", "/ui/farogpt/consulta", 5), 0)
        for path in ("/ui/notifications", "/community/alerts/feed", "/ui/farogpt/inicio"):
            self.assertEqual(limits.for_user("GET", path, 4), 0)
        for method, path in (("POST", "/ui/reports/completo/pdf"),
                             ("GET", "/reporteinstitucionales/farodeesperanza/data")):
            self.assertEqual(limits.for_user(method, path, 4), 0)
            self.assertGreater(limits.for_user(method, path, 4), 0)
            self.assertEqual(limits.for_user(method, path, 5), 0)
