"""Optimistic writes to a shared plan. The caller owns commit and rollback."""
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.work_plan import WorkPlan


class PlanConflict(Exception):
    """The requested revision or draft is no longer available."""


@dataclass(frozen=True)
class PlanState:
    revision: int = 0
    version: int = 0
    draft: dict | None = None
    published: dict | None = None
    published_at: datetime | None = None


_table = WorkPlan.__table__
_c = _table.c
_fields = (_c.revision, _c.version, _c.draft, _c.published, _c.published_at)


def _state(row) -> PlanState:
    stamp = row.published_at
    if stamp is not None and stamp.tzinfo is None:  # SQLite drops UTC offsets.
        stamp = stamp.replace(tzinfo=timezone.utc)
    return PlanState(row.revision, row.version, row.draft, row.published, stamp)


def read_plan(db: Session, year: int, month: int) -> PlanState:
    row = db.execute(
        select(*_fields).where(_c.plan_year == year, _c.plan_month == month)
    ).one_or_none()
    return _state(row) if row else PlanState()


def write_plan(
    db: Session, year: int, month: int, revision: int, action: str, actor_id: int,
    plan: dict | None = None,
) -> PlanState:
    if action not in {"save", "publish", "discard"}:
        raise ValueError("Acción de planificación inválida.")
    if action == "save" and not isinstance(plan, dict):
        raise ValueError("Se requiere el contenido del borrador.")

    now = datetime.now(timezone.utc)
    changes = dict(revision=revision + 1, updated_at=now, updated_by_user_id=actor_id)
    if revision == 0:
        if action != "save":
            raise PlanConflict
        # Only the first creator can insert this month, even if both saw it empty.
        statement = insert(_table).values(
            plan_year=year, plan_month=month, draft=plan, version=0, **changes
        )
        try:
            return _state(db.execute(statement.returning(*_fields)).one())
        except IntegrityError as error:
            if (getattr(error.orig, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_PRIMARYKEY"
                    or "(2627)" in str(error.orig)):  # SQL Server duplicate primary key
                raise PlanConflict from error
            raise

    # Compare and mutate in one statement. Discard keeps the revision, even
    # before the first publication, so an old editor cannot recreate the draft.
    statement = update(_table).where(
        _c.plan_year == year, _c.plan_month == month, _c.revision == revision
    )
    if action == "save":
        changes["draft"] = plan
    else:
        statement = statement.where(_c.draft.is_not(None))
        changes["draft"] = None
        if action == "publish":
            changes.update(
                published=plan if plan is not None else _c.draft, version=_c.version + 1,
                published_at=now, published_by_user_id=actor_id,
            )
    row = db.execute(statement.values(**changes).returning(*_fields)).one_or_none()
    if row is None:
        raise PlanConflict
    return _state(row)
