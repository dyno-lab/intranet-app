"""Export the current Faro participant list and its demographic profile together."""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from typing import Iterable

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.chart import BarChart, DoughnutChart, Reference
from openpyxl.chart.data_source import AxDataSource, NumData, NumVal, StrData, StrRef, StrVal
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.series import DataPoint, SeriesLabel
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

PARTICIPANT_COLUMNS = [
    "participant_id", "expediente_num", "nombre", "inicial", "apellido_paterno", "apellido_materno",
    "fecha_nacimiento", "edad", "genero", "estatus", "estado", "vca", "primera_vez",
    "escolaridad_participante", "composicion_familiar", "grupo_familiar", "fuente_ingreso_principal",
    "rango_ingreso", "edificio", "apart",
]
EXCEL_COLUMNS = [*PARTICIPANT_COLUMNS, "residencial", "jefe_familia"]
NAVY = "103755"
TEAL = "0A7C76"
BLUE = "1857B3"
PALE = "EFF5FC"
MINT = "E8F6F3"
WHITE = "FFFFFF"
MUTED = "536C82"


@dataclass
class ResidentialTotals:
    name: str
    count: int = 0
    female: int = 0
    male: int = 0
    active: int = 0
    heads: int = 0

    @property
    def missing_gender(self):
        return self.count - self.female - self.male

    def add(self, record):
        gender = (record["genero"] or "").strip().upper()
        self.count += 1
        self.female += gender in ("F", "FEMENINO")
        self.male += gender in ("M", "MASCULINO")
        self.active += record["estado"] == "Activo"
        self.heads += record["jefe_familia"] == "Sí"


def _write(cell, value):
    # A participant's text can start with "=" or contain an Excel error literal.
    if isinstance(value, str):
        cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
        cell.data_type = "s"
    else:
        cell.value = value


def _block(sheet, address, value, *, color=NAVY, fill=None, bold=False, size=10,
           align="center", number_format=None):
    if ":" in address:
        sheet.merge_cells(address)
    cell = sheet[address.split(":")[0]]
    _write(cell, value)
    cell.font = Font(name="Arial", size=size, bold=bold, color=color)
    cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=True)
    if fill:
        cell.fill = PatternFill("solid", fgColor=fill)
    if number_format:
        cell.number_format = number_format


def _heading(sheet, address, title):
    _block(sheet, address, "  " + title, fill=NAVY, color=WHITE, align="left", bold=True, size=11)


def _chart(sheet, chart, start, end, label_col, count_col, first, last, title):
    # Cache the plotted cells too, so previews can show the chart before Excel opens it.
    values = Reference(sheet, min_col=count_col, min_row=first, max_row=last)
    labels = Reference(sheet, min_col=label_col, min_row=first, max_row=last)
    chart.add_data(values)
    series = chart.series[0]
    series.title = SeriesLabel(v=title)
    chart.legend.position = "b"
    chart.legend.overlay = False
    names = [StrVal(idx=i, v=sheet.cell(row, label_col).value) for i, row in enumerate(range(first, last + 1))]
    counts = [NumVal(idx=i, v=sheet.cell(row, count_col).value) for i, row in enumerate(range(first, last + 1))]
    series.cat = AxDataSource(strRef=StrRef(f=str(labels), strCache=StrData(ptCount=len(names), pt=names)))
    series.val.numRef.numCache = NumData(formatCode="0", ptCount=len(counts), pt=counts)
    chart.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=start[0] - 1, row=start[1] - 1),
        to=AnchorMarker(col=end[0], row=end[1]),
    )
    sheet.add_chart(chart)


def _bars(sheet, start, end, count_col, first, last, color, title, horizontal=False):
    chart = BarChart()
    chart.type = "bar" if horizontal else "col"
    chart.varyColors = False
    chart.x_axis.delete = False
    chart.x_axis.axPos = "l" if horizontal else "b"
    chart.x_axis.tickLblPos = "low"
    chart.y_axis.delete = False
    chart.y_axis.axPos = "b" if horizontal else "l"
    chart.y_axis.tickLblPos = "nextTo"
    chart.y_axis.majorGridlines = None
    chart.y_axis.scaling.min = 0
    chart.y_axis.numFmt = "0"
    chart.x_axis.tickLblSkip = 1
    if horizontal:
        chart.x_axis.scaling.orientation = "maxMin"
        chart.y_axis.crosses = "max"
    # Desktop Excel can repeat the series, category and key on every bar if omitted.
    chart.dataLabels = DataLabelList(
        showVal=True, dLblPos="outEnd", showSerName=False, showCatName=False,
        showLegendKey=False, showPercent=False, showBubbleSize=False,
    )
    _chart(sheet, chart, start, end, 2, count_col, first, last, title)
    chart.series[0].graphicalProperties.solidFill = color
    chart.series[0].graphicalProperties.line.noFill = True


