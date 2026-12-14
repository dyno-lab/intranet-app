"""Three fixed content pages following the academic grades divider in the monthly PDF."""
from __future__ import annotations

from io import BytesIO
from math import ceil

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.pdfgen.canvas import Canvas

from app.services import full_monthly_report_charts as charts

INK = colors.HexColor("#17365D")
TEXT = colors.HexColor("#24364B")
MUTED = colors.HexColor("#48617A")
PALE = colors.HexColor("#E7EFF9")
RULE = colors.HexColor("#C4D2E2")
STRIPE = colors.HexColor("#F3F7FC")
MARGIN = 36


def _text(c, x, y, value, size=10, *, bold=False, color=TEXT, align="left", limit=None):
    label = str(value)
    font = "Helvetica-Bold" if bold else "Helvetica"
    if limit:
        size = min(size, limit * size / max(1, c.stringWidth(label, font, size)))
    c.setFillColor(color)
    c.setFont(font, size)
    draw = {"left": c.drawString, "center": c.drawCentredString, "right": c.drawRightString}
    draw[align](x, y, label)


def _fill(c, x, y, width, height, color):
    c.setFillColor(color)
    c.rect(x, y, width, height, fill=1, stroke=0)


def _heading(c, data, title, size=letter):
    width, height = size
    c.setPageSize(size)
    c.drawImage(str(charts.REFERENCE / "table_program_faro.png"), MARGIN, height - 62,
                width=175, height=31, preserveAspectRatio=True, mask="auto")
    _text(c, width - MARGIN, height - 43, data["period_label"], 12, color=INK, bold=True, align="right")
    names = ", ".join(str(p.name) for p in data["proposals"])
    if c.stringWidth(names, "Helvetica", 8) > width - 280:
        names = f'{len(data["proposals"])} propuestas seleccionadas'
    _text(c, width - MARGIN, height - 58, names, 9, color=MUTED, align="right", limit=width - 280)
    _fill(c, MARGIN, height - 75, width - 2 * MARGIN, 1.2, charts.BLUE)
    _text(c, MARGIN, height - 103, title, 18, bold=True, color=INK)


def _pie(c, segments, center, radius):
    entries = [(s["label"], s["value"]) for s in segments]
    if any(value for _, value in entries):
        # Use the existing institutional pie. Small slices are identified in
        # the adjacent key so a label can never cover a neighboring percentage.
        charts._pie(c, entries, center, radius, depth=10, explode=1.5, outside=False, inside_percent=False)
    else:
        _text(c, *center, "Sin notas registradas", 11, color=MUTED, align="center")


def _legend(c, segments, x, y, width, row_height):
    _fill(c, x, y - row_height, width, row_height, PALE)
    for label, fraction in (("Nota", .20), ("Cantidad", .51), ("Porcentaje", .82)):
        _text(c, x + width * fraction, y - row_height * .67, label, 9, bold=True, color=INK, align="center")
    for index, segment in enumerate(segments):
        bottom = y - (index + 2) * row_height
        if index % 2:
            _fill(c, x, bottom, width, row_height, STRIPE)
        line = bottom + row_height * .33
        _fill(c, x + 10, bottom + row_height / 2 - 4.5, 9, 9, charts.PIE_COLORS[index])
        _text(c, x + width * .20, line, segment["label"], bold=True, align="center")
        _text(c, x + width * .51, line, segment["value"], align="center")
        _text(c, x + width * .82, line, f'{segment["percentage"]:.2f}%', align="center")


