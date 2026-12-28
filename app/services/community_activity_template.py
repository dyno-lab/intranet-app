"""Excel entry form for the Community activity catalog, scoped to one program and fiscal year."""
from datetime import date
from io import BytesIO

from openpyxl import Workbook
from openpyxl.utils import column_index_from_string
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, NamedStyle, PatternFill, Protection, Side
from openpyxl.worksheet.datavalidation import DataValidation

from app.services.community_activity import GOAL_TYPE_OPTIONS

SHEET_NAME = "Actividades"
HEADER_ROW = 7
FIRST_ROW = HEADER_ROW + 1
MAX_ROWS = 1000
HEADERS = (
    "Código", "Descripción", "Tipo de meta", "Meta mensual", "Meta total del período",
    "Meta activa", "Permitir detalle en Asistencias",
)
_LAST_ROW = FIRST_ROW + MAX_ROWS - 1
_DARK, _GREEN, _MINT = "102E24", "126443", "E4F2E8"
_REQUIRED, _OPTIONAL, _UNUSED = "FFF3C4", "DAF3E1", "EBEEF0"


def _fill(color):
    return PatternFill("solid", fgColor=color, bgColor=color)


def _entry_rules(sheet):
    def rule(column, message, **options):
        validation = DataValidation(
            **options, showErrorMessage=True, errorStyle="stop", errorTitle="Revisa el valor",
            error=message, showInputMessage=True, promptTitle=HEADERS[column_index_from_string(column) - 1],
            prompt=message,
        )
        sheet.add_data_validation(validation)
        validation.add(f"{column}{FIRST_ROW}:{column}{_LAST_ROW}")

    rule("A", "Escribe un código de hasta 50 caracteres.", type="textLength",
         operator="between", formula1="1", formula2="50")
    rule("B", "La descripción es opcional y admite hasta 255 caracteres.", type="textLength",
         operator="between", formula1="0", formula2="255", allow_blank=True)
    labels = dict(GOAL_TYPE_OPTIONS)
    rule("C", "Selecciona el tipo de meta para ver qué cantidades debes indicar.",
         type="list", formula1='"' + ",".join(labels.values()) + '"')
    rule("F", "Selecciona Sí para activar la meta o No para dejarla inactiva.",
         type="list", formula1='"Sí,No"')
    rule("G", "Selecciona Sí para permitir que el personal describa lo realizado en cada sesión.",
         type="list", formula1='"Sí,No"')

    # Relative row references let Excel evaluate each row against its own goal type.
    monthly = f'$C{FIRST_ROW}="{labels["monthly_fixed"]}"'
    period = f'$C{FIRST_ROW}="{labels["period_fixed"]}"'
    optional = f'OR({monthly},$C{FIRST_ROW}="{labels["as_needed"]}")'
    for column, required, allowed in (("D", monthly, monthly), ("E", period, f"OR({period},{optional})")):
        cell = f"{column}{FIRST_ROW}"
        number = f"ISNUMBER({cell}),{cell}=INT({cell}),{cell}>=1,{cell}<=2147483647"
        formula = f'OR(AND({cell}="",NOT({required})),AND({allowed},{number}))'
        rule(column, "Usa un entero entre 1 y 2147483647. Deja en blanco las celdas grises.",
             type="custom", formula1=formula)
        cells = f"{cell}:{column}{_LAST_ROW}"
        sheet.conditional_formatting.add(cells, FormulaRule(formula=[required], fill=_fill(_REQUIRED)))
        if column == "E":
            sheet.conditional_formatting.add(cells, FormulaRule(formula=[optional], fill=_fill(_OPTIONAL)))


def build_activity_template(*, program_label: str, year_label: str, download_date: date, binding: str) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_NAME
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 85
    sheet.sheet_properties.tabColor = _GREEN
    for column, width in zip("ABCDEFG", (19, 39, 39, 17, 20, 14, 24)):
        sheet.column_dimensions[column].width = width
    for row, height in enumerate((36, 22, 22, 22, 28, 24, 36), 1):
        sheet.row_dimensions[row].height = height

    def label(address, text, background, ink=_DARK, *, size=11, bold=True, center=False):
        if ":" in address:
            sheet.merge_cells(address)
        cell = sheet[address.split(":")[0]]
        cell.value = text
        cell.data_type = "s"  # Program names are literals, including a leading "=".
        cell.fill = _fill(background)
        cell.font = Font(name="Calibri", color=ink, bold=bold, size=size)
        cell.alignment = Alignment(
            vertical="center", horizontal="center" if center else "left", indent=0 if center else 1,
            wrap_text=center, shrink_to_fit=not center,
        )

    label("A1:G1", "Comunidad y Prevención   /   Importación de actividades", _DARK, "FFFFFF", size=16)
    context = (("Programa", program_label), ("Año fiscal", year_label),
               ("Descarga", download_date.strftime("%d/%m/%Y")))
    for index, (title, value) in enumerate(context, 2):
        label(f"A{index}", title, _MINT, _GREEN)
        label(f"B{index}:G{index}", value, "F1F7F3", bold=False)
    label("A5:G5", "Usa una fila por actividad. Escribe el código y selecciona el tipo de meta, "
          "si la meta está activa y si se permite el detalle en Asistencias.", "FFFFFF", bold=False)
    label("A6:C6", "Guía de colores para las cantidades de las metas", _MINT, _GREEN)
    label("D6", "Requerida", _REQUIRED, "674B00", center=True)
    label("E6", "Opcional", _OPTIONAL, _GREEN, center=True)
    label("F6:G6", "No aplica · deja en blanco", _UNUSED, "45525D", center=True)
    for column, header in zip("ABCDEFG", HEADERS):
        label(f"{column}{HEADER_ROW}", header, _GREEN, "FFFFFF", center=True)

    # Sheet protection prevents accidental changes. The importer verifies the signed context separately.
    sheet["I1"] = binding
    sheet.column_dimensions["I"].hidden = True
    sheet.protection.sheet = True
    sheet.freeze_panes = f"A{FIRST_ROW}"
    sheet.sheet_view.selection[-1].activeCell = sheet.sheet_view.selection[-1].sqref = sheet.freeze_panes

    line = Side(style="thin", color="C8DCD0")
    for style_name, columns, color in (("entry_text", "AB", "FFFFFF"), ("entry_choice", "CFG", "F1F7F3"),
                                       ("entry_quantity", "DE", _UNUSED)):
        style = NamedStyle(
            name=style_name, protection=Protection(locked=False), fill=_fill(color),
            font=Font(name="Calibri", size=11, color=_DARK), border=Border(bottom=line, right=line),
            alignment=Alignment(vertical="center", horizontal="left" if style_name == "entry_text" else "center",
                                wrap_text=True),
            number_format="@" if style_name == "entry_text" else "General",
        )
        workbook.add_named_style(style)
        for column in columns:
            for row in range(FIRST_ROW, _LAST_ROW + 1):
                sheet[f"{column}{row}"].style = style_name
    _entry_rules(sheet)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
