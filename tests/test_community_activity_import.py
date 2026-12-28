"""HTTP round trips for Community's program/year activity spreadsheets."""
from io import BytesIO
import re
import time
import unittest
from unittest.mock import patch

from openpyxl import load_workbook
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from tests import test_community_activities as fixtures
from app.models.community import CPFiscalYear
from app.models.community_activity import CPActivity, CPFiscalActivity
from app.services.community_activity import GOAL_TYPE_OPTIONS


IMPORT = "/community/activities/import"
GOALS = dict(GOAL_TYPE_OPTIONS)
PREVIEW_FIELD = r'name="preview_token"\s+value="([^"]+)"'


def activity_row(code, kind="none", monthly=None, period=None, *, description="Orientación",
                 active="Sí", detail="No"):
    return code, description, GOALS[kind], monthly, period, active, detail


class ActivityImportRouteTests(fixtures.ActivityDatabaseFixture, unittest.TestCase):
    page = fixtures.CommunityActivityRouteTests.page
    tearDown = fixtures.CommunityActivityRouteTests.tearDown

    def setUp(self):
        fixtures.CommunityActivityRouteTests.setUp(self)
        self.scope = dict(program_id=self.voca.program_id, fiscal_year_id=self.year.fiscal_year_id)
        self.form = dict(self.scope, token=fixtures.CommunityActivityRouteTests.token(self))

    def download(self):
        response = self.client.get(f"{IMPORT}/template", params=self.scope)
        self.assertEqual(response.status_code, 200)
        self.assertIn(".xlsx", response.headers["content-disposition"])
        return response.content

    def workbook(self, *rows, **changes):
        if not hasattr(self, "_template"):
            self._template = self.download()
        with BytesIO(self._template) as stream:
            book = load_workbook(stream)
        sheet = book["Actividades"]
        self.assertIn("VOCA", sheet["B2"].value)
        self.assertIn("2026", sheet["B3"].value)
        for index, row in enumerate(rows, 8):
            for col, value in enumerate(row, 1):
                sheet.cell(index, col).value = value
        for cell, value in changes.items():
            sheet[cell] = value
        with BytesIO() as stream:
            book.save(stream)
            book.close()
            return stream.getvalue()

    def preview(self, payload, **changes):
        return self.client.post(f"{IMPORT}/preview", data={**self.form, **changes},
                                files={"file": ("renombrada.xlsx", payload)})

    def review(self, payload):
        response = self.preview(payload)
        self.assertEqual(response.status_code, 200)
        field = re.search(PREVIEW_FIELD, response.text)
        self.assertIsNotNone(field, "Falta la confirmación para una plantilla válida.")
        return field.group(1)

    def confirm(self, ticket, **changes):
        return self.client.post(f"{IMPORT}/confirm", data={**self.form, "preview_token": ticket, **changes})

    def assert_rejected(self, response):
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])

    def assert_counts(self, activities, links):
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(CPActivity)), activities)
            self.assertEqual(db.scalar(select(func.count()).select_from(CPFiscalActivity)), links)

    def test_controls_require_a_specific_open_year(self):
        response = self.page()
        self.assertIn(f"{IMPORT}/template?", response.text)
        self.assertIn(f"{IMPORT}/preview", response.text)
        self.assertIn("Crear actividad", response.text)
        unfiltered = self.client.get("/community/activities", params={**self.scope, "fiscal_year_id": 0})
        self.assertNotIn(f"{IMPORT}/template", unfiltered.text)
        with Session(self.engine) as db:
            db.get(CPFiscalYear, self.year.fiscal_year_id).status = "closed"
            db.commit()
        self.assertNotIn(f"{IMPORT}/preview", self.page().text)

    def test_review_then_create_associate_and_skip_without_changing_history(self):
        with Session(self.engine) as db:
            other_year = self.next_year.fiscal_year_id
            historical = self.activity(db, code="OLD", years=[other_year]).activity_id
            db.get(CPFiscalYear, other_year).status = "closed"
            self.activity(db, code="SAME")
            self.activity(db, code="0001", program_id=self.tanf.program_id)
            db.commit()
        payload = self.workbook(
            activity_row("0001", "monthly_fixed", 8, 96, active="No", detail="Sí"),
            activity_row("old", "period_fixed", period=30),
            activity_row(" SAME "),
            activity_row("NEW", "as_needed", period=10, description=None),
        )
        ticket = self.review(payload)
        self.assert_counts(3, 3)
        saved = self.confirm(ticket)
        self.assertEqual(saved.status_code, 303)
        self.assertIn("msg=", saved.headers["location"])
        self.assert_rejected(self.confirm(ticket))
        self.assert_counts(5, 6)
        with Session(self.engine) as db:
            by_code = {a.code: a for a in db.scalars(
                select(CPActivity).where(CPActivity.program_id == self.voca.program_id))}
            self.assertTrue(by_code["0001"].allows_session_detail)
            current = self.year.fiscal_year_id
            monthly = db.get(CPFiscalActivity, (by_code["0001"].activity_id, current))
            self.assertEqual((monthly.goal_type, monthly.goal_value, monthly.period_goal_value,
                              monthly.goal_is_active), ("monthly_fixed", 8, 96, False))
            self.assertIsNone(by_code["NEW"].description)
            needed = db.get(CPFiscalActivity, (by_code["NEW"].activity_id, current))
            self.assertEqual((needed.goal_type, needed.period_goal_value), ("as_needed", 10))
            self.assertEqual(db.get(CPFiscalActivity, (historical, current)).period_goal_value, 30)
            self.assertEqual(db.get(CPFiscalActivity, (historical, other_year)).goal_type, "none")
        repeated = self.preview(payload)
        self.assertEqual(repeated.status_code, 200)
        self.assertNotRegex(repeated.text, PREVIEW_FIELD)
        self.assert_counts(5, 6)

    def test_invalid_rows_prevent_confirmation_of_valid_rows(self):
        cases = {
            "duplicate": activity_row(" abc "),
            "code": activity_row(" "),
            "type": ("BAD", "", "Otra meta", None, None, "Sí", "No"),
            "required monthly": activity_row("BAD", "monthly_fixed"),
            "required period": activity_row("BAD", "period_fixed"),
            "fraction": activity_row("BAD", "monthly_fixed", 1.5),
            "zero": activity_row("BAD", "period_fixed", period=0),
            "too large": activity_row("BAD", "as_needed", period=2147483648),
            "unexpected monthly": activity_row("BAD", "as_needed", 1),
            "unexpected period": activity_row("BAD", period=5),
            "active": activity_row("BAD", active="otro"),
            "detail": activity_row("BAD", detail="otro"),
            "formula": activity_row("BAD", description="=1+1"),
            "long code": activity_row("A" * 51),
            "rounded number": activity_row(1234567890123456),
            "SQL code limit": activity_row("A" * 49 + "🌱"),
            "SQL description limit": activity_row("BAD", description="A" * 254 + "🌱"),
        }
        for case, invalid in cases.items():
            with self.subTest(case=case):
                page = self.preview(self.workbook(activity_row("ABC"), (), (), invalid))
                self.assertEqual(page.status_code, 200)
                self.assertNotRegex(page.text, PREVIEW_FIELD)
                # Count blank lines in the reference back to the source file.
                self.assertRegex(page.text, r">\s*(?:Fila\s+)?11\s*<")
        self.assert_counts(0, 0)

    def test_inactive_or_conflicting_entries_are_not_replaced(self):
        with Session(self.engine) as db:
            self.activity(db, code="INACTIVE").is_active = False
            fiscal_only = self.activity(db, code="OFF").activity_id
            db.get(CPFiscalActivity, (fiscal_only, self.year.fiscal_year_id)).is_active = False
            self.activity(db, code="EXISTS")
            db.commit()
        for row in (activity_row("INACTIVE"), activity_row("OFF"), activity_row("EXISTS", detail="Sí"),
                    activity_row("EXISTS", description="Cambio"), activity_row("EXISTS", "monthly_fixed", 12)):
            with self.subTest(row=row):
                page = self.preview(self.workbook(activity_row("NEW"), row))
                self.assertEqual(page.status_code, 200)
                self.assertNotRegex(page.text, PREVIEW_FIELD)
        self.assert_counts(3, 3)

    def test_malformed_file_or_wrong_program_year_and_edited_template_are_rejected(self):
        row = activity_row("ABC")
        payload = self.workbook(row)
        self.assert_rejected(self.preview(b"not an xlsx"))
        self.assert_rejected(self.preview(self.workbook()))
        self.assert_rejected(self.preview(b"X" * (2 * 1024 * 1024 + 1)))
        self.assert_rejected(self.preview(self.workbook(row, A1008="OUT")))
        self.assert_rejected(self.preview(payload, program_id=self.tanf.program_id))
        self.assert_rejected(self.preview(payload, fiscal_year_id=self.next_year.fiscal_year_id))
        for cell in ("A7", "B2", "B3", "I1"):
            with self.subTest(cell=cell):
                self.assert_rejected(self.preview(self.workbook(row, **{cell: "Otro"})))
        self.assert_counts(0, 0)

    def test_numeric_code_with_custom_padding_is_not_silently_shortened(self):
        book = load_workbook(BytesIO(self.workbook(activity_row(1))))
        book.active["A8"].number_format = "0000"
        stream = BytesIO()
        book.save(stream)
        book.close()
        response = self.preview(stream.getvalue())
        self.assertIn("ceros iniciales", response.text)
        self.assertNotRegex(response.text, PREVIEW_FIELD)

    def test_preview_expires_and_cannot_be_reused_in_another_session(self):
        ticket = self.review(self.workbook(activity_row("ABC")))
        # Advance just past the preview lifetime, keeping the browser session valid.
        with patch("itsdangerous.TimestampSigner.get_timestamp", return_value=int(time.time()) + 901):
            self.assert_rejected(self.confirm(ticket))
        self.client.cookies.clear()
        new_session_token = fixtures.CommunityActivityRouteTests.token(self)
        self.assert_rejected(self.confirm(ticket, token=new_session_token))
        self.assert_counts(0, 0)

    def test_full_template_round_trip(self):
        payload = self.workbook(*(activity_row(f"{i:04d}") for i in range(1000)))
        ticket = self.review(payload)
        saved = self.confirm(ticket)
        self.assertIn("msg=", saved.headers["location"])
        self.assert_counts(1000, 1000)

    def test_all_endpoints_enforce_admin_and_program_and_both_posts_require_csrf(self):
        payload = self.workbook(activity_row("ABC"))
        ticket = self.review(payload)
        self.assertEqual(self.preview(payload, token="bad").status_code, 403)
        self.assertEqual(self.confirm(ticket, token="bad").status_code, 403)
        for role, program_id in (("supervisor", None), ("user", None), ("viewer", None),
                                 ("admin", self.tanf.program_id)):
            with self.subTest(role=role, program_id=program_id):
                self.role, self.selected_program_id = role, program_id
                self.assertEqual(self.client.get(f"{IMPORT}/template", params=self.scope).status_code, 403)
                self.assertEqual(self.preview(payload).status_code, 403)
                self.assertEqual(self.confirm(ticket).status_code, 403)
        self.assert_counts(0, 0)

    def test_confirmation_checks_signature_scope_and_current_year_status(self):
        payload = self.workbook(activity_row("ABC"))
        ticket = self.review(payload)
        self.assert_rejected(self.confirm(ticket + "extra"))
        self.assert_rejected(self.confirm(ticket, program_id=self.tanf.program_id))
        self.assert_rejected(self.confirm(ticket, fiscal_year_id=self.next_year.fiscal_year_id))
        with Session(self.engine) as db:
            db.get(CPFiscalYear, self.year.fiscal_year_id).status = "closed"
            db.commit()
        self.assert_rejected(self.confirm(ticket))
        self.assert_rejected(self.preview(payload))
        self.assert_rejected(self.client.get(f"{IMPORT}/template", params=self.scope))
        self.assert_counts(0, 0)

    def test_changed_catalog_between_steps_requires_a_new_preview(self):
        ticket = self.review(self.workbook(activity_row("ABC"), activity_row("XYZ")))
        with Session(self.engine) as db:
            self.activity(db, code="XYZ")
            db.commit()
        self.assert_rejected(self.confirm(ticket))
        self.assert_counts(1, 1)

    def test_rollback_on_fiscal_link_failure_includes_new_catalog_entries(self):
        ticket = self.review(self.workbook(activity_row("ABC"), activity_row("XYZ")))
        with self.engine.begin() as connection:
            connection.execute(text("""
                CREATE TRIGGER fail_link BEFORE INSERT ON cp_fiscal_activities
                BEGIN SELECT RAISE(ABORT, 'test failure'); END;
            """))
        self.assert_rejected(self.confirm(ticket))
        self.assert_counts(0, 0)
