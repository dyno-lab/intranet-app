from __future__ import annotations

import csv
import io
import unicodedata
from datetime import date, datetime
from urllib.parse import parse_qsl, urlencode
from fastapi import APIRouter, Depends, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from starlette.datastructures import FormData
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from math import ceil
from sqlalchemy.orm import Session

from app.models.participant import Participant
from app.models.participant_profile_field_value import ParticipantProfileFieldValue
from app.models.activity_session import ActivitySession
from app.models.activity_code import ActivityCode
from app.models.employee import Employee
from app.models.attendance import Attendance
from app.models.proposal import Proposal
from app.models.user import User
from app.models.catalog_type import CatalogType
from app.models.catalog_option import CatalogOption
from app.models.residential import Residential
from app.models.person import Person
from app.models.proposal_participant import ProposalParticipant
from app.models.pregnancy_report_item import PregnancyReportItem
from app.models.school_dropout_report_item import SchoolDropoutReportItem
from app.models.school_grade_report_item import SchoolGradeReportItem

from app.core.auth import get_current_user, require_admin, is_admin_or_supervisor
from app.services.participant_profile_fields import (
    build_profile_field_form_values,
    extract_profile_field_inputs,
    load_all_profile_fields,
    load_active_new_list_fields,
    load_profile_field_presence_by_participants,
    load_participant_profile_values,
    save_profile_field_values,
    validate_profile_field_inputs,
)
from app.core.config import settings
from app.core.community_access import csrf_token, validate_csrf
from app.core.record_identifiers import build_expediente_number
from app.core.participant_household import require_head_of_household_allowed
from app.core.residential_scope import (
    has_global_residential_access,
    require_record_residential_id,
    require_write_residential_id,
)
from app.core.proposal_guard import (
    FINALIZED_STATUS,
    is_proposal_finalized,
    require_session_proposal_not_finalized,
)
from app.core.period_guard import (
    is_session_date_in_locked_period,
    proposal_locked_through_label,
    require_session_date_in_open_period,
    require_session_date_not_future,
)
from app.core.session_rules import activity_code_allowed_for_proposal
from app.services.activity_proposals import attach_activity_assigned_proposal_ids, load_activity_codes_for_proposal
from app.services.session_control_numbers import persist_session_control_number, update_session_fields
from app.services.monthly_attendance import change_months
from app.services.proposal_participant_sync import get_different_proposal_participant_fields
from app.services.participant_residency import (
    stay_on_date, eligible_on_date, session_snapshot_join, lock_residential,
    require_session_stay_compatibility,
)
from app.services.participant_transfers import require_available_number
from app.services.participant_list_excel import PARTICIPANT_COLUMNS, participant_list_excel
from app.services.participant_history import residential_history_page, participant_history_context
from app.services.community_identity import (
    linked_identity, has_identity_review, pending_identity_review, linked_participant_ids,
)
from app.services.community_identity_registration import prepare_registration_identity, save_registration_identity
from app.helpers.report_context import MIN_REPORTING_YEAR
from app.api.deps import get_db
from app.helpers.query_filters import OptionalQueryInt

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


# ============================================================
# HELPERS
# ============================================================

def _parse_date(value: str | None):
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d").date()


def _session_date_bounds() -> tuple[date, date]:
    today = date.today()
    return (
        date(MIN_REPORTING_YEAR, 1, 1),
        today,
    )


def _validate_session_date_or_redirect(raw_value: str | None, redirect_url: str) -> date | RedirectResponse:
    try:
        parsed = _parse_date(raw_value)
    except (TypeError, ValueError):
        return _redirect_with_msg(redirect_url, "Error: La fecha de la sesión no es válida.")

    if parsed is None:
        return _redirect_with_msg(redirect_url, "Error: La fecha de la sesión es requerida.")

    min_date, max_date = _session_date_bounds()
    if parsed < min_date or parsed > max_date:
        return _redirect_with_msg(
            redirect_url,
            f"Error: La fecha de la sesión debe estar entre {min_date.isoformat()} y {max_date.isoformat()}.",
        )

    return parsed


def _validate_session_date(raw_value: str | None) -> tuple[date | None, str | None]:
    try:
        parsed = _parse_date(raw_value)
    except (TypeError, ValueError):
        return None, "Error: La fecha de la sesión no es válida."

    if parsed is None:
        return None, "Error: La fecha de la sesión es requerida."

    min_date, max_date = _session_date_bounds()
    if parsed < min_date or parsed > max_date:
        return None, f"Error: La fecha de la sesión debe estar entre {min_date.isoformat()} y {max_date.isoformat()}."

    return parsed, None


