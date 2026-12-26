"""Read-only, whole-month service reports. The agency's monthly assembler stays separate."""
from __future__ import annotations

import re
from calendar import monthrange
from datetime import date

from fastapi import HTTPException
from sqlalchemy import and_, extract, func, select

from app.core.auth import require_admin_or_supervisor
from app.models.activity_session import ActivitySession
from app.models.attendance import Attendance
from app.models.participant import Participant
from app.models.person import Person
from app.models.pregnancy_report import PregnancyReport
from app.models.proposal import Proposal
from app.models.proposal_participant import ProposalParticipant
from app.models.residential import Residential
from app.models.school_dropout_report import SchoolDropoutReport
from app.models.visit_report import VisitReport
from app.services.consolidado_mensual_service import _official_residential_sort_key
from app.services.full_monthly_report_data import _GlobalReportUser
from app.services.full_monthly_report_supplemental_data import _population_counts
from app.services.full_monthly_report_targets import PROPOSAL_TARGETS, configured_targets
from app.services.participant_residency import session_snapshot_join


def _month(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:20[0-9]{2}|2100)-(?:0[1-9]|1[0-2])", value):
        raise HTTPException(422, "Selecciona un mes inicial y uno final válidos.")
    return date.fromisoformat(value + "-01")


def catalogue(db):
    from app.services.consolidated_proposals import proposal_groups

    proposals = db.scalars(select(Proposal).order_by(Proposal.code)).all()
    return proposals, proposal_groups(db, proposals)


def _contracts(chosen, first, last, values):
    if len(chosen) == 1:
        return {}

    def length(a, b):
        return (b.year - a.year) * 12 + b.month - a.month + 1

    contracts = {}
    for proposal in chosen:
        key = proposal.proposal_id
        try:
            begin = _month(values.get(f"contract_start_{key}"))
            finish = _month(values.get(f"contract_end_{key}"))
        except HTTPException as exc:
            raise HTTPException(422, f"Indica los meses de inicio y fin del contrato de {proposal.name}.") from exc
        if finish < begin:
            raise HTTPException(422, f"El fin del contrato de {proposal.name} es anterior a su inicio.")
        overlap = length(max(first, begin), min(last, finish))
        if overlap < 1:
            raise HTTPException(422, f"El contrato de {proposal.name} no coincide con los meses seleccionados.")
        contracts[key] = {"start": begin, "end": finish, "included": overlap, "duration": length(begin, finish)}
    return contracts


def select_period(db, ids, start, end, *, options=None, values=None):
    """Validate server-side on both preview and PDF, including finalized proposals."""
    from app.services.consolidated_proposals import validate_proposals

    first, last = _month(start), _month(end)
    if last < first:
        raise HTTPException(422, "El mes final debe ser igual o posterior al inicial.")
    try:
        selected = {int(i) for i in ids}
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "Selecciona propuestas válidas.") from exc
    if not 1 <= len(selected) <= 50 or min(selected) <= 0:
        raise HTTPException(422, "Selecciona entre una y 50 propuestas.")
    proposals, groups = options if options is not None else catalogue(db)
    chosen = [p for p in proposals if p.proposal_id in selected]
    if len(chosen) != len(selected):
        raise HTTPException(422, "Una de las propuestas seleccionadas no existe.")
    validate_proposals(db, chosen)
    contracts = _contracts(chosen, first, last, values or {})
    # A copied plan inherits its reference frequencies, never its parent's sessions.
    roots = {groups[p.proposal_id] for p in chosen}
    plan = [p for p in proposals if p.proposal_id in roots and
            (p.code.strip(), p.name.strip()) in PROPOSAL_TARGETS]
    sites = sorted(db.scalars(select(Residential).where(Residential.is_active == True)).all(),  # noqa: E712
                   key=_official_residential_sort_key)
    months = [date(n // 12, n % 12 + 1, 1) for n in range(
        first.year * 12 + first.month - 1, last.year * 12 + last.month)]
    return {
        "start": first, "end": last.replace(day=monthrange(last.year, last.month)[1]), "contracts": contracts,
        "months": months, "proposals": chosen, "sites": sites,
        "selected_proposal_ids": [p.proposal_id for p in chosen],
        "institutional_plan": bool(plan), "plan": plan or chosen,
        "fixed_targets": configured_targets(plan or chosen, sites)["targets"],
    }


