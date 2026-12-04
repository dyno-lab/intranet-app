"""Read-only registration dashboard and roster, always scoped to visible programs."""
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select

from app.models.community import CPFiscalYear, CPParticipant, CPParticipantProgram, CPProgram
from app.models.community_catalog import CPProfileField, CPProfileValue
from app.models.community_fiscal import CPFiscalEnrollment, CPFiscalParticipant, CPFiscalState, CPEnrollmentPeriod
from app.services.community_fiscal import build_participant_snapshot, comparable_snapshot
from app.services.community_identity import linked_participant_ids


AGE_RANGES = (
    {"value": "lt5", "label": "0–5 años", "min": 0, "max": 5},
    {"value": "6_7", "label": "6–7 años", "min": 6, "max": 7},
    {"value": "8_10", "label": "8–10 años", "min": 8, "max": 10},
    {"value": "11_15", "label": "11–15 años", "min": 11, "max": 15},
    {"value": "16_21", "label": "16–21 años", "min": 16, "max": 21},
    {"value": "22_59", "label": "22–59 años", "min": 22, "max": 59},
    {"value": "60_plus", "label": "60 años en adelante", "min": 60, "max": None},
)


def participant_query(context):
    return select(CPParticipant).where(select(CPParticipantProgram.participant_id).where(
        CPParticipantProgram.participant_id == CPParticipant.participant_id,
        CPParticipantProgram.program_id.in_(context.visible_program_ids),
    ).exists())


def participant_search(term):
    """Match all words across identity fields, escaping percent and underscore."""
    fields = (CPParticipant.expediente_num, CPParticipant.nombre,
              CPParticipant.apellido_paterno, CPParticipant.apellido_materno)
    return and_(*[or_(*[field.icontains(word, autoescape=True) for field in fields])
                  for word in term.split()])


def _integer(params, key, default=None, minimum=0, maximum=130):
    raw = params.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise HTTPException(422, f"El filtro {key} debe ser un número entero.")
    if not minimum <= value <= maximum:
        raise HTTPException(422, f"El filtro {key} está fuera del rango permitido.")
    return value


def roster_filters(params, context):
    program_id = _integer(params, "program_id", minimum=1, maximum=2147483647)
    if program_id is not None and program_id not in context.visible_program_ids:
        raise HTTPException(403, "Programa no autorizado para la selección actual de Comunidad.")
    age_range = params.get("age_range", "").strip()
    selected = next((row for row in AGE_RANGES if row["value"] == age_range), None)
    if age_range and selected is None:
        raise HTTPException(422, "Rango de edad no válido.")
    age_min = _integer(params, "age_min", default=selected["min"] if selected else None)
    age_max = _integer(params, "age_max", default=selected["max"] if selected else None)
    if age_min is not None and age_max is not None and age_min > age_max:
        raise HTTPException(422, "La edad desde no puede ser mayor que la edad hasta.")
    return {"q": params.get("q", "").strip()[:150],
            "expediente_num": params.get("expediente_num", "").strip().upper()[:80],
            "program_id": program_id, "age_range": age_range, "age_min": age_min, "age_max": age_max,
            "per_page": _integer(params, "per_page", default=25, minimum=1, maximum=100)}


def filtered_query(context, filters, *, today=None):
    query = participant_query(context)
    if filters["program_id"] is not None:
        query = query.where(select(CPParticipantProgram.participant_id).where(
            CPParticipantProgram.participant_id == CPParticipant.participant_id,
            CPParticipantProgram.program_id == filters["program_id"],
        ).exists())
    if filters["q"]:
        query = query.where(participant_search(filters["q"]))
    if filters["expediente_num"]:
        query = query.where(func.upper(CPParticipant.expediente_num) == filters["expediente_num"])
    today = today or date.today()

    def cutoff(years):
        year = today.year - years
        return date(year, today.month, min(today.day, monthrange(year, today.month)[1]))

    if filters["age_min"] is not None:
        query = query.where(CPParticipant.fecha_nacimiento <= cutoff(filters["age_min"]))
    if filters["age_max"] is not None:
        query = query.where(CPParticipant.fecha_nacimiento > cutoff(filters["age_max"] + 1))
    return query


