"""Screen-only audit of the consolidated report on the synthetic route fixture."""
import unittest
from unittest.mock import patch

from tests import test_consolidated_routes as fixtures
from app.api.routes import consolidated_report as routes


class ConsolidatedAuditRouteTests(unittest.TestCase):
    def setUp(self):
        self.real_generate = routes._generate
        self.http = fixtures.ConsolidatedRouteTests()
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def test_only_an_explicit_audit_after_preview_runs_the_checks(self):
        with patch.object(routes, "build_audit") as audit:
            for params in ({}, {"audit": "1"}):
                initial = self.http.client.get(fixtures.URL, params=params)
                self.assertEqual(initial.status_code, 200)
                self.assertNotIn("Auditar resultados", initial.text)
            for params in ({}, {"audit": "0"}):
                preview = self.http.preview(**params)
                self.assertEqual(preview.status_code, 200)
                self.assertIn("Auditar resultados", preview.text)
                self.assertRegex(preview.text, r'<button[^>]*form="sc-filters"[^>]*name="audit" value="1"')
                self.assertNotIn('id="sc-audit-output"', preview.text)
                self.assertIsNone(preview.context.get("audit"))
            audit.assert_not_called()

    def test_admin_and_supervisor_can_audit_the_same_global_preview(self):
        for role in ("admin", "supervisor"):
            with self.subTest(role=role):
                self.http.user.role = role
                page = self.http.preview(audit="1")
                self.assertEqual(page.status_code, 200, page.text)
                self.assertEqual(page.headers["cache-control"], "no-store")
                self.assertIn('id="sc-audit-output"', page.text)
                self.assertIn("Volver a auditar", page.text)
                self.assertEqual(page.context["report"]["selected_proposal_ids"], [1, 2])
                self.assertEqual(self.http.user._active_residential_id, 1)
                result = page.context["audit"]
                rows = result["rows"]
                self.assertTrue(rows)
                self.assertEqual(result["differences"], 0)
                self.assertEqual(result["unverified"], sum(row["status"] == "unverified" for row in rows))
                self.assertEqual(result["matches"] + result["unverified"], len(rows))
                self.assertEqual(result["without_attendance"], 1)
                self.assertEqual(result["overlap"], 1)
                for row in rows:
                    self.assertTrue({"label", "actual", "reference", "difference", "status"} <= row.keys())
                    self.assertIn(row["status"], ("ok", "unverified"))
                    if row["status"] == "ok":
                        self.assertEqual(row["actual"], row["reference"])
                by_label = {row["label"]: row for row in rows}
                for label, value in (("No duplicados", 2), ("Participaciones", 4), ("Actividades", 4),
                                     ("No duplicados · 07/2026", 2), ("No duplicados · 08/2026", 1)):
                    row = by_label[label]
                    self.assertEqual((row["actual"], row["reference"], row["difference"]), (value, value, 0))
        self.http.generate.assert_not_called()

    def test_audit_detects_changed_total_without_using_it_as_its_reference(self):
        build = routes.build_summary

        def altered_summary(*args, **kwargs):
            report = build(*args, **kwargs)
            # The underlying records still represent two distinct people.
            report["no_duplicado"]["total_all"] += 7
            return report

        with patch.object(routes, "build_summary", side_effect=altered_summary):
            page = self.http.preview(audit="1")
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(page.context["report"]["no_duplicado"]["total_all"], 9)
        result = page.context["audit"]
        differences = [r for r in result["rows"] if r["status"] == "difference"]
        self.assertEqual(result["differences"], len(differences))
        self.assertIn((9, 2, 7), [(r["actual"], r["reference"], r["difference"]) for r in differences])
        self.assertIn(differences[0]["label"], page.text)
        self.assertIn('data-audit-state="difference"', page.text)
        self.assertIn("<td>+7</td>", page.text)
        self.http.generate.assert_not_called()

    def test_access_and_filter_validation_precede_audit(self):
        with patch.object(routes, "build_audit") as audit:
            for invalid in ({"proposal_id": ["1", "3"], "contract_start_3": "2026-07",
                             "contract_end_3": "2026-08"}, {"contract_start_2": ""},
                            {"start": "2026-09"}, {"proposal_id": []}):
                with self.subTest(invalid=invalid):
                    page = self.http.preview(audit="1", **invalid)
                    self.assertEqual(page.status_code, 422)
                    self.assertNotIn("Auditar resultados", page.text)
                    self.assertIsNone(page.context.get("audit"))
            for role in ("user", "viewer"):
                with self.subTest(role=role):
                    self.http.user.role = role
                    self.assertEqual(self.http.preview(audit="1").status_code, 403)
            audit.assert_not_called()

    def test_pdf_skips_audit_even_when_requested_in_post(self):
        # Exercise the real PDF summary/details path, replacing only the renderer.
        self.http.generate.side_effect = self.real_generate
        form = self.http.form()
        with patch.object(routes, "build_audit") as audit, patch(
            "app.services.consolidated_pdf.render_pdf", return_value=self.http.pdf
        ) as render:
            response = self.http.post({**form, "audit": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.http.pdf)
        audit.assert_not_called()
        render.assert_called_once()
        self.assertNotIn("audit", render.call_args.args[0])
        self.assertNotIn("audit", render.call_args.args[1])