def _contexts(db, user, data):
    return dict(db=db, current_user=_GlobalReportUser(user), proposal_id=data["selected_proposal_ids"],
                month=None, year=None, period_type="custom", start_date=data["start"],
                end_date=data["end"], employee_id=0)


def _monthly(db, user, data):
    from app.api.routes import reports

    ids = data["selected_proposal_ids"]
    year, month = (extract(part, ActivitySession.session_date) for part in ("year", "month"))
    sessions = {(y, m): count for y, m, count in db.execute(
        select(year, month, func.count(ActivitySession.session_id))
        .where(ActivitySession.proposal_id.in_(ids), ActivitySession.session_date.between(data["start"], data["end"]))
        .group_by(year, month)
    )}
    names = dict(reports.MONTH_OPTIONS)
    result = []
    for day in data["months"]:
        count = sessions.get((day.year, day.month), 0)
        # Same metric as No Duplicados. Do not sum these unique counts for the period.
        unique = reports._calculate_no_duplicado_metric(
            db, user, ids, day.month, day.year, 0)["total_all"] if count else 0
        result.append({"label": f"{names[day.month]} {day.year}", "short": day.strftime("%m/%Y"),
                       "activities": count, "unique": unique})
    return result


def build_summary(db, current_user, selection, authorized_name=None):
    from app.api.routes import reports
    from app.services.consolidated_goals import build_goals

    require_admin_or_supervisor(current_user)
    common = _contexts(db, current_user, selection)
    with db.no_autoflush:
        goals = build_goals(db, selection["proposals"], selection["start"], selection["end"],
                            selection["months"], len(selection["sites"]),
                            institutional_plan=selection["institutional_plan"], contracts=selection["contracts"] or None)
        unique = reports._build_no_duplicado_context(**common, authorized_name=authorized_name)
        participations = reports._build_no_duplicado_context(**common, duplicated=True, authorized_name=authorized_name)
        monthly = _monthly(db, common["current_user"], selection)
    return {
        **selection, "goals": goals, "monthly": monthly, "period_label": unique["period_label"],
        "no_duplicado": unique, "duplicado": participations,
        "activities": sum(row["activities"] for row in monthly),
        "authorized_name": unique["authorized_name"],
    }


def _target_tables(db, data, common):
    """Regroup the official snapshots into the four narrower age bands on sheet X."""
    from app.api.routes import reports

    ids, start, end = data["selected_proposal_ids"], data["start"], data["end"]
    participants = {"global": {}}
    participants.update({r.residential_id: {} for r in data["sites"]})
    rows = db.execute(
        select(Participant, ProposalParticipant, ActivitySession.residential_id)
        .select_from(Participant)
        .join(Attendance, Attendance.participant_id == Participant.participant_id)
        .join(ActivitySession, ActivitySession.session_id == Attendance.session_id)
        .outerjoin(Person, Person.legacy_participant_id == Participant.participant_id)
        .outerjoin(ProposalParticipant, session_snapshot_join())
        .where(Attendance.attended == True, ActivitySession.proposal_id.in_(ids),  # noqa: E712
               ActivitySession.session_date.between(start, end)).distinct()
    )
    for person, snapshot, site in rows:
        key = (person.participant_id, snapshot.proposal_participant_id if snapshot is not None else None)
        participants["global"][key] = person, snapshot
        if site in participants:
            participants[site][key] = person, snapshot
    data["target_population_rows"] = {
        k: _population_counts(list(rows.values()), ids) for k, rows in participants.items()
    }
    first = db.scalar(
        select(func.min(ActivitySession.session_date))
        .join(Attendance, Attendance.session_id == ActivitySession.session_id)
        .where(ActivitySession.proposal_id.in_(ids), Attendance.attended == True,  # noqa: E712
               ActivitySession.session_date <= end)
    )
    def cumulative(site_id, context):
        if first is None or first >= start:
            return context["total_all"]
        query = dict(common, start_date=first, employee_id=-site_id if site_id else 0)
        return reports._calculate_no_duplicado_metric(**query)["total_all"]

    data["target_cumulative"] = {
        "total_all": cumulative(None, data["no_duplicado"]),
        "by_residential": {row["residential_id"]: cumulative(row["residential_id"], row["no_duplicado"])
                           for row in data["residentials"]},
        "period_label": f"{first:%d/%m/%Y} al {end:%d/%m/%Y}" if first else f"Sin asistencias al {end:%d/%m/%Y}",
    }


