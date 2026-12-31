"""Printable Faro program calendar. Keep plan text and PDF bytes in memory."""
from __future__ import annotations

import calendar
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import landscape, legal
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph

from app.services.work_plan import primary_service

_IMAGES = Path(__file__).resolve().parents[1] / "static" / "img"
_MONTHS = ("", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto",
           "Septiembre", "Octubre", "Noviembre", "Diciembre")
_DAYS = ("Dom", "Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sáb")
_PAPER = landscape(legal)
_MARGIN = 20
_WIDTH = _PAPER[0] - 2 * _MARGIN
_TOP = _PAPER[1] - 96
_GRID_TOP = _TOP - 16
_INK = "#15191F"
_PAY = "#456F2D"
_CHECK = "#2A5296"
_BANDS = {"1A": "#FF993F", "2B": "#176DAE", "3C": "#94CC55", "4D": "#FFDB61"}
_HIGHLIGHTS = {"golden": "#FFCD41", "last": "#F9CAAE", "closed": "#FFFFFF"}


def _line(text, width, size, *, background=None, white=False, alignment=TA_LEFT):
    style = ParagraphStyle(
        "Calendar", fontName="Times-Roman", fontSize=size, leading=size * 1.13, spaceAfter=0.5,
        textColor=colors.HexColor("#FFFFFF" if white else _INK),
        backColor=colors.HexColor(background) if background else None,
        alignment=alignment,
    )
    line = Paragraph(text, style)
    line.wrap(width, _PAPER[1])
    return line


def _entry(item):
    code = escape(item["code"])
    return (f"<b>{code}</b> " if code else "") + escape(item["name"])


def _height(lines):
    return sum(line.height + line.style.spaceAfter for line in lines)


def _draw(pdf, lines, x, top):
    for line in lines:
        top -= line.height
        line.drawOn(pdf, x, top)
        top -= line.style.spaceAfter
    return top


def _header(pdf, title, value, status):
    pdf.drawImage(str(_IMAGES / "bonafide-header-avp.png"), _MARGIN + 6, _TOP + 20, 130, 60,
                  preserveAspectRatio=True, mask="auto")
    pdf.drawImage(str(_IMAGES / "logo-centros-isolina.png"), _PAPER[0] / 2 - 98, _TOP + 28, 196, 68,
                  preserveAspectRatio=True, mask="auto")
    pdf.setFillColor(colors.HexColor(_INK))
    pdf.setFont("Times-Roman", 11)
    pdf.drawCentredString(_PAPER[0] / 2, _TOP + 22, "Programa Faro de Esperanza / Plan de Trabajo Mensual")
    pdf.setFont("Times-Bold", 14)
    pdf.drawCentredString(_PAPER[0] / 2, _TOP + 6, title)
    pdf.setFont("Times-Bold", 11)
    pdf.drawRightString(_MARGIN + _WIDTH, _TOP + 61, status)
    text = f"<i>Valor del mes · {escape(value) or 'Sin definir'}</i>"
    value_line = _line(text, 270, 13, alignment=TA_RIGHT)
    value_line.drawOn(pdf, _MARGIN + _WIDTH - 270, _TOP + 7)


def _dates(days):
    if not days:
        return "Sin definir"
    return " y ".join(filter(None, (", ".join(map(str, days[:-1])), str(days[-1]))))


def _legend(plan, size, summary):
    width = _WIDTH / 3 - 10
    columns = []
    extra = ("Otros",) if any(primary_service(t["code"]) == "Otros" for t in plan["topics"]) else ()
    for group in (("1A", "2B"), ("3C", *extra), ("4D",)):
        lines = []
        for code in group:
            entries = [item for item in plan["topics"] if primary_service(item["code"]) == code]
            lines.append(_line(f"<b> Servicio {code}</b>", width, size + 1,
                               background=_BANDS.get(code, "#DCE6EE"), white=code == "2B"))
            if entries and summary:
                lines.append(_line(f"{len(entries)} en el anexo", width, size))
            elif entries:
                lines.extend(_line(_entry(item), width, size) for item in entries)
            else:
                lines.append(_line("Sin temas registrados", width, size))
        columns.append(lines)
    for label, dates, color in (("Días de pago", plan["pay"], _PAY), ("Cuadre de nómina", plan["check"], _CHECK)):
        columns[-1].append(_line(f"<b>{label} · {_dates(dates)}</b>", width, size + 1,
                                 background=color, white=True, alignment=TA_CENTER))
    columns[-1].append(_line("<i>Plan sujeto a cambios</i>", width, size, alignment=TA_CENTER))
    height = max(_height(columns[0]), _height(columns[1]), _height(columns[2]) + 53) + 8
    return columns, height


def _day_lines(items, width, size):
    lines = []
    for item in items:
        text = _entry(item)
        highlight = _HIGHLIGHTS.get(item["kind"])
        if highlight:
            text = f"<b>{text}</b>"
        lines.append(_line(text, width, size, background=highlight, alignment=TA_CENTER if highlight else TA_LEFT))
    return lines


