"""Validate Faro attendance before staging any session or monthly changes."""
from collections.abc import Iterable

from fastapi import HTTPException
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.models.activity_session import ActivitySession
from app.models.attendance import Attendance
from app.models.person import Person
from app.models.proposal_participant import ProposalParticipant
from app.models.user import User
from app.services.monthly_attendance import change_months
from app.services.participant_residency import eligible_on_date, lock_residential
from app.services.session_control_numbers import persist_session_control_number


ATTENDANCE_REQUIRED = "Marca al menos un participante para guardar la asistencia."


def stage_session_attendance(
    db: Session,
    session: ActivitySession,
    actor: User,
    participant_ids: Iterable[int],
    *,
    residential_code: str | None = None,
) -> None:
    """Stage the session, control number, marks and month in the caller's transaction."""
    creating = session.session_id is None
    if not session.proposal_id:
        raise HTTPException(422, "Selecciona una propuesta para registrar la asistencia.")

    locked_ids = set()
    if creating:
        if not residential_code or not session.residential_id:
            raise HTTPException(409, "El residencial activo no tiene un código válido.")
        lock_residential(db, session.residential_id)
    else:
        # Edits already hold the residential lock before refreshing the session.
        # Disabled checkboxes are omitted from POST. Keep their original marks.
        locked_ids = set(db.scalars(
            select(Attendance.proposal_participant_id)
            .join(ProposalParticipant, ProposalParticipant.proposal_participant_id == Attendance.proposal_participant_id)
            .where(Attendance.session_id == session.session_id,
                   Attendance.attended == True, ProposalParticipant.is_active == False)  # noqa: E712
        ))

    present = set(participant_ids) | locked_ids
    if not present:
        raise HTTPException(422, ATTENDANCE_REQUIRED)
    if any(pid <= 0 or pid > 2147483647 for pid in present):
        raise HTTPException(422, "La selección de participantes no es válida.")

    stmt = (
        select(ProposalParticipant, Person.legacy_participant_id)
        .join(Person, Person.person_id == ProposalParticipant.person_id)
        .where(ProposalParticipant.proposal_participant_id.in_(present),
               ProposalParticipant.proposal_id == session.proposal_id)
    )
    if session.residential_id is not None:
        stmt = stmt.where(ProposalParticipant.residential_id == session.residential_id)
    records = db.execute(stmt).all()
    if len(records) != len(present):
        raise HTTPException(422, "Selecciona participantes de la propuesta y del residencial de la sesión.")
    for record, _ in records:
        if not eligible_on_date(record, session.session_date):
            raise HTTPException(422, "El participante no pertenecía a este residencial en la fecha de la sesión.")
        if not record.is_active and record.proposal_participant_id not in locked_ids:
            raise HTTPException(422, "No se puede registrar asistencia para participantes inactivos.")

    change_months(db, actor, [(session.proposal_id, session.residential_id, session.session_date)],
                  reason="Se creó una actividad" if creating else "Se guardaron asistencias")
    if creating:
        db.add(session)
        db.flush()
        persist_session_control_number(db, session, residential_code)
    else:
        remove = delete(Attendance).where(Attendance.session_id == session.session_id)
        if locked_ids:
            remove = remove.where(or_(Attendance.proposal_participant_id.is_(None),
                                      Attendance.proposal_participant_id.not_in(locked_ids)))
        db.execute(remove)

    for record, legacy_id in records:
        if record.proposal_participant_id not in locked_ids:
            db.add(Attendance(
                participant_id=legacy_id,
                proposal_participant_id=record.proposal_participant_id,
                session_id=session.session_id,
                attended=True,
                marked_by=actor.username,
            ))
