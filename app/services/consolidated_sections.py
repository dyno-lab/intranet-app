"""Read-only supporting sections for a consolidated report over full months."""
from __future__ import annotations

from datetime import date

from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core.auth import require_admin_or_supervisor
from app.helpers.report_context import base_reports_context
from app.helpers.report_proposals import proposal_ids
from app.helpers.reports import normalize_text
from app.models.activity_code import ActivityCode
from app.models.activity_session import ActivitySession
from app.models.attendance import Attendance
from app.models.participant import Participant
from app.models.person import Person
from app.models.pregnancy_report import PregnancyReport
from app.models.pregnancy_report_item import PregnancyReportItem
from app.models.proposal_participant import ProposalParticipant
from app.models.residential import Residential
from app.models.school_dropout_report import SchoolDropoutReport
from app.models.school_dropout_report_item import SchoolDropoutReportItem
from app.models.visit_report import VisitReport
from app.models.visit_report_referral import VisitReportReferral
from app.services.full_monthly_report_data import (
    SCHOOL_YEAR_END_MONTH, SCHOOL_YEAR_START_MONTH, VISIT_CERTIFICATION_CODES, _latest_grade_items,
)
from app.services.participant_residency import monthly_snapshot_join


GRADES = ("SC", "EE", "K", *(str(n) for n in range(1, 13)))
SCHOOL_FLAGS = {
    "tutoring": "attended_tutoring", "school": "attended_school",
    "report_10": "report_10_weeks", "report_20": "report_20_weeks",
    "report_30": "report_30_weeks", "report_40": "report_40_weeks",
}


def _in_months(report, keys):
    return (report.report_year * 100 + report.report_month).in_(keys)


def _people(db, ids, keys, *, workshops):
    """Use the latest eligible site's demographics, retaining earlier positive flags."""
    report, item = ((PregnancyReport, PregnancyReportItem) if workshops
                    else (SchoolDropoutReport, SchoolDropoutReportItem))
    # Select only the fields required for the two summaries. As in the other
    # reports, fall back to the participant only if there is no historical stay.
    gender = case((ProposalParticipant.proposal_participant_id.is_not(None),
                   ProposalParticipant.genero), else_=Participant.genero)
    flags = {"pregnant": "is_pregnant"} if workshops else SCHOOL_FLAGS
    stmt = (
        select(item.participant_id, report.residential_id, Residential.name, gender.label("gender"),
               *(getattr(item, field).label(key) for key, field in flags.items()))
        .select_from(item)
        .join(report, report.report_id == item.report_id)
        .join(Participant, Participant.participant_id == item.participant_id)
        .outerjoin(Person, Person.legacy_participant_id == Participant.participant_id)
        .outerjoin(ProposalParticipant, monthly_snapshot_join(
            report.proposal_id, report.residential_id, report.report_year, report.report_month))
        .outerjoin(Residential, Residential.residential_id == report.residential_id)
        .where(report.proposal_id.in_(ids), _in_months(report, keys))
        .order_by(report.report_year, report.report_month, report.report_id, item.report_item_id)
    )
    if workshops:
        stmt = stmt.where(item.participated_workshops == True)  # noqa: E712
    else:
        stmt = stmt.add_columns(item.current_grade)

    people = {}
    for row in db.execute(stmt).mappings():
        person = people.setdefault(row["participant_id"], {})
        person["site"] = row["residential_id"]
        person["name"] = normalize_text(row["name"]) or "Sin residencial"
        person["gender"] = normalize_text(row["gender"]).upper()[:1] or person.get("gender", "")
        for flag in flags:
            person[flag] = person.get(flag, False) or bool(row[flag])
        if not workshops:
            person["grade"] = normalize_text(row["current_grade"]).upper() or person.get("grade", "")
    return people.values()


def _summary(db, ids, keys, *, workshops):
    def empty():
        counts = {"recruited": 0, "f": 0, "m": 0}
        if workshops:
            return dict(counts, pregnant_f=0, pregnant_m=0)
        return {**counts, **dict.fromkeys(SCHOOL_FLAGS, 0), "grades": dict.fromkeys(GRADES, 0)}

    total, sites = empty(), {}
    for person in _people(db, ids, keys, workshops=workshops):
        site = person["site"]
        if site not in sites:
            sites[site] = dict(empty(), residential_id=site, residential_name=person["name"])
        for counts in (sites[site], total):
            counts["recruited"] += 1
            gender = person["gender"].lower()
            if gender in ("f", "m"):
                counts[gender] += 1
                if workshops and person["pregnant"]:
                    counts["pregnant_" + gender] += 1
            if not workshops:
                if person["grade"] in counts["grades"]:
                    counts["grades"][person["grade"]] += 1
                for flag in SCHOOL_FLAGS:
                    counts[flag] += int(person[flag])

    rows = sorted(sites.values(), key=lambda row: row["residential_name"])
    for counts in [*rows, total]:
        n = counts["recruited"]
        if workshops:
            cases = counts["pregnant_f"] + counts["pregnant_m"]
            counts.update(participation=n, pregnancy_cases=cases, non_pregnant=n - cases,
                          prevention_pct=round((n - cases) / n * 100, 2) if n else 0)
        else:
            for key in ("tutoring", "school"):
                counts[key + "_pct"] = round(counts[key] / n * 100, 2) if n else 0
    if workshops:
        return dict(rows=rows, total=total, workshops_only=True, chart_labels=["Embarazos", "No embarazos"],
                    chart_values=[total["pregnancy_cases"], total["non_pregnant"]])
    return dict(rows=rows, total=total, grade_columns=list(GRADES))