def _overview(c, data):
    notes = data["notas"]
    _heading(c, data, "Promedio general de los participantes")
    total = notes["total_row"]["TOTAL"]
    count = sum(notes["pie_values"])
    _text(c, MARGIN, 669, f"{total:,} participantes   /   {count:,} con promedio de A a F", color=MUTED)
    _pie(c, notes["general_chart_segments"], (169, 578), (111, 62))
    _legend(c, notes["general_chart_segments"], 314, 643, 262, 22)
    _text(c, MARGIN, 471, "Distribución por edad", 13, color=INK, bold=True)
    _text(c, 576, 471, f'Edad al {notes["age_as_of"]:%d/%m/%Y}', 10, color=MUTED, align="right")

    columns = ["Edad", *notes["pie_labels"], "Especial", "K", "Total"]
    widths = [76, 53, 53, 53, 53, 53, 75, 54, 70]
    rows = notes["rows"]
    height = 320 / (len(rows) + 2)
    for index, row in enumerate([None, *rows, notes["total_row"]]):
        header = row is None
        last = row is notes["total_row"]
        values = columns if header else [
            "Total" if last else row["age_label"], *(row[label] for label in columns[1:-1]), row["TOTAL"],
        ]
        bottom = 457 - (index + 1) * height
        if header or last or index % 2 == 0:
            _fill(c, MARGIN, bottom, sum(widths), height, INK if header else PALE if last else STRIPE)
        x = MARGIN
        for col, (value, width) in enumerate(zip(values, widths)):
            _text(c, x + width / 2, bottom + height / 2 - 3.2, value, 9.5, align="center",
                  bold=header or last or col in (0, len(columns) - 1), color=colors.white if header else TEXT)
            x += width
    _text(c, MARGIN, 120, "Especial y K (kínder) pueden coincidir con una nota. Cada registro cuenta una sola vez en el total.",
          8.6, color=MUTED)
    for x, width, label in ((70, 227, "Firma"), (387, 150, "Fecha (día / mes / año)")):
        _fill(c, x, 66, width, .6, MUTED)
        _text(c, x + width / 2, 51, label, 9, align="center")
    c.showPage()


def _sites(data):
    # Follow the official report order, including sites with no grades.
    # Also preserve historical sites and unassigned records in the global data.
    reported = {row["residential_id"]: row for row in data["notas"]["residential_chart_rows"]}
    for site in data["residentials"]:
        row = reported.pop(site["residential_id"], None)
        yield row if row is not None else {"residential_name": site["residential_name"], "total": 0}
    yield from reported.values()


def _residentials(c, data):
    _heading(c, data, "Notas por residencial", landscape(letter))
    notes = data["notas"]
    _text(c, MARGIN, 489, "Porcentaje de cada nota entre los participantes con promedio registrado", color=MUTED)
    letters = notes["pie_labels"]
    for i, label in enumerate(letters):
        _fill(c, 573 + i * 39, 487, 10, 10, charts.PIE_COLORS[i])
        _text(c, 588 + i * 39, 488, label, 10, bold=True)

    rows = list(_sites(data))
    _text(c, MARGIN, 467,
          f'Último informe con datos por residencial y propuesta desde el inicio del año escolar '
          f'({notes["school_year_start"]:%d/%m/%Y}) hasta el {notes["age_as_of"]:%d/%m/%Y}.',
          10, color=INK)
    # Split large rosters into columns on the same physical page.
    panels = max(1, ceil(len(rows) / 36))
    per_panel = max(1, ceil(len(rows) / panels))
    panel_width = (720 - 14 * (panels - 1)) / panels
    line_height = min(26, 382 / per_panel)
    font_size = min(9.5, line_height * .72)
    for panel in range(panels):
        left = MARGIN + panel * (panel_width + 14)
        label_width = 155 if panels == 1 else panel_width * .36
        source_width = 107 if panels == 1 else panel_width * .23
        source_x = left + label_width + source_width / 2
        count_x = left + label_width + source_width + 15
        bar_x = count_x + 26
        bar_width = left + panel_width - bar_x - (223 if panels == 1 else 8)
        _fill(c, left, 429, panel_width, 22, PALE)
        _text(c, left + 6, 436, "Residencial", 9, bold=True, color=INK, limit=label_width - 9)
        _text(c, source_x, 436, "Último informe", 9, align="center", bold=True, color=INK, limit=source_width - 4)
        _text(c, count_x, 436, "Total", 9, align="center", bold=True, color=INK)
        _text(c, bar_x + bar_width / 2, 436, "Distribución", 9, align="center", bold=True, color=INK, limit=bar_width)
        if panels == 1:
            for i, label in enumerate(letters):
                _text(c, left + panel_width - 193 + i * 43, 436, label, 9, bold=True, color=INK, align="center")
        for idx, row in enumerate(rows[panel * per_panel:(panel + 1) * per_panel]):
            bottom = 429 - (idx + 1) * line_height
            baseline = bottom + line_height / 2 - font_size * .34
            if idx % 2:
                _fill(c, left, bottom, panel_width, line_height, STRIPE)
            _text(c, left + 6, baseline, row["residential_name"], font_size, limit=label_width - 9)
            source = " / ".join(
                f'{notes["month_lookup"][month][:3]}. {year}' for year, month in row.get("source_periods", ())
            )
            _text(c, source_x, baseline, source or "Sin datos", font_size, color=INK if source else MUTED,
                  align="center", limit=source_width - 4)
            _text(c, count_x, baseline, row["total"], font_size, bold=True, align="center")
            if not row["total"]:
                _text(c, bar_x, baseline, "Sin promedio", font_size, color=MUTED, limit=bar_width)
                continue
            x = bar_x
            for i, segment in enumerate(row["breakdown"]):
                width = bar_width * segment["value"] / row["total"]
                if width:
                    _fill(c, x, bottom + .21 * line_height, width, .58 * line_height, charts.PIE_COLORS[i])
                if panels == 1:
                    _text(c, left + panel_width - 193 + i * 43, baseline, f'{segment["percentage"]:.1f}%',
                          font_size - .5, align="center")
                x += width
    caption = ("Cada barra representa el 100% de los promedios de su residencial." if sum(notes["pie_values"])
               else "Sin notas registradas con promedio de A a F en este período.")
    _text(c, MARGIN, 30, caption, 9, color=MUTED)
    c.showPage()


