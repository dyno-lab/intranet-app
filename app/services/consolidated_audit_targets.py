"""Independent target checks for the consolidated report's activity rows."""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.activity_productivity_goal import ActivityProductivityGoal as Goal
from app.models.activity_session import ActivitySession
from app.models.attendance import Attendance
from app.models.residential import Residential
from app.services.consolidated_policy import SHARED_RECRUITMENT_CODES
from app.services.full_monthly_report_checklist_goals import AS_NEEDED, FIXED_TARGETS
from app.services.full_monthly_report_targets import PROPOSAL_TARGETS


def _month(day):
    return day.year * 12 + day.month


def _coverage(db, report, ids):
    """Rebuild calendar coverage from dates alone, including both endpoints."""
    end = report["end"]
    if len(ids) == 1:
        confirmed = select(Attendance.session_id).where(
            Attendance.session_id == ActivitySession.session_id,
            Attendance.attended == True,  # noqa: E712
        ).exists()
        first = db.scalar(select(func.min(ActivitySession.session_date)).where(
            ActivitySession.proposal_id == ids[0], ActivitySession.session_date <= end, confirmed,
        ))
        return {ids[0]: Fraction(1)}, _month(end) - _month(first or end) + 1

    requested = set(range(_month(report["start"]), _month(end) + 1))
    fractions, covered = {}, set()
    for proposal_id in ids:
        contract = report["contracts"][proposal_id]
        term = range(_month(contract["start"]), _month(contract["end"]) + 1)
        included = requested.intersection(term)
        if not included:
            raise HTTPException(422, "El contrato no cubre ningún mes del período que se audita.")
        covered.update(included)
        fractions[proposal_id] = Fraction(len(included), len(term))
    return fractions, len(covered)


def _result(monthly=None, period=None, *, as_needed=False):
    # Round only after adding the exact contract contributions.
    if period is not None:
        hundredths = round(period * 100)
        period = hundredths // 100 if hundredths % 100 == 0 else hundredths / 100
    return {"monthly_target": monthly, "period_target": period, "as_needed": as_needed}


def _configured(code, entries, fractions, months, site_count):
    if not entries:
        return _result()
    if len(set(entries.values())) != 1:
        raise HTTPException(422, f"La actividad {code} tiene metas incompatibles entre las propuestas auditadas.")
    kind, value, period = next(iter(entries.values()))
    if kind == "per_residential_min_1":
        return _result(as_needed=True)
    if kind == "per_residential_fixed":
        monthly = (value or 0) * site_count
    elif kind == "global_fixed":
        monthly = value or 0
    elif kind == "per_residential_period_fixed":
        monthly = period = period or value or 0
    else:
        return _result()

    # Only proposals with an active obligation contribute to this activity.
    if period:
        return _result(monthly, sum(period * fractions[pid] for pid in entries))
    return _result(monthly, monthly * months)


def reference_targets(db, report):
    """Use the report only for selected scope, validated plan and row identities.

    Recruitment may have no activity ID. Its printed code can still carry
    an approved frequency. Outside that plan it needs an actual database goal.
    """
    keys = [(row["activity_id"], row["code"].strip().casefold()) for row in report["goals"]]
    if not keys:
        return {}
    ids = list(dict.fromkeys(report["selected_proposal_ids"]))
    plan = report.get("plan") or report.get("proposals", ())
    institutional = report.get("institutional_plan") or any(
        (proposal.code.strip(), proposal.name.strip()) in PROPOSAL_TARGETS for proposal in plan
    )
    configured = defaultdict(dict)
    with db.no_autoflush:
        fractions, months = _coverage(db, report, ids)
        stmt = select(Goal.activity_code_id, Goal.proposal_id, Goal.goal_type,
                      Goal.goal_value, Goal.period_goal_value).where(
            Goal.proposal_id.in_(ids), Goal.is_active == True,  # noqa: E712
        )
        for activity, proposal, kind, value, period in db.execute(stmt):
            configured[activity][proposal] = (kind, value, period)
        site_count = max(1, db.scalar(select(func.count(Residential.residential_id)).where(
            Residential.is_active == True,  # noqa: E712
        )))

    result = {}
    for activity_id, code in keys:
        if institutional and code in FIXED_TARGETS:
            monthly, period = FIXED_TARGETS[code]
            multiplier = 1 if code in SHARED_RECRUITMENT_CODES else sum(fractions.values())
            target = _result(monthly, period * multiplier)
        elif institutional and code in AS_NEEDED:
            target = _result(as_needed=True)
        else:
            target = _configured(code, configured.get(activity_id), fractions, months, site_count)
        result[activity_id, code] = target
    return result
