"""Monthly execution and proposal-period goals for Informe Consolidado only."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from fractions import Fraction

from fastapi import HTTPException
from sqlalchemy import and_, distinct, extract, func, select

from app.helpers.sql_batches import query_rows_by_id_batches
from app.models.activity_code import ActivityCode
from app.models.activity_productivity_goal import ActivityProductivityGoal as Goal
from app.models.activity_session import ActivitySession
from app.models.attendance import Attendance
from app.models.proposal_activity_code import ProposalActivityCode
from app.models.proposal_population_group import ProposalPopulationGroup as Group
from app.models.proposal_report_program import ProposalReportProgram as Program
from app.models.proposal_report_program_activity import ProposalReportProgramActivity as LegacyActivity
from app.models.proposal_report_program_activity_code import ProposalReportProgramActivityCode as LegacyCode
from app.models.proposal_report_program_population import ProposalReportProgramPopulation as Population
from app.models.proposal_report_program_population_activity_code import (
    ProposalReportProgramPopulationActivityCode as PopulationCode,
)
from app.services.consolidated_policy import SHARED_RECRUITMENT_CODES
from app.services.full_monthly_report_checklist_goals import AS_NEEDED, FIXED_TARGETS, reference_plan_multiplier
from app.services.full_monthly_report_recruitment import recruitment_code
from app.services.hoja_cotejo_admin_service import _inclusive_months, _target_for_goal


def _structure(db, proposal_ids):
    """Batch the checklist's population-first mappings, retaining proposal ownership."""
    code_id = func.coalesce(PopulationCode.activity_code_id, LegacyCode.activity_code_id)
    group_id = func.coalesce(Population.population_group_id, Program.population_group_id)
    assigned = select(ProposalActivityCode.activity_code_id).where(
        ProposalActivityCode.proposal_id == Program.proposal_id,
        ProposalActivityCode.activity_code_id == ActivityCode.activity_code_id,
        ProposalActivityCode.is_active == True,  # noqa: E712
    ).exists()
    stmt = (
        select(Program.proposal_id, Program.code, Group.label, ActivityCode.activity_code_id,
               ActivityCode.code, ActivityCode.description)
        .select_from(Program)
        .outerjoin(Population, and_(Population.program_id == Program.program_id,
                                    Population.is_active == True))  # noqa: E712
        .outerjoin(PopulationCode, PopulationCode.program_population_id == Population.program_population_id)
        .outerjoin(LegacyActivity, and_(LegacyActivity.program_id == Program.program_id,
                                       Population.program_population_id.is_(None)))
        .outerjoin(LegacyCode, LegacyCode.program_activity_id == LegacyActivity.program_activity_id)
        .outerjoin(Group, and_(Group.population_group_id == group_id, Group.proposal_id == Program.proposal_id))
        .outerjoin(ActivityCode, and_(ActivityCode.activity_code_id == code_id,
                                      (ActivityCode.proposal_id == Program.proposal_id) | assigned))
        .where(Program.is_active == True)  # noqa: E712
        .order_by(Program.sort_order, Program.code, Population.sort_order, Population.program_population_id,
                  ActivityCode.activity_code_id)
    )
    groups, memberships = defaultdict(dict), defaultdict(set)
    for proposal, program, label, activity, code, description in query_rows_by_id_batches(
        db, stmt, Program.proposal_id, proposal_ids
    ):
        key = (program, label or "Sin clasificación")
        members = groups[key]
        if activity is not None:
            members[activity] = (code, description or "")
            memberships[proposal, activity].add(key)

    goals = defaultdict(list)
    stmt = (select(Goal, ActivityCode.code, ActivityCode.description)
            .join(ActivityCode, ActivityCode.activity_code_id == Goal.activity_code_id)
            .where(Goal.is_active == True).order_by(ActivityCode.code, Goal.proposal_id))  # noqa: E712
    mapped = {activity for members in groups.values() for activity in members}
    for goal, code, description in query_rows_by_id_batches(db, stmt, Goal.proposal_id, proposal_ids):
        goals[goal.activity_code_id].append(goal)
        if goal.activity_code_id not in mapped and goal.goal_type != "none":
            groups["Sin programa", ""][goal.activity_code_id] = (code, description or "")
    return groups, memberships, goals


def _execution(db, proposal_ids, start, end, memberships, *, include_history):
    # Monthly sessions include those without attendance. Only sessions with
    # at least one confirmed attendee contribute to history and recruitment.
    year, month = extract("year", ActivitySession.session_date), extract("month", ActivitySession.session_date)
    keys = (ActivitySession.proposal_id, ActivitySession.activity_code_id, ActivitySession.residential_id,
            year, month)
    stmt = (select(*keys, func.count(distinct(ActivitySession.session_id)),
                   func.count(distinct(Attendance.session_id)), func.count(Attendance.attendance_id))
            .select_from(ActivitySession)
            .outerjoin(Attendance, and_(Attendance.session_id == ActivitySession.session_id,
                                        Attendance.attended == True))  # noqa: E712
            .where(ActivitySession.session_date <= end)
            .group_by(*keys))
    if not include_history:
        stmt = stmt.where(ActivitySession.session_date >= start)
    counts, participations, confirmed_counts = Counter(), Counter(), Counter()
    sites = defaultdict(set)
    first = None
    for proposal, activity, site, y, m, sessions, confirmed, present in query_rows_by_id_batches(
        db, stmt, ActivitySession.proposal_id, proposal_ids
    ):
        current = date(y, m, 1)
        if current >= start:
            counts[activity, current] += sessions
            participations[activity, current] += present
        if not confirmed:
            continue
        first = min(first, current) if first else current
        confirmed_counts[activity] += confirmed
        if site is not None:
            for key in memberships.get((proposal, activity), ()):
                sites[key, current if current >= start else None].add(site)
    return counts, participations, confirmed_counts, sites, first