def _gender_panel(sheet, total):
    _heading(sheet, "M8:V8", "Distribución por género")
    for address, label in (("R11:S11", "Género"), ("T11", "Cant."), ("U11:V11", "Porcentaje")):
        _block(sheet, address, label, fill=PALE, bold=True)
    counts = (total.female, total.male, total.missing_gender, total.count)
    for row, (label, amount) in enumerate(zip(("Femenino", "Masculino", "Sin dato", "Total"), counts), 12):
        fill = MINT if row == 15 else PALE if row % 2 == 0 else WHITE
        _block(sheet, f"R{row}:S{row}", label, fill=fill, bold=row == 15)
        _block(sheet, f"T{row}", amount, fill=fill, bold=True)
        _block(sheet, f"U{row}:V{row}", amount / total.count, fill=fill, number_format="0.0%")
    chart = DoughnutChart(holeSize=54)
    chart.varyColors = True
    _chart(sheet, chart, (13, 9), (17, 18), 18, 20, 12, 14, "Participantes por género")
    for index, color in enumerate(("156281", "ED7735", "8194A4")):
        point = DataPoint(idx=index)
        point.graphicalProperties.solidFill = color
        chart.series[0].data_points.append(point)


def _residential_panel(sheet, groups, total):
    _heading(sheet, "B20:V20", "Participantes por residencial")
    horizontal = len(groups) > 8 or any(len(group.name) > 20 for group in groups)
    chart_rows = max(10, len(groups) * 2) if horizontal else 10
    header = 22 + chart_rows
    sheet.row_dimensions[header].height = 25
    titles = ("Residencial", "Participantes", "% del total", "Femenino", "Masculino",
              "Sin dato¹", "Activos", "Jefes de familia")
    spans = ("B{}:E{}", "F{}:H{}", "I{}:K{}", "L{}:N{}", "O{}:P{}", "Q{}:R{}", "S{}:T{}", "U{}:V{}")
    for span, label in zip(spans, titles):
        _block(sheet, span.format(header, header), label, fill=PALE, bold=True)
    for row, group in enumerate([*groups, total], header + 1):
        fill = MINT if group is total else PALE if row % 2 else WHITE
        values = (group.name, group.count, group.count / total.count, group.female, group.male,
                  group.missing_gender, group.active, group.heads)
        sheet.row_dimensions[row].height = 17 * max(1, (len(group.name) + 26) // 27)
        for i, (span, value) in enumerate(zip(spans, values)):
            _block(sheet, span.format(row, row), value, fill=fill, bold=group is total or i == 1,
                   align="left" if i == 0 else "center", color=TEAL if i == 1 else NAVY,
                   number_format="0.0%" if i == 2 else None)
    last = header + len(groups)
    _bars(sheet, (2, 21), (22, header - 2), 6, header + 1, last, TEAL,
          "Participantes por residencial", horizontal=horizontal)
    _block(sheet, f"B{last + 2}:V{last + 2}", "¹ Participantes sin género válido registrado.",
           color=MUTED, size=9, align="left")
    return last + 3


def _age_panel(sheet, first, ranges, ages, total):
    _heading(sheet, "B8:K8", "Participantes por edad en años")
    _heading(sheet, f"B{first}:K{first}", "Detalle por grupo de edad")
    _heading(sheet, f"M{first}:V{first}", "Criterios del resumen")
    sheet.row_dimensions[first].height = 23
    for offset, text in (
        (2, "Cada participante cuenta una vez en su residencial actual."),
        (4, "El total incluye las edades y los géneros sin informar."),
        (6, "Las cifras corresponden a los filtros aplicados en Faro al descargar el archivo."),
    ):
        row = first + offset
        _block(sheet, f"M{row}:V{row + 1}", text, align="left", color=MUTED)
    labels = ("Edad", "Participantes", "% del total")
    for span, label in zip(("B{}:D{}", "E{}:G{}", "H{}:K{}"), labels):
        _block(sheet, span.format(first + 1, first + 1), label, fill=PALE, bold=True)
    groups = []
    for option in ranges:
        low, high = option["min"], option["max"]
        label = f"{low}–{high}" if high is not None else f"{low}+"
        groups.append((label, ages[option["value"]]))
    groups.append(("Sin dato", ages[None]))
    for row, (label, amount) in enumerate([*groups, ("Total", total)], first + 2):
        fill = MINT if label == "Total" else PALE if row % 2 else WHITE
        _block(sheet, f"B{row}:D{row}", label, fill=fill, bold=label == "Total")
        _block(sheet, f"E{row}:G{row}", amount, fill=fill, bold=True, color=TEAL)
        _block(sheet, f"H{row}:K{row}", amount / total, fill=fill, number_format="0.0%")
    _bars(sheet, (2, 9), (11, 18), 5, first + 2, first + 1 + len(groups), BLUE, "Participantes por edad")


def _profile(sheet, by_site, total, ranges, ages, exported_on):
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 85
    sheet.sheet_properties.tabColor = TEAL
    sheet.sheet_format.defaultRowHeight = 17
    for index in range(1, 24):
        sheet.column_dimensions[get_column_letter(index)].width = 2.5 if index in (1, 12, 23) else 8.5
    for row, height in ((1, 8), (3, 29), (4, 8), (6, 29), (7, 8), (8, 23), (19, 8), (20, 23)):
        sheet.row_dimensions[row].height = height
    _block(sheet, "B2:K2", "PROGRAMA FARO DE ESPERANZA", color=TEAL, bold=True, align="left")
    _block(sheet, "B3:N3", "Perfil demográfico de participantes", size=18, bold=True, align="left")
    _block(sheet, "O3:V3", f"Fecha de exportación   {exported_on:%d/%m/%Y}", color=MUTED, align="right")
    for left, right, label, number, color, bg in (
        ("B", "F", "Participantes", total.count, BLUE, PALE),
        ("G", "K", "Residenciales", len(by_site.keys() - {None}), NAVY, "F4F8FC"),
        ("M", "Q", "Activos", total.active, TEAL, MINT),
        ("R", "V", "Jefes de familia", total.heads, NAVY, "F0F6F9"),
    ):
        _block(sheet, f"{left}5:{right}5", label, color=color, fill=bg, bold=True)
        _block(sheet, f"{left}6:{right}6", number, color=color, fill=bg, bold=True, size=18, number_format="#,##0")
    if not total.count:
        _block(sheet, "B8:V8", "Sin participantes para los filtros seleccionados.", fill=PALE)
        return
    groups = sorted(by_site.values(), key=lambda group: (-group.count, group.name.casefold()))
    _gender_panel(sheet, total)
    first = _residential_panel(sheet, groups, total)
    _age_panel(sheet, first, ranges, ages, total.count)


def participant_list_excel(records: Iterable[dict], age_ranges: list[dict], exported_on: date) -> bytes:
    workbook = Workbook()
    detail = workbook.active
    detail.title = "Participantes"
    detail.sheet_view.showGridLines = False
    detail.freeze_panes = "C2"
    detail.sheet_properties.tabColor = NAVY
    detail.row_dimensions[1].height = 24
    for i, column in enumerate(EXCEL_COLUMNS, 1):
        width = max(len(column) + 6, 14)
        if column in ("expediente_num", "nombre", "apellido_paterno", "apellido_materno", "residencial"):
            width = 30
        detail.column_dimensions[get_column_letter(i)].width = width
        _block(detail, f"{get_column_letter(i)}1", column, fill=NAVY, color=WHITE, bold=True, align="left")

    total = ResidentialTotals("Total")
    by_site = {}
    ages = Counter()
    centered = Alignment(horizontal="center", vertical="center")
    for row, record in enumerate(records, 2):
        site_id = record["residential_id"]
        if site_id not in by_site:
            by_site[site_id] = ResidentialTotals(record["residencial"] or "Sin residencial")
        by_site[site_id].add(record)
        total.add(record)
        age = record["edad"]
        age_group = next((option["value"] for option in age_ranges
                          if age is not None and age >= option["min"]
                          and (option["max"] is None or age <= option["max"])), None)
        ages[age_group] += 1
        for col, column in enumerate(EXCEL_COLUMNS, 1):
            cell = detail.cell(row, col)
            _write(cell, record[column])
            if column == "fecha_nacimiento" and cell.value:
                cell.number_format = "dd/mm/yyyy"
            if column in ("edad", "genero", "estado", "jefe_familia"):
                cell.alignment = centered
    if total.count:
        last_column = get_column_letter(len(EXCEL_COLUMNS))
        table = Table(displayName="ListaParticipantes", ref=f"A1:{last_column}{detail.max_row}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
        detail.add_table(table)

    _profile(workbook.create_sheet("Perfil demográfico"), by_site, total, age_ranges, ages, exported_on)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
