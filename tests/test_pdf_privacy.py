"""Exercise PDF subprocess boundaries with synthetic templates and files only."""
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jinja2 import DictLoader, Environment


MARKER = "synthetic-record-123"
PDF = b"%PDF-1.7\nsynthetic\n%%EOF"


class PDFPrivacyTests(unittest.TestCase):
    def setUp(self):
        config = Path(self.enterContext(tempfile.TemporaryDirectory()), "settings.env")
        config.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {
            "FARO_ENV_FILE": str(config), "DB_SERVER": "db.invalid", "DB_NAME": "example",
            "DB_USER": "example", "DB_PASSWORD": "example",
        }, clear=True):
            from app.services import report_pdf
        self.pdf = report_pdf
        self.enterContext(patch.object(report_pdf, "_resolve_wkhtmltopdf_binary", return_value="wkhtmltopdf"))
        self.enterContext(patch.object(report_pdf, "_resolve_chromium_pdf_binary", return_value="chrome"))
        self.run_process = self.enterContext(patch.object(report_pdf.subprocess, "run"))
        html = '<html><head></head><body><img src="/static/icon.png">{{ name }} {{ pdf_renderer }}</body></html>'
        self.options = {
            "templates": SimpleNamespace(env=Environment(loader=DictLoader({"report": html}))),
            "template_name": "report",
            "context": {"name": "Prueba ñ " + MARKER},
        }

    def test_wkhtmltopdf_streams_html_and_pdf_without_a_named_report_file(self):
        self.run_process.return_value = subprocess.CompletedProcess([], 0, stdout=PDF)
        with patch.object(tempfile, "NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as named:
            output = self.pdf.render_template_to_pdf_bytes(**self.options, wkhtmltopdf_args=["--page-size", "Legal"])
        self.assertEqual(output, PDF)
        named.assert_not_called()
        args, options = self.run_process.call_args
        self.assertEqual(args[0][-4:], ["--page-size", "Legal", "-", "-"])
        self.assertNotIn(MARKER, str(args))
        html = options["input"].decode("utf-8")
        self.assertIn("Prueba ñ " + MARKER + " wkhtmltopdf", html)
        self.assertIn((self.pdf.STATIC_DIR / "icon.png").as_uri(), html)
        self.assertEqual(options["stdout"], subprocess.PIPE)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        self.assertGreater(options["timeout"], 0)

    def test_chromium_removes_html_pdf_and_profile_after_success_and_failure(self):
        workspaces = []

        def browser(command, **options):
            paths = dict(arg.split("=", 1) for arg in command if "=" in arg)
            pdf = Path(paths["--print-to-pdf"])
            profile = Path(paths["--user-data-dir"])
            workspaces.append(pdf.parent)
            self.assertEqual(profile.parent, pdf.parent)
            profile.mkdir(exist_ok=True)
            (profile / "history").write_text(MARKER, encoding="utf-8")
            html = (pdf.parent / "report.html").read_text(encoding="utf-8")
            self.assertIn(MARKER, html)
            self.assertIn("data-pdf-ready", html)
            self.assertNotIn(MARKER, str(command))
            pdf.write_bytes(PDF)
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(command, 1, output=PDF, stderr=MARKER.encode())
            return subprocess.CompletedProcess(command, int(outcome == "error"), stderr=MARKER.encode())

        self.run_process.side_effect = browser
        for outcome in ("success", "error", "timeout"):
            with self.subTest(outcome=outcome):
                if outcome == "success":
                    self.assertEqual(self.pdf.render_template_to_chromium_pdf_bytes(**self.options), PDF)
                else:
                    with self.assertRaises(self.pdf.PDFRenderError) as caught:
                        self.pdf.render_template_to_chromium_pdf_bytes(**self.options)
                    self.assertNotIn(MARKER, str(caught.exception))
                    self.assertNotIn(str(workspaces[-1]), str(caught.exception))
                self.assertFalse(workspaces[-1].exists())
                options = self.run_process.call_args.kwargs
                self.assertEqual(options["stderr"], subprocess.DEVNULL)
                self.assertEqual(options["stdout"], subprocess.DEVNULL)
                self.assertGreater(options["timeout"], 0)
        self.assertEqual(len(set(workspaces)), 3)

    def test_chromium_removes_partial_html_if_writing_fails(self):
        write = Path.write_text
        created = []

        def fail_after_write(path, text, **options):
            created.append(path)
            write(path, text, **options)
            raise OSError(f"{path} {MARKER}")

        with patch.object(Path, "write_text", fail_after_write), self.assertRaises(self.pdf.PDFRenderError) as caught:
            self.pdf.render_template_to_chromium_pdf_bytes(**self.options)
        self.run_process.assert_not_called()
        self.assertFalse(created[0].parent.exists())
        self.assertNotIn(MARKER, str(caught.exception))
        self.assertNotIn(str(created[0]), str(caught.exception))

    def test_raw_diagnostics_and_file_paths_are_never_public_errors(self):
        for render in (self.pdf.render_template_to_pdf_bytes, self.pdf.render_template_to_chromium_pdf_bytes):
            for failure in (subprocess.CompletedProcess([], 1, stdout=PDF, stderr=MARKER.encode()),
                            subprocess.TimeoutExpired([MARKER], 1, output=PDF),
                            OSError("C:/private/" + MARKER)):
                with self.subTest(renderer=render.__name__, failure=type(failure).__name__):
                    self.run_process.side_effect = [failure]
                    with self.assertRaises(self.pdf.PDFRenderError) as caught:
                        render(**self.options)
                    message = str(caught.exception)
                    self.assertNotIn(MARKER, message)
                    self.assertNotIn("%PDF", message)
                    self.assertNotIn("C:/private", message)
                    self.assertIn("PDF", message)