def _referrals(db, ids, keys, site_labels):
    # The existing visits context intentionally omits referrals in custom mode.
    # Read all matching months together, preserving distinct events at one agency.
    report, referral = VisitReport, VisitReportReferral
    stmt = (
        select(report.residential_id, Residential.name, referral.referral_type,
               referral.agency, referral.reference_or_purpose)
        .select_from(report)
        .join(referral, referral.report_id == report.report_id)
        .outerjoin(Residential, Residential.residential_id == report.residential_id)
        .where(report.proposal_id.in_(ids), _in_months(report, keys))
        .order_by(report.report_year, report.report_month, report.report_id,
                  referral.sort_order, referral.referral_id)
    )
    return [
        {"residential_name": site_labels.get(site, name or "Sin residencial"),
         "referral_type": kind, "agency": agency or "", "reference_or_purpose": purpose or ""}
        for site, name, kind, agency, purpose in db.execute(stmt)
    ]


def _certification(db, ids, start, end, residentials):
    # The certificate counts confirmed attendances for seven fixed codes.
    # The visits chart independently counts sessions configured for each proposal.
    stmt = (
        select(ActivitySession.residential_id, Residential.name, func.count(Attendance.attendance_id))
        .select_from(ActivitySession)
        .join(Attendance, Attendance.session_id == ActivitySession.session_id)
        .join(ActivityCode, ActivityCode.activity_code_id == ActivitySession.activity_code_id)
        .outerjoin(Residential, Residential.residential_id == ActivitySession.residential_id)
        .where(ActivitySession.proposal_id.in_(ids), ActivitySession.session_date.between(start, end),
               Attendance.attended == True,  # noqa: E712
               func.lower(func.ltrim(func.rtrim(ActivityCode.code))).in_(VISIT_CERTIFICATION_CODES))
        .group_by(ActivitySession.residential_id, Residential.name)
    )
    counts = {site: {"residential_id": site, "residential_name": name or "Sin residencial",
                     "attendances": int(count)} for site, name, count in db.execute(stmt)}
    rows = [counts.pop(site.residential_id, {"residential_id": site.residential_id,
                                            "residential_name": site.name, "attendances": 0})
            for site in residentials]
    rows.extend(sorted(counts.values(), key=lambda row: row["residential_name"].casefold()))
    return {"rows": rows, "total": sum(row["attendances"] for row in rows)}


def build_sections(db: Session, user, ids, start: date, end: date, months: list[date],
                   authorized_name: str | None, residentials: list[Residential]) -> dict:
    """Build PDF contexts for a validated inclusive range and global report user."""
    from app.api.routes import reports

    require_admin_or_supervisor(user)
    ids = proposal_ids(ids)
    if not ids or not months or end < start:
        raise HTTPException(422, "Selecciona propuestas y un período válido.")
    keys = [day.year * 100 + day.month for day in months]
    common = dict(db=db, current_user=user, proposal_id=ids, month=end.month, year=end.year,
                  employee_id=0, period_type="custom", start_date=start, end_date=end)
    with db.no_autoflush:
        visits = reports._build_visits_context(**common, authorized_name=authorized_name)
        referrals = _referrals(db, ids, keys, visits["user_residential_map"])
        visits.update(referral_rows=referrals, referral_count=len(referrals))
        if SCHOOL_YEAR_END_MONTH < end.month < SCHOOL_YEAR_START_MONTH:
            notes = {"period_notice": "Fuera del período de notas", "residential_chart_rows": []}
        else:
            year = end.year if end.month >= SCHOOL_YEAR_START_MONTH else end.year - 1
            school_start = date(year, SCHOOL_YEAR_START_MONTH, 1)
            notes = reports._build_notes_context(
                **common, individual_age_as_of=end,
                selected_item_ids=_latest_grade_items(ids, school_start, end),
            )
            notes.update(age_as_of=end, school_year_start=school_start)

        context = base_reports_context(db, user, reports.MONTH_OPTIONS)
        context.update(selected_proposal_id=ids[0], selected_proposal_ids=ids, selected_employee_id=0,
                       selected_month=end.month, selected_year=end.year, selected_user=None,
                       selected_period_type="custom", selected_start_date=start.isoformat(),
                       selected_end_date=end.isoformat(), is_global=True, residential_name="Global",
                       period_label=visits["period_label"])
        return {
            "embarazo": {**context, **_summary(db, ids, keys, workshops=True)},
            "desercion": {**context, **_summary(db, ids, keys, workshops=False)},
            "visitas": visits,
            "adm": reports._build_adm_context(**common, authorized_name=authorized_name),
            "notas": notes,
            "visit_certification": _certification(db, ids, start, end, residentials),
        }
