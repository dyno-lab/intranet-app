"""Review a batch without writes, then apply only the reviewed additions in one transaction."""
from __future__ import annotations

from collections import Counter

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import require_session_secret
from app.models.community import CPProgram
from app.models.community_activity import CPActivity, CPFiscalActivity
from app.services.community_activity import GOAL_TYPE_OPTIONS, activity_fields, goal_values, require_open_fiscal_year
from app.services.community_activity_excel import ImportRow, ImportTarget


_TYPES = {label.casefold(): key for key, label in GOAL_TYPE_OPTIONS}
_BOOLEAN = {"sí": True, "si": True, "no": False}
_EXPIRED = "La vista previa venció o no corresponde a esta selección. Vuelva a cargar el archivo."


def _validate(row: ImportRow) -> None:
    code, description, label, monthly, period, active, detail = row.values
    try:
        activity_fields(code, description)
    except ValueError as exc:
        row.errors.append(str(exc))
    else:
        # NVARCHAR capacity on SQL Server is measured in UTF-16 code units.
        if max(len(value.encode("utf-16-le")) for value in (code, code.upper())) > 100:
            row.errors.append("Acorte el código. Algunos símbolos ocupan dos de los 50 espacios disponibles.")
        if len(description.encode("utf-16-le")) > 510:
            row.errors.append("Acorte la descripción. Algunos símbolos ocupan dos de los 255 espacios disponibles.")
    kind = _TYPES.get(label.casefold())
    if active.casefold() not in _BOOLEAN:
        row.errors.append("En Meta activa seleccione Sí o No.")
    if detail.casefold() not in _BOOLEAN:
        row.errors.append("En Permitir detalle en Asistencias seleccione Sí o No.")
    row.detail = _BOOLEAN.get(detail.casefold(), False)
    if not kind:
        row.errors.append("Seleccione un tipo de meta de la lista.")
        return
    if monthly and kind != "monthly_fixed":
        row.errors.append("La meta mensual debe quedar en blanco para este tipo de meta.")
    if period and kind == "none":
        row.errors.append("Sin meta productiva requiere dejar en blanco la meta total del período.")
    try:
        row.goals = goal_values(kind, monthly, period, _BOOLEAN.get(active.casefold(), False))
    except ValueError as exc:
        row.errors.append(str(exc))


def _classify(row: ImportRow, activity: CPActivity, link: CPFiscalActivity | None) -> None:
    row.activity_id = activity.activity_id
    if not activity.is_active or (link and not link.is_active):
        row.errors.append("La actividad está inactiva. Revise su estado en Actividades.")
    if row.values[1] and row.values[1] != activity.description:
        row.errors.append("La descripción difiere del catálogo. Deje la celda vacía para conservar la existente.")
    if row.detail != activity.allows_session_detail:
        row.errors.append("Permitir detalle en Asistencias debe coincidir con la configuración del programa.")
    if link and any(getattr(link, field) != value for field, value in row.goals.items()):
        row.errors.append("Ya tiene otra meta en este año fiscal. Para cambiarla use Editar en Actividades.")
    if not row.errors:
        # Show and bind the actual shared values, even if the user omitted the description.
        row.values[:2] = [activity.code, activity.description or ""]
        row.action = "skip" if link else "associate"


def review_rows(db: Session, target: ImportTarget, rows: list[ImportRow], *, lock: bool = False) -> Counter:
    first, duplicates = {}, set()
    for row in rows:
        _validate(row)
        key = row.values[0].upper()
        if key in first:
            original = first[key]
            row.errors.append(f"Código repetido en la fila {original.number}.")
            if key not in duplicates:
                original.errors.append(f"Código repetido en la fila {row.number}.")
                duplicates.add(key)
        elif key and len(key.encode("utf-16-le")) <= 100:
            first[key] = row

    query = select(CPActivity, CPFiscalActivity).outerjoin(CPFiscalActivity, and_(
        CPFiscalActivity.activity_id == CPActivity.activity_id,
        CPFiscalActivity.fiscal_year_id == target.fiscal_year_id,
    )).where(CPActivity.program_id == target.program_id, CPActivity.code_key.in_(list(first)))
    if lock:
        query = query.with_hint(CPActivity, "WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
    catalog = {activity.code_key: (activity, link) for activity, link in db.execute(query)}
    for key, row in first.items():
        if row.errors:
            continue
        if key in catalog:
            _classify(row, *catalog[key])
        else:
            row.action = "new"
    return Counter(row.action for row in rows)


def _signer():
    return URLSafeTimedSerializer(require_session_secret(), salt="community-activity-preview-v1")


def _plan(rows):
    return [[row.number, row.values, row.action, row.activity_id] for row in rows]


def preview_token(target: ImportTarget, rows: list[ImportRow], user_id: int, csrf: str) -> str | None:
    if any(row.errors for row in rows) or all(row.action == "skip" for row in rows):
        return None
    # No uploaded files, catalog content or large lists are kept in the session.
    return _signer().dumps([user_id, csrf, target.identity, _plan(rows)])


def confirm_import(db: Session, *, program_id: int, fiscal_year_id: int, user_id: int,
                   csrf: str, ticket: str) -> Counter:
    try:
        actor, session, identity, expected = _signer().loads(ticket, max_age=900)
    except BadData as exc:
        raise ValueError(_EXPIRED) from exc
    if (actor, session) != (user_id, csrf) or identity[:2] != [program_id, fiscal_year_id]:
        raise ValueError(_EXPIRED)

    # Same lock order as manual edits. Never reactivate an association or update a prior goal.
    year = require_open_fiscal_year(db, fiscal_year_id, program_id)
    program = db.scalar(select(CPProgram).where(CPProgram.program_id == program_id)
                        .with_hint(CPProgram, "WITH (HOLDLOCK)", dialect_name="mssql")
                        .execution_options(populate_existing=True))
    if not program or not program.is_active:
        raise ValueError("Programa no disponible.")
    target = ImportTarget.for_program(program, year)
    if identity != target.identity:
        raise ValueError(_EXPIRED)
    rows = [ImportRow(number, values.copy()) for number, values, _, _ in expected]
    counts = review_rows(db, target, rows, lock=True)
    if counts["error"] or _plan(rows) != expected:
        raise ValueError("El catálogo cambió desde la vista previa. Vuelva a cargar el Excel para revisar los cambios.")

    created = {}
    for row in rows:
        if row.action == "new":
            code, key, description = activity_fields(*row.values[:2])
            created[row.number] = CPActivity(program_id=program_id, code=code, code_key=key,
                                             description=description, allows_session_detail=row.detail)
    db.add_all(created.values())
    db.flush()
    for row in rows:
        if row.action in ("new", "associate"):
            activity_id = created[row.number].activity_id if row.action == "new" else row.activity_id
            db.add(CPFiscalActivity(activity_id=activity_id, program_id=program_id,
                                    fiscal_year_id=fiscal_year_id, **row.goals))
    db.flush()
    return counts
