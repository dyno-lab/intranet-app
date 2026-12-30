"""A calendar month shared by the entire Faro program."""
from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WorkPlan(Base):
    __tablename__ = "faro_work_plans"
    __table_args__ = (
        CheckConstraint("plan_month BETWEEN 1 AND 12", name="CK_faro_work_plans_month"),
    )

    plan_year: Mapped[int] = mapped_column(primary_key=True)
    plan_month: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int]
    version: Mapped[int]
    draft: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    published: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_by_user_id: Mapped[int | None]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_by_user_id: Mapped[int]