def _parse_optional_int(value: str | int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _calc_age(dob: date | None):
    if not dob:
        return None
    today = date.today()
    return today.year - dob.year - (
        (today.month, today.day) < (dob.month, dob.day)
    )


def _subtract_years(reference: date, years: int) -> date:
    try:
        return reference.replace(year=reference.year - years)
    except ValueError:
        # 29/feb -> 28/feb en años no bisiestos.
        return reference.replace(month=2, day=28, year=reference.year - years)


def _age_bounds_from_filters(
    age_range: str | None,
    age_min: int | None,
    age_max: int | None,
) -> tuple[int | None, int | None]:
    min_age = age_min if age_min is not None and age_min >= 0 else None
    max_age = age_max if age_max is not None and age_max >= 0 else None

    if age_range:
        selected = next((option for option in ATTENDANCE_AGE_RANGE_OPTIONS if option["value"] == age_range), None)
        if selected:
            min_age = selected["min"]
            max_age = selected["max"]

    if min_age is not None and max_age is not None and min_age > max_age:
        min_age, max_age = max_age, min_age

    return min_age, max_age


def _apply_age_filters(stmt, min_age: int | None, max_age: int | None):
    today = date.today()

    # Edad >= min_age => fecha_nacimiento <= hoy - min_age años.
    if min_age is not None:
        stmt = stmt.where(Participant.fecha_nacimiento <= _subtract_years(today, min_age))

    # Edad <= max_age => fecha_nacimiento > hoy - (max_age + 1) años.
    if max_age is not None:
        stmt = stmt.where(Participant.fecha_nacimiento > _subtract_years(today, max_age + 1))

    return stmt


def _apply_expediente_filter(stmt, expediente_num: str | None):
    normalized_expediente = (expediente_num or "").strip().upper()
    if not normalized_expediente:
        return stmt
    return stmt.where(
        func.upper(func.ltrim(func.rtrim(Participant.expediente_num)))
        == normalized_expediente
    )



def _participant_initial_error(value: str | None) -> str | None:
    if value is not None and len(value) > 12:
        return "Error: Inicial permite hasta 12 caracteres."
    return None


def _normalize_required_participant_gender(value: str | None) -> str | None:
    normalized = (value or "").strip().upper()
    return normalized if normalized in {"F", "M"} else None


def _proposal_participant_needs_sync(
    proposal_participant: ProposalParticipant,
    participant: Participant,
) -> bool:
    return bool(
        get_different_proposal_participant_fields(
            proposal_participant,
            participant,
        )
    )


def _empty_new_list_dashboard_row(label: str, residential_id: int | None = None):
    return {
        "residential_id": residential_id,
        "label": label,
        "registered_count": 0,
        "assigned_count": 0,
        "pending_sync_count": 0,
    }


def _build_new_list_dashboard(
    db: Session,
    current_user: User,
    is_admin_supervisor: bool,
    selected_residential_id: int | None,
):
    participant_stmt = (
        select(
            Participant,
            Participant.residential_id.label("owner_residential_id"),
            Residential.name.label("residential_name"),
        )
        .outerjoin(Residential, Residential.residential_id == Participant.residential_id)
        .order_by(Residential.name, Participant.apellido_paterno, Participant.nombre)
    )

    if selected_residential_id:
        participant_stmt = participant_stmt.where(Participant.residential_id == selected_residential_id)

    participant_rows = db.execute(participant_stmt).all()

    participants_by_id: dict[int, Participant] = {}
    participant_residential_keys: dict[int, int | None] = {}
    dashboard_rows_by_key: dict[int | None, dict] = {}

    for participant, owner_residential_id, residential_name in participant_rows:
        participants_by_id[participant.participant_id] = participant
        participant_residential_keys[participant.participant_id] = owner_residential_id
        label = residential_name or "Sin residencial"
        row = dashboard_rows_by_key.setdefault(
            owner_residential_id,
            _empty_new_list_dashboard_row(label, owner_residential_id),
        )
        row["registered_count"] += 1

    assigned_participant_ids: set[int] = set()
    pending_sync_participant_ids: set[int] = set()
    if participants_by_id:
        participant_ids = list(participants_by_id)
        proposal_rows = []
        proposal_participant_batch_size = 1000

        for offset in range(0, len(participant_ids), proposal_participant_batch_size):
            participant_id_batch = participant_ids[
                offset : offset + proposal_participant_batch_size
            ]
            proposal_rows.extend(
                db.execute(
                    select(ProposalParticipant, Person, Proposal)
                    .join(Person, Person.person_id == ProposalParticipant.person_id)
                    .join(Proposal, Proposal.proposal_id == ProposalParticipant.proposal_id)
                    .where(Person.legacy_participant_id.in_(participant_id_batch),
                           ProposalParticipant.valid_until.is_(None))
                ).all()
            )

        for proposal_participant, person, proposal in proposal_rows:
            if (
                is_proposal_finalized(proposal)
                or not bool(getattr(proposal, "is_active", False))
                or (getattr(proposal, "status", "") or "").strip().lower() != "active"
            ):
                continue

            participant_id = person.legacy_participant_id
            if not participant_id or participant_id not in participants_by_id:
                continue

            assigned_participant_ids.add(participant_id)
            if _proposal_participant_needs_sync(
                proposal_participant,
                participants_by_id[participant_id],
            ):
                pending_sync_participant_ids.add(participant_id)

    for participant_id in assigned_participant_ids:
        key = participant_residential_keys.get(participant_id)
        if key in dashboard_rows_by_key:
            dashboard_rows_by_key[key]["assigned_count"] += 1

    for participant_id in pending_sync_participant_ids:
        key = participant_residential_keys.get(participant_id)
        if key in dashboard_rows_by_key:
            dashboard_rows_by_key[key]["pending_sync_count"] += 1

    residential_rows = sorted(dashboard_rows_by_key.values(), key=lambda row: row["label"])
    totals = _empty_new_list_dashboard_row("Total")
    for row in residential_rows:
        totals["registered_count"] += row["registered_count"]
        totals["assigned_count"] += row["assigned_count"]
        totals["pending_sync_count"] += row["pending_sync_count"]

    if not is_admin_supervisor:
        residential_rows = []
    elif selected_residential_id:
        residential_rows = []

    return {
        "totals": totals,
        "residential_rows": residential_rows,
        "show_residential_breakdown": bool(is_admin_supervisor and not selected_residential_id),
    }


def _hours_from_minutes(minutes: float | None) -> float | None:
    if minutes is None:
        return None
    return round(minutes / 60, 6)


def _check_participant_access(p: Participant, user: User, request: Request):
    if has_global_residential_access(user):
        return
    residential_id = require_record_residential_id(request, user)
    if p.residential_id == residential_id:
        return
    raise HTTPException(status_code=403)


def _check_session_access(s: ActivitySession, user: User, request: Request):
    if has_global_residential_access(user):
        return
    residential_id = require_record_residential_id(request, user)
    if s.residential_id == residential_id:
        return
    raise HTTPException(status_code=403)


def _is_participant_active(participant: Participant) -> bool:
    return bool(getattr(participant, "is_active", False))


def _parse_activity_code_number(value: str | None) -> int:
    try:
        return int((value or "").strip())
    except (TypeError, ValueError):
        return 10**9


def _activity_code_sort_key(code: str | None) -> tuple[int, int, str, str]:
    raw_code = (code or "").strip()
    parts = [part.strip().lower() for part in raw_code.split(".") if part.strip()]

    if len(parts) >= 3:
        program_part = parts[0]
        classification_part = ".".join(parts[1:-1])
        activity_part = parts[-1]
    elif len(parts) == 2:
        program_part = parts[0]
        classification_part = parts[1]
        activity_part = ""
    elif len(parts) == 1:
        program_part = parts[0]
        classification_part = ""
        activity_part = ""
    else:
        program_part = ""
        classification_part = ""
        activity_part = ""

    return (
        _parse_activity_code_number(program_part),
        _parse_activity_code_number(activity_part),
        classification_part,
        raw_code.lower(),
    )


def _sort_activity_codes(activity_codes: list[ActivityCode]) -> list[ActivityCode]:
    return sorted(activity_codes, key=lambda activity_code: _activity_code_sort_key(activity_code.code))


def _load_activity_codes_for_proposal(db: Session, proposal_id: int | None, active_only: bool = True):
    activity_codes = load_activity_codes_for_proposal(db, proposal_id, active_only=active_only)
    return _sort_activity_codes(attach_activity_assigned_proposal_ids(db, activity_codes))


def _redirect_if_proposal_finalized(proposal: Proposal | None, redirect_url: str, message: str):
    if is_proposal_finalized(proposal):
        return _redirect_with_msg(redirect_url, message)
    return None


def _normalize_catalog_key(value: str | None) -> str:
    text = (value or "").strip().lower().replace(" ", "_").replace("-", "_")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return "_".join(part for part in text.split("_") if part)


def _load_catalog_options(db: Session, key: str):
    normalized_key = _normalize_catalog_key(key)
    catalog_types = db.execute(
        select(CatalogType).where(CatalogType.is_active == True)  # noqa: E712
    ).scalars().all()

    matching_type_ids = [
        ct.catalog_type_id
        for ct in catalog_types
        if _normalize_catalog_key(ct.key) == normalized_key
    ]
    if not matching_type_ids:
        return []

    return db.execute(
        select(CatalogOption)
        .where(
            CatalogOption.catalog_type_id.in_(matching_type_ids),
            CatalogOption.is_active == True,  # noqa: E712
        )
        .order_by(CatalogOption.sort_order, CatalogOption.label)
    ).scalars().all()


def _participant_form_catalogs(db: Session):
    return {
        "escolaridad_participante_options": _load_catalog_options(db, "escolaridad_participante"),
        "composicion_familiar_options": _load_catalog_options(db, "composicion_familiar"),
        "grupo_familiar_options": _load_catalog_options(db, "grupo_familiar"),
        "fuente_ingreso_principal_options": _load_catalog_options(db, "fuente_ingreso_principal"),
        "rango_ingreso_options": _load_catalog_options(db, "rango_ingreso"),
        "estatus_options": _load_catalog_options(db, "estatus_participante"),
        "relacion_familiar_options": _load_catalog_options(db, "relacion_familiar"),
    }


def _participant_profile_context(
    db: Session,
    participant_id: int | None = None,
    form_values: dict[int, str] | None = None,
):
    profile_fields = load_active_new_list_fields(db)
    stored_values = load_participant_profile_values(db, participant_id) if participant_id else {}
    resolved_values = form_values if form_values is not None else build_profile_field_form_values(profile_fields, stored_values)
    return {
        "participant_profile_fields": profile_fields,
        "participant_profile_form_values": resolved_values,
    }


ATTENDANCE_AGE_RANGE_OPTIONS = [
    {"value": "lt5", "label": "0–5 años", "min": 0, "max": 5},
    {"value": "6_7", "label": "6 – 7 años", "min": 6, "max": 7},
    {"value": "8_10", "label": "8 – 10 años", "min": 8, "max": 10},
    {"value": "11_15", "label": "11 – 15 años", "min": 11, "max": 15},
    {"value": "16_21", "label": "16 – 21 años", "min": 16, "max": 21},
    {"value": "22_59", "label": "22 – 59 años", "min": 22, "max": 59},
    {"value": "60_plus", "label": "60 años en adelante", "min": 60, "max": None},
]


def _load_session_proposal_participants(db: Session, session: ActivitySession, current_user: User):
    if not session.proposal_id:
        return []

    stmt = (
        select(ProposalParticipant)
        .where(ProposalParticipant.proposal_id == session.proposal_id,
               stay_on_date(session.session_date))
        .order_by(
            ProposalParticipant.apellido_paterno,
            ProposalParticipant.apellido_materno,
            ProposalParticipant.nombre,
        )
    )

    if session.residential_id is not None:
        stmt = stmt.where(ProposalParticipant.residential_id == session.residential_id)

    proposal_participants = db.execute(stmt).scalars().all()
    result = []
    for proposal_participant in proposal_participants:
        result.append({
            "proposal_participant": proposal_participant,
            "is_active": bool(getattr(proposal_participant, "is_active", False)),
            "age": _calc_age(proposal_participant.fecha_nacimiento),
        })
    return result


def _csv_response(filename: str, headers: list[str], rows: list[list[object]]):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerows(rows)
    content = "\ufeff" + buffer.getvalue()

    return StreamingResponse(
        iter([content]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _redirect_with_msg(url: str, msg: str):
    separator = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{separator}msg={msg}", status_code=303)



def _build_sessions_stmt(current_user: User):
    attendance_counts = (
        select(
            Attendance.session_id.label("session_id"),
            func.count(Attendance.attendance_id).label("participation_count"),
        )
        .where(Attendance.attended == True)  # noqa: E712
        .group_by(Attendance.session_id)
        .subquery()
    )

    stmt = (
        select(
            ActivitySession.session_id,
            ActivitySession.control_number,
            ActivitySession.session_date,
            ActivityCode.code,
            ActivityCode.description,
            Employee.employee_code,
            Employee.full_name,
            ActivitySession.hours,
            Proposal.code.label("proposal_code"),
            Proposal.name.label("proposal_name"),
            Proposal.status.label("proposal_status"),
            User.username.label("created_by_username"),
            Residential.name.label("created_by_residential"),
            func.coalesce(attendance_counts.c.participation_count, 0).label("participation_count"),
        )
        .join(ActivityCode, ActivitySession.activity_code_id == ActivityCode.activity_code_id)
        .join(Employee, ActivitySession.employee_id == Employee.employee_id)
        .outerjoin(Proposal, ActivitySession.proposal_id == Proposal.proposal_id)
        .outerjoin(User, ActivitySession.created_by_user_id == User.user_id)
        .outerjoin(Residential, ActivitySession.residential_id == Residential.residential_id)
        .outerjoin(attendance_counts, attendance_counts.c.session_id == ActivitySession.session_id)
        .order_by(
            ActivitySession.session_date.desc(),
            ActivitySession.session_id.desc(),
        )
    )

    return stmt


def _apply_session_filters(stmt, fd, td, proposal_id_int, month_int, year_int):
    if fd:
        stmt = stmt.where(ActivitySession.session_date >= fd)
    if td:
        stmt = stmt.where(ActivitySession.session_date <= td)
    if proposal_id_int:
        stmt = stmt.where(ActivitySession.proposal_id == proposal_id_int)
    if month_int:
        stmt = stmt.where(func.month(ActivitySession.session_date) == month_int)
    if year_int:
        stmt = stmt.where(func.year(ActivitySession.session_date) == year_int)
    return stmt


def _apply_session_proposal_visibility(stmt, proposal_id_int: int | None):
    if proposal_id_int is not None:
        return stmt
    return stmt.where(
        or_(
            ActivitySession.proposal_id.is_(None),
            Proposal.status.is_(None),
            Proposal.status != FINALIZED_STATUS,
        )
    )


def _apply_session_residential_filter(
    stmt,
    current_user: User,
    residential_id_int: int | None,
    *,
    user_joined: bool = False,
):
    if not residential_id_int:
        return stmt
    return stmt.where(ActivitySession.residential_id == residential_id_int)


def _build_filtered_session_ids_stmt(
    current_user: User,
    fd,
    td,
    proposal_id_int,
    month_int,
    year_int,
    residential_id_int: int | None = None,
    control_number_text: str | None = None,
):
    stmt = select(ActivitySession.session_id).outerjoin(
        Proposal,
        ActivitySession.proposal_id == Proposal.proposal_id,
    )
    stmt = _apply_session_residential_filter(
        stmt,
        current_user,
        residential_id_int,
        user_joined=False,
    )

    stmt = _apply_session_filters(stmt, fd, td, proposal_id_int, month_int, year_int)
    stmt = _apply_session_proposal_visibility(stmt, proposal_id_int)

    if control_number_text:
        stmt = stmt.where(ActivitySession.control_number.ilike(f"%{control_number_text}%"))

    return stmt


def _calculate_listado_metrics(
    db: Session,
    current_user: User,
    fd,
    td,
    proposal_id_int,
    month_int,
    year_int,
    residential_id_int: int | None = None,
    control_number_text: str | None = None,
):
    filtered_session_ids = _build_filtered_session_ids_stmt(
        current_user=current_user,
        fd=fd,
        td=td,
        proposal_id_int=proposal_id_int,
        month_int=month_int,
        year_int=year_int,
        residential_id_int=residential_id_int,
        control_number_text=control_number_text,
    ).subquery()

    filtered_session_id_select = select(filtered_session_ids.c.session_id)
    metrics_stmt = select(
        select(func.count())
        .select_from(filtered_session_ids)
        .scalar_subquery()
        .label("total_activities"),
        select(func.count(func.distinct(Participant.participant_id)))
        .select_from(Attendance)
        .join(Participant, Participant.participant_id == Attendance.participant_id)
        .where(
            Attendance.attended == True,  # noqa: E712
            Attendance.session_id.in_(filtered_session_id_select),
        )
        .scalar_subquery()
        .label("unique_participants"),
        select(func.count(Attendance.attendance_id))
        .select_from(Attendance)
        .join(Participant, Participant.participant_id == Attendance.participant_id)
        .where(
            Attendance.attended == True,  # noqa: E712
            Attendance.session_id.in_(filtered_session_id_select),
        )
        .scalar_subquery()
        .label("total_participations"),
    )
    metrics_row = db.execute(metrics_stmt).one()

    return {
        "total_activities": metrics_row.total_activities or 0,
        "unique_participants": metrics_row.unique_participants or 0,
        "total_participations": metrics_row.total_participations or 0,
    }


def _paginate(total_items: int, page: int, per_page: int):
    safe_per_page = max(1, per_page)
    total_pages = max(1, ceil(total_items / safe_per_page)) if total_items else 1
    safe_page = min(max(1, page), total_pages)
    offset = (safe_page - 1) * safe_per_page
    return {
        "page": safe_page,
        "per_page": safe_per_page,
        "total_items": total_items,
        "total_pages": total_pages,
        "offset": offset,
        "has_prev": safe_page > 1,
        "has_next": safe_page < total_pages,
        "prev_page": safe_page - 1 if safe_page > 1 else None,
        "next_page": safe_page + 1 if safe_page < total_pages else None,
    }


_NEW_LIST_RETURN_QUERY_KEYS = (
    "page",
    "history_page",
    "per_page",
    "age_range",
    "age_min",
    "age_max",
    "expediente_num",
    "residential_id",
)


def _normalize_new_list_return_query(return_query: str | None) -> str:
    parsed_values = {
        key: value.strip()
        for key, value in parse_qsl(return_query or "", keep_blank_values=False)
        if key in _NEW_LIST_RETURN_QUERY_KEYS and value.strip()
    }

    normalized_values: dict[str, str | int] = {}
    for key in ("page", "per_page", "history_page"):
        parsed = _parse_optional_int(parsed_values.get(key))
        if parsed is not None:
            normalized_values[key] = max(1, parsed)

    age_range = parsed_values.get("age_range")
    if age_range and any(option["value"] == age_range for option in ATTENDANCE_AGE_RANGE_OPTIONS):
        normalized_values["age_range"] = age_range

    age_min = _parse_optional_int(parsed_values.get("age_min"))
    age_max = _parse_optional_int(parsed_values.get("age_max"))
    age_min = age_min if age_min is not None and age_min >= 0 else None
    age_max = age_max if age_max is not None and age_max >= 0 else None
    if age_min is not None and age_max is not None and age_min > age_max:
        age_min, age_max = age_max, age_min
    if age_min is not None:
        normalized_values["age_min"] = age_min
    if age_max is not None:
        normalized_values["age_max"] = age_max

    expediente_num = parsed_values.get("expediente_num")
    if expediente_num:
        normalized_values["expediente_num"] = expediente_num.upper()

    residential_id = _parse_optional_int(parsed_values.get("residential_id"))
    if residential_id is not None and residential_id > 0:
        normalized_values["residential_id"] = residential_id

    return urlencode(normalized_values)


def _build_new_list_url(return_query: str | None) -> str:
    normalized_return_query = _normalize_new_list_return_query(return_query)
    if normalized_return_query:
        return f"/ui/new-list?{normalized_return_query}"
    return "/ui/new-list"


def _build_participant_expediente_url(participant_id: int, return_query: str | None) -> str:
    normalized_return_query = _normalize_new_list_return_query(return_query)
    path = f"/ui/new-list/{participant_id}/expediente"
    if normalized_return_query:
        return f"{path}?{urlencode({'return_query': normalized_return_query})}"
    return path


def _parse_optional_filter_date(value: str | None) -> date | None:
    try:
        return _parse_date((value or "").strip())
    except (TypeError, ValueError):
        return None


def _build_participation_url(
    participant_id: int,
    return_query: str,
    filters: dict[str, str],
    page: int | None = None,
) -> str:
    params: list[tuple[str, str | int]] = []
    if return_query:
        params.append(("return_query", return_query))
    for context_key, query_key in (
        ("from_date", "participation_from_date"),
        ("to_date", "participation_to_date"),
        ("proposal_id", "participation_proposal_id"),
        ("activity", "participation_activity"),
    ):
        if filters.get(context_key):
            params.append((query_key, filters[context_key]))
    if page is not None:
        params.append(("participation_page", max(1, page)))

    path = f"/ui/new-list/{participant_id}/expediente"
    return f"{path}?{urlencode(params)}" if params else path


def _render_listado_selector(
    request: Request,
    db: Session,
    current_user: User,
    control_number: str | None = None,
    residential_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    proposal_id: str | None = None,
    month: str | None = None,
    year: str | None = None,
    page: int = 1,
    per_page: int = 25,
    msg: str | None = None,
    create_form: dict | None = None,
):
    fd = _parse_date(from_date) if from_date else None
    td = _parse_date(to_date) if to_date else None
    control_number_text = (control_number or "").strip()
    is_admin_supervisor = has_global_residential_access(current_user)
    residential_id_int = _parse_optional_int(residential_id) if is_admin_supervisor else require_record_residential_id(request, current_user)
    proposal_id_int = int(proposal_id) if proposal_id and proposal_id.strip() else None
    month_int = int(month) if month and month.strip() else None
    year_int = int(year) if year and year.strip() else None

    base_stmt = _build_sessions_stmt(current_user)
    base_stmt = _apply_session_residential_filter(
        base_stmt,
        current_user,
        residential_id_int,
        user_joined=True,
    )
    base_stmt = _apply_session_filters(base_stmt, fd, td, proposal_id_int, month_int, year_int)
    base_stmt = _apply_session_proposal_visibility(base_stmt, proposal_id_int)
    if control_number_text:
        base_stmt = base_stmt.where(ActivitySession.control_number.ilike(f"%{control_number_text}%"))

    total_items = db.execute(
        select(func.count()).select_from(base_stmt.order_by(None).subquery())
    ).scalar_one()
    pagination = _paginate(total_items=total_items, page=page, per_page=per_page)
    metrics = _calculate_listado_metrics(
        db=db,
        current_user=current_user,
        fd=fd,
        td=td,
        proposal_id_int=proposal_id_int,
        month_int=month_int,
        year_int=year_int,
        residential_id_int=residential_id_int,
        control_number_text=control_number_text,
    )

    stmt = base_stmt.offset(pagination["offset"]).limit(pagination["per_page"])
    sessions = db.execute(stmt).all()

    activity_codes = _sort_activity_codes(
        db.execute(
            select(ActivityCode).where(ActivityCode.is_active == True)  # noqa: E712
        ).scalars().all()
    )
    activity_codes = attach_activity_assigned_proposal_ids(db, activity_codes)
    employees = db.execute(
        select(Employee).where(Employee.is_active == True).order_by(Employee.full_name)  # noqa: E712
    ).scalars().all()
    proposals = db.execute(
        select(Proposal).order_by(Proposal.code)
    ).scalars().all()
    residentials = []
    if is_admin_supervisor:
        residentials = db.execute(
            select(Residential)
            .where(Residential.is_active == True)  # noqa: E712
            .order_by(Residential.name)
        ).scalars().all()

    month_options = [
        (1, "Enero"),
        (2, "Febrero"),
        (3, "Marzo"),
        (4, "Abril"),
        (5, "Mayo"),
        (6, "Junio"),
        (7, "Julio"),
        (8, "Agosto"),
        (9, "Septiembre"),
        (10, "Octubre"),
        (11, "Noviembre"),
        (12, "Diciembre"),
    ]
    current_year = date.today().year
    filter_years = list(range(MIN_REPORTING_YEAR, current_year + 1))
    session_date_min, session_date_max = _session_date_bounds()

    return templates.TemplateResponse(
        request=request,
        name="ui/select_session.html",
        context={
            "request": request,
            "sessions": sessions,
            "activity_codes": activity_codes,
            "employees": employees,
            "proposals": proposals,
            "residentials": residentials,
            "selected_proposal_id": proposal_id_int,
            "selected_residential_id": residential_id_int,
            "selected_control_number": control_number_text,
            "selected_month": month_int,
            "selected_year": year_int,
            "month_options": month_options,
            "filter_years": filter_years,
            "from_date": fd,
            "to_date": td,
            "current_user": current_user,
            "phase2_expediente_enabled": settings.PHASE2_EXPEDIENTE_ENABLED,
            "years": list(range(MIN_REPORTING_YEAR, date.today().year + 1)),
            "session_date_min": session_date_min.isoformat(),
            "session_date_max": session_date_max.isoformat(),
            "pagination": pagination,
            "total_activities": metrics["total_activities"],
            "unique_participants": metrics["unique_participants"],
            "total_participations": metrics["total_participations"],
            "is_admin_or_supervisor_view": is_admin_supervisor,
            "msg": msg,
            "create_form": create_form or {},
        },
    )


# ============================================================
# HOME
# ============================================================

@router.get("/", response_class=HTMLResponse)
def ui_home(
    request: Request,
    msg: str | None = None,
    current_user: User = Depends(get_current_user),
):
    return templates.TemplateResponse(
        request=request,
        name="ui/home.html",
        context={
            "request": request,
            "current_user": current_user,
            "phase2_expediente_enabled": settings.PHASE2_EXPEDIENTE_ENABLED,
            "years": list(range(date.today().year - 2, date.today().year + 3)),
            "msg": msg,
        },
    )


# ============================================================
# NEW LIST
# ============================================================

@router.get("/new-list", response_class=HTMLResponse)
def new_list(
    request: Request,
    page: int = 1,
    per_page: int = 25,
    history_page: OptionalQueryInt = 1,
    age_range: str | None = None,
    age_min: str | None = None,
    age_max: str | None = None,
    expediente_num: str | None = None,
    residential_id: str | None = None,
    msg: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    base_stmt = select(Participant)
    is_admin_supervisor = has_global_residential_access(current_user)
    selected_residential_id = _parse_optional_int(residential_id)
    if not is_admin_supervisor:
        selected_residential_id = require_record_residential_id(request, current_user)
    selected_age_min, selected_age_max = _age_bounds_from_filters(
        age_range,
        _parse_optional_int(age_min),
        _parse_optional_int(age_max),
    )
    selected_expediente_num = (expediente_num or "").strip().upper()

    if selected_age_min is not None or selected_age_max is not None:
        base_stmt = _apply_age_filters(base_stmt, selected_age_min, selected_age_max)
    base_stmt = _apply_expediente_filter(base_stmt, selected_expediente_num)

    if selected_residential_id:
        base_stmt = base_stmt.where(Participant.residential_id == selected_residential_id)

    query_params = {
        "per_page": per_page,
        "age_range": age_range or "",
        "age_min": "" if selected_age_min is None else selected_age_min,
        "age_max": "" if selected_age_max is None else selected_age_max,
        "expediente_num": selected_expediente_num,
    }
    if is_admin_supervisor:
        query_params["residential_id"] = selected_residential_id or ""

    query_string = urlencode({key: value for key, value in query_params.items() if value != ""})

    residentials = []
    if is_admin_supervisor:
        residentials = db.execute(
            select(Residential)
            .where(Residential.is_active == True)  # noqa: E712
            .order_by(Residential.name)
        ).scalars().all()

    expediente_residential = (
        db.get(Residential, selected_residential_id)
        if selected_residential_id
        else None
    )
    new_list_dashboard = _build_new_list_dashboard(
        db=db,
        current_user=current_user,
        is_admin_supervisor=is_admin_supervisor,
        selected_residential_id=selected_residential_id,
    )

    total_items = db.execute(
        select(func.count()).select_from(base_stmt.subquery())
    ).scalar_one()
    pagination = _paginate(total_items=total_items, page=page, per_page=per_page)

    stmt = base_stmt.order_by(
        Participant.apellido_paterno,
        Participant.nombre
    ).offset(pagination["offset"]).limit(pagination["per_page"])

    participants = db.execute(stmt).scalars().all()
    identity_linked_ids = linked_participant_ids(db, "faro", [p.participant_id for p in participants])

    participant_profile_presence = load_profile_field_presence_by_participants(
        db,
        [p.participant_id for p in participants],
        ["telefono", "email"],
    )

    current_return_query = _normalize_new_list_return_query(
        urlencode({"page": pagination["page"], **query_params})
    )
    rows = [
        {
            "p": p,
            "age": _calc_age(p.fecha_nacimiento),
            "identity_linked": p.participant_id in identity_linked_ids,
            "is_active": _is_participant_active(p),
            "is_head_of_household": bool(getattr(p, "is_head_of_household", False)),
            "has_phone": participant_profile_presence.get(p.participant_id, {}).get("telefono", False),
            "has_email": participant_profile_presence.get(p.participant_id, {}).get("email", False),
            "expediente_url": _build_participant_expediente_url(
                p.participant_id,
                current_return_query,
            ),
        }
        for p in participants
    ]

    history = residential_history_page(db, selected_residential_id, page=history_page,
        per_page=pagination["per_page"], expediente=selected_expediente_num,
        born_before=_subtract_years(date.today(), selected_age_min) if selected_age_min is not None else None,
        born_after=_subtract_years(date.today(), selected_age_max + 1) if selected_age_max is not None else None)
    history_return_query = _normalize_new_list_return_query(urlencode({"page": pagination["page"],
        **query_params, "history_page": history["page"]}))
    for row in history["rows"]:
        row["url"] = f"/ui/new-list/{row['audit'].participant_id}/history/{row['audit'].transfer_id}?" + urlencode({"return_query": history_return_query})
    for direction, value in (("previous", history["page"] - 1), ("next", history["page"] + 1)):
        history[direction + "_url"] = "/ui/new-list?" + urlencode({"page": pagination["page"], **query_params,
            "history_page": value}) + "#participants-history-card"

    context = {
        "request": request,
        "rows": rows,
        "current_user": current_user,
        "phase2_expediente_enabled": settings.PHASE2_EXPEDIENTE_ENABLED,
        "years": list(range(date.today().year - 2, date.today().year + 3)),
        "pagination": pagination,
        "participant_age_range_options": ATTENDANCE_AGE_RANGE_OPTIONS,
        "selected_age_range": age_range or "",
        "selected_age_min": selected_age_min,
        "selected_age_max": selected_age_max,
        "selected_expediente_num": selected_expediente_num,
        "residentials": residentials,
        "selected_residential_id": selected_residential_id if is_admin_supervisor else None,
        "expediente_residential": expediente_residential,
        "is_admin_or_supervisor_view": is_admin_supervisor,
        "new_list_query_string": query_string,
        "new_list_return_query": current_return_query,
        "new_list_dashboard": new_list_dashboard,
        "participant_history": history,
        "msg": msg,
    }
    context.update(_participant_form_catalogs(db))
    context.update(_participant_profile_context(db))
    context.update(getattr(request.state, 'participant_registration', {}))
    context['registration_values'] = context.get('registration_values', {})
    if settings.COMMUNITY_ENABLED:
        context['csrf_token'] = csrf_token(request)

    return templates.TemplateResponse(request=request, name="ui/new_list.html", context=context)


def _registration_response(request, db, current_user, residential_id, form_data, **extra):
    """Render the same form with server-escaped input after a pre-save review."""
    fields = load_active_new_list_fields(db)
    request.state.participant_registration = {
        'registration_values': dict(form_data),
        'participant_profile_form_values': extract_profile_field_inputs(form_data, fields),
        **extra,
    }
    return new_list(request, residential_id=str(residential_id), db=db, current_user=current_user)


@router.post("/new-list/create")
async def create_participant(
    expediente_num: str | None = Form(default=None),
    residential_id: int | None = Form(default=None),
    exp_year: int | None = Form(default=None),
    exp_employee_initials: str | None = Form(default=None),
    exp_seq4: str | None = Form(default=None),
    nombre: str = Form(...),
    inicial: str | None = Form(default=None),
    apellido_paterno: str = Form(...),
    apellido_materno: str | None = Form(default=None),
    fecha_nacimiento: str | None = Form(default=None),
    genero: str | None = Form(default=None),
    edificio: str | None = Form(default=None),
    apart: str | None = Form(default=None),
    estatus: str | None = Form(default=None),
    vca: str | None = Form(default=None),
    primera_vez: str | None = Form(default=None),
    escolaridad_participante: str | None = Form(default=None),
    composicion_familiar: str | None = Form(default=None),
    grupo_familiar: str | None = Form(default=None),
    relacion_familiar: str | None = Form(default=None),
    fuente_ingreso_principal: str | None = Form(default=None),
    rango_ingreso: str | None = Form(default=None),
    is_head_of_household: str | None = Form(default=None),
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        record_residential_id = require_write_residential_id(
            request,
            current_user,
            db,
            residential_id,
        )
    except HTTPException as exc:
        return _redirect_with_msg("/ui/new-list", f"Error: {exc.detail}")
    record_residential = db.get(Residential, record_residential_id)
    if record_residential is None or not record_residential.is_active:
        return _redirect_with_msg("/ui/new-list", "Error: El residencial activo no está disponible.")

    form_data: FormData = await request.form()
    if settings.COMMUNITY_ENABLED:
        validate_csrf(request, str(form_data.get('token', '')))
        if form_data.get('identity_action') == 'edit':
            return _registration_response(request, db, current_user, record_residential_id, form_data)

    normalized_gender = _normalize_required_participant_gender(genero)
    if normalized_gender is None:
        return _redirect_with_msg(
            "/ui/new-list",
            "Error: Selecciona el sexo del participante (F o M).",
        )

    if settings.PHASE2_EXPEDIENTE_ENABLED:
        if exp_year is None:
            return _redirect_with_msg("/ui/new-list", "Error: Selecciona el año del expediente.")

        initials = record_residential.code.strip().upper()
        if not initials:
            return _redirect_with_msg("/ui/new-list", "Error: El residencial no tiene un código válido.")

        seq4 = (exp_seq4 or "").strip()
        if not (len(seq4) == 4 and seq4.isdigit()):
            return _redirect_with_msg("/ui/new-list", "Error: Los 4 dígitos deben ser exactamente 4 números (ej. 0001).")

        used_seq = db.execute(
            select(Participant).where(
                Participant.residential_id == record_residential_id,
                Participant.exp_seq4 == seq4,
            )
        ).scalar_one_or_none()
        if used_seq:
            if form_data.get('identity_confirmation'):
                return _registration_response(request, db, current_user, record_residential_id, form_data,
                    registration_error=f'El número {seq4} ya fue utilizado en el residencial {initials}. Seleccione otro número; sus datos se conservaron.')
            return _redirect_with_msg(
                "/ui/new-list",
                f"Error: El número {seq4} ya fue utilizado en el residencial {initials}.",
            )

        expediente_num = build_expediente_number(
            year=exp_year,
            residential_code=initials,
            sequence=seq4,
        )
    else:
        expediente_num = (expediente_num or "").strip()
        if not expediente_num:
            return _redirect_with_msg("/ui/new-list", "Error: Número de expediente es requerido.")

    exists = db.execute(
        select(Participant).where(Participant.expediente_num == expediente_num)
    ).scalar_one_or_none()
    if exists:
        if form_data.get('identity_confirmation'):
            return _registration_response(request, db, current_user, record_residential_id, form_data,
                registration_error='El número de expediente ya existe. Seleccione otro número; sus datos se conservaron.')
        return _redirect_with_msg("/ui/new-list", "Error: El expediente ya existe.")

    try:
        require_available_number(db, record_residential_id, exp_seq4, expediente_num=expediente_num)
    except HTTPException as exc:
        return _redirect_with_msg("/ui/new-list", str(exc.detail))

    initial_error = _participant_initial_error(inicial)
    if initial_error:
        return _redirect_with_msg("/ui/new-list", initial_error)

    profile_fields = load_active_new_list_fields(db)
    profile_field_values = extract_profile_field_inputs(form_data, profile_fields)
    profile_field_errors = validate_profile_field_inputs(profile_fields, profile_field_values)
    if profile_field_errors:
        return _redirect_with_msg("/ui/new-list", profile_field_errors[0])

    normalized_estatus = (estatus or "").strip()
    participant_is_active = normalized_estatus.lower() in {"activo", "active"}
    marked_as_head_of_household = is_head_of_household == "on"

    if marked_as_head_of_household and participant_is_active:
        try:
            require_head_of_household_allowed(
                db,
                residential_id=record_residential_id,
                edificio=edificio,
                apart=apart,
            )
        except HTTPException as exc:
            return _redirect_with_msg("/ui/new-list", str(exc.detail))

    p = Participant(
        expediente_num=expediente_num,
        nombre=nombre,
        inicial=inicial,
        apellido_paterno=apellido_paterno,
        apellido_materno=apellido_materno,
        fecha_nacimiento=_parse_date(fecha_nacimiento),
        genero=normalized_gender,
        edificio=edificio,
        apart=apart,
        estatus=normalized_estatus or None,
        vca=vca,
        primera_vez=primera_vez,
        escolaridad_participante=escolaridad_participante,
        composicion_familiar=composicion_familiar,
        grupo_familiar=grupo_familiar,
        relacion_familiar=relacion_familiar,
        fuente_ingreso_principal=fuente_ingreso_principal,
        rango_ingreso=rango_ingreso,
        is_head_of_household=marked_as_head_of_household,
        is_active=participant_is_active,
        residential_id=record_residential_id,
        created_by_user_id=current_user.user_id,
    )

    if settings.PHASE2_EXPEDIENTE_ENABLED:
        p.exp_year = exp_year
        p.exp_employee_initials = initials
        p.exp_seq4 = seq4

    try:
        identity_prompt, identity_decision = prepare_registration_identity(db, 'faro',
            {**dict(form_data), 'expediente_num': expediente_num}, form_data,
            actor_user_id=current_user.user_id, csrf=csrf_token(request) if settings.COMMUNITY_ENABLED else '')
    except ValueError as exc:
        db.rollback()
        return _registration_response(request, db, current_user, record_residential_id, form_data,
                                      registration_error=str(exc))
    if identity_prompt:
        return _registration_response(request, db, current_user, record_residential_id, form_data,
                                      identity_prompt=identity_prompt)
    try:
        db.add(p)
        db.flush()
        save_profile_field_values(db, p, profile_fields, profile_field_values)
        save_registration_identity(db, 'faro', p.participant_id, identity_decision, actor_user_id=current_user.user_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        return _registration_response(request, db, current_user, record_residential_id, form_data,
            registration_error='Otro empleado guardó el número o revisó la coincidencia. Revise los datos e intente nuevamente.')

    if settings.COMMUNITY_ENABLED and pending_identity_review(db, "faro", p.participant_id):
        return _redirect_with_msg(_build_participant_expediente_url(p.participant_id, None),
                                  "Participante creado. Tiene coincidencias pendientes para revisar con Comunidad y Prevención.")
    return _redirect_with_msg("/ui/new-list", "Participante creado exitosamente.")


def _participant_delete_blockers(db: Session, participant_id: int) -> list[str]:
    reference_checks = (
        (
            "asistencias",
            select(Attendance.attendance_id).where(
                Attendance.participant_id == participant_id
            ),
        ),

        (
            "informes de notas escolares",
            select(SchoolGradeReportItem.report_item_id).where(
                SchoolGradeReportItem.participant_id == participant_id
            ),
        ),
        (
            "informes de deserción escolar",
            select(SchoolDropoutReportItem.report_item_id).where(
                SchoolDropoutReportItem.participant_id == participant_id
            ),
        ),
        (
            "informes de embarazo",
            select(PregnancyReportItem.report_item_id).where(
                PregnancyReportItem.participant_id == participant_id
            ),
        ),
        (
            "propuestas",
            select(ProposalParticipant.proposal_participant_id)
            .join(Person, Person.person_id == ProposalParticipant.person_id)
            .where(Person.legacy_participant_id == participant_id),
        ),
    )

    blockers = []
    for label, statement in reference_checks:
        reference_id = db.execute(statement.limit(1)).scalar_one_or_none()
        if reference_id is not None:
            blockers.append(label)
    if settings.COMMUNITY_ENABLED and has_identity_review(db, "faro", participant_id):
        blockers.append("revisiones de identidad con Comunidad y Prevención")
    return blockers


@router.post("/new-list/{participant_id}/delete")
def delete_participant(
    participant_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not is_admin_or_supervisor(current_user):
        raise HTTPException(status_code=403, detail="Acceso denegado.")

    participant = db.get(Participant, participant_id)
    if participant is None:
        raise HTTPException(status_code=404, detail="Participante no existe.")
    _check_participant_access(participant, current_user, request)

    blockers = _participant_delete_blockers(db, participant_id)
    if blockers:
        return _redirect_with_msg(
            "/ui/new-list",
            "Error: No se puede eliminar en modo seguridad. "
            f"El expediente conserva referencias en: {', '.join(blockers)}.",
        )

    try:
        profile_field_values = ParticipantProfileFieldValue.__table__
        db.execute(
            profile_field_values.delete().where(
                profile_field_values.c.participant_id == participant_id,
                or_(
                    profile_field_values.c.value.is_(None),
                    func.ltrim(func.rtrim(profile_field_values.c.value)) == "",
                ),
            )
        )
        remaining_profile_value_id = db.execute(
            select(profile_field_values.c.participant_profile_field_value_id)
            .where(profile_field_values.c.participant_id == participant_id)
            .limit(1)
        ).scalar_one_or_none()
        if remaining_profile_value_id is not None:
            db.rollback()
            return _redirect_with_msg(
                "/ui/new-list",
                "Error: No se puede eliminar en modo seguridad. "
                "El expediente conserva referencias en: "
                "campos adicionales del expediente con información.",
            )

        db.execute(
            Participant.__table__.delete().where(
                Participant.__table__.c.participant_id == participant_id
            )
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        return _redirect_with_msg(
            "/ui/new-list",
            "Error: El expediente conserva datos relacionados y no pudo eliminarse.",
        )

    return _redirect_with_msg("/ui/new-list", "Participante eliminado exitosamente.")


def _participant_export_query(
    request: Request,
    age_range: str | None = None,
    age_min: str | None = None,
    age_max: str | None = None,
    expediente_num: str | None = None,
    residential_id: str | None = None,
    current_user: User = Depends(get_current_user),
):
    is_admin_supervisor = has_global_residential_access(current_user)
    selected_residential_id = _parse_optional_int(residential_id)
    if not is_admin_supervisor:
        selected_residential_id = require_record_residential_id(request, current_user)
    selected_age_min, selected_age_max = _age_bounds_from_filters(
        age_range,
        _parse_optional_int(age_min),
        _parse_optional_int(age_max),
    )

    stmt = select(Participant).order_by(
        Participant.apellido_paterno,
        Participant.apellido_materno,
        Participant.nombre,
    )

    if selected_age_min is not None or selected_age_max is not None:
        stmt = _apply_age_filters(stmt, selected_age_min, selected_age_max)
    stmt = _apply_expediente_filter(stmt, expediente_num)

    if selected_residential_id:
        stmt = stmt.where(Participant.residential_id == selected_residential_id)

    return stmt


def _participant_export_row(participant: Participant) -> dict:
    row = {
        column: getattr(participant, column)
        for column in PARTICIPANT_COLUMNS if column not in ("edad", "estado")
    }
    row["edad"] = _calc_age(participant.fecha_nacimiento)
    row["estado"] = "Activo" if _is_participant_active(participant) else "Inactivo"
    return row


@router.get("/new-list/export.csv")
def export_participants_csv(stmt=Depends(_participant_export_query), db: Session = Depends(get_db)):
    rows = []
    for participant in db.scalars(stmt):
        row = _participant_export_row(participant)
        rows.append([row[column] for column in PARTICIPANT_COLUMNS])
    return _csv_response(
        filename=f"participantes_{date.today().isoformat()}.csv",
        headers=PARTICIPANT_COLUMNS,
        rows=rows,
    )


@router.get("/new-list/export.xlsx")
def export_participants_excel(stmt=Depends(_participant_export_query), db: Session = Depends(get_db)):
    stmt = stmt.add_columns(Residential.name).outerjoin(
        Residential, Residential.residential_id == Participant.residential_id
    )
    today = date.today()
    records = (
        {
            **_participant_export_row(participant),
            "residential_id": participant.residential_id,
            "residencial": residential_name,
            "jefe_familia": "Sí" if participant.is_head_of_household else "No",
        }
        for participant, residential_name in db.execute(stmt)
    )
    return Response(
        content=participant_list_excel(records, ATTENDANCE_AGE_RANGE_OPTIONS, today),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="participantes_{today.isoformat()}.xlsx"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ============================================================
# PARTICIPANT EXPEDIENTE / AUDIT PROFILE
# ============================================================

@router.get("/new-list/{participant_id}/history/{transfer_id}", response_class=HTMLResponse)
def participant_historical_expediente(
    participant_id: int, transfer_id: int, request: Request,
    return_query: str | None = None, participation_page: OptionalQueryInt = 1,
    participation_proposal_id: OptionalQueryInt = None,
    participation_from_date: str | None = None, participation_to_date: str | None = None,
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user),
):
    context = participant_history_context(db, request, current_user, participant_id, transfer_id,
        page=participation_page, proposal_id=participation_proposal_id,
        from_date=_parse_optional_filter_date(participation_from_date),
        to_date=_parse_optional_filter_date(participation_to_date))
    return_query = _normalize_new_list_return_query(return_query)
    if not return_query and has_global_residential_access(current_user):
        return_query = urlencode({"residential_id": context["audit"].from_residential_id})
    path = f"/ui/new-list/{participant_id}/history/{transfer_id}"
    filters = {"return_query": return_query, "participation_proposal_id": participation_proposal_id or "",
               "participation_from_date": participation_from_date or "", "participation_to_date": participation_to_date or ""}
    context.update(request=request, current_user=current_user, return_query=return_query, history_path=path,
        back_to_list_url=_build_new_list_url(return_query) + "#participants-history-card",
        previous_url=path + "?" + urlencode({**filters, "participation_page": context["page"] - 1}) + "#history-participations",
        next_url=path + "?" + urlencode({**filters, "participation_page": context["page"] + 1}) + "#history-participations")
    return templates.TemplateResponse(request=request, name="ui/participant_history.html", context=context,
                                      headers={"Cache-Control": "no-store"})


@router.get("/new-list/{participant_id}/expediente", response_class=HTMLResponse)
def participant_expediente(
    participant_id: int,
    request: Request,
    return_query: str | None = None,
    participation_page: int = 1,
    participation_from_date: str | None = None,
    participation_to_date: str | None = None,
    participation_proposal_id: str | None = None,
    participation_activity: str | None = None,
    msg: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    p = db.execute(
        select(Participant).where(Participant.participant_id == participant_id)
    ).scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="Participante no existe.")

    _check_participant_access(p, current_user, request)
    normalized_return_query = _normalize_new_list_return_query(return_query)

    context = {
        "request": request,
        "p": p,
        "age": _calc_age(p.fecha_nacimiento),
        "current_user": current_user,
        "phase2_expediente_enabled": settings.PHASE2_EXPEDIENTE_ENABLED,
        "is_active": _is_participant_active(p),
        "is_head_of_household": bool(getattr(p, "is_head_of_household", False)),
        "return_query": normalized_return_query,
        "back_to_list_url": _build_new_list_url(normalized_return_query),
        "can_transfer_participant": current_user.role in {"admin", "supervisor"} and has_global_residential_access(current_user),
        "msg": msg,
    }
    if settings.COMMUNITY_ENABLED:
        context["community_identity_linked"] = linked_identity(db, "faro", participant_id)
        context['community_identity_reviewed'] = current_user.role != 'viewer' and has_identity_review(db, 'faro', participant_id)
        context["community_identity_pending"] = (
            current_user.role != "viewer" and pending_identity_review(db, "faro", participant_id)
        )
    context.update(
        _load_participant_expediente_context(
            db,
            p,
            current_user=current_user,
            return_query=normalized_return_query,
            participation_page=participation_page,
            participation_from_date=participation_from_date,
            participation_to_date=participation_to_date,
            participation_proposal_id=participation_proposal_id,
            participation_activity=participation_activity,
        )
    )

    return templates.TemplateResponse(request=request, name="ui/participant_expediente.html", context=context)


# ============================================================
# EDIT PARTICIPANT (FASE 1 + FASE 2)
# ============================================================

@router.get("/new-list/{participant_id}/edit", response_class=HTMLResponse)
def edit_participant_form(
    participant_id: int,
    request: Request,
    msg: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    p = db.execute(
        select(Participant).where(Participant.participant_id == participant_id)
    ).scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="Participante no existe.")

    _check_participant_access(p, current_user, request)

    context = {
        "request": request,
        "p": p,
        "current_user": current_user,
        "phase2_expediente_enabled": settings.PHASE2_EXPEDIENTE_ENABLED,
        "years": list(range(date.today().year - 2, date.today().year + 3)),
        "participant_residential": db.get(Residential, p.residential_id) if p.residential_id else None,
        "msg": msg,
    }
    context.update(_participant_form_catalogs(db))
    context.update(_participant_profile_context(db, participant_id=p.participant_id))

    return templates.TemplateResponse(request=request, name="ui/edit_participant.html", context=context)


def _build_expediente_profile_context(profile_fields: list, profile_values_by_field: dict[int, str]):
    profile_items = []
    missing_profile_fields = []
    for field in profile_fields:
        field_id = field.participant_profile_field_id
        value = profile_values_by_field.get(field_id, "") or ""
        has_value = bool(value.strip())
        is_historical = not (
            bool(getattr(field, "is_active", False))
            and bool(getattr(field, "applies_to_new_list", False))
        )
        if is_historical and not has_value:
            continue

        item = {
            "field": field,
            "value": value,
            "has_value": has_value,
            "is_historical": is_historical,
        }
        profile_items.append(item)
        if not is_historical and not has_value:
            missing_profile_fields.append(field)

    return {
        "profile_items": profile_items,
        "profile_fields": [item["field"] for item in profile_items],
        "profile_values_by_field": profile_values_by_field,
        "missing_profile_fields": missing_profile_fields,
        "missing_profile_count": len(missing_profile_fields),
    }


def _participant_attendance_conditions(
    participant_id: int,
    person_id: int | None,
    scoped_residential_id: int | None,
):
    identity_condition = Attendance.participant_id == participant_id
    if person_id is not None:
        identity_condition = or_(
            identity_condition,
            ProposalParticipant.person_id == person_id,
        )

    conditions = [
        identity_condition,
        Attendance.attended == True,  # noqa: E712
    ]
    if scoped_residential_id is not None:
        conditions.extend(
            [
                ActivitySession.residential_id == scoped_residential_id,
                or_(
                    Attendance.proposal_participant_id.is_(None),
                    ProposalParticipant.residential_id == scoped_residential_id,
                ),
            ]
        )
    return conditions


def _build_participant_formal_proposals_stmt(
    person_id: int,
    scoped_residential_id: int | None,
):
    stmt = (
        select(ProposalParticipant, Proposal)
        .join(Proposal, Proposal.proposal_id == ProposalParticipant.proposal_id)
        .where(ProposalParticipant.person_id == person_id)
        .order_by(Proposal.code, Proposal.name, ProposalParticipant.valid_from, ProposalParticipant.proposal_participant_id)
    )
    if scoped_residential_id is not None:
        stmt = stmt.where(ProposalParticipant.residential_id == scoped_residential_id)
    return stmt


def _build_participant_historical_proposals_stmt(
    participant_id: int,
    person_id: int | None,
    scoped_residential_id: int | None,
):
    return (
        select(Proposal)
        .select_from(Attendance)
        .outerjoin(
            ProposalParticipant,
            ProposalParticipant.proposal_participant_id == Attendance.proposal_participant_id,
        )
        .join(ActivitySession, ActivitySession.session_id == Attendance.session_id)
        .join(Proposal, Proposal.proposal_id == ActivitySession.proposal_id)
        .where(
            *_participant_attendance_conditions(
                participant_id,
                person_id,
                scoped_residential_id,
            )
        )
        .distinct()
        .order_by(Proposal.code, Proposal.name)
    )


def _build_participant_participation_stmt(
    participant_id: int,
    person_id: int | None,
    scoped_residential_id: int | None,
):
    return (
        select(
            Attendance,
            ActivitySession,
            ActivityCode,
            Employee,
            Proposal,
            ProposalParticipant,
        )
        .select_from(Attendance)
        .outerjoin(
            ProposalParticipant,
            ProposalParticipant.proposal_participant_id == Attendance.proposal_participant_id,
        )
        .join(ActivitySession, ActivitySession.session_id == Attendance.session_id)
        .join(ActivityCode, ActivityCode.activity_code_id == ActivitySession.activity_code_id)
        .join(Employee, Employee.employee_id == ActivitySession.employee_id)
        .outerjoin(Proposal, Proposal.proposal_id == ActivitySession.proposal_id)
        .where(
            *_participant_attendance_conditions(
                participant_id,
                person_id,
                scoped_residential_id,
            )
        )
        .order_by(
            ActivitySession.session_date.desc(),
            ActivitySession.session_id.desc(),
            Attendance.attendance_id.desc(),
        )
    )


def _apply_participant_participation_filters(
    stmt,
    from_date: date | None,
    to_date: date | None,
    proposal_id: int | None,
    activity: str,
):
    if from_date is not None:
        stmt = stmt.where(ActivitySession.session_date >= from_date)
    if to_date is not None:
        stmt = stmt.where(ActivitySession.session_date <= to_date)
    if proposal_id is not None:
        stmt = stmt.where(ActivitySession.proposal_id == proposal_id)
    if activity:
        activity_search = f"%{activity}%"
        stmt = stmt.where(
            or_(
                ActivityCode.code.ilike(activity_search),
                ActivityCode.description.ilike(activity_search),
            )
        )
    return stmt


_PARTICIPATION_MONTH_LABELS = (
    "",
    "Ene",
    "Feb",
    "Mar",
    "Abr",
    "May",
    "Jun",
    "Jul",
    "Ago",
    "Sep",
    "Oct",
    "Nov",
    "Dic",
)


def _shift_month_start(reference: date, months: int) -> date:
    month_index = reference.year * 12 + reference.month - 1 + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def _participant_participation_chart_period(
    from_date: date | None,
    to_date: date | None,
) -> tuple[date, date]:
    period_end = to_date or date.today()
    base_start = _shift_month_start(period_end.replace(day=1), -11)
    if from_date is None or from_date <= base_start:
        return base_start, period_end
    return from_date.replace(day=1), period_end


def _build_participant_participation_chart_stmt(
    participant_id: int,
    person_id: int | None,
    scoped_residential_id: int | None,
    period_start: date,
    period_end: date,
    proposal_id: int | None,
    activity: str,
):
    participation_year = func.year(ActivitySession.session_date)
    participation_month = func.month(ActivitySession.session_date)
    stmt = (
        select(
            participation_year.label("year"),
            participation_month.label("month"),
            func.count(Attendance.attendance_id).label("value"),
        )
        .select_from(Attendance)
        .outerjoin(
            ProposalParticipant,
            ProposalParticipant.proposal_participant_id == Attendance.proposal_participant_id,
        )
        .join(ActivitySession, ActivitySession.session_id == Attendance.session_id)
        .join(ActivityCode, ActivityCode.activity_code_id == ActivitySession.activity_code_id)
        .where(
            *_participant_attendance_conditions(
                participant_id,
                person_id,
                scoped_residential_id,
            )
        )
    )
    stmt = _apply_participant_participation_filters(
        stmt,
        period_start,
        period_end,
        proposal_id,
        activity,
    )
    return stmt.group_by(
        participation_year,
        participation_month,
    ).order_by(
        participation_year,
        participation_month,
    )


def _build_participation_chart_context(
    monthly_rows,
    period_start: date,
    period_end: date,
):
    monthly_values: dict[tuple[int, int], int] = {}
    for row in monthly_rows:
        key = (int(row.year), int(row.month))
        monthly_values[key] = monthly_values.get(key, 0) + max(0, int(row.value or 0))

    month_starts = []
    current_month = period_start
    while current_month <= period_end:
        month_starts.append(current_month)
        current_month = _shift_month_start(current_month, 1)

    max_value = max(monthly_values.values(), default=0)
    include_year = len({month_start.year for month_start in month_starts}) > 1
    chart_rows = []
    for month_start in month_starts:
        value = monthly_values.get((month_start.year, month_start.month), 0)
        percentage = round(value * 100 / max_value) if max_value else 0
        chart_rows.append(
            {
                "year": month_start.year,
                "month": month_start.month,
                "label": (
                    f"{_PARTICIPATION_MONTH_LABELS[month_start.month]} {month_start.year}"
                    if include_year
                    else _PARTICIPATION_MONTH_LABELS[month_start.month]
                ),
                "value": value,
                "percentage": min(100, max(0, int(percentage))),
            }
        )

    if not month_starts:
        period_label = ""
    else:
        first_month = month_starts[0]
        last_month = month_starts[-1]
        first_label = f"{_PARTICIPATION_MONTH_LABELS[first_month.month]} {first_month.year}"
        last_label = f"{_PARTICIPATION_MONTH_LABELS[last_month.month]} {last_month.year}"
        period_label = first_label if first_month == last_month else f"{first_label} – {last_label}"

    chart_total = sum(row["value"] for row in chart_rows)
    return {
        "participation_chart_rows": chart_rows,
        "participation_chart_total": chart_total,
        "participation_chart_period_label": period_label,
        "participation_chart_has_data": chart_total > 0,
    }


def _build_participant_participation_metrics_stmt(
    participant_id: int,
    person_id: int | None,
    scoped_residential_id: int | None,
):
    return (
        select(
            func.count(Attendance.attendance_id).label("participation_total"),
            func.max(ActivitySession.session_date).label("last_participation_date"),
        )
        .select_from(Attendance)
        .outerjoin(
            ProposalParticipant,
            ProposalParticipant.proposal_participant_id == Attendance.proposal_participant_id,
        )
        .join(ActivitySession, ActivitySession.session_id == Attendance.session_id)
        .where(
            *_participant_attendance_conditions(
                participant_id,
                person_id,
                scoped_residential_id,
            )
        )
    )


def _load_participant_expediente_context(
    db: Session,
    participant: Participant,
    *,
    current_user: User,
    return_query: str = "",
    participation_page: int = 1,
    participation_from_date: str | None = None,
    participation_to_date: str | None = None,
    participation_proposal_id: str | None = None,
    participation_activity: str | None = None,
):
    all_profile_fields = load_all_profile_fields(db)
    profile_values_by_field = build_profile_field_form_values(
        all_profile_fields,
        load_participant_profile_values(db, participant.participant_id),
    )
    profile_context = _build_expediente_profile_context(
        all_profile_fields,
        profile_values_by_field,
    )

    participant_residential = None
    if participant.residential_id:
        participant_residential = db.execute(
            select(Residential).where(
                Residential.residential_id == participant.residential_id
            )
        ).scalar_one_or_none()

    person = db.execute(
        select(Person).where(Person.legacy_participant_id == participant.participant_id)
    ).scalar_one_or_none()
    person_id = person.person_id if person else None
    scoped_residential_id = (
        None
        if has_global_residential_access(current_user)
        else participant.residential_id
    )

    proposal_participants_by_proposal_id: dict[int, dict[str, object | None]] = {}
    if person_id is not None:
        proposal_rows = db.execute(
            _build_participant_formal_proposals_stmt(
                person_id,
                scoped_residential_id,
            )
        ).all()
        for proposal_participant, proposal in proposal_rows:
            proposal_participants_by_proposal_id[proposal.proposal_id] = {
                "proposal_participant": proposal_participant,
                "proposal": proposal,
                "relationship_source": "formal",
            }

    historical_proposals = db.execute(
        _build_participant_historical_proposals_stmt(
            participant.participant_id,
            person_id,
            scoped_residential_id,
        )
    ).scalars().all()
    for proposal in historical_proposals:
        if proposal.proposal_id not in proposal_participants_by_proposal_id:
            proposal_participants_by_proposal_id[proposal.proposal_id] = {
                "proposal_participant": None,
                "proposal": proposal,
                "relationship_source": "historical",
            }

    proposal_participants = sorted(
        proposal_participants_by_proposal_id.values(),
        key=lambda row: (
            ((row["proposal"].code if row["proposal"] else "") or ""),
            ((row["proposal"].name if row["proposal"] else "") or ""),
        ),
    )

    from_date = _parse_optional_filter_date(participation_from_date)
    to_date = _parse_optional_filter_date(participation_to_date)
    if from_date is not None and to_date is not None and from_date > to_date:
        from_date, to_date = to_date, from_date

    proposal_id = _parse_optional_int(participation_proposal_id)
    if proposal_id is not None and proposal_id <= 0:
        proposal_id = None
    activity = (participation_activity or "").strip()
    participation_filters = {
        "from_date": from_date.isoformat() if from_date else "",
        "to_date": to_date.isoformat() if to_date else "",
        "proposal_id": str(proposal_id) if proposal_id is not None else "",
        "activity": activity,
    }

    base_participation_stmt = _build_participant_participation_stmt(
        participant.participant_id,
        person_id,
        scoped_residential_id,
    )
    filtered_participation_stmt = _apply_participant_participation_filters(
        base_participation_stmt,
        from_date,
        to_date,
        proposal_id,
        activity,
    )
    participation_total_items = db.execute(
        select(func.count()).select_from(
            filtered_participation_stmt.order_by(None).subquery()
        )
    ).scalar_one()
    participation_pagination = _paginate(
        total_items=participation_total_items,
        page=participation_page,
        per_page=25,
    )

    participation_result_rows = db.execute(
        filtered_participation_stmt
        .offset(participation_pagination["offset"])
        .limit(participation_pagination["per_page"])
    ).all()
    participation_rows = [
        {
            "attendance": attendance,
            "session": session,
            "activity_code": activity_code,
            "employee": employee,
            "proposal": proposal,
            "proposal_participant": proposal_participant,
            "source": (
                "Propuesta"
                if attendance.proposal_participant_id is not None
                else "New-list directo"
            ),
            "session_url": f"/ui/listado/{session.session_id}",
        }
        for (
            attendance,
            session,
            activity_code,
            employee,
            proposal,
            proposal_participant,
        ) in participation_result_rows
    ]

    metrics_row = db.execute(
        _build_participant_participation_metrics_stmt(
            participant.participant_id,
            person_id,
            scoped_residential_id,
        )
    ).one()

    participation_chart_period_start, participation_chart_period_end = (
        _participant_participation_chart_period(from_date, to_date)
    )
    participation_chart_monthly_rows = db.execute(
        _build_participant_participation_chart_stmt(
            participant.participant_id,
            person_id,
            scoped_residential_id,
            participation_chart_period_start,
            participation_chart_period_end,
            proposal_id,
            activity,
        )
    ).all()
    participation_chart_context = _build_participation_chart_context(
        participation_chart_monthly_rows,
        participation_chart_period_start,
        participation_chart_period_end,
    )
    normalized_return_query = _normalize_new_list_return_query(return_query)

    context = {
        **profile_context,
        **participation_chart_context,
        "participant_residential": participant_residential,
        "person": person,
        "proposal_participants": proposal_participants,
        "proposal_count": len(proposal_participants),
        "participation_rows": participation_rows,
        "participation_total": metrics_row.participation_total or 0,
        "last_participation_date": metrics_row.last_participation_date,
        "participation_filters": participation_filters,
        "participation_pagination": participation_pagination,
        "participation_first_url": _build_participation_url(
            participant.participant_id,
            normalized_return_query,
            participation_filters,
            1,
        ),
        "participation_prev_url": _build_participation_url(
            participant.participant_id,
            normalized_return_query,
            participation_filters,
            participation_pagination["prev_page"] or 1,
        ),
        "participation_next_url": _build_participation_url(
            participant.participant_id,
            normalized_return_query,
            participation_filters,
            participation_pagination["next_page"]
            or participation_pagination["total_pages"],
        ),
        "participation_last_url": _build_participation_url(
            participant.participant_id,
            normalized_return_query,
            participation_filters,
            participation_pagination["total_pages"],
        ),
        "participation_clear_url": _build_participation_url(
            participant.participant_id,
            normalized_return_query,
            {},
        ),
    }
    return context


@router.post("/new-list/{participant_id}/edit")
async def edit_participant_save(
    participant_id: int,
    expediente_num: str | None = Form(default=None),
    exp_year: int | None = Form(default=None),
    exp_employee_initials: str | None = Form(default=None),
    exp_seq4: str | None = Form(default=None),
    nombre: str = Form(...),
    inicial: str | None = Form(default=None),
    apellido_paterno: str = Form(...),
    apellido_materno: str | None = Form(default=None),
    fecha_nacimiento: str | None = Form(default=None),
    genero: str | None = Form(default=None),
    edificio: str | None = Form(default=None),
    apart: str | None = Form(default=None),
    estatus: str | None = Form(default=None),
    vca: str | None = Form(default=None),
    primera_vez: str | None = Form(default=None),
    escolaridad_participante: str | None = Form(default=None),
    composicion_familiar: str | None = Form(default=None),
    grupo_familiar: str | None = Form(default=None),
    relacion_familiar: str | None = Form(default=None),
    fuente_ingreso_principal: str | None = Form(default=None),
    rango_ingreso: str | None = Form(default=None),
    is_head_of_household: str | None = Form(default=None),
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    p = db.execute(
        select(Participant).where(Participant.participant_id == participant_id)
    ).scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="Participante no existe.")

    _check_participant_access(p, current_user, request)
    record_residential_id = p.residential_id or require_record_residential_id(request, current_user)
    record_residential = db.get(Residential, record_residential_id)
    if record_residential is None:
        return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", "Error: El residencial histórico no está disponible.")

    normalized_gender = _normalize_required_participant_gender(genero)
    if normalized_gender is None:
        return _redirect_with_msg(
            f"/ui/new-list/{participant_id}/edit",
            "Error: Selecciona el sexo del participante (F o M).",
        )

    phase2_expediente_enabled = settings.PHASE2_EXPEDIENTE_ENABLED
    if phase2_expediente_enabled:
        if exp_year is None:
            return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", "Error: Selecciona el año del expediente.")

        initials = record_residential.code.strip().upper()
        if not initials:
            return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", "Error: El residencial no tiene un código válido.")

        seq4 = (exp_seq4 or "").strip()
        if not (len(seq4) == 4 and seq4.isdigit()):
            return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", "Error: Los 4 dígitos deben ser exactamente 4 números (ej. 0001).")

        used_seq = db.execute(
            select(Participant).where(
                Participant.residential_id == record_residential_id,
                Participant.exp_seq4 == seq4,
                Participant.participant_id != p.participant_id,
            )
        ).scalar_one_or_none()
        if used_seq:
            return _redirect_with_msg(
                f"/ui/new-list/{participant_id}/edit",
                f"Error: El número {seq4} ya fue utilizado en el residencial {initials}.",
            )

        expediente_num_final = build_expediente_number(
            year=exp_year,
            residential_code=initials,
            sequence=seq4,
        )
    else:
        expediente_num_final = (expediente_num or "").strip()
        if not expediente_num_final:
            return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", "Error: Número de expediente es requerido.")

    exists = db.execute(
        select(Participant).where(
            Participant.expediente_num == expediente_num_final,
            Participant.participant_id != p.participant_id,
        )
    ).scalar_one_or_none()
    if exists:
        return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", "Error: El expediente ya existe.")

    try:
        require_available_number(db, record_residential_id, exp_seq4, participant_id=participant_id,
                                 expediente_num=expediente_num_final)
        if db.scalar(select(Participant.residential_id).where(Participant.participant_id == participant_id)) != record_residential_id:
            raise HTTPException(409, "El participante fue trasladado. Recargue el expediente antes de editarlo.")
    except HTTPException as exc:
        return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", str(exc.detail))

    initial_error = _participant_initial_error(inicial)
    if initial_error:
        return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", initial_error)

    profile_fields = load_active_new_list_fields(db)
    form_data: FormData = await request.form()
    profile_field_values = extract_profile_field_inputs(form_data, profile_fields)
    profile_field_errors = validate_profile_field_inputs(profile_fields, profile_field_values)
    if profile_field_errors:
        return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", profile_field_errors[0])

    normalized_estatus = (estatus or "").strip()
    participant_is_active = normalized_estatus.lower() in {"activo", "active"}
    marked_as_head_of_household = is_head_of_household == "on"

    if marked_as_head_of_household and participant_is_active:
        try:
            require_head_of_household_allowed(
                db,
                residential_id=record_residential_id,
                edificio=edificio,
                apart=apart,
                exclude_participant_id=p.participant_id,
            )
        except HTTPException as exc:
            return _redirect_with_msg(f"/ui/new-list/{participant_id}/edit", str(exc.detail))

    participant_values = {
        "residential_id": record_residential_id,
        "expediente_num": expediente_num_final,
        "nombre": nombre,
        "inicial": inicial,
        "apellido_paterno": apellido_paterno,
        "apellido_materno": apellido_materno,
        "fecha_nacimiento": _parse_date(fecha_nacimiento),
        "genero": normalized_gender,
        "edificio": edificio,
        "apart": apart,
        "estatus": normalized_estatus or None,
        "is_active": participant_is_active,
        "vca": vca,
        "primera_vez": primera_vez,
        "escolaridad_participante": escolaridad_participante,
        "composicion_familiar": composicion_familiar,
        "grupo_familiar": grupo_familiar,
        "relacion_familiar": relacion_familiar,
        "fuente_ingreso_principal": fuente_ingreso_principal,
        "rango_ingreso": rango_ingreso,
        "is_head_of_household": marked_as_head_of_household,
    }
    if phase2_expediente_enabled:
        participant_values.update(
            exp_year=exp_year,
            exp_employee_initials=initials,
            exp_seq4=seq4,
        )

    db.execute(
        update(Participant)
        .where(Participant.participant_id == p.participant_id)
        .values(**participant_values)
        .execution_options(synchronize_session=False)
    )
    save_profile_field_values(db, p, profile_fields, profile_field_values)
    db.commit()

    return _redirect_with_msg("/ui/new-list", "Participante actualizado exitosamente.")


# ============================================================
# LISTADO - SESIONES
# ============================================================

@router.get("/listado", response_class=HTMLResponse)
def listado_selector(
    request: Request,
    control_number: str | None = None,
    residential_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    proposal_id: str | None = None,
    month: str | None = None,
    year: str | None = None,
    page: int = 1,
    per_page: int = 25,
    msg: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return _render_listado_selector(
        request=request,
        db=db,
        current_user=current_user,
        control_number=control_number,
        residential_id=residential_id,
        from_date=from_date,
        to_date=to_date,
        proposal_id=proposal_id,
        month=month,
        year=year,
        page=page,
        per_page=per_page,
        msg=msg,
    )


@router.get("/listado/export.csv")
def export_sessions_csv(
    request: Request,
    control_number: str | None = None,
    residential_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    proposal_id: str | None = None,
    month: str | None = None,
    year: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    fd = _parse_date(from_date) if from_date else None
    td = _parse_date(to_date) if to_date else None
    proposal_id_int = int(proposal_id) if proposal_id and proposal_id.strip() else None
    month_int = int(month) if month and month.strip() else None
    year_int = int(year) if year and year.strip() else None
    control_number_text = (control_number or "").strip()
    residential_id_int = (
        _parse_optional_int(residential_id)
        if has_global_residential_access(current_user)
        else require_record_residential_id(request, current_user)
    )

    stmt = _build_sessions_stmt(current_user)
    stmt = _apply_session_residential_filter(
        stmt,
        current_user,
        residential_id_int,
        user_joined=True,
    )
    stmt = _apply_session_filters(stmt, fd, td, proposal_id_int, month_int, year_int)
    stmt = _apply_session_proposal_visibility(stmt, proposal_id_int)
    if control_number_text:
        stmt = stmt.where(ActivitySession.control_number.ilike(f"%{control_number_text}%"))
    sessions = db.execute(stmt).all()

    rows = []
    for s in sessions:
        rows.append([
            s.session_id,
            s.control_number or "",
            s.session_date.isoformat() if s.session_date else "",
            s.proposal_code or "",
            s.proposal_name or "",
            s.code or "",
            s.description or "",
            s.employee_code or "",
            s.full_name or "",
            s.hours or "",
        ])

    return _csv_response(
        filename=f"sesiones_{date.today().isoformat()}.csv",
        headers=[
            "session_id",
            "control_number",
            "fecha",
            "propuesta_codigo",
            "propuesta_nombre",
            "actividad_codigo",
            "actividad_descripcion",
            "empleado_codigo",
            "empleado_nombre",
            "horas",
        ],
        rows=rows,
    )


def _render_open_session(
    request: Request,
    session_id: int,
    db: Session,
    current_user: User,
    control_number: str | None = None,
    residential_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    proposal_id: str | None = None,
    month: str | None = None,
    year: str | None = None,
    page: int | None = None,
    per_page: int | None = None,
    msg: str | None = None,
    edit_form: dict | None = None,
    open_edit_session_form: bool = False,
):
    s = db.get(ActivitySession, session_id)
    if not s:
        raise HTTPException(status_code=404, detail="SesiÃ³n no encontrada.")

    _check_session_access(s, current_user, request)

    activity_code = db.get(ActivityCode, s.activity_code_id)
    employee = db.get(Employee, s.employee_id)
    proposal = db.get(Proposal, s.proposal_id) if s.proposal_id else None
    proposal_is_finalized = is_proposal_finalized(proposal)
    session_period_locked = bool(proposal and is_session_date_in_locked_period(proposal, s.session_date))

    activity_codes = _load_activity_codes_for_proposal(db, s.proposal_id, active_only=True)
    employees = db.execute(
        select(Employee).where(Employee.is_active == True).order_by(Employee.full_name)  # noqa: E712
    ).scalars().all()
    proposals = db.execute(select(Proposal).order_by(Proposal.code)).scalars().all()

    proposal_participant_rows = _load_session_proposal_participants(db, s, current_user)

    att_stmt = select(Attendance.proposal_participant_id).where(
        Attendance.session_id == session_id,
        Attendance.attended == True,
        Attendance.proposal_participant_id.is_not(None),
    )
    attended_ids = set(db.execute(att_stmt).scalars().all())

    list_query_params = {
        "control_number": control_number or "",
        "residential_id": residential_id or "",
        "proposal_id": proposal_id or "",
        "month": month or "",
        "year": year or "",
        "from_date": from_date or "",
        "to_date": to_date or "",
        "page": page or "",
        "per_page": per_page or "",
    }
    list_query_string = urlencode({k: v for k, v in list_query_params.items() if v not in (None, "")})
    back_to_list_url = f"/ui/listado?{list_query_string}" if list_query_string else "/ui/listado"
    session_date_min, session_date_max = _session_date_bounds()

    return templates.TemplateResponse(
        request=request,
        name="ui/listado.html",
        context={
            "request": request,
            "session": s,
            "activity_code": activity_code,
            "employee": employee,
            "proposal": proposal,
            "proposal_is_finalized": proposal_is_finalized,
            "session_period_locked": session_period_locked,
            "session_period_lock_label": proposal_locked_through_label(proposal),
            "activity_codes": activity_codes,
            "employees": employees,
            "proposals": proposals,
            "proposal_participant_rows": proposal_participant_rows,
            "attendance_age_range_options": ATTENDANCE_AGE_RANGE_OPTIONS,
            "attended_ids": attended_ids,
            "current_user": current_user,
            "phase2_expediente_enabled": settings.PHASE2_EXPEDIENTE_ENABLED,
            "years": list(range(MIN_REPORTING_YEAR, date.today().year + 1)),
            "session_date_min": session_date_min.isoformat(),
            "session_date_max": session_date_max.isoformat(),
            "msg": msg,
            "back_to_list_url": back_to_list_url,
            "edit_form": edit_form or {},
            "open_edit_session_form": open_edit_session_form,
        },
    )


@router.get("/listado/export-attendance.csv")
def export_attendance_csv(
    request: Request,
    control_number: str | None = None,
    residential_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    proposal_id: str | None = None,
    month: str | None = None,
    year: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    fd = _parse_date(from_date) if from_date else None
    td = _parse_date(to_date) if to_date else None
    proposal_id_int = int(proposal_id) if proposal_id and proposal_id.strip() else None
    month_int = int(month) if month and month.strip() else None
    year_int = int(year) if year and year.strip() else None
    control_number_text = (control_number or "").strip()
    residential_id_int = (
        _parse_optional_int(residential_id)
        if has_global_residential_access(current_user)
        else require_record_residential_id(request, current_user)
    )

    has_proposal_snapshot = ProposalParticipant.proposal_participant_id.is_not(None)
    stmt = (
        select(
            ActivitySession.session_id,
            ActivitySession.control_number,
            ActivitySession.session_date,
            Proposal.code.label("proposal_code"),
            Proposal.name.label("proposal_name"),
            ActivityCode.code.label("activity_code"),
            ActivityCode.description.label("activity_description"),
            Employee.employee_code,
            Employee.full_name.label("employee_name"),
            Participant.participant_id,
            case(
                (has_proposal_snapshot, ProposalParticipant.expediente_num),
                else_=Participant.expediente_num,
            ).label("expediente_num"),
            case(
                (has_proposal_snapshot, ProposalParticipant.nombre),
                else_=Participant.nombre,
            ).label("nombre"),
            case(
                (has_proposal_snapshot, ProposalParticipant.apellido_paterno),
                else_=Participant.apellido_paterno,
            ).label("apellido_paterno"),
            case(
                (has_proposal_snapshot, ProposalParticipant.apellido_materno),
                else_=Participant.apellido_materno,
            ).label("apellido_materno"),
            case(
                (has_proposal_snapshot, ProposalParticipant.genero),
                else_=Participant.genero,
            ).label("genero"),
            case(
                (has_proposal_snapshot, ProposalParticipant.estatus),
                else_=Participant.estatus,
            ).label("estatus"),
            Attendance.attended,
        )
        .join(Attendance, Attendance.session_id == ActivitySession.session_id)
        .join(Participant, Participant.participant_id == Attendance.participant_id)
        .outerjoin(Person, Person.legacy_participant_id == Participant.participant_id)
        .outerjoin(
            ProposalParticipant,
            session_snapshot_join(),
        )
        .join(ActivityCode, ActivitySession.activity_code_id == ActivityCode.activity_code_id)
        .join(Employee, ActivitySession.employee_id == Employee.employee_id)
        .outerjoin(Proposal, ActivitySession.proposal_id == Proposal.proposal_id)
        .where(Attendance.attended == True)  # noqa: E712
        .order_by(
            ActivitySession.session_date.desc(),
            ActivitySession.session_id.desc(),
            Participant.apellido_paterno,
            Participant.nombre,
        )
    )

    stmt = _apply_session_residential_filter(
        stmt,
        current_user,
        residential_id_int,
        user_joined=False,
    )

    stmt = _apply_session_filters(stmt, fd, td, proposal_id_int, month_int, year_int)
    if control_number_text:
        stmt = stmt.where(ActivitySession.control_number.ilike(f"%{control_number_text}%"))
    attendance_rows = db.execute(stmt).all()

    rows = []
    for row in attendance_rows:
        rows.append([
            row.session_id,
            row.control_number or "",
            row.session_date.isoformat() if row.session_date else "",
            row.proposal_code or "",
            row.proposal_name or "",
            row.activity_code or "",
            row.activity_description or "",
            row.employee_code or "",
            row.employee_name or "",
            row.participant_id,
            row.expediente_num or "",
            row.nombre or "",
            row.apellido_paterno or "",
            row.apellido_materno or "",
            row.genero or "",
            row.estatus or "",
            "Sí" if row.attended else "No",
        ])

    return _csv_response(
        filename=f"asistencias_{date.today().isoformat()}.csv",
        headers=[
            "session_id",
            "control_number",
            "fecha",
            "propuesta_codigo",
            "propuesta_nombre",
            "actividad_codigo",
            "actividad_descripcion",
            "empleado_codigo",
            "empleado_nombre",
            "participant_id",
            "expediente_num",
            "nombre",
            "apellido_paterno",
            "apellido_materno",
            "genero",
            "estatus",
            "asistio",
        ],
        rows=rows,
    )


@router.post("/listado/create-session")
def create_session_ui(
    request: Request,
    session_date: str = Form(...),
    residential_id: int | None = Form(default=None),
    activity_code_id: int = Form(...),
    employee_id: int = Form(...),
    proposal_id: int | None = Form(default=None),
    hours_minutes: float | None = Form(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    parsed_session_date, session_date_error = _validate_session_date(session_date)
    if session_date_error:
        return _render_listado_selector(
            request=request,
            db=db,
            current_user=current_user,
            residential_id=str(residential_id) if residential_id else None,
            msg=session_date_error,
            create_form={
                "session_date": session_date,
                "activity_code_id": activity_code_id,
                "employee_id": employee_id,
                "proposal_id": proposal_id,
                "hours_minutes": hours_minutes,
            },
        )

    proposal = None
    if proposal_id:
        proposal = db.get(Proposal, proposal_id)
        if not proposal:
            return _redirect_with_msg("/ui/listado", "Error: La propuesta seleccionada no existe.")
        redirect = _redirect_if_proposal_finalized(
            proposal,
            "/ui/listado",
            "Error: La propuesta seleccionada está finalizada y no permite crear sesiones.",
        )
        if redirect:
            return redirect
        try:
            require_session_date_in_open_period(
                proposal,
                parsed_session_date,
                message=f"Error: La propuesta seleccionada tiene periodos cerrados hasta {proposal_locked_through_label(proposal)} y no permite crear sesiones en ese rango.",
            )
        except HTTPException as exc:
            return _render_listado_selector(
                request=request,
                db=db,
                current_user=current_user,
                residential_id=str(residential_id) if residential_id else None,
                msg=str(exc.detail),
                create_form={
                    "session_date": session_date,
                    "activity_code_id": activity_code_id,
                    "employee_id": employee_id,
                    "proposal_id": proposal_id,
                    "hours_minutes": hours_minutes,
                },
            )

    try:
        require_session_date_not_future(parsed_session_date)
    except HTTPException as exc:
        return _render_listado_selector(
            request=request,
            db=db,
            current_user=current_user,
            residential_id=str(residential_id) if residential_id else None,
            msg=str(exc.detail),
            create_form={
                "session_date": session_date,
                "activity_code_id": activity_code_id,
                "employee_id": employee_id,
                "proposal_id": proposal_id,
                "hours_minutes": hours_minutes,
            },
        )

    activity_code = db.get(ActivityCode, activity_code_id)
    if not activity_code:
        return _redirect_with_msg("/ui/listado", "Error: El código de actividad seleccionado no existe.")
    if not activity_code_allowed_for_proposal(db, activity_code, proposal_id):
        return _redirect_with_msg("/ui/listado", "Error: La actividad no pertenece a la propuesta seleccionada.")
    employee = db.get(Employee, employee_id)
    if not employee:
        return _redirect_with_msg("/ui/listado", "Error: El empleado seleccionado no existe.")
    try:
        record_residential_id = require_write_residential_id(
            request,
            current_user,
            db,
            residential_id,
        )
    except HTTPException as exc:
        return _redirect_with_msg("/ui/listado", f"Error: {exc.detail}")
    record_residential = db.get(Residential, record_residential_id)
    if record_residential is None or not record_residential.code.strip():
        return _redirect_with_msg("/ui/listado", "Error: El residencial activo no tiene un código válido.")

    s = ActivitySession(
        session_date=parsed_session_date,
        activity_code_id=activity_code_id,
        employee_id=employee_id,
        proposal_id=proposal.proposal_id if proposal else None,
        hours=_hours_from_minutes(hours_minutes),
        residential_id=record_residential_id,
        created_by_user_id=current_user.user_id,
    )

    change_months(db, current_user, [(s.proposal_id, s.residential_id, s.session_date)], reason="Se creó una actividad")
    db.add(s)
    db.flush()
    persist_session_control_number(db, s, record_residential.code)
    db.commit()
    db.refresh(s)

    return _redirect_with_msg(f"/ui/listado/{s.session_id}", "Sesión creada exitosamente.")


# ============================================================
# LISTADO - OPEN SESSION (mark attendance)
# ============================================================

@router.get("/listado/{session_id}", response_class=HTMLResponse)
def open_session(
    session_id: int,
    request: Request,
    control_number: str | None = None,
    residential_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    proposal_id: str | None = None,
    month: str | None = None,
    year: str | None = None,
    page: OptionalQueryInt = None,
    per_page: OptionalQueryInt = None,
    msg: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    s = db.get(ActivitySession, session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Sesión no encontrada.")

    _check_session_access(s, current_user, request)

    activity_code = db.get(ActivityCode, s.activity_code_id)
    employee = db.get(Employee, s.employee_id)
    proposal = db.get(Proposal, s.proposal_id) if s.proposal_id else None
    proposal_is_finalized = is_proposal_finalized(proposal)

    activity_codes = _load_activity_codes_for_proposal(db, s.proposal_id, active_only=True)
    employees = db.execute(
        select(Employee).where(Employee.is_active == True).order_by(Employee.full_name)  # noqa: E712
    ).scalars().all()
    proposals = db.execute(select(Proposal).order_by(Proposal.code)).scalars().all()

    proposal_participant_rows = _load_session_proposal_participants(db, s, current_user)

    att_stmt = select(Attendance.proposal_participant_id).where(
        Attendance.session_id == session_id,
        Attendance.attended == True,
        Attendance.proposal_participant_id.is_not(None),
    )
    attended_ids = set(db.execute(att_stmt).scalars().all())

    list_query_params = {
        "control_number": control_number or "",
        "residential_id": residential_id or "",
        "proposal_id": proposal_id or "",
        "month": month or "",
        "year": year or "",
        "from_date": from_date or "",
        "to_date": to_date or "",
        "page": page or "",
        "per_page": per_page or "",
    }
    list_query_string = urlencode({k: v for k, v in list_query_params.items() if v not in (None, "")})
    back_to_list_url = f"/ui/listado?{list_query_string}" if list_query_string else "/ui/listado"
    session_date_min, session_date_max = _session_date_bounds()

    return templates.TemplateResponse(
        request=request,
        name="ui/listado.html",
        context={
            "request": request,
            "session": s,
            "activity_code": activity_code,
            "employee": employee,
            "proposal": proposal,
            "proposal_is_finalized": proposal_is_finalized,
            "activity_codes": activity_codes,
            "employees": employees,
            "proposals": proposals,
            "proposal_participant_rows": proposal_participant_rows,
            "attendance_age_range_options": ATTENDANCE_AGE_RANGE_OPTIONS,
            "attended_ids": attended_ids,
            "current_user": current_user,
            "phase2_expediente_enabled": settings.PHASE2_EXPEDIENTE_ENABLED,
            "years": list(range(MIN_REPORTING_YEAR, date.today().year + 1)),
            "session_date_min": session_date_min.isoformat(),
            "session_date_max": session_date_max.isoformat(),
            "msg": msg,
            "back_to_list_url": back_to_list_url,
        },
    )


@router.post("/listado/{session_id}")
async def save_attendance(
    session_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    s = db.get(ActivitySession, session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Sesión no encontrada.")

    _check_session_access(s, current_user, request)
    lock_residential(db, s.residential_id)
    db.refresh(s)

    try:
        require_session_proposal_not_finalized(
            db,
            s,
            message="Error: La propuesta de esta sesión está finalizada y no permite modificar asistencias.",
        )
        proposal = db.get(Proposal, s.proposal_id) if s.proposal_id else None
        require_session_date_in_open_period(
            proposal,
            s.session_date,
            message=f"Error: La propuesta de esta sesión tiene periodos cerrados hasta {proposal_locked_through_label(proposal)} y no permite modificar asistencias de ese periodo.",
        )
    except HTTPException as exc:
        return _redirect_with_msg(f"/ui/listado/{session_id}", str(exc.detail))

    if not s.proposal_id:
        return _redirect_with_msg(
            f"/ui/listado/{session_id}",
            "Error: Esta fase solo permite guardar asistencias nuevas usando participantes operativos de sesiones con propuesta.",
        )

    existing_locked_inactive_ids = set(
        db.execute(
            select(Attendance.proposal_participant_id)
            .join(
                ProposalParticipant,
                ProposalParticipant.proposal_participant_id == Attendance.proposal_participant_id,
            )
            .where(
                Attendance.session_id == session_id,
                Attendance.attended == True,  # noqa: E712
                Attendance.proposal_participant_id.is_not(None),
                ProposalParticipant.is_active == False,  # noqa: E712
            )
        ).scalars().all()
    )

    form = await request.form()
    present = [int(v) for v in form.getlist("present")]
    present_ids = list(dict.fromkeys(present + list(existing_locked_inactive_ids)))

    if present_ids:
        pp_stmt = select(ProposalParticipant).where(
            ProposalParticipant.proposal_participant_id.in_(present_ids)
        )
        if s.residential_id is not None:
            pp_stmt = pp_stmt.where(ProposalParticipant.residential_id == s.residential_id)

        selected_participants = db.execute(pp_stmt).scalars().all()
        selected_map = {
            p.proposal_participant_id: p
            for p in selected_participants
        }

        missing_ids = [pid for pid in present_ids if pid not in selected_map]
        if missing_ids:
            return _redirect_with_msg(
                f"/ui/listado/{session_id}",
                "Error: No tienes permiso para registrar asistencia para uno o más participantes operativos.",
            )

        invalid_proposal_ids = [
            pid for pid, proposal_participant in selected_map.items()
            if proposal_participant.proposal_id != s.proposal_id
        ]
        if invalid_proposal_ids:
            return _redirect_with_msg(
                f"/ui/listado/{session_id}",
                "Error: Uno o más participantes operativos no pertenecen a la propuesta de esta sesión.",
            )

        if any(not eligible_on_date(record, s.session_date) for record in selected_map.values()):
            return _redirect_with_msg(f"/ui/listado/{session_id}",
                                      "Error: El participante no pertenecía a este residencial en la fecha de la sesión.")

        inactive_ids = [
            pid for pid, proposal_participant in selected_map.items()
            if not bool(getattr(proposal_participant, "is_active", False))
        ]
        newly_selected_inactive_ids = [
            pid for pid in inactive_ids
            if pid not in existing_locked_inactive_ids
        ]
        if newly_selected_inactive_ids:
            return _redirect_with_msg(
                f"/ui/listado/{session_id}",
                "Error: No se puede registrar asistencia para participantes operativos inactivos.",
            )

    change_months(db, current_user, [(s.proposal_id, s.residential_id, s.session_date)], reason="Se guardaron asistencias")
    db.execute(
        delete(Attendance).where(Attendance.session_id == session_id)
    )

    legacy_participant_map: dict[int, int | None] = {}
    if present_ids:
        person_rows = db.execute(
            select(ProposalParticipant.proposal_participant_id, Person.legacy_participant_id)
            .join(Person, Person.person_id == ProposalParticipant.person_id)
            .where(ProposalParticipant.proposal_participant_id.in_(present_ids))
        ).all()
        legacy_participant_map = {
            proposal_participant_id: legacy_participant_id
            for proposal_participant_id, legacy_participant_id in person_rows
        }

    for proposal_participant_id in present_ids:
        att = Attendance(
            participant_id=legacy_participant_map.get(proposal_participant_id),
            proposal_participant_id=proposal_participant_id,
            session_id=session_id,
            attended=True,
            marked_by=current_user.username,
        )
        db.add(att)

    db.commit()

    return _redirect_with_msg(f"/ui/listado/{session_id}", "Asistencia guardada exitosamente.")


@router.post("/listado/{session_id}/clear-attendance")
def clear_attendance(
    session_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    s = db.get(ActivitySession, session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Sesión no encontrada.")

    if not is_admin_or_supervisor(current_user):
        raise HTTPException(status_code=403, detail="Acceso denegado.")

    _check_session_access(s, current_user, request)
    lock_residential(db, s.residential_id)
    db.refresh(s)

    try:
        require_session_proposal_not_finalized(
            db,
            s,
            message="Error: La propuesta de esta sesión está finalizada y no permite eliminar asistencias.",
        )
        proposal = db.get(Proposal, s.proposal_id) if s.proposal_id else None
        require_session_date_in_open_period(
            proposal,
            s.session_date,
            message=f"Error: La propuesta de esta sesión tiene periodos cerrados hasta {proposal_locked_through_label(proposal)} y no permite eliminar asistencias de ese periodo.",
        )
    except HTTPException as exc:
        return _redirect_with_msg(f"/ui/listado/{session_id}", str(exc.detail))

    change_months(db, current_user, [(s.proposal_id, s.residential_id, s.session_date)], reason="Se eliminaron asistencias")
    db.execute(
        delete(Attendance).where(Attendance.session_id == session_id)
    )
    db.commit()

    return _redirect_with_msg(f"/ui/listado/{session_id}", "Asistencias eliminadas exitosamente.")


@router.post("/listado/{session_id}/edit")
def edit_session(
    session_id: int,
    request: Request,
    session_date: str = Form(...),
    activity_code_id: int = Form(...),
    employee_id: int = Form(...),
    proposal_id: int | None = Form(default=None),
    hours_minutes: float | None = Form(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    s = db.get(ActivitySession, session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Sesión no encontrada.")

    parsed_session_date, session_date_error = _validate_session_date(session_date)
    if session_date_error:
        return _render_open_session(
            request=request,
            session_id=session_id,
            db=db,
            current_user=current_user,
            msg=session_date_error,
            edit_form={
                "session_date": session_date,
                "activity_code_id": activity_code_id,
                "employee_id": employee_id,
                "proposal_id": proposal_id,
                "hours_minutes": hours_minutes,
            },
            open_edit_session_form=True,
        )

    assert parsed_session_date is not None
    _check_session_access(s, current_user, request)
    lock_residential(db, s.residential_id)
    db.refresh(s)

    try:
        require_session_proposal_not_finalized(
            db,
            s,
            message="Error: La propuesta de esta sesión está finalizada y no permite editar la sesión.",
        )
        current_proposal = db.get(Proposal, s.proposal_id) if s.proposal_id else None
        require_session_date_in_open_period(
            current_proposal,
            s.session_date,
            message=f"Error: La propuesta de esta sesión tiene periodos cerrados hasta {proposal_locked_through_label(current_proposal)} y no permite editar la sesión.",
        )
    except HTTPException as exc:
        return _redirect_with_msg(f"/ui/listado/{session_id}", str(exc.detail))

    try:
        require_session_date_not_future(parsed_session_date)
    except HTTPException as exc:
        return _render_open_session(
            request=request,
            session_id=session_id,
            db=db,
            current_user=current_user,
            msg=str(exc.detail),
            edit_form={
                "session_date": session_date,
                "activity_code_id": activity_code_id,
                "employee_id": employee_id,
                "proposal_id": proposal_id,
                "hours_minutes": hours_minutes,
            },
            open_edit_session_form=True,
        )

    if proposal_id:
        proposal = db.get(Proposal, proposal_id)
        if not proposal:
            return _redirect_with_msg(f"/ui/listado/{session_id}", "Error: La propuesta seleccionada no existe.")
        redirect = _redirect_if_proposal_finalized(
            proposal,
            f"/ui/listado/{session_id}",
            "Error: La propuesta seleccionada está finalizada y no permite editar sesiones.",
        )
        if redirect:
            return redirect
        try:
            require_session_date_in_open_period(
                proposal,
                parsed_session_date,
                message=f"Error: La propuesta seleccionada tiene periodos cerrados hasta {proposal_locked_through_label(proposal)} y no permite editar sesiones en ese rango.",
            )
        except HTTPException as exc:
            return _render_open_session(
                request=request,
                session_id=session_id,
                db=db,
                current_user=current_user,
                msg=str(exc.detail),
                edit_form={
                    "session_date": session_date,
                    "activity_code_id": activity_code_id,
                    "employee_id": employee_id,
                    "proposal_id": proposal_id,
                    "hours_minutes": hours_minutes,
                },
                open_edit_session_form=True,
            )
        selected_proposal_id = proposal.proposal_id
    else:
        selected_proposal_id = None

    activity_code = db.get(ActivityCode, activity_code_id)
    if not activity_code:
        return _redirect_with_msg(f"/ui/listado/{session_id}", "Error: El código de actividad seleccionado no existe.")
    if not activity_code_allowed_for_proposal(db, activity_code, selected_proposal_id):
        return _redirect_with_msg(f"/ui/listado/{session_id}", "Error: La actividad no pertenece a la propuesta seleccionada.")

    try:
        require_session_stay_compatibility(db, s, parsed_session_date, selected_proposal_id)
    except HTTPException as exc:
        return _redirect_with_msg(f"/ui/listado/{session_id}", str(exc.detail))
    record_residential = db.get(Residential, s.residential_id) if s.residential_id else None
    change_months(db, current_user, [
        (s.proposal_id, s.residential_id, s.session_date),
        (selected_proposal_id, s.residential_id, parsed_session_date),
    ], reason="Se modificó una actividad")
    update_session_fields(
        db,
        s,
        record_residential.code if record_residential else None,
        session_date=parsed_session_date,
        activity_code_id=activity_code_id,
        employee_id=employee_id,
        proposal_id=selected_proposal_id,
        hours=_hours_from_minutes(hours_minutes),
    )
    db.commit()

    return _redirect_with_msg(f"/ui/listado/{session_id}", "Sesión actualizada exitosamente.")


@router.post("/listado/{session_id}/delete")
def delete_session(
    session_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not is_admin_or_supervisor(current_user):
        raise HTTPException(status_code=403, detail="Acceso denegado.")

    s = db.get(ActivitySession, session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Sesión no encontrada.")

    _check_session_access(s, current_user, request)
    lock_residential(db, s.residential_id)
    db.refresh(s)

    try:
        require_session_proposal_not_finalized(
            db,
            s,
            message="Error: La propuesta de esta sesión está finalizada y no permite eliminar la sesión.",
        )
        proposal = db.get(Proposal, s.proposal_id) if s.proposal_id else None
        require_session_date_in_open_period(
            proposal,
            s.session_date,
            message=f"Error: La propuesta de esta sesión tiene periodos cerrados hasta {proposal_locked_through_label(proposal)} y no permite eliminar la sesión.",
        )
    except HTTPException as exc:
        return _redirect_with_msg("/ui/listado", str(exc.detail))

    change_months(db, current_user, [(s.proposal_id, s.residential_id, s.session_date)], reason="Se eliminó una actividad")
    db.execute(
        delete(Attendance).where(Attendance.session_id == session_id)
    )
    db.execute(
        delete(ActivitySession).where(ActivitySession.session_id == session_id)
    )

    db.commit()

    return _redirect_with_msg("/ui/listado", "Sesión eliminada exitosamente.")
