"""Read-only comparison of a Faro plan with confirmed sessions at each site."""
import re
import unicodedata
from calendar import monthrange
from collections import defaultdict
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.residential_scope import has_global_residential_access
from app.models.activity_code import ActivityCode
from app.models.activity_session import ActivitySession
from app.models.attendance import Attendance
from app.models.employee import Employee
from app.models.residential import Residential
from app.models.user import User

# The operational catalog splits arts and sports into A and B (as in the checklist).
_SPLIT_CODES = {"3.c.31": {"3.a.31", "3.b.31"}, "4.d.11": {"4.a.11", "4.b.11"}}
# The supplied plan names the five towns in the titles of its 2B 2 visits.
# Look for whole names so an edited separator or a time does not change the scope.
_VISIT_TOWNS = re.compile(r"\b(?:mayaguez|salinas|guayama|ponce|juana diaz)\b")


def _plain(value):
    text = " ".join(value.casefold().split())
    return "".join(c for c in unicodedata.normalize("NFD", text)
                   if not unicodedata.combining(c))


def activity_options(label: str) -> list[set[str]]:
    """Expand planning shorthand without matching prefixes or guessing unknown codes."""
    service = None
    options = []
    for part in re.split(r"[/,+]", label.casefold()):
        match = re.fullmatch(r"(?:(1a|2b|3c|4d)\s+)?(\d+)(?:\.?([a-z]))?", part.strip())
        if not match:
            return []
        service = match[1] or service
        if not service:
            return []
        number, suffix = match[2], match[3]
        code = f"{service[0]}.{service[1]}.{number}"
        if suffix:
            options.append({f"{code}.{suffix}", f"{service[0]}.{suffix}.{number}"})
        else:
            options.append({code} | _SPLIT_CODES.get(code, set()))
    return options


def _confirmed_sessions(db, site_ids, start, end):
    by_site = defaultdict(list)
    if not site_ids or start > end:
        return by_site
    attended = select(1).select_from(Attendance).where(
        Attendance.session_id == ActivitySession.session_id,
        Attendance.attended == True,  # noqa: E712
        or_(Attendance.participant_id.is_not(None), Attendance.proposal_participant_id.is_not(None)),
    ).exists()
    statement = (
        select(ActivitySession.residential_id, ActivitySession.session_id, ActivitySession.session_date,
               ActivitySession.activity_code_id, ActivitySession.control_number,
               Employee.full_name.label("employee"), User.username.label("registered_by"))
        .select_from(ActivitySession)
        .outerjoin(Employee, Employee.employee_id == ActivitySession.employee_id)
        .outerjoin(User, User.user_id == ActivitySession.created_by_user_id)
        .where(ActivitySession.residential_id.in_(site_ids),
               ActivitySession.session_date.between(start, end), attended)
        .order_by(ActivitySession.session_date, ActivitySession.session_id)
    )
    for session in db.execute(statement):
        by_site[session.residential_id].append(session)
    return by_site


def _match(entries, sessions):
    """One session per planned entry. Prefer the same date, then the nearest free date.

    Reassign only when required to satisfy another entry with overlapping alternatives.
    """
    candidates = []
    for entry in entries:
        days = {i: abs(s.session_date.day - entry["day"]) for i, s in enumerate(sessions)
                if s.activity_code_id in entry["ids"]}
        candidates.append(sorted(days, key=days.get))
    owner = {}

    def assign(i, seen, same_day):
        occupied = []
        for j in candidates[i]:
            if same_day and sessions[j].session_date.day != entries[i]["day"]:
                break
            if j in seen:
                continue
            if j not in owner:
                owner[j] = i
                return True
            occupied.append(j)
        for j in occupied:
            if j not in seen:
                seen.add(j)
                if assign(owner[j], seen, same_day):
                    owner[j] = i
                    return True
        return False

    def priority(i):
        nearest = abs(sessions[candidates[i][0]].session_date.day - entries[i]["day"])
        return nearest, len(candidates[i]), i

    for same_day in (True, False):
        remaining = set(range(len(entries))) - set(owner.values())
        for i in sorted((k for k in remaining if candidates[k]), key=priority):
            if len(owner) == len(sessions):
                break
            assign(i, set(), same_day)
    return {i: sessions[j] for j, i in owner.items()}


def _site_progress(site, entries, sessions, catalog, unknown):
    town = _plain(site.municipality)
    applicable = [e for e in entries if not e["towns"] or town in e["towns"]]
    matched = _match(applicable, sessions)
    details = []
    other_date = 0
    for i, entry in enumerate(applicable):
        session = matched.get(i)
        moved = session is not None and session.session_date.day != entry["day"]
        other_date += int(moved)
        details.append({"event": entry, "session": session, "moved": moved,
                        "actual_code": catalog[session.activity_code_id] if session else None})
    done, total = len(matched), len(applicable)
    return {
        "name": site.name, "municipality": site.municipality, "details": details,
        "done": done, "total": total, "other_date": other_date, "pending": total - done,
        "percent": round(100 * done / total, 1) if total else None,
        "complete": bool(total and total == done and not unknown),
    }


def monthly_progress(db: Session, user: User, year: int, month: int, plan: dict, *, today: date):
    start = date(year, month, 1)
    last = date(year, month, monthrange(year, month)[1])
    end = min(last, today)
    sites_query = select(Residential).where(Residential.is_active == True)  # noqa: E712
    if not has_global_residential_access(user):
        sites_query = sites_query.where(Residential.residential_id == getattr(user, "_active_residential_id", None))
    sites = db.scalars(sites_query.order_by(Residential.name, Residential.residential_id)).all()
    # Historical sessions may refer to a code now inactive. Do not use today's proposal.
    catalog = dict(db.execute(select(ActivityCode.activity_code_id, ActivityCode.code)).all())
    ids = defaultdict(set)
    for key, code in catalog.items():
        ids[code.strip().casefold()].add(key)
    entries, unknown = [], []
    upcoming = 0
    for event in plan["events"]:
        if event["kind"] != "activity":
            continue
        if date(year, month, event["day"]) > end:
            upcoming += 1
            continue
        selected = event.get("activity_code_id")
        if selected is not None:
            candidates = {selected} if selected in catalog else set()
            codes = {catalog[selected].strip().casefold()} if candidates else set()
        else:
            codes = set().union(*activity_options(event["code"]))
            candidates = set().union(*(ids[c] for c in codes))
        if not candidates:
            unknown.append(event)
            continue
        towns = set(_VISIT_TOWNS.findall(_plain(event["name"]))) if codes == {"2.b.2"} else None
        entries.append({**event, "ids": candidates, "towns": towns})
    by_site = _confirmed_sessions(db, [s.residential_id for s in sites], start, end) if entries else {}
    rows = [_site_progress(s, entries, by_site.get(s.residential_id, []), catalog, unknown) for s in sites]
    return {
        "rows": rows, "unknown": unknown, "upcoming": upcoming, "closed": today > last,
        "cutoff": end if end >= start else None, "targeted": any(e["towns"] for e in entries),
        "complete": sum(r["complete"] for r in rows), "with_pending": sum(r["pending"] > 0 for r in rows),
        "done": sum(r["done"] for r in rows), "total": sum(r["total"] for r in rows),
        "other_date": sum(r["other_date"] for r in rows),
    }