def program_links(db, context, participant_ids):
    links = defaultdict(list)
    if participant_ids:
        for association, program in db.execute(select(CPParticipantProgram, CPProgram).join(
            CPProgram, CPProgram.program_id == CPParticipantProgram.program_id
        ).where(CPParticipantProgram.participant_id.in_(participant_ids),
                CPParticipantProgram.program_id.in_(context.visible_program_ids)).order_by(CPProgram.code)):
            links[association.participant_id].append({"code": program.code, "name": program.name,
                                                     "record_number": association.record_number})
    return links


def _sync_link(person, year, program_ids, kind, program_codes):
    params = {'q': person.expediente_num}
    if year is not None:
        params = {'fiscal_year_id': year.fiscal_year_id, **params}
    assigned = kind == 'pending'
    if assigned:
        params['sync_filter'] = 'pending'
    else:
        params['available_filter'] = 'review' if year else 'never'
    label = year.code if year else 'Añadir al año fiscal'
    if year and year.program_id is not None:
        label = f'{program_codes[year.program_id]} · {label}'
    return {'kind': kind, 'label': label, 'program_ids': program_ids,
            'fiscal_year_id': year.fiscal_year_id if year else None,
            'url': '/community/fiscal-participants?' + urlencode(params)
                   + ('#assigned-participants' if assigned else '#available-participants')}


def continuing_memberships(db, visible_ids, program_ids):
    # Review renewal only when the person was active on the preceding period's
    # final day. Reading dated enrollments also covers transitions from shared years.
    rows = db.execute(select(CPFiscalEnrollment.participant_id, CPFiscalEnrollment.program_id,
                            CPFiscalYear.end_date).join(
        CPFiscalYear, CPFiscalYear.fiscal_year_id == CPFiscalEnrollment.fiscal_year_id).join(
        CPEnrollmentPeriod, CPEnrollmentPeriod.enrollment_id == CPFiscalEnrollment.enrollment_id).where(
        CPFiscalEnrollment.participant_id.in_(visible_ids), CPFiscalEnrollment.program_id.in_(program_ids),
        CPEnrollmentPeriod.start_date <= CPFiscalYear.end_date,
        or_(CPEnrollmentPeriod.end_date.is_(None), CPEnrollmentPeriod.end_date > CPFiscalYear.end_date)))
    return set(rows)


def incorporation_candidate(person, program_link, year, continuing):
    association_date = program_link.created_at.date()
    if any(day is not None and year.start_date <= day <= year.end_date
           for day in (person.fecha_solicitud, association_date)):
        return True
    return (year.start_date > date.min and
            (person.participant_id, year.program_id, year.start_date - timedelta(days=1)) in continuing)


