import unittest
from datetime import date
from io import BytesIO

from openpyxl import load_workbook

from app.services.community_activity import GOAL_TYPE_OPTIONS
from app.services.community_activity_template import build_activity_template


class ActivityTemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        content = build_activity_template(
            program_label="=VOCA", year_label="2026–2027", download_date=date(2026, 9, 4),
            binding="test-binding",
        )
        workbook = load_workbook(BytesIO(content))
        cls.addClassCleanup(workbook.close)
        cls.sheet = workbook["Actividades"]

    def test_context_is_literal_and_protected(self):
        sheet = self.sheet
        self.assertEqual(sheet.parent.sheetnames, ["Actividades"])
        self.assertTrue(sheet.protection.sheet)
        self.assertTrue(sheet.column_dimensions["I"].hidden)
        expected = {"B2": "=VOCA", "B3": "2026–2027", "B4": "04/09/2026", "I1": "test-binding"}
        for key, value in expected.items():
            self.assertEqual(sheet[key].value, value)
            self.assertEqual(sheet[key].data_type, "s")
            self.assertTrue(sheet[key].protection.locked)

    def test_input_area_is_empty_editable_and_preserves_code_format(self):
        sheet = self.sheet
        self.assertEqual(sheet.freeze_panes, "A8")
        self.assertEqual([cell.value for cell in sheet["A7:G7"][0]], [
            "Código", "Descripción", "Tipo de meta", "Meta mensual", "Meta total del período",
            "Meta activa", "Permitir detalle en Asistencias",
        ])
        for row in sheet.iter_rows(min_row=8, max_row=1007, max_col=7):
            self.assertEqual(row[0].number_format, "@")
            for cell in row:
                self.assertFalse(cell.protection.locked)
                self.assertIsNone(cell.value)
        self.assertTrue(sheet["A1008"].protection.locked)

    def test_lists_lengths_and_conditional_goals(self):
        sheet = self.sheet
        validations = sheet.data_validations.dataValidation
        for column in "ABCDEFG":
            rule, = (rule for rule in validations if column + "8" in rule)
            self.assertIn(column + "1007", rule)
            self.assertNotIn(column + "1008", rule)
            self.assertTrue(rule.showErrorMessage)
            self.assertLessEqual(len(rule.promptTitle), 32)
            self.assertLessEqual(len(rule.prompt), 255)
            self.assertLessEqual(len(rule.formula1), 255)
            if column in "AB":
                self.assertEqual(rule.type, "textLength")
                self.assertEqual(rule.formula2, "50" if column == "A" else "255")
            elif column in "CFG":
                self.assertEqual(rule.type, "list")
                self.assertFalse(rule.showDropDown)
                labels = [label for _, label in GOAL_TYPE_OPTIONS] if column == "C" else ["Sí", "No"]
                self.assertEqual(rule.formula1, '"' + ",".join(labels) + '"')
            else:
                self.assertEqual(rule.type, "custom")
                self.assertIn("$C8", rule.formula1)
                self.assertIn("2147483647", rule.formula1)

        goals = dict(GOAL_TYPE_OPTIONS)
        for column, required in (("D", "monthly_fixed"), ("E", "period_fixed")):
            rules = sheet.conditional_formatting[f"{column}8:{column}1007"]
            for rule in rules:
                self.assertLessEqual(len(rule.formula[0]), 255)
            formulas = " ".join(rule.formula[0] for rule in rules)
            self.assertIn(goals[required], formulas)
            if column == "E":
                self.assertIn(goals["monthly_fixed"], formulas)
                self.assertIn(goals["as_needed"], formulas)
