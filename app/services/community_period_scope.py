"""Program boundaries for fiscal operations. Historical shared years have no owner."""
from collections.abc import Iterable

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.community import CPFiscalYear


def visible_fiscal_years(db: Session, program_ids: Iterable[int], *, active_only: bool = False):
    query = select(CPFiscalYear).where(
        or_(CPFiscalYear.program_id.is_(None), CPFiscalYear.program_id.in_(set(program_ids)))
    )
    if active_only:
        query = query.where(CPFiscalYear.is_active == True)  # noqa: E712 (SQL Server BIT)
    return list(db.scalars(query.order_by(CPFiscalYear.start_date.desc(), CPFiscalYear.code)))


def require_period_program(year: CPFiscalYear, program_id: int) -> None:
    if year.program_id is not None and year.program_id != program_id:
        raise ValueError("El período fiscal no pertenece al programa seleccionado.")