def _participant_sync_state(db, context, participant_ids=None):
    scoped = participant_query(context)
    if participant_ids is not None:
        scoped = scoped.where(CPParticipant.participant_id.in_(participant_ids))
    visible_ids = scoped.with_only_columns(CPParticipant.participant_id)
    people = {p.participant_id: p for p in db.scalars(scoped)}
    associations, registered = defaultdict(list), defaultdict(set)
    codes = {p.program_id: p.code for p in context.visible_programs}
    for link in db.scalars(select(CPParticipantProgram).where(CPParticipantProgram.participant_id.in_(visible_ids))):
        associations[link.participant_id].append(link)
        if link.program_id in codes:
            registered[link.program_id].add(link.participant_id)
    profiles = defaultdict(list)
    for field, value in db.execute(select(CPProfileField, CPProfileValue).join(
        CPProfileValue, CPProfileValue.field_id == CPProfileField.field_id
    ).where(CPProfileValue.participant_id.in_(visible_ids))):
        profiles[value.participant_id].append((field, value))
    period_scope = or_(CPFiscalYear.program_id.is_(None), CPFiscalYear.program_id.in_(codes))
    years = db.execute(select(CPFiscalYear, CPFiscalState.snapshots_frozen).outerjoin(
        CPFiscalState, CPFiscalState.fiscal_year_id == CPFiscalYear.fiscal_year_id).where(period_scope).order_by(
        CPFiscalYear.start_date.desc(), CPFiscalYear.fiscal_year_id.desc())).all()
    snapshots = {(row.participant_id, row.fiscal_year_id): row for row in db.scalars(
        select(CPFiscalParticipant).join(CPFiscalYear, CPFiscalYear.fiscal_year_id == CPFiscalParticipant.fiscal_year_id)
        .where(CPFiscalParticipant.participant_id.in_(visible_ids), period_scope))}
    scoped_programs = {year.program_id for year, _ in years if year.program_id is not None}
    continuing = continuing_memberships(db, visible_ids, scoped_programs) if scoped_programs else set()
    assigned, pending = defaultdict(set), defaultdict(set)
    notices = {}
    for pid, person in people.items():
        links = associations[pid]
        owned_links = {link.program_id: link for link in links if link.program_id in codes}
        actions = []
        has_visible_copy = False
        current = {}
        for year, frozen in years:
            owner = year.program_id
            if owner is not None and owner not in owned_links:
                continue
            row = snapshots.get((pid, year.fiscal_year_id))
            if row is not None:
                has_visible_copy = True
            if not year.is_active or year.status != 'active':
                continue
            targets = set(owned_links) if owner is None else {owner}
            if row is None:
                if owner is not None and not frozen and incorporation_candidate(person, owned_links[owner], year, continuing):
                    actions.append(_sync_link(person, year, targets, 'unassigned', codes))
                continue
            for program_id in targets:
                assigned[program_id].add(pid)
            if frozen:
                continue
            contextual_links = links if owner is None else [owned_links[owner]]
            if owner not in current:
                current[owner] = build_participant_snapshot(db, person, profile_rows=profiles[pid],
                                                            program_rows=contextual_links)
            if comparable_snapshot(row, contextual_links) != current[owner]:
                for program_id in targets:
                    pending[program_id].add(pid)
                actions.append(_sync_link(person, year, targets, 'pending', codes))
        # Original records with only shared years retain their general first-assignment notice.
        legacy_targets = set(owned_links) - scoped_programs
        if legacy_targets and not has_visible_copy:
            actions.append(_sync_link(person, None, legacy_targets, 'unassigned', codes))
        if actions:
            kinds = {action['kind'] for action in actions}
            if len(kinds) > 1:
                kind, label = 'mixed', 'Pendientes de incorporación y sincronización'
            elif 'pending' in kinds:
                kind, label = 'pending', 'Pendiente de sincronización'
            else:
                kind, label = 'unassigned', 'Pendiente de añadir a un año fiscal'
            notices[pid] = {'kind': kind, 'label': label, 'links': actions}
    return registered, assigned, pending, notices


def participant_sync_notices(db, context, participant_ids=None):
    return _participant_sync_state(db, context, participant_ids)[3]


def registration_dashboard(db, context):
    registered, assigned, pending, notices = _participant_sync_state(db, context)

    def counts(people, associated, changed):
        return {"registered_count": len(people), "assigned_count": len(associated),
                "pending_sync_count": len(changed)}

    totals = counts(*(set().union(*groups.values()) for groups in (registered, assigned, pending)))
    return {"totals": totals, "sync_notices": notices, "program_rows": [
        {"program_id": p.program_id, "label": f"{p.code} · {p.name}",
         **counts(registered[p.program_id], assigned[p.program_id], pending[p.program_id])}
        for p in context.visible_programs]}


def roster_page(db, context, params):
    filters = roster_filters(params, context)
    query = filtered_query(context, filters)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    total_pages = max(1, (total + filters["per_page"] - 1) // filters["per_page"])
    page = min(_integer(params, "page", default=1, minimum=1, maximum=2147483647), total_pages)
    people = db.scalars(query.order_by(CPParticipant.participant_id.desc()).offset(
        (page - 1) * filters["per_page"]).limit(filters["per_page"])).all()
    participant_ids = [p.participant_id for p in people]
    query_string = urlencode({key: value for key, value in filters.items() if value is not None and value != ""})
    page_links = {key: f"/community/participants?{query_string}&page={number}#participants-table-card" for key, number in (
        ("first", 1), ("prev", max(1, page - 1)), ("next", min(total_pages, page + 1)), ("last", total_pages))}
    return {"participants": people, "total": total, "page": page, "total_pages": total_pages,
            "filters": filters, "age_ranges": AGE_RANGES, "query_string": query_string, "page_links": page_links,
            "participant_programs": program_links(db, context, participant_ids),
            "identity_linked_ids": linked_participant_ids(db, "community", participant_ids)}