def _letter_coverage(db, data):
    """Reach is the union of session sites with confirmed attendance in the range."""
    ids = data["selected_proposal_ids"]
    rows = db.execute(
        select(ActivitySession.residential_id, func.count(Attendance.attendance_id))
        .outerjoin(Attendance, and_(Attendance.session_id == ActivitySession.session_id,
                                    Attendance.attended == True))  # noqa: E712
        .where(ActivitySession.proposal_id.in_(ids), ActivitySession.session_date.between(data["start"], data["end"]))
        .group_by(ActivitySession.residential_id)
    ).all()
    reached = {site for site, n in rows if n and site is not None}
    all_sites = {site for site, _ in rows}
    all_sites.update(row["residential_id"] for row in data["notas"]["residential_chart_rows"])
    start, end = data["start"], data["end"]
    for report in (PregnancyReport, SchoolDropoutReport, VisitReport):
        period = report.report_year * 100 + report.report_month
        all_sites.update(db.scalars(select(report.residential_id).where(
            report.proposal_id.in_(ids), period.between(start.year * 100 + start.month, end.year * 100 + end.month)
        ).distinct()))
    inactive = [site for site in db.scalars(select(Residential).where(Residential.is_active == False)  # noqa: E712
                                             .order_by(Residential.code)) if site.residential_id in all_sites]
    data["coverage"] = {
        "has_unassigned_data": None in all_sites,
        "inactive_residentials_with_data": [{"residential_name": site.name} for site in inactive],
    }
    names = {site.residential_id: site.name for site in [*data["sites"], *inactive]}
    data["recruitment"] = {
        "monthly_residential_ids": sorted(reached),
        "residential_names": {site: names.get(site, str(site)) for site in reached},
        "groups": {(row["program"], row["population"]): {
            "monthly_count": row["period_count"], "cumulative_count": row["cumulative"]
        } for row in data["goals"] if row["recruitment"]},
    }


def build_details(db, current_user, data, authorized_name):
    """Expand a freshly computed summary only for the PDF, never from browser totals."""
    from app.api.routes import reports
    from app.services.consolidated_sections import build_sections

    require_admin_or_supervisor(current_user)
    common = _contexts(db, current_user, data)
    with db.no_autoflush:
        data.update(build_sections(db, common["current_user"], data["selected_proposal_ids"],
                                   data["start"], data["end"], data["months"], authorized_name, data["sites"]))
        data["por_programa"] = reports._build_por_programa_context(**common, authorized_name=authorized_name)
        data["hoja_cotejo"] = reports._build_hoja_cotejo_context(**common)
        data["total_contact_hours"] = data["hoja_cotejo"]["total_contact_hours"]
        _letter_coverage(db, data)
        data["residentials"] = []
        for site in data["sites"]:
            scoped = dict(common, employee_id=-site.residential_id)
            named = dict(scoped, authorized_name=authorized_name)
            data["residentials"].append({
                "residential_id": site.residential_id, "residential_name": site.name, "residential": site,
                "no_duplicado": reports._build_no_duplicado_context(**named),
                "duplicado": reports._build_no_duplicado_context(**named, duplicated=True),
                "bonafide": reports._build_bonafide_context(**scoped),
                "por_programa": reports._build_por_programa_context(**named),
                "hoja_cotejo": reports._build_hoja_cotejo_context(**scoped),
            })
        _target_tables(db, data, common)
    return data
