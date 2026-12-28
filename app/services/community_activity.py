"""Activity/ADM services validate and flush; callers authorize and own the transaction.

No service commits. Removal is limited to unused configuration in open years.
Fiscal deactivation affects only that year's availability, preserving report joins.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.community import CPFiscalYear, CPProgram
from app.models.community_activity import CPActivity, CPFiscalActivity, CPADMServiceActivity, CPADMServiceType
from app.services.community_period_scope import require_period_program


GOAL_TYPE_OPTIONS = (
    ("none", "Sin meta productiva"),
    ("as_needed", "Según necesidad"),
    ("monthly_fixed", "Cantidad fija por programa por mes"),
    ("period_fixed", "Acumulada por período"),
)


def _positive_goal(value: str | int | None, label: str, *, required: bool = False) -> int | None:
    if value is None or value == "":
        if required:
            raise ValueError(f"{label} es requerida.")
        return None
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit():
        raise ValueError(f"{label} debe ser un número entero positivo.")
    if len(str(value)) > 10 or not 1 <= int(value) <= 2147483647:
        raise ValueError(f"{label} debe estar entre 1 y 2147483647.")
    return int(value)


def goal_values(goal_type: str, goal_value: str | int | None,
                period_goal_value: str | int | None, goal_is_active: bool) -> dict:
    if goal_type not in dict(GOAL_TYPE_OPTIONS):
        raise ValueError("Seleccione un tipo de meta válido.")
    # Each activity belongs to one program; a period goal is its total for the fiscal year.
    value = _positive_goal(goal_value, "Meta mensual", required=True) if goal_type == "monthly_fixed" else None
    period = (_positive_goal(period_goal_value, "Meta del período", required=goal_type == "period_fixed")
              if goal_type != "none" else None)
    return dict(goal_type=goal_type, goal_value=value, period_goal_value=period, goal_is_active=bool(goal_is_active))


def format_goal(association: CPFiscalActivity) -> str:
    kind = association.goal_type
    if kind == "none":
        return "Sin meta productiva"
    if kind == "monthly_fixed":
        label = f"{association.goal_value} / programa / mes"
    elif kind == "period_fixed":
        return f"{association.period_goal_value} / programa / período"
    else:
        label = "Según necesidad"
    if association.period_goal_value is not None:
        label += f" · {association.period_goal_value} total / período"
    return label


def _text(value: str | None, label: str, limit: int, *, required: bool = True) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{label}: valor inválido.")
    clean = (value or "").strip()
    if required and not clean:
        raise ValueError(f"{label} es requerido.")
    if len(clean) > limit:
        raise ValueError(f"{label} permite hasta {limit} caracteres.")
    return clean or None


def activity_fields(code: str, description: str | None) -> tuple[str, str, str | None]:
    """The catalog and Excel imports use the same per-program code key."""
    code = _text(code, "Código de actividad", 50)
    key = code.upper()
    if len(key) > 50:
        raise ValueError("El código normalizado de actividad permite hasta 50 caracteres.")
    return code, key, _text(description, "Descripción", 255, required=False)


def _locked_fiscal_year(db: Session, fiscal_year_id: int) -> CPFiscalYear | None:
    statement = select(CPFiscalYear).where(CPFiscalYear.fiscal_year_id == fiscal_year_id)
    # Retain the year-row lock until the caller commits, including configuration copies.
    if db.get_bind().dialect.name == "mssql":
        statement = statement.with_hint(CPFiscalYear, "WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
    return db.scalar(statement.execution_options(populate_existing=True))


def require_open_fiscal_year(db: Session, fiscal_year_id: int, program_id: int | None = None) -> CPFiscalYear:
    year = _locked_fiscal_year(db, fiscal_year_id)
    if year is None or not year.is_active:
        raise ValueError("Año fiscal no disponible.")
    if program_id is not None:
        require_period_program(year, program_id)
    if year.status != "active":
        raise ValueError("El año fiscal está cerrado. Debe reabrirlo para modificar su configuración.")
    return year


def _program(db: Session, program_id: int) -> CPProgram:
    program = db.get(CPProgram, program_id)
    if program is None or not program.is_active:
        raise ValueError("Programa no disponible.")
    return program


def _activity(db: Session, activity_id: int, program_id: int) -> CPActivity:
    activity = db.scalar(select(CPActivity).where(CPActivity.activity_id == activity_id)
                         .with_hint(CPActivity, "WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
                         .execution_options(populate_existing=True))
    if activity is None or activity.program_id != program_id:
        raise ValueError("La actividad no pertenece al programa seleccionado.")
    return activity


def create_activity(db: Session, *, program_id: int, code: str, description: str | None,
                    fiscal_year_ids: Iterable[int], goal_type: str = "none", goal_value: str | int | None = None,
                    period_goal_value: str | int | None = None, goal_is_active: bool = True,
                    allows_session_detail: bool = False) -> CPActivity:
    goals = goal_values(goal_type, goal_value, period_goal_value, goal_is_active)
    _program(db, program_id)
    years = sorted(set(fiscal_year_ids))
    if not years:
        raise ValueError("Seleccione al menos un año fiscal abierto para la actividad.")
    for year_id in years:
        require_open_fiscal_year(db, year_id, program_id)
    code, key, description = activity_fields(code, description)
    if db.scalar(select(CPActivity.activity_id).where(CPActivity.program_id == program_id, CPActivity.code_key == key)) is not None:
        raise ValueError("Ya existe una actividad con ese código en el programa. Asóciela al año fiscal.")
    activity = CPActivity(program_id=program_id, code=code, code_key=key, description=description,
                          allows_session_detail=allows_session_detail)
    db.add(activity)
    db.flush()
    db.add_all([CPFiscalActivity(activity_id=activity.activity_id, fiscal_year_id=year_id,
                                program_id=program_id, **goals) for year_id in years])
    db.flush()
    return activity


def associate_activity(db: Session, *, activity_id: int, program_id: int,
                       fiscal_year_id: int) -> CPFiscalActivity:
    require_open_fiscal_year(db, fiscal_year_id, program_id)
    _program(db, program_id)
    activity = _activity(db, activity_id, program_id)
    if not activity.is_active:
        raise ValueError("La actividad no está disponible.")
    association = db.get(CPFiscalActivity, (activity_id, fiscal_year_id))
    if association is None:
        association = CPFiscalActivity(activity_id=activity_id, fiscal_year_id=fiscal_year_id, program_id=program_id)
        db.add(association)
    else:
        association.is_active = True
    db.flush()
    return association


def _lock_activity_years(db: Session, activity_id: int, program_id: int) -> CPActivity:
    """Keep year-before-activity lock order, also used by associations and ADM writes."""
    statement = select(CPFiscalActivity.fiscal_year_id).where(CPFiscalActivity.activity_id == activity_id)
    year_ids = set(db.scalars(statement))
    for year_id in sorted(year_ids):
        require_open_fiscal_year(db, year_id, program_id)
    activity = _activity(db, activity_id, program_id)
    if set(db.scalars(statement)) != year_ids:
        raise ValueError("La asociación a años fiscales cambió. Recargue y vuelva a intentarlo.")
    return activity


def update_activity(db: Session, *, activity_id: int, program_id: int,
                    code: str, description: str | None, active: bool,
                    allows_session_detail: bool | None = None) -> CPActivity:
    _program(db, program_id)
    activity = _lock_activity_years(db, activity_id, program_id)
    code, key, description = activity_fields(code, description)
    if db.scalar(select(CPActivity.activity_id).where(
        CPActivity.program_id == program_id, CPActivity.code_key == key,
        CPActivity.activity_id != activity_id,
    )) is not None:
        raise ValueError("Ya existe una actividad con ese código en el programa.")
    activity.code, activity.code_key, activity.description = code, key, description
    activity.is_active = bool(active)
    if allows_session_detail is not None:
        activity.allows_session_detail = allows_session_detail
    db.flush()
    return activity


def update_activity_year(db: Session, *, activity_id: int, program_id: int, fiscal_year_id: int,
                         active: bool, goal_type: str = "none", goal_value: str | int | None = None,
                         period_goal_value: str | int | None = None, goal_is_active: bool = True) -> CPFiscalActivity:
    goals = goal_values(goal_type, goal_value, period_goal_value, goal_is_active)
    association = set_activity_active(db, activity_id=activity_id, program_id=program_id,
                                      fiscal_year_id=fiscal_year_id, active=active)
    for key, value in goals.items():
        setattr(association, key, value)
    db.flush()
    return association


def _require_unused_activity(db: Session, activity_id: int, fiscal_year_id: int | None = None) -> None:
    from app.models.community_operations import CPActivitySession

    for model, label in ((CPActivitySession, "sesiones"), (CPADMServiceActivity, "asociaciones ADM")):
        query = select(model.activity_id).where(model.activity_id == activity_id)
        if fiscal_year_id is not None:
            query = query.where(model.fiscal_year_id == fiscal_year_id)
        if db.scalar(query.limit(1)) is not None:
            raise ValueError(f"La actividad tiene {label}. No puede eliminarse ni retirarse de ese año; puede desactivarla.")


def unassociate_activity(db: Session, *, activity_id: int, program_id: int, fiscal_year_id: int) -> None:
    require_open_fiscal_year(db, fiscal_year_id, program_id)
    _program(db, program_id)
    _activity(db, activity_id, program_id)
    association = db.get(CPFiscalActivity, (activity_id, fiscal_year_id))
    if association is None:
        raise ValueError("La actividad no está asociada al año fiscal.")
    _require_unused_activity(db, activity_id, fiscal_year_id)
    db.delete(association)
    db.flush()


def delete_activity(db: Session, *, activity_id: int, program_id: int) -> None:
    _program(db, program_id)
    activity = _lock_activity_years(db, activity_id, program_id)
    _require_unused_activity(db, activity_id)
    for association in db.scalars(select(CPFiscalActivity).where(CPFiscalActivity.activity_id == activity_id)):
        db.delete(association)
    db.flush()
    db.delete(activity)
    db.flush()


def set_activity_active(db: Session, *, activity_id: int, program_id: int,
                        fiscal_year_id: int, active: bool) -> CPFiscalActivity:
    require_open_fiscal_year(db, fiscal_year_id, program_id)
    _program(db, program_id)
    activity = _activity(db, activity_id, program_id)
    association = db.get(CPFiscalActivity, (activity_id, fiscal_year_id))
    if association is None:
        raise ValueError("La actividad no está asociada al año fiscal.")
    if active and not activity.is_active and not association.is_active:
        raise ValueError("La actividad no está disponible.")
    association.is_active = bool(active)
    db.flush()
    return association


def _service_name(name: str) -> tuple[str, str]:
    name = _text(name, "Nombre del tipo de servicio", 150)
    key = name.upper()
    if len(key) > 150:
        raise ValueError("El nombre normalizado permite hasta 150 caracteres.")
    return name, key


def _sort_order(sort_order: int) -> int:
    if isinstance(sort_order, bool) or not isinstance(sort_order, int) or not 0 <= sort_order <= 9999:
        raise ValueError("El orden debe ser un número entero entre 0 y 9999.")
    return sort_order


def _has_sessions(db: Session, *, fiscal_year_id: int, program_id: int,
                  activity_ids: Iterable[int]) -> bool:
    # Local import keeps the configuration model independent of operational services.
    from app.models.community_operations import CPActivitySession

    ids = tuple(activity_ids)
    if not ids:
        return False
    return db.scalar(select(CPActivitySession.session_id).where(
        CPActivitySession.fiscal_year_id == fiscal_year_id,
        CPActivitySession.program_id == program_id,
        CPActivitySession.activity_id.in_(ids),
    ).limit(1)) is not None


def create_adm_service_type(db: Session, *, program_id: int, fiscal_year_id: int,
                            name: str, sort_order: int = 0) -> CPADMServiceType:
    require_open_fiscal_year(db, fiscal_year_id, program_id)
    _program(db, program_id)
    name, key = _service_name(name)
    order = _sort_order(sort_order)
    if db.scalar(select(CPADMServiceType.adm_service_type_id).where(
        CPADMServiceType.program_id == program_id, CPADMServiceType.fiscal_year_id == fiscal_year_id,
        CPADMServiceType.name_key == key,
    )) is not None:
        raise ValueError("Ya existe ese tipo de servicio en el programa y año fiscal.")
    service = CPADMServiceType(program_id=program_id, fiscal_year_id=fiscal_year_id,
                               name=name, name_key=key, sort_order=order)
    db.add(service)
    db.flush()
    return service


def _service(db: Session, service_type_id: int, program_id: int, fiscal_year_id: int) -> CPADMServiceType:
    require_open_fiscal_year(db, fiscal_year_id, program_id)
    _program(db, program_id)
    service = db.get(CPADMServiceType, service_type_id)
    if service is None or service.program_id != program_id or service.fiscal_year_id != fiscal_year_id:
        raise ValueError("Tipo de servicio no disponible en el programa y año fiscal seleccionados.")
    return service


def update_adm_service_type(db: Session, *, service_type_id: int, program_id: int,
                            fiscal_year_id: int, name: str, sort_order: int, active: bool) -> CPADMServiceType:
    service = _service(db, service_type_id, program_id, fiscal_year_id)
    name, key = _service_name(name)
    order = _sort_order(sort_order)
    duplicate = db.scalar(select(CPADMServiceType.adm_service_type_id).where(
        CPADMServiceType.program_id == program_id, CPADMServiceType.fiscal_year_id == fiscal_year_id,
        CPADMServiceType.name_key == key, CPADMServiceType.adm_service_type_id != service_type_id,
    ))
    if duplicate is not None:
        raise ValueError("Ya existe ese tipo de servicio en el programa y año fiscal.")
    if name != service.name or order != service.sort_order:
        activities = db.scalars(select(CPADMServiceActivity.activity_id).where(
            CPADMServiceActivity.adm_service_type_id == service_type_id,
            CPADMServiceActivity.is_active == True,  # noqa: E712
        )).all()
        if _has_sessions(db, fiscal_year_id=fiscal_year_id, program_id=program_id, activity_ids=activities):
            raise ValueError("El tipo de servicio tiene actividades registradas. Su nombre y orden se conservan para proteger los reportes históricos.")
    service.name, service.name_key, service.sort_order, service.is_active = name, key, order, bool(active)
    db.flush()
    return service


def assign_adm_activity(db: Session, *, service_type_id: int, program_id: int,
                        fiscal_year_id: int, activity_id: int) -> CPADMServiceActivity:
    service = _service(db, service_type_id, program_id, fiscal_year_id)
    if not service.is_active:
        raise ValueError("Reactive el tipo de servicio antes de asociar actividades.")
    activity = _activity(db, activity_id, program_id)
    fiscal_activity = db.get(CPFiscalActivity, (activity_id, fiscal_year_id))
    if not activity.is_active or fiscal_activity is None or not fiscal_activity.is_active:
        raise ValueError("La actividad debe estar activa y asociada al mismo programa y año fiscal.")
    existing = db.scalar(select(CPADMServiceActivity).where(
        CPADMServiceActivity.fiscal_year_id == fiscal_year_id,
        CPADMServiceActivity.activity_id == activity_id, CPADMServiceActivity.is_active == True,  # noqa: E712
    ))
    if existing is not None:
        if existing.adm_service_type_id == service_type_id:
            return existing
        raise ValueError("La actividad ya está asociada a otro tipo de servicio ADM. Quite esa asociación primero.")
    if _has_sessions(db, fiscal_year_id=fiscal_year_id, program_id=program_id, activity_ids=[activity_id]):
        raise ValueError("La actividad tiene sesiones registradas. Su clasificación ADM se conserva para proteger los reportes históricos.")
    mapping = db.scalar(select(CPADMServiceActivity).where(
        CPADMServiceActivity.adm_service_type_id == service_type_id, CPADMServiceActivity.activity_id == activity_id,
    ))
    if mapping is None:
        mapping = CPADMServiceActivity(adm_service_type_id=service_type_id, activity_id=activity_id,
                                        fiscal_year_id=fiscal_year_id, program_id=program_id)
        db.add(mapping)
    else:
        mapping.is_active = True
    db.flush()
    return mapping


def unassign_adm_activity(db: Session, *, service_type_id: int, program_id: int,
                          fiscal_year_id: int, activity_id: int) -> None:
    _service(db, service_type_id, program_id, fiscal_year_id)
    mapping = db.scalar(select(CPADMServiceActivity).where(
        CPADMServiceActivity.adm_service_type_id == service_type_id,
        CPADMServiceActivity.activity_id == activity_id,
    ))
    if mapping is None:
        raise ValueError("Asociación ADM no encontrada.")
    if mapping.is_active and _has_sessions(db, fiscal_year_id=fiscal_year_id, program_id=program_id, activity_ids=[activity_id]):
        raise ValueError("La actividad tiene sesiones registradas. No puede quitar su clasificación ADM histórica.")
    mapping.is_active = False
    db.flush()


def copy_fiscal_configuration(db: Session, source_fiscal_year_id: int, target_fiscal_year_id: int) -> dict[str, int]:
    """Copy configuration into an empty open year; no participants or transactions.

    The source may be closed. A nonempty destination is rejected rather than merged
    or overwritten. The caller must commit or roll back the complete operation.
    """
    if source_fiscal_year_id == target_fiscal_year_id:
        raise ValueError("Seleccione un año fiscal de destino distinto al de origen.")
    # Lock both rows in ID order so an active source cannot change during copying.
    years = {year_id: _locked_fiscal_year(db, year_id)
             for year_id in sorted((source_fiscal_year_id, target_fiscal_year_id))}
    if years[source_fiscal_year_id] is None:
        raise ValueError("Año fiscal de origen no encontrado.")
    target = require_open_fiscal_year(db, target_fiscal_year_id)
    source = years[source_fiscal_year_id]
    if source.program_id is not None and source.program_id != target.program_id:
        raise ValueError("Seleccione una configuración de origen del mismo programa.")
    for model in (CPFiscalActivity, CPADMServiceType):
        if db.scalar(select(model).where(model.fiscal_year_id == target_fiscal_year_id).limit(1)) is not None:
            raise ValueError("El año fiscal de destino ya tiene configuración. La copia requiere un año sin configuración.")
    def source_rows(model):
        query = select(model).where(model.fiscal_year_id == source_fiscal_year_id)
        if target.program_id is not None:
            query = query.where(model.program_id == target.program_id)
        return db.scalars(query).all()

    activities = source_rows(CPFiscalActivity)
    services = source_rows(CPADMServiceType)
    mappings = source_rows(CPADMServiceActivity)
    db.add_all([CPFiscalActivity(activity_id=row.activity_id, fiscal_year_id=target_fiscal_year_id,
                                program_id=row.program_id, is_active=row.is_active,
                                goal_type=row.goal_type, goal_value=row.goal_value,
                                period_goal_value=row.period_goal_value, goal_is_active=row.goal_is_active)
                for row in activities])
    db.flush()
    service_ids: dict[int, int] = {}
    for row in services:
        clone = CPADMServiceType(fiscal_year_id=target_fiscal_year_id, program_id=row.program_id,
                                 name=row.name, name_key=row.name_key, sort_order=row.sort_order, is_active=row.is_active)
        db.add(clone)
        db.flush()
        service_ids[row.adm_service_type_id] = clone.adm_service_type_id
    db.add_all([CPADMServiceActivity(adm_service_type_id=service_ids[row.adm_service_type_id],
                                    activity_id=row.activity_id, fiscal_year_id=target_fiscal_year_id,
                                    program_id=row.program_id, is_active=row.is_active) for row in mappings])
    db.flush()
    return {"activities": len(activities), "service_types": len(services), "mappings": len(mappings)}
