"""Read-only assembly of the existing monthly report contexts.

The individual contexts remain the source of truth for counts, percentages and
hours. Additional institutional tables regroup those same participants using
the supplied template's age bands and retain the existing identity rules.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, or_, select, union
from sqlalchemy.orm import Session

from app.core.auth import require_admin_or_supervisor
from app.helpers.report_proposals import proposal_ids as normalize_proposal_ids
from app.models.activity_session import ActivitySession
from app.models.activity_code import ActivityCode
from app.models.attendance import Attendance
from app.models.pregnancy_report import PregnancyReport
from app.models.proposal import Proposal
from app.models.residential import Residential
from app.models.school_dropout_report import SchoolDropoutReport
from app.models.school_grade_report import SchoolGradeReport
from app.models.school_grade_report_item import SchoolGradeReportItem
from app.models.user import User
from app.models.visit_report import VisitReport
from app.services.hoja_cotejo_admin_service import build_hoja_cotejo_admin_context
from app.services.consolidado_mensual_service import _official_residential_sort_key
from app.services.full_monthly_report_supplemental_data import build_supplemental_data
from app.services.full_monthly_report_recruitment import build_recruitment_data
from app.services.full_monthly_report_extension import consolidate_extension_checklists


VISIT_CERTIFICATION_CODES = ("1.a.2", "1.a.9", "2.b.2", "3.c.2", "3.c.10", "3.c.20", "4.d.2")
SCHOOL_YEAR_START_MONTH = 8
SCHOOL_YEAR_END_MONTH = 5


def _latest_grade_items(proposal_ids: list[int], school_start: date, cutoff: date):
    """Select all usable rows of the latest report for each proposal and site."""
    report = SchoolGradeReport
    item = SchoolGradeReportItem
    # A facilitator can add a roster before entering marks. Exclude those
    # placeholders before ranking, but keep zero and non-graded K/EE entries.
    has_data = or_(
        func.coalesce(
            item.average_grade, item.spanish_grade, item.english_grade, item.math_grade,
            item.science_grade, item.social_studies_grade, item.elective_1_grade,
            item.elective_2_grade, item.elective_3_grade, item.elective_4_grade,
        ).is_not(None),
        item.grade_level.in_(("K", "EE")),
        item.is_content_room == True,  # noqa: E712
    )
    # All participants in the same report share a rank. Never fill gaps in a
    # newer report with individual participants from an earlier one.
    ranked = (
        select(
            item.report_item_id,
            func.dense_rank().over(
                partition_by=(report.proposal_id, report.residential_id),
                order_by=(report.report_year.desc(), report.report_month.desc(), report.report_id.desc()),
            ).label("report_rank"),
        )
        .select_from(report)
        .join(item, item.report_id == report.report_id)
        .where(
            report.proposal_id.in_(proposal_ids),
            report.report_month.between(1, 12),
            (report.report_year * 100 + report.report_month).between(
                school_start.year * 100 + school_start.month, cutoff.year * 100 + cutoff.month,
            ),
            has_data,
        )
        .subquery()
    )
    return select(ranked.c.report_item_id).where(ranked.c.report_rank == 1)


def _visit_certification(db, proposal_ids, month, year, residentials):
    """Count confirmed attendance for the certification's approved activities.

    Group by the session's residential, without deduplicating people or joining
    configurable visit/program mappings that could exclude or multiply rows.
    """
    results = db.execute(
        select(ActivitySession.residential_id, Residential.name, func.count(Attendance.attendance_id))
        .select_from(ActivitySession)
        .join(Attendance, Attendance.session_id == ActivitySession.session_id)
        .join(ActivityCode, ActivityCode.activity_code_id == ActivitySession.activity_code_id)
        .outerjoin(Residential, Residential.residential_id == ActivitySession.residential_id)
        .where(
            ActivitySession.proposal_id.in_(proposal_ids),
            ActivitySession.session_date >= date(year, month, 1),
            ActivitySession.session_date <= date(year, month, monthrange(year, month)[1]),
            Attendance.attended == True,  # noqa: E712
            func.lower(func.ltrim(func.rtrim(ActivityCode.code))).in_(VISIT_CERTIFICATION_CODES),
        )
        .group_by(ActivitySession.residential_id, Residential.name)
    ).all()
    by_id = {identifier: {"residential_id": identifier, "residential_name": name or "Sin residencial",
                          "attendances": int(count)} for identifier, name, count in results}
    rows = [by_id.pop(row["residential_id"], {
        "residential_id": row["residential_id"], "residential_name": row["residential_name"], "attendances": 0,
    }) for row in residentials]
    # Preserve historical/unassigned attendance as additional rows, as the old
    # global summary did, rather than silently dropping it from the total.
    rows.extend(sorted(by_id.values(), key=lambda row: row["residential_name"].casefold()))
    return {"rows": rows, "total": sum(row["attendances"] for row in rows)}


class _GlobalReportUser:
    """Read-only view of an authorized user for this explicitly global report."""

    _active_residential_id = None

    def __init__(self, user: User):
        self._user = user

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_user"), name)


def _coverage(db: Session, proposal_ids: list[int], month: int, year: int, grade_sites: set) -> dict[str, Any]:
    """Describe historical scope that existing residential selectors exclude."""
    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    sources = [
        select(ActivitySession.residential_id).where(
            ActivitySession.proposal_id.in_(proposal_ids),
            ActivitySession.session_date >= start,
            ActivitySession.session_date <= end,
        ),
    ]
    for report in (PregnancyReport, SchoolDropoutReport, VisitReport):
        sources.append(select(report.residential_id).where(
            report.proposal_id.in_(proposal_ids),
            report.report_month == month,
            report.report_year == year,
        ))
    historical_scope = union(*sources).subquery()
    historical_ids = select(historical_scope.c.residential_id)
    inactive = db.execute(
        select(Residential).where(
            Residential.is_active == False,  # noqa: E712
            or_(Residential.residential_id.in_(historical_ids), Residential.residential_id.in_(grade_sites)),
        ).order_by(Residential.code, Residential.name)
    ).scalars().all()
    has_unassigned = db.execute(
        select(historical_scope.c.residential_id).where(
            historical_scope.c.residential_id.is_(None)
        ).limit(1)
    ).first() is not None
    return {
        "residential_scope": "active_residentials",
        "inactive_residentials_with_data": [
            {"residential_id": row.residential_id, "residential_name": row.name}
            for row in inactive
        ],
        "has_unassigned_data": has_unassigned or None in grade_sites,
    }


def build_full_monthly_report_data(
    db: Session,
    current_user: User,
    proposal_ids: list[int],
    month: int,
    year: int,
    authorized_name: str | None = None,
) -> dict[str, Any]:
    """Return one monthly, global report for admins or supervisors without writes.

    Stable public shape:
    * ``proposals`` contains the selected Proposal models; ``month``, ``year``,
      ``period_label`` and ``authorized_name`` describe the document.
    * ``no_duplicado``, ``duplicado``, ``por_programa``,
      ``desercion``, ``visitas``, ``adm`` and ``hoja_cotejo`` are unmodified
      existing report-builder contexts for all selected proposals, globally.
    * ``embarazo`` uses the existing summary restricted to records with
      workshops checked, for both its table and pregnancy-prevention chart.
    * ``notas`` uses each site's latest report per proposal from August
      through May, with ages at month-end. June and July carry a notice only.
    * ``residentials`` contains the active Residential model, its ID/name and
      existing no_duplicado, duplicado, bonafide, por_programa and hoja_cotejo
      contexts for that residential. Global totals must never be reconstructed
      by adding these rows, because a person may attend in multiple locations.
    * ``hoja_cotejo_admin`` keeps one existing context per proposal, except
      explicitly selecting both 005 and 006 produces one extension checklist
      with shared goals and continuous cumulative attendance.
    * ``program_hours`` and ``total_contact_hours`` expose the current Hoja de
      Cotejo values; ``provenance`` identifies their source. ``coverage`` flags
      inactive or unassigned locations present in the global source data.
    * ``target_population_rows`` regroups monthly participants into the supplied
      template's age/sex bands. ``target_cumulative`` contains unique people
      from the first confirmed attendance through the selected month's end,
      with separate residential and global counts and proposal start dates.
    * ``recruitment`` counts distinct session residentials reached by confirmed
      attendance, monthly and across the proposal history, by program/population.
    * ``visit_certification`` counts confirmed attendance for the seven approved
      visit activity codes, by session residential, for the selected month only.

    Existing residential reports only allow active locations. The complete
    report preserves that rule for its individual sheets while retaining the
    original unrestricted global totals and exposing coverage information.
    """
    require_admin_or_supervisor(current_user)
    selected_ids = normalize_proposal_ids(proposal_ids)
    if not selected_ids:
        raise HTTPException(status_code=422, detail="Selecciona al menos una propuesta.")
    try:
        month_end = date(year, month, monthrange(year, month)[1])
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Selecciona un mes y año válidos.")

    # Import at the assembly seam to avoid a cycle when the report router loads
    # this service. Existing builders and their contracts remain untouched.
    from app.api.routes import reports

    report_user = _GlobalReportUser(current_user)
    with db.no_autoflush:
        proposals = db.execute(
            select(Proposal).where(Proposal.proposal_id.in_(selected_ids))
            .order_by(Proposal.proposal_id)
        ).scalars().all()
        if len(proposals) != len(selected_ids):
            raise HTTPException(status_code=422, detail="Una de las propuestas seleccionadas no existe.")

        common = dict(db=db, current_user=report_user, proposal_id=selected_ids,
                      month=month, year=year, employee_id=0)
        if SCHOOL_YEAR_END_MONTH < month < SCHOOL_YEAR_START_MONTH:
            # Keep the four pages without querying grades outside the reporting cycle.
            notes = {"period_notice": "Fuera del período de notas", "residential_chart_rows": []}
        else:
            start_year = year if month >= SCHOOL_YEAR_START_MONTH else year - 1
            school_start = date(start_year, SCHOOL_YEAR_START_MONTH, 1)
            notes = reports._build_notes_context(
                **common, individual_age_as_of=month_end,
                selected_item_ids=_latest_grade_items(selected_ids, school_start, month_end),
            )
            notes["age_as_of"] = month_end
            notes["school_year_start"] = school_start
        named = dict(common, authorized_name=authorized_name)
        contexts = {
            "no_duplicado": reports._build_no_duplicado_context(**named),
            "duplicado": reports._build_no_duplicado_context(**named, duplicated=True),
            "por_programa": reports._build_por_programa_context(**named),
            "embarazo": reports._build_pregnancy_summary_context(**common, workshops_only=True),
            "desercion": reports._build_school_dropout_summary_context(**common),
            "notas": notes,
            "visitas": reports._build_visits_context(**named),
            "adm": reports._build_adm_context(**named),
            "hoja_cotejo": reports._build_hoja_cotejo_context(**common),
        }
        residential_models = db.execute(
            select(Residential).where(Residential.is_active == True)  # noqa: E712
            .order_by(Residential.code, Residential.name)
        ).scalars().all()
        residential_models.sort(key=_official_residential_sort_key)
        residentials = []
        for residential in residential_models:
            # Negative values are existing, collision-free residential tokens.
            scoped = dict(common, employee_id=-residential.residential_id)
            scoped_named = dict(scoped, authorized_name=authorized_name)
            residentials.append({
                "residential": residential,
                "residential_id": residential.residential_id,
                "residential_name": residential.name,
                "no_duplicado": reports._build_no_duplicado_context(**scoped_named),
                "duplicado": reports._build_no_duplicado_context(**scoped_named, duplicated=True),
                "bonafide": reports._build_bonafide_context(**scoped),
                "por_programa": reports._build_por_programa_context(**scoped_named),
                "hoja_cotejo": reports._build_hoja_cotejo_context(**scoped),
            })
        admin_contexts = [
            build_hoja_cotejo_admin_context(
                db, proposal_id=proposal.proposal_id, month=month, year=year,
                current_user=report_user, authorized_name=authorized_name,
            )
            for proposal in proposals
        ]
        grade_sites = {row["residential_id"] for row in notes["residential_chart_rows"]}
        coverage = _coverage(db, selected_ids, month, year, grade_sites)
        supplemental = build_supplemental_data(
            db, report_user, selected_ids, month, year, residentials,
        )
        recruitment = build_recruitment_data(db, report_user, selected_ids, month, year)
        admin_contexts = consolidate_extension_checklists(
            db, report_user, proposals, admin_contexts, recruitment, contexts["hoja_cotejo"], month, year,
        )
        visit_certification = _visit_certification(db, selected_ids, month, year, residentials)

    hoja = contexts["hoja_cotejo"]
    return {
        "proposals": proposals,
        "selected_proposal_ids": selected_ids,
        "month": month,
        "year": year,
        "period_label": contexts["no_duplicado"]["period_label"],
        "authorized_name": contexts["no_duplicado"]["authorized_name"],
        **contexts,
        **supplemental,
        "recruitment": recruitment,
        "residentials": residentials,
        "visit_certification": visit_certification,
        "hoja_cotejo_admin": admin_contexts,
        "total_contact_hours": hoja["total_contact_hours"],
        "program_hours": [
            {"program_code": block["program"].code,
             "program_display_name": block["program_display_name"],
             "contact_hours": block["program_contact_hours"]}
            for block in hoja["program_blocks"]
        ],
        "coverage": {**coverage, "active_residential_count": len(residentials)},
        "provenance": {
            "metrics": "existing_report_contexts",
            "global_unique": "no_duplicado.total_all",
            "global_duplicates": "duplicado.total_all",
            "program_hours": "hoja_cotejo.program_blocks.program_contact_hours",
            "total_contact_hours": "hoja_cotejo.total_contact_hours",
            "visit_certification": "confirmed_attendance_for_approved_visit_codes",
            "admin_goals": ("hoja_cotejo_admin_with_shared_extension"
                            if any(context.get("selected_proposal_ids") for context in admin_contexts)
                            else "hoja_cotejo_admin_by_proposal"),
        },
    }
