"""Adapt consolidated values to the agency's existing 14-section PDF."""
from __future__ import annotations

from collections import defaultdict

from app.services.full_monthly_report_frontmatter import MONTHS
from app.services.full_monthly_report_pdf import build_full_monthly_pdf
from app.services.hoja_cotejo_admin_service import _format_achievement_text, _format_cumulative_ratio, _percent


def _row(goal):
    count, cumulative = goal["counts"][-1], goal["cumulative"]
    monthly, period = goal["monthly_target"], goal["period_target"]
    if goal["as_needed"]:
        label, met = "Según Necesidad", bool(count)
    elif monthly is None:
        label, met = "Meta no configurada", None
    elif goal["code"].strip().casefold() == "4.d.12" and monthly == 1:
        label, met = "1 Actividad", count >= monthly
    else:
        label, met = f"{monthly} Mensual", count >= monthly
    if goal["recruitment"]:
        achievement = (f"{count} residenciales atendidos en el mes; "
                       f"{cumulative} residenciales distintos acumulados en el período de la propuesta.")
    else:
        achievement = _format_achievement_text(count, goal["participations"][-1])

    # Keep the agency's whole-number, capped percentages in print. The
    # on-screen comparison retains the precise percentage and overachievement.
    return {
        "activity_code": goal["code"], "activity_description": goal["description"],
        "activities_count": count, "achievement_text": achievement,
        "monthly_percent": _percent(count, 1 if goal["as_needed"] else monthly), "met": met,
        "goal_summary": label,
        "cumulative_ratio": _format_cumulative_ratio(cumulative, period),
        "percent": _percent(cumulative, 1 if goal["as_needed"] else period),
    }


def _checklist(data):
    """One checklist, using the official order, grouping, headers and page layout."""
    groups = defaultdict(lambda: defaultdict(list))
    for row in data["goals"]:
        groups[row["program"]][row["population"] or row["program"]].append(row)
    blocks = []
    for program, populations in groups.items():
        entries = []
        for population, rows in populations.items():
            entries.append((population, None))
            entries.extend((None, _row(goal)) for goal in rows)
        blocks.append((program, entries))
    proposals = data["proposals"]
    label = " / ".join(f"{p.code} - {p.name}" for p in proposals)
    if len(label) > 110:
        label = f"{len(proposals)} propuestas según la carta de presentación"
    if data["contracts"]:
        label += f" · Meta prorrateada del {data['period_label']}"
    return {
        "proposal": proposals[0], "proposal_label": label,
        "selected_proposal_id": proposals[0].proposal_id,
        "selected_month": data["end"].month, "selected_year": data["end"].year,
        "period_label": data["monthly"][-1]["label"], "consolidated_rows": blocks,
    }


def render_pdf(data, supplements):
    start, end = data["start"], data["end"]
    book = {**data, "month": end.month, "year": end.year, "target_plan": data["plan"],
            "document_title": "Informe Consolidado de Servicios", "hoja_cotejo_admin": [_checklist(data)]}
    if len(data["months"]) > 1:
        book["consolidated_period"] = f"{MONTHS[start.month]} {start.year} a {MONTHS[end.month]} {end.year}"
    else:
        book["period_label"] = data["monthly"][0]["label"]
    # Only selected proposals, even when their status is now finalized.
    def sheet(context):
        return {**context, "proposals": data["proposals"], "period_label": book["period_label"],
                "consolidated_sheet": True}

    for key in ("no_duplicado", "duplicado", "por_programa", "embarazo", "desercion"):
        book[key] = sheet(data[key])
    book["residentials"] = [
        {**site, **{key: sheet(site[key]) for key in ("no_duplicado", "duplicado", "bonafide")}}
        for site in data["residentials"]
    ]
    return build_full_monthly_pdf(book, supplements)