def _calendar(pdf, weeks, events, plan, widths, size, footer_height, annex_days=None):
    cells = {}
    heights = []
    room = _GRID_TOP - _MARGIN - footer_height
    for week in weeks:
        for day, width in zip(week, widths):
            cells[day] = _day_lines(events[day], width - 6, size)
            if annex_days is not None and _height(cells[day]) > room / len(weeks) - 17:
                annex_days.add(day)
                count = len(events[day])
                cells[day] = [_line(f"<b>{count}</b> en el anexo", width - 6, size, alignment=TA_CENTER)]
        heights.append(17 + max(_height(cells[day]) for day in week))
    remaining = room - sum(heights)
    if remaining < 0:
        return False

    pdf.setStrokeColor(colors.HexColor("#363B3E"))
    pdf.setLineWidth(0.6)
    x = _MARGIN
    for label, width in zip(_DAYS, widths):
        pdf.setFillColor(colors.HexColor("#F5F7F8"))
        pdf.rect(x, _GRID_TOP, width, 16, fill=1)
        pdf.setFillColor(colors.HexColor(_INK))
        pdf.setFont("Times-Bold", 10)
        pdf.drawCentredString(x + width / 2, _GRID_TOP + 4, label)
        x += width

    top = _GRID_TOP
    for week, height in zip(weeks, heights):
        x = _MARGIN
        bottom = top - height - remaining / len(weeks)
        for i, (day, width) in enumerate(zip(week, widths)):
            weekend = i in (0, 6) and not events[day]
            pdf.setFillColor(colors.HexColor("#BE382D" if weekend else "#FFFFFF"))
            pdf.rect(x, bottom, width, top - bottom, fill=1)
            if day:
                closed = len(events[day]) == 1 and events[day][0]["kind"] == "closed"
                if closed:
                    pdf.saveState()
                    pdf.setStrokeColor(colors.grey)
                    pdf.line(x + 3, top - 4, x + width - 3, bottom + 4)
                    pdf.restoreState()
                color = _CHECK if day in plan["check"] else _PAY if day in plan["pay"] else _INK
                pdf.setFillColor(colors.white if weekend else colors.HexColor(color))
                pdf.setFont("Times-Bold", 10)
                pdf.drawRightString(x + width - 4, top - 10, str(day))
                start = top - 13
                if closed:
                    start -= (start - bottom - _height(cells[day])) / 2
                _draw(pdf, cells[day], x + 3, start)
            x += width
        top = bottom
    return True


def _annex(pdf, title, status, plan, events, annex_days, annex_topics):
    rows = [(f"Día {day}", item) for day in sorted(annex_days) for item in events[day]]
    if annex_topics:
        rows.extend(("Tema del mes", item) for item in plan["topics"])
    top = 0
    for label, item in rows:
        line = _line(f"<b>{label}</b> · {_entry(item)}", _WIDTH, 11)
        if top - line.height < _MARGIN:
            pdf.showPage()
            _header(pdf, title, plan["value"], status)
            pdf.setFont("Times-Bold", 12)
            pdf.drawString(_MARGIN, _TOP - 12, f"Anexo de actividades y temas · Página {pdf.getPageNumber()}")
            top = _TOP - 22
        top = _draw(pdf, [line], _MARGIN, top) - 3


def build_work_plan_pdf(year: int, month: int, plan: dict, version: int) -> bytes:
    """Render the approved sheet, reserving an annex for exceptionally full months."""
    data = BytesIO()
    pdf = Canvas(data, pagesize=_PAPER)
    title = f"{_MONTHS[month]} {year}"
    status = "Borrador" if not version else "Publicado" if version == 1 else f"Enmendado · Versión {version}"
    pdf.setTitle(f"Plan de Trabajo Mensual - {title}")
    pdf.setAuthor("Programa Faro de Esperanza")
    _header(pdf, title, plan["value"], status)

    weeks = calendar.Calendar(calendar.SUNDAY).monthdayscalendar(year, month)
    events = defaultdict(list)
    for item in plan["events"]:
        events[item["day"]].append(item)
    # Weekends with scheduled entries get the same width as weekdays.
    weights = [1 if i not in (0, 6) or any(events[w[i]] for w in weeks) else 0.23 for i in range(7)]
    widths = [_WIDTH * weight / sum(weights) for weight in weights]
    annex_days = set()
    annex_topics = False
    for size in (10, 9.5, 9, 8.5, 8):
        columns, height = _legend(plan, size, False)
        if _calendar(pdf, weeks, events, plan, widths, size, height):
            break
    else:
        # Keep the monthly overview legible when a single day or service is overloaded.
        if height > 185:
            columns, height = _legend(plan, 9, True)
            annex_topics = True
        _calendar(pdf, weeks, events, plan, widths, 9, height, annex_days)

    pdf.rect(_MARGIN, _MARGIN, _WIDTH, height)
    for index, lines in enumerate(columns):
        _draw(pdf, lines, _MARGIN + 5 + index * _WIDTH / 3, _MARGIN + height - 4)
    pdf.drawImage(str(_IMAGES / "no-duplicado-footer-faro.png"), _MARGIN + _WIDTH * 2 / 3,
                  _MARGIN, _WIDTH / 3, 56, preserveAspectRatio=True, mask="auto")
    if annex_days or annex_topics:
        _annex(pdf, title, status, plan, events, annex_days, annex_topics)
    pdf.save()
    return data.getvalue()
