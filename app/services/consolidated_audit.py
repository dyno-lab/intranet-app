"""Independent, read-only checks of the consolidated preview. Never used for PDF generation."""
from __future__ import annotations

from collections import Counter, defaultdict

from sqlalchemy import distinct, extract, func, select

from app.core.auth import require_admin_or_supervisor
from app.models.activity_code import ActivityCode
from app.models.activity_session import ActivitySession as Session
from app.models.attendance import Attendance
from app.services.consolidated_audit_targets import reference_targets
from app.services.report_programs import resolve_effective_program_population_blocks


def _attendance(db, report):
    """Count actual confirmations without demographic filters or participant snapshots."""
    stmt = (
        select(func.count(distinct(Attendance.participant_id)), func.count(Attendance.attendance_id))
        .select_from(Attendance)
        .join(Session, Session.session_id == Attendance.session_id)
        .where(Session.proposal_id.in_(report["selected_proposal_ids"]),
               Session.session_date.between(report["start"], report["end"]),
               Attendance.attended == True)  # noqa: E712
    )
    unique, participations = db.execute(stmt).one()
    grouped = stmt.add_columns(Session.proposal_id).group_by(Session.proposal_id)
    by_id = {pid: count for count, _, pid in db.execute(grouped)}
    proposals = [{"name": p.name, "unique": by_id.get(p.proposal_id, 0)} for p in report["proposals"]]
    year, month = extract("year", Session.session_date), extract("month", Session.session_date)
    monthly = {(y, m): count for count, _, y, m in db.execute(stmt.add_columns(year, month).group_by(year, month))}
    return unique, participations, proposals, monthly


def _sessions(db, report):
    """One row per session, even for a group session with dozens of people."""
    ids = report["selected_proposal_ids"]
    start, end = report["start"], report["end"]
    memberships = defaultdict(set)
    for pid in ids:
        for block in resolve_effective_program_population_blocks(db, pid):
            for pop in block["population_blocks"]:
                for activity in pop["rows"]:
                    memberships[pid, activity["activity_code_id"]].add(
                        (block["program"].code, pop["population_label"]))

    confirmed = select(Attendance.session_id).where(
        Attendance.session_id == Session.session_id, Attendance.attended == True,  # noqa: E712
    ).exists()
    # EXISTS in WHERE is portable to SQL Server. The second query intentionally
    # counts all sessions (the monthly column also includes sessions with no attendees).
    scope = (Session.proposal_id.in_(ids), Session.session_date <= end)
    attended = select(Session.proposal_id, Session.activity_code_id, Session.session_date,
                      Session.residential_id).where(*scope, confirmed)
    if len(ids) > 1:
        attended = attended.where(Session.session_date >= start)
    cumulative = Counter()
    coverage = defaultdict(set)
    confirmed_in_range = 0
    for pid, activity, day, site in db.execute(attended):
        cumulative[activity] += 1
        confirmed_in_range += int(day >= start)
        if site is None:
            continue
        for group in memberships[pid, activity]:
            coverage[group, "history"].add(site)
            if day >= start:
                coverage[group, "period"].add(site)
                coverage[group, day.replace(day=1)].add(site)

    sessions = (
        select(Session.activity_code_id, Session.session_date, ActivityCode.code)
        .select_from(Session)
        .outerjoin(ActivityCode, ActivityCode.activity_code_id == Session.activity_code_id)
        .where(*scope, Session.session_date >= start)
    )
    monthly, counts, codes = Counter(), Counter(), {}
    for activity, day, code in db.execute(sessions):
        month = day.replace(day=1)
        monthly[month] += 1
        counts[activity, month] += 1
        codes[activity] = code or "Sin código"
    return monthly, counts, cumulative, coverage, codes, sum(monthly.values()) - confirmed_in_range


def _compare(label, actual, reference, *, detail=""):
    difference = None
    if reference is None or actual is None:
        status = "unverified"
    elif isinstance(actual, str) or isinstance(reference, str):
        status = "ok" if actual == reference else "difference"
    else:
        difference = round(actual - reference, 2)
        status = "difference" if difference else "ok"
    return dict(label=label, actual=actual, reference=reference, difference=difference,
                status=status, detail=detail)


def _goal_checks(goal, target, months, counts, cumulative, coverage):
    activity, code = goal["activity_id"], goal["code"]
    detail = goal["description"]
    if goal["recruitment"]:
        group = goal["program"], goal["population"]
        detail += " · " + goal["population"]
        monthly = [len(coverage[group, day]) for day in months]
        period, total = len(coverage[group, "period"]), len(coverage[group, "history"])
    else:
        monthly = [counts[activity, day] for day in months]
        period, total = sum(monthly), cumulative[activity]

    def check(label, actual, reference):
        return _compare(f"{code} · {label}", actual, reference, detail=detail)

    yield check("Rango elegido", goal["period_count"], period)
    yield check("Acumulado", goal["cumulative"], total)
    # Always show the monthly column printed at closing, plus any earlier discrepancies.
    for i, day in enumerate(months):
        if i == len(months) - 1 or goal["counts"][i] != monthly[i]:
            yield check(f"Mes {day:%m/%Y}", goal["counts"][i], monthly[i])
    if goal["as_needed"] or target["as_needed"]:
        yield check("Frecuencia", "Según necesidad" if goal["as_needed"] else "Numérica",
                    "Según necesidad" if target["as_needed"] else "Numérica")
    else:
        yield check("Meta mensual", goal["monthly_target"], target["monthly_target"])
        yield check("Meta del período", goal["period_target"], target["period_target"])


def build_audit(db, current_user, report):
    """Compare a server-built preview against the same scope, without writing any data."""
    require_admin_or_supervisor(current_user)
    with db.no_autoflush:
        unique, participations, proposals, by_month = _attendance(db, report)
        monthly, counts, cumulative, coverage, codes, empty = _sessions(db, report)
        targets = reference_targets(db, report)
    rows = [
        _compare("No duplicados", report["no_duplicado"]["total_all"], unique),
        _compare("Participaciones", report["duplicado"]["total_all"], participations),
        _compare("Actividades", report["activities"], sum(monthly.values())),
    ]
    for day, item in zip(report["months"], report["monthly"], strict=True):
        rows.append(_compare(f"No duplicados · {day:%m/%Y}", item["unique"],
                             by_month.get((day.year, day.month), 0)))
        rows.append(_compare(f"Actividades · {day:%m/%Y}", item["activities"], monthly[day]))
    coverage_warnings = []
    for goal in report["goals"]:
        key = goal["activity_id"], goal["code"].strip().casefold()
        rows.extend(_goal_checks(goal, targets[key], report["months"], counts, cumulative, coverage))
        target = targets[key]["period_target"]
        if goal["recruitment"] and target is not None and target > len(report["sites"]):
            coverage_warnings.append({"code": goal["code"], "target": target})
        codes.pop(goal["activity_id"], None)
    for activity, code in sorted(codes.items(), key=lambda pair: pair[1]):
        rows.append(_compare(f"{code} · Sin fila de cotejo", None,
                             sum(counts[activity, m] for m in report["months"]),
                             detail="Sesiones registradas sin fila correspondiente. Revisa la asignación al programa."))
    totals = Counter(row["status"] for row in rows)
    return {
        "rows": rows, "differences": totals["difference"], "unverified": totals["unverified"],
        "matches": totals["ok"], "proposals": proposals, "without_attendance": empty,
        "unique": unique, "overlap": sum(p["unique"] for p in proposals) - unique,
        "coverage_warnings": coverage_warnings,
    }