def _prorate(obligations, shares):
    # Retain exact contract fractions until the total has been computed.
    total = sum(value * shares[proposal_id] for proposal_id, value in obligations)
    rounded = round(total, 2)
    return int(rounded) if rounded.denominator == 1 else float(rounded)


def _targets(code, goals, institutional, shares, residential_count, elapsed):
    normalized = code.strip().casefold()
    if institutional and normalized in FIXED_TARGETS:
        monthly, period = FIXED_TARGETS[normalized]
        if normalized in SHARED_RECRUITMENT_CODES:
            return monthly, period, False
        return monthly, _prorate(((pid, period) for pid in shares), shares), False
    if institutional and normalized in AS_NEEDED:
        return None, None, True

    signatures = {(goal.goal_type, goal.goal_value, goal.period_goal_value) for goal in goals}
    if len(signatures) > 1:
        raise HTTPException(422, f"La actividad {code} tiene metas diferentes entre las propuestas "
                            "seleccionadas. Revisa el tipo de meta y los valores del mes y del período.")
    if not goals or goals[0].goal_type == "none":
        return None, None, False
    if goals[0].goal_type == "per_residential_min_1":
        return None, None, True
    monthly = _target_for_goal(goals[0], max(residential_count, 1))
    if goals[0].period_goal_value or goals[0].goal_type == "per_residential_period_fixed":
        obligations = ((goal.proposal_id, goal.period_goal_value or goal.goal_value or 0) for goal in goals)
        period = _prorate(obligations, shares)
    else:
        period = monthly * elapsed if monthly is not None else None
    return monthly, period, False


def _percent(value, target, as_needed):
    if as_needed:
        return 100 if value else 0
    return round(100 * value / target, 2) if target else None


def build_goals(db, proposals, start, end, months, residential_count, *, institutional_plan=False, contracts=None):
    """One shared monthly frequency and additive full-period obligations.

    Proposals belong to a validated family. The caller supplies its institutional
    lineage for copies. Contract selections use confirmed execution within
    the requested months. Without contracts, history runs through the cutoff.
    """
    selected = {p.proposal_id: p for p in proposals}
    institutional = institutional_plan or any(
        reference_plan_multiplier({"proposal": p, "selected_proposal_id": p.proposal_id})
        for p in selected.values()
    )
    with db.no_autoflush:
        groups, memberships, goals = _structure(db, selected)
        counts, participations, confirmed, sites, first = _execution(
            db, selected, start, end, memberships, include_history=not contracts,
        )
    if contracts:
        shares = {pid: Fraction(contracts[pid]["included"], contracts[pid]["duration"]) for pid in selected}
        elapsed = len({month for month in months
                       if any(contracts[pid]["start"] <= month <= contracts[pid]["end"] for pid in selected)})
    else:
        shares = {pid: Fraction(1) for pid in selected}
        elapsed = _inclusive_months(first, end)

    rows = []
    seen = set()
    for key, members in groups.items():
        program, label = key
        recruitment = recruitment_code(program, label, ({"activity_code": code} for code, _ in members.values()))
        original = next((i for i, (code, _) in members.items() if code.strip().casefold() == recruitment), None)
        activities = []
        if recruitment:
            activities.append((original, recruitment, "Reclutamiento de grupos", True))
        activities.extend((i, code, description, False) for i, (code, description) in members.items() if i != original)
        for activity, code, description, is_recruitment in activities:
            if is_recruitment:
                monthly_sites = [sites.get((key, month), ()) for month in months]
                monthly_counts = [len(values) for values in monthly_sites]
                reached = set().union(*monthly_sites)
                period_count = len(reached)
                reached.update(sites.get((key, None), ()))
                executed = len(reached)
            else:
                if activity in seen:
                    continue
                seen.add(activity)
                monthly_counts = [counts[activity, month] for month in months]
                period_count = sum(monthly_counts)
                executed = confirmed[activity]
            monthly, period, as_needed = _targets(
                code, goals.get(activity, []), institutional, shares, residential_count, elapsed,
            )
            rows.append({
                "activity_id": activity, "code": code, "description": description, "program": program, "population": label,
                "recruitment": is_recruitment, "monthly_target": monthly, "period_target": period,
                "as_needed": as_needed, "counts": monthly_counts,
                "period_count": period_count, "cumulative": executed,
                "participations": [participations[activity, month] for month in months],
                "monthly_percentages": [_percent(value, monthly, as_needed) for value in monthly_counts],
                "period_percent": _percent(executed, period, as_needed),
            })
    return rows
