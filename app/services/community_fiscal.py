"""Fiscal services flush only; callers authorize, commit, and roll back failures."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timezone
import json
from typing import Iterable

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.community import CPFiscalYear, CPParticipant, CPParticipantProgram, CPProgram, _utcnow
from app.models.community_fiscal import CPFiscalEnrollment, CPFiscalParticipant, CPFiscalState, CPEnrollmentPeriod
from app.services.community import INTAKE_FIELDS, _date, _text, _validate_actor
from app.services.community_period_scope import require_period_program


SNAPSHOT_FIELDS = tuple(column.key for column in CPParticipant.__table__.columns
                        if column.key not in {"created_at", "updated_at", "created_by_user_id"})


def _fiscal_year(db: Session, fiscal_year_id: int) -> CPFiscalYear:
    # Serializes a fiscal mutation with closing/freezing the year, and concurrent
    # enrollment interval changes. The caller holds this lock until commit.
    year = db.scalar(select(CPFiscalYear).where(CPFiscalYear.fiscal_year_id == fiscal_year_id)
                     .with_hint(CPFiscalYear, "WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
                     .execution_options(populate_existing=True))
    if year is None or not year.is_active:
        raise ValueError("El año fiscal no existe o no está disponible.")
    return year


def require_fiscal_writable(db: Session, fy_id: int, event_date: date | None = None,
                            snapshots: bool = False) -> CPFiscalYear:
    year = _fiscal_year(db, fy_id)
    if year.status != "active":
        raise ValueError("El año fiscal está cerrado. Debe reabrirse antes de modificarlo.")
    state = db.get(CPFiscalState, fy_id, populate_existing=True)
    if snapshots and state and state.snapshots_frozen:
        raise ValueError("Los datos de participantes están congelados. Descongélelos antes de sincronizar.")
    if event_date is not None:
        event_date = _date(event_date, "Fecha efectiva")
        if event_date > date.today():
            raise ValueError("No se permiten fechas futuras en las operaciones del año fiscal.")
        if not year.start_date <= event_date <= year.end_date:
            raise ValueError("La fecha debe estar dentro del inicio y fin del año fiscal.")
        if state and state.locked_through and event_date <= state.locked_through:
            raise ValueError(f"Los períodos están cerrados hasta {state.locked_through:%d/%m/%Y}.")
    return year


def _state(db: Session, fiscal_year_id: int, actor_user_id: int) -> CPFiscalState:
    _validate_actor(actor_user_id)
    state = db.get(CPFiscalState, fiscal_year_id)
    if state is None:
        state = CPFiscalState(fiscal_year_id=fiscal_year_id, updated_by_user_id=actor_user_id)
        db.add(state)
    state.updated_by_user_id = actor_user_id
    state.updated_at = _utcnow()
    return state


def set_snapshot_freeze(db: Session, fiscal_year_id: int, *, frozen: bool, actor_user_id: int) -> CPFiscalState:
    year = _fiscal_year(db, fiscal_year_id)
    if not frozen and year.status != "active":
        raise ValueError("Reabra el año fiscal antes de descongelar sus datos.")
    state = _state(db, fiscal_year_id, actor_user_id)
    state.snapshots_frozen = frozen
    db.flush()
    return state


def set_fiscal_status(db: Session, fiscal_year_id: int, *, closed: bool, actor_user_id: int,
                      closure_note: str | None = None) -> CPFiscalYear:
    year = _fiscal_year(db, fiscal_year_id)
    note = _text(closure_note, "Nota de cierre", 500) if closure_note is not None else None
    was_closed = year.status == "closed"
    state = _state(db, fiscal_year_id, actor_user_id)
    year.status = "closed" if closed else "active"
    if closed:
        state.snapshots_frozen = True
        if not was_closed:
            state.closed_at = _utcnow()
            state.closed_by_user_id = actor_user_id
            state.closure_note = note
    # Reopening deliberately retains both demographic freeze and month locks.
    db.flush()
    return year


def set_fiscal_lock(db: Session, fiscal_year_id: int, *, locked_through: date | None,
                    actor_user_id: int, period_lock_note: str | None = None) -> CPFiscalState:
    year = require_fiscal_writable(db, fiscal_year_id)
    note = _text(period_lock_note, "Nota del período", 500) if period_lock_note is not None else None
    if locked_through is not None:
        locked_through = _date(locked_through, "Cierre mensual")
        last_day = date(locked_through.year, locked_through.month,
                        monthrange(locked_through.year, locked_through.month)[1])
        if locked_through != min(last_day, year.end_date):
            raise ValueError("El cierre debe ser el último día del mes o el fin del año fiscal.")
        if not year.start_date <= locked_through <= year.end_date:
            raise ValueError("El período de cierre debe pertenecer al año fiscal.")
        if locked_through > date.today():
            raise ValueError("No se pueden cerrar períodos con fechas futuras.")
    state = _state(db, fiscal_year_id, actor_user_id)
    state.locked_through = locked_through
    if period_lock_note is not None:
        state.period_lock_note = note
    db.flush()
    return state


def build_participant_snapshot(db: Session, participant: CPParticipant, *, profile_rows=None, program_rows=None) -> dict:
    from app.models.community_catalog import CPProfileField, CPProfileValue

    values = {}
    for field in SNAPSHOT_FIELDS:
        value = getattr(participant, field)
        values[field] = value.isoformat() if isinstance(value, (date, datetime)) else value
    # Include inactive definitions too: disabling a field never erases history.
    # The registration dashboard supplies a batch to avoid a query per record.
    profile = profile_rows if profile_rows is not None else db.execute(select(CPProfileField, CPProfileValue).join(
        CPProfileValue, CPProfileValue.field_id == CPProfileField.field_id
    ).where(CPProfileValue.participant_id == participant.participant_id)).all()
    values["profile_fields"] = {field.field_key: {"label": field.label, "value": value.value}
                                 for field, value in profile}
    programs = program_rows if program_rows is not None else db.scalars(select(CPParticipantProgram).where(
        CPParticipantProgram.participant_id == participant.participant_id)).all()
    values["program_ids"] = sorted(link.program_id for link in programs)
    return values


def comparable_snapshot(row: CPFiscalParticipant, program_rows) -> dict:
    """Normalize legacy metadata in memory only; never rewrite a historical row."""
    saved = json.loads(row.snapshot_json)
    saved.pop("vca", None)
    for key in INTAKE_FIELDS:
        saved.setdefault(key, None)
    if "program_ids" not in saved:
        def utc(value):
            return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        # Before program IDs were stored, the association timestamp supplies the
        # baseline. A later program is pending; existing programs are not new.
        saved["program_ids"] = sorted(link.program_id for link in program_rows
            if utc(link.created_at) <= utc(row.updated_at))
    return saved


SNAPSHOT_LABELS = {
    "expediente_num": "Número de expediente", "exp_year": "Año de expediente",
    "exp_sequence": "Secuencia", "nombre": "Nombre", "inicial": "Inicial",
    "apellido_paterno": "Apellido paterno", "apellido_materno": "Apellido materno",
    "genero": "Género", "fecha_nacimiento": "Fecha de nacimiento", "direccion_fisica": "Dirección física",
    "pueblo": "Pueblo", "primera_vez": "Participa por primera vez", "escolaridad_participante": "Escolaridad",
    "composicion_familiar": "Composición familiar", "relacion_familiar": "Relación familiar",
    "estatus": "Estatus", "grupo_familiar": "Grupo familiar", "fuente_ingreso_principal": "Fuente de ingreso principal",
    "rango_ingreso": "Rango de ingreso", "is_head_of_household": "Jefe de familia", "telefono": "Teléfono", "email": "Email",
    "fecha_solicitud": "Fecha de solicitud", "procedencia_solicitud": "Procedencia de la solicitud",
    "emergencia_nombre": "Contacto de emergencia: nombre", "emergencia_relacion": "Contacto de emergencia: relación",
    "emergencia_telefono": "Contacto de emergencia: teléfono",
}


def snapshot_changes(row, current, program_rows, program_labels):
    saved = comparable_snapshot(row, program_rows)
    changes = []

    def display(value):
        if value is None or value == "":
            return "—"
        if isinstance(value, bool):
            return "Sí" if value else "No"
        return str(value)

    for key, label in SNAPSHOT_LABELS.items():
        if saved.get(key) != current.get(key):
            before, after = saved.get(key), current.get(key)
            if key in ("fecha_nacimiento", "fecha_solicitud"):
                before = date.fromisoformat(before).strftime('%d/%m/%Y') if before else None
                after = date.fromisoformat(after).strftime('%d/%m/%Y') if after else None
            changes.append({"label": label, "before": display(before), "after": display(after)})
    previous_profile, current_profile = saved.get('profile_fields', {}), current.get('profile_fields', {})
    for key in sorted(previous_profile.keys() | current_profile.keys()):
        before, after = previous_profile.get(key, {}), current_profile.get(key, {})
        if before and after and before.get('label') != after.get('label'):
            changes.append({"label": f"Nombre del campo de perfil: {key}",
                "before": display(before.get('label')), "after": display(after.get('label'))})
        if before.get('value') != after.get('value') or bool(before) != bool(after):
            changes.append({"label": after.get('label') or before.get('label') or key,
                "before": display(before.get('value')), "after": display(after.get('value'))})
    old_ids, new_ids = set(saved['program_ids']), set(current['program_ids'])
    for pid in sorted(new_ids - old_ids):
        changes.append({"label": "Programa añadido", "before": "No asociado",
                        "after": program_labels.get(pid, f"Programa {pid}")})
    for pid in sorted(old_ids - new_ids):
        changes.append({"label": "Programa retirado", "before": program_labels.get(pid, f"Programa {pid}"),
                        "after": "No asociado"})
    return changes


def snapshot_for_participant(db: Session, participant_id: int, fiscal_year_id: int) -> dict | None:
    row = db.get(CPFiscalParticipant, (participant_id, fiscal_year_id))
    return json.loads(row.snapshot_json) if row else None


def sync_participants(db: Session, fiscal_year_id: int, participant_ids: Iterable[int],
                      *, actor_user_id: int, mode: str = "sync") -> int:
    if mode not in {"sync", "add", "pending"}:
        raise ValueError("Seleccione una acción de sincronización válida.")
    year = require_fiscal_writable(db, fiscal_year_id, snapshots=True)
    _validate_actor(actor_user_id)
    ids = sorted(set(participant_ids))
    if not ids:
        raise ValueError("Seleccione participantes para sincronizar.")
    participants = db.scalars(select(CPParticipant).where(CPParticipant.participant_id.in_(ids))
                              .order_by(CPParticipant.participant_id)
                              .with_hint(CPParticipant, "WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
                              .execution_options(populate_existing=True)).all()
    if len(participants) != len(ids):
        raise ValueError("Uno o más expedientes seleccionados no existen.")
    count = 0
    for participant in participants:
        row = db.get(CPFiscalParticipant, (participant.participant_id, fiscal_year_id))
        if (mode == "add" and row is not None) or (mode == "pending" and row is None):
            continue
        links = db.scalars(select(CPParticipantProgram).where(
            CPParticipantProgram.participant_id == participant.participant_id)).all()
        if year.program_id is not None:
            links = [link for link in links if link.program_id == year.program_id]
            if not links:
                raise ValueError("El expediente no pertenece al programa de este período.")
        current = build_participant_snapshot(db, participant, program_rows=links)
        if mode == "pending" and comparable_snapshot(row, links) == current:
            continue
        snapshot_json = json.dumps(current, ensure_ascii=False, sort_keys=True)
        if row is None:
            row = CPFiscalParticipant(participant_id=participant.participant_id, fiscal_year_id=fiscal_year_id)
            db.add(row)
        row.snapshot_json = snapshot_json
        row.updated_by_user_id = actor_user_id
        row.updated_at = _utcnow()
        count += 1
    db.flush()
    return count


def fiscal_history_ids(db: Session, fiscal_year_id: int, participant_ids):
    """All history counts, including absent attendance and empty grade entries."""
    from app.models.community_operations import CPActivitySession, CPAttendance, CPGradeItem, CPGradeReport
    enrolled = set(db.scalars(select(CPFiscalEnrollment.participant_id).where(
        CPFiscalEnrollment.fiscal_year_id == fiscal_year_id, CPFiscalEnrollment.participant_id.in_(participant_ids))))
    attendance = set(db.scalars(select(CPAttendance.participant_id).join(
        CPActivitySession, CPActivitySession.session_id == CPAttendance.session_id).where(
        CPActivitySession.fiscal_year_id == fiscal_year_id, CPAttendance.participant_id.in_(participant_ids))))
    grades = set(db.scalars(select(CPGradeItem.participant_id).join(
        CPGradeReport, CPGradeReport.report_id == CPGradeItem.report_id).where(
        CPGradeReport.fiscal_year_id == fiscal_year_id, CPGradeItem.participant_id.in_(participant_ids))))
    return enrolled | attendance | grades


def remove_fiscal_participant(db: Session, *, participant_id: int, fiscal_year_id: int,
                             allowed_program_ids: set[int], actor_user_id: int):
    from app.services.community import _participant_for_update

    year = require_fiscal_writable(db, fiscal_year_id, snapshots=True)
    _validate_actor(actor_user_id)
    _participant_for_update(db, participant_id)
    programs = set(db.scalars(select(CPParticipantProgram.program_id).where(
        CPParticipantProgram.participant_id == participant_id)))
    if year.program_id is not None:
        if year.program_id not in allowed_program_ids or year.program_id not in programs:
            raise ValueError("El expediente o el período no corresponde al programa seleccionado.")
    elif not programs or not programs.issubset(allowed_program_ids):
        raise ValueError("El expediente pertenece a otros programas. Cambie a Administración general para quitarlo del año fiscal.")
    row = db.get(CPFiscalParticipant, (participant_id, fiscal_year_id))
    if row is None:
        raise ValueError("El expediente no está asociado a este año fiscal.")
    if participant_id in fiscal_history_ids(db, fiscal_year_id, [participant_id]):
        raise ValueError("No se puede quitar: tiene altas, bajas, asistencias o notas en este año fiscal. Gestione la baja desde sus programas.")
    db.delete(row)
    db.flush()


def _enrollment(db: Session, participant_id: int, program_id: int, fiscal_year_id: int) -> CPFiscalEnrollment | None:
    return db.scalar(select(CPFiscalEnrollment).where(
        CPFiscalEnrollment.participant_id == participant_id,
        CPFiscalEnrollment.program_id == program_id,
        CPFiscalEnrollment.fiscal_year_id == fiscal_year_id,
    ))


def is_enrolled_on(db: Session, participant_id: int, program_id: int,
                   fiscal_year_id: int, on_date: date) -> bool:
    # This read intentionally ignores today's enrollment status and year locks.
    # Historical attendance remains valid after discharge or fiscal closure.
    return db.scalar(select(CPEnrollmentPeriod.period_id).join(
        CPFiscalEnrollment, CPFiscalEnrollment.enrollment_id == CPEnrollmentPeriod.enrollment_id
    ).join(CPFiscalYear, CPFiscalYear.fiscal_year_id == CPFiscalEnrollment.fiscal_year_id).where(
        CPFiscalEnrollment.participant_id == participant_id,
        CPFiscalEnrollment.program_id == program_id,
        CPFiscalEnrollment.fiscal_year_id == fiscal_year_id,
        CPFiscalYear.start_date <= on_date, CPFiscalYear.end_date >= on_date,
        CPEnrollmentPeriod.start_date <= on_date,
        or_(CPEnrollmentPeriod.end_date.is_(None), CPEnrollmentPeriod.end_date > on_date),
    ).limit(1)) is not None


def _membership_context(db: Session, participant_id: int, program_id: int, fiscal_year_id: int,
                         event_date: date, actor_user_id: int) -> None:
    _validate_actor(actor_user_id)
    year = require_fiscal_writable(db, fiscal_year_id, event_date)
    require_period_program(year, program_id)
    program = db.get(CPProgram, program_id)
    if program is None or not program.is_active:
        raise ValueError("El programa no existe o está inactivo.")
    if db.get(CPParticipantProgram, (participant_id, program_id)) is None:
        raise ValueError("Primero asocie el expediente al programa.")
    if db.get(CPFiscalParticipant, (participant_id, fiscal_year_id)) is None:
        raise ValueError("Un Supervisor o Administrador debe sincronizar el expediente al año fiscal antes del alta.")


def _period(db: Session, enrollment: CPFiscalEnrollment, *, start_date: date, actor_user_id: int,
            reason: str, observation: str | None) -> CPEnrollmentPeriod:
    period = CPEnrollmentPeriod(enrollment_id=enrollment.enrollment_id, start_date=start_date,
                                reason=_text(reason, "Motivo", 250, required=True),
                                observation=_text(observation, "Observación", 1000),
                                created_by_user_id=actor_user_id)
    db.add(period)
    db.flush()
    return period


def enroll_participant(db: Session, *, participant_id: int, program_id: int, fiscal_year_id: int,
                        start_date: date, actor_user_id: int, reason: str = "Alta inicial",
                        observation: str | None = None) -> CPFiscalEnrollment:
    start_date = _date(start_date, "Fecha de alta")
    _membership_context(db, participant_id, program_id, fiscal_year_id, start_date, actor_user_id)
    if _enrollment(db, participant_id, program_id, fiscal_year_id) is not None:
        raise ValueError("Ya existe una matrícula en este programa y año fiscal. Utilice Reactivar si está de baja.")
    enrollment = CPFiscalEnrollment(participant_id=participant_id, program_id=program_id,
                                    fiscal_year_id=fiscal_year_id, created_by_user_id=actor_user_id)
    db.add(enrollment)
    db.flush()
    _period(db, enrollment, start_date=start_date, actor_user_id=actor_user_id,
            reason=reason, observation=observation)
    return enrollment


def discharge_participant(db: Session, *, participant_id: int, program_id: int, fiscal_year_id: int,
                          end_date: date, actor_user_id: int, reason: str,
                          observation: str | None = None) -> CPEnrollmentPeriod:
    end_date = _date(end_date, "Fecha de baja")
    _membership_context(db, participant_id, program_id, fiscal_year_id, end_date, actor_user_id)
    enrollment = _enrollment(db, participant_id, program_id, fiscal_year_id)
    period = db.scalar(select(CPEnrollmentPeriod).where(
        CPEnrollmentPeriod.enrollment_id == enrollment.enrollment_id,
        CPEnrollmentPeriod.end_date.is_(None),
    )) if enrollment else None
    if period is None:
        raise ValueError("El participante no tiene un período activo en este programa y año fiscal.")
    if end_date < period.start_date:
        raise ValueError("La baja no puede ser anterior al inicio del período activo.")
    _require_discharge_without_records(db, participant_id, program_id, fiscal_year_id, end_date)
    period.end_date = end_date
    period.end_reason = _text(reason, "Motivo de baja", 250, required=True)
    period.end_observation = _text(observation, "Observación", 1000)
    period.ended_by_user_id = actor_user_id
    period.ended_at = _utcnow()
    db.flush()
    return period


def reactivate_participant(db: Session, *, participant_id: int, program_id: int, fiscal_year_id: int,
                           start_date: date, actor_user_id: int, reason: str,
                           observation: str | None = None) -> CPEnrollmentPeriod:
    start_date = _date(start_date, "Fecha de reactivación")
    _membership_context(db, participant_id, program_id, fiscal_year_id, start_date, actor_user_id)
    enrollment = _enrollment(db, participant_id, program_id, fiscal_year_id)
    if enrollment is None:
        raise ValueError("No existe matrícula previa. Registre primero el alta en el programa y año fiscal.")
    periods = db.scalars(select(CPEnrollmentPeriod).where(
        CPEnrollmentPeriod.enrollment_id == enrollment.enrollment_id,
    ).order_by(CPEnrollmentPeriod.start_date)).all()
    if any(period.end_date is None for period in periods):
        raise ValueError("El participante ya está activo en este programa y año fiscal.")
    if periods and (start_date < periods[-1].end_date or start_date <= periods[-1].start_date):
        raise ValueError("La reactivación debe comenzar después del inicio anterior y no antes de la última baja.")
    return _period(db, enrollment, start_date=start_date, actor_user_id=actor_user_id,
                   reason=reason, observation=observation)


def _require_discharge_without_records(db: Session, participant_id: int, program_id: int,
                                       fiscal_year_id: int, end_date: date) -> None:
    """Operational implementation is supplied with the attendance model contract."""
    # Membership history is not deleted or rewritten. Existing attendance must
    # never be placed outside its valid interval by a retroactive discharge.
    from app.services.community_operations import has_participation_on_or_after
    if has_participation_on_or_after(db, participant_id, program_id, fiscal_year_id, end_date):
        raise ValueError("Existen asistencias o notas desde esa fecha. Revise los registros antes de aplicar una baja retroactiva.")