def _subjects(c, data):
    _heading(c, data, "Notas por materia")
    _text(c, MARGIN, 669, "Cada porcentaje se calcula con las notas registradas en esa materia.", color=MUTED)
    for index, card in enumerate(data["notas"]["subject_chart_cards"]):
        x = MARGIN + (index % 2) * 278
        top = 645 - (index // 2) * 310
        _fill(c, x, top - 26, 262, 26, INK)
        _text(c, x + 10, top - 17, card["subject_name"], 12, bold=True, color=colors.white)
        _text(c, x + 131, top - 43, f'{sum(card["counts"].values()):,} notas registradas', 10,
              color=MUTED, align="center")
        _pie(c, card["segments"], (x + 131, top - 97), (83, 43))
        _legend(c, card["segments"], x, top - 162, 262, 20)
        _fill(c, x, top - 283, 262, .6, RULE)
    c.showPage()


def notes_pdf(data: dict) -> bytes:
    output = BytesIO()
    canvas = Canvas(output, pagesize=letter, pageCompression=1)
    canvas.setTitle("Informe de notas académicas - " + data["period_label"])
    canvas.setAuthor("Programa Faro de Esperanza")
    notice = data["notas"].get("period_notice")
    if notice:
        for title, size in (
            ("Promedio general de los participantes", letter),
            ("Notas por residencial", landscape(letter)),
            ("Notas por materia", letter),
        ):
            _heading(canvas, data, title, size)
            width, height = size
            y = height / 2 + 18
            _fill(canvas, MARGIN, y - 46, width - 2 * MARGIN, 92, STRIPE)
            _fill(canvas, MARGIN, y - 46, 3, 92, charts.BLUE)
            _text(canvas, width / 2, y + 4, notice, 16, bold=True, color=INK, align="center")
            _text(canvas, width / 2, y - 18, "El período de notas comienza en agosto y termina en mayo.",
                  11, color=MUTED, align="center")
            canvas.showPage()
    else:
        _overview(canvas, data)
        _residentials(canvas, data)
        _subjects(canvas, data)
    canvas.save()
    return output.getvalue()
