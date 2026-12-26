"""HTTP contract for the new consolidated report, using only synthetic data."""
from datetime import date
from io import BytesIO
import re
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.middleware.sessions import SessionMiddleware

from tests import test_full_monthly_report_data as fixtures
from app.api.deps import get_db
from app.api.routes import consolidated_report as routes
from app.core.auth import get_current_user


URL = "/ui/reports/consolidado"
FILTERS = {"proposal_id": ["2", "1", "2"], "start": "2026-07", "end": "2026-08",
           "contract_start_1": "2026-05", "contract_end_1": "2026-07",
           "contract_start_2": "2026-07", "contract_end_2": "2026-09"}


class ConsolidatedRouteTests(unittest.TestCase):
    def setUp(self):
        # The app serves GET and POST in worker threads. All requests must see
        # the same in-memory database, each with a fresh ORM session.
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        f = fixtures.FullMonthlyReportDataTests()
        with patch.object(fixtures, "create_engine", return_value=engine):
            f.setUp()
        self.addCleanup(f.doCleanups)
        proposals = f.tables["proposals"]
        for identifier, code, name in ((1, "005", "2025-000094-B"), (2, "006", "2025-000094-C")):
            f.db.execute(proposals.update().where(proposals.c.proposal_id == identifier)
                         .values(code=code, name=name))
        sites = f.tables["residentials"]
        f.db.execute(sites.update().where(sites.c.residential_id == 1).values(rq_code="RQ1014"))
        f.insert("activity_sessions", session_id=6, employee_id=1, proposal_id=2, residential_id=2,
                 session_date=date(2026, 8, 31), activity_code_id=10, hours=2)
        f.insert("attendance", attendance_id=7, session_id=6, participant_id=1, attended=True)
        f.db.commit()
        self.user = f.user
        self.user._active_residential_id = 1

        def database():
            with Session(engine) as db:
                yield db

        def current_user():
            if self.user is None:
                raise HTTPException(303, headers={"Location": "/home"})
            return self.user

        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="isolated-consolidated-test-session")
        app.include_router(routes.router, prefix="/ui/reports")
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[get_current_user] = current_user
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)

        output = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        writer.write(output)
        self.pdf = output.getvalue()
        stub = patch.object(routes, "_generate", return_value=self.pdf)
        self.generate = stub.start()
        self.addCleanup(stub.stop)

    def preview(self, **changes):
        return self.client.get(URL, params={**FILTERS, **changes})

    def form(self):
        response = self.preview()
        self.assertEqual(response.status_code, 200, response.text)
        token = re.search(r'name="token" value="([^"]+)"', response.text)
        self.assertIsNotNone(token)
        return {**FILTERS, "token": token.group(1)}

    def post(self, form, **options):
        return self.client.post(URL + "/pdf", data=form, **options)

    def test_initial_page_and_real_preview_preserve_global_scope_for_authorized_roles(self):
        for role in ("admin", "supervisor"):
            with self.subTest(role=role):
                self.user.role = role
                page = self.client.get(URL)
                self.assertEqual(page.status_code, 200)
                self.assertIn("Informe Consolidado de Servicios", page.text)
                self.assertNotIn('id="sc-results"', page.text)
                self.assertEqual(page.headers["cache-control"], "no-store")
                response = self.preview()
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.template.name, "ui/reports/consolidated.html")
                self.assertIn("01/07/2026 al 31/08/2026", response.text)
                self.assertIn("Julio 2026", response.text)
                self.assertIn("Agosto 2026", response.text)
                self.assertIn('action="/ui/reports/consolidado/pdf"', response.text)
                self.assertEqual(response.text.count('name="proposal_id" value="2"'), 1)
                self.assertRegex(response.text, r'name="target_1"[^>]+value="192"[^>]+readonly')
                report = response.context["report"]
                self.assertEqual(report["selected_proposal_ids"], [1, 2])
                self.assertEqual(report["no_duplicado"]["total_all"], 2)
                self.assertEqual(report["duplicado"]["total_all"], 4)
                self.assertEqual([m["unique"] for m in report["monthly"]], [2, 1])
                self.assertEqual([m["activities"] for m in report["monthly"]], [3, 1])
                self.assertEqual(self.user._active_residential_id, 1)
        self.generate.assert_not_called()

    def test_single_proposal_excludes_other_family_members(self):
        result = self.preview(proposal_id="2")
        self.assertEqual(result.status_code, 200, result.text)
        report = result.context["report"]
        self.assertEqual(report["selected_proposal_ids"], [2])
        self.assertEqual(report["no_duplicado"]["total_all"], 1)
        self.assertEqual(report["duplicado"]["total_all"], 2)

    def test_other_roles_cannot_use_preview_or_submit_a_previously_valid_form(self):
        form = self.form()
        for role in ("user", "viewer"):
            with self.subTest(role=role):
                self.user.role = role
                self.assertEqual(self.client.get(URL).status_code, 403)
                self.assertEqual(self.preview().status_code, 403)
                self.assertEqual(self.post(form).status_code, 403)
        self.user = None
        for response in (self.preview(), self.post(form)):
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/home")
        self.generate.assert_not_called()

    def test_missing_incorrect_and_cross_session_tokens_are_rejected(self):
        form = self.form()
        for values in (FILTERS, {**form, "token": "inválido"}):
            self.assertEqual(self.post(values).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.post(form).status_code, 403)
        self.generate.assert_not_called()

    def test_invalid_dates_and_unrelated_proposals_rejected_on_both_endpoints(self):
        form = self.form()
        for invalid in ({"start": "2026-09"}, {"end": "2026-13"}, {"start": "2026-07-03"},
                        {"start": ""}, {"proposal_id": []}, {"proposal_id": ["1", "3"]},
                        {"contract_start_1": ""}, {"contract_end_2": "2026-06"},
                        {"contract_end_1": "2026-06"}, {"contract_start_2": "2026-13"},
                        {"proposal_id": "999"}):
            with self.subTest(invalid=invalid):
                response = self.preview(**invalid)
                self.assertEqual(response.status_code, 422)
                self.assertIn('role="alert"', response.text)
                self.assertNotIn('id="sc-results"', response.text)
                self.assertEqual(self.post({**form, **invalid}).status_code, 422)
        self.generate.assert_not_called()

    def test_pdf_response_revalidates_period_and_honors_options_and_targets(self):
        for role, disposition in (("admin", "inline"), ("supervisor", "attachment")):
            with self.subTest(role=role):
                self.user.role = role
                response = self.post({**self.form(), "disposition": disposition, "authorized_name": "  Firma  ",
                                      "target_2": "0", "charts": "1", "breakdown": "1",
                                      "letter_date": "2026-09-01", "narrative": "  Texto  ",
                                      "centers_notes": "  Centros  "})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.content, self.pdf)
                self.assertEqual(response.headers["content-type"], "application/pdf")
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertEqual(response.headers["content-disposition"],
                                 f'{disposition}; filename="servicios_2026_07_a_2026_08.pdf"')
                _, user, selection, extras = self.generate.call_args.args
                self.assertEqual(user.role, role)
                self.assertEqual(selection["selected_proposal_ids"], [1, 2])
                self.assertEqual((selection["start"], selection["end"]), (date(2026, 7, 1), date(2026, 8, 31)))
                self.assertEqual(extras["targets"], {1: 192, 2: 0})
                self.assertNotIn("charts", extras)
                self.assertEqual(selection["contracts"][1]["included"], 1)
                self.assertEqual(selection["contracts"][2]["included"], 2)
                self.assertEqual((extras["authorized_name"], extras["narrative"]), ("Firma", "Texto"))
                self.assertEqual(extras["centers_notes"], "Centros")

    def test_bad_targets_letter_date_and_disposition_never_reach_renderer(self):
        form = self.form()
        for fields in ({"target_1": "384"}, {"target_2": "-1"}, {"target_2": "1000001"},
                       {"target_999": "10"}, {"letter_date": "2026-02-31"}, {"disposition": "zip"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.post({**form, **fields}).status_code, 400)
        self.generate.assert_not_called()

    def test_partial_url_and_duplicated_identifiers(self):
        self.assertEqual(self.client.get(URL, params={"proposal_id": 1, "start": "2026-07"}).status_code, 422)
        result = self.preview(proposal_id=["02", "1", "2"])
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.context["selected_proposal_ids"], [1, 2])
        self.assertIn('name="contract_end_2" value="2026-09"', result.text)
        self.assertNotIn('name="charts"', result.text)
        self.assertIn('class="sc-comparisons"', result.text)

    def test_attachments_route_to_section_and_residential_and_do_not_persist(self):
        form = self.form()
        file = ("prueba.pdf", self.pdf, "application/pdf")
        response = self.post(form, files={"staffing_pdf": file, "signed_bonafide_pdf_2": file, "photos": file})
        self.assertEqual(response.status_code, 200, response.text)
        extras = self.generate.call_args.args[3]
        self.assertEqual(extras["files"]["staffing_pdf"]["content"], self.pdf)
        self.assertEqual(set(extras["signed_bonafides"]), {2})
        self.assertEqual(extras["photos"], [{"kind": "pdf", "content": self.pdf}])
        self.assertEqual(self.post(form).status_code, 200)
        extras = self.generate.call_args.args[3]
        self.assertFalse(extras["files"] or extras["photos"] or extras["signed_bonafides"])

    def test_invalid_attachments_cannot_replace_a_residential_sheet(self):
        form = self.form()
        file = ("prueba.pdf", self.pdf, "application/pdf")
        for parts in ([("signed_bonafide_pdf_99", file)], [("centers_pdf", ("bad.pdf", b"invalid"))],
                      [("signed_bonafide_pdf_2", file)] * 2, [("photos", file)] * 21):
            with self.subTest(field=parts[0][0]):
                self.assertEqual(self.post(form, files=parts).status_code, 400)
        self.generate.assert_not_called()
