"""Minute-level security counters. Both timestamps are naive UTC."""
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, text
from sqlalchemy.dialects.mssql import DATETIME2
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PlatformSecurityEvent(Base):
    __tablename__ = "platform_security_events"
    __table_args__ = (
        Index("UX_platform_security_events_bucket", "bucket", "category", "reason", "area",
              "status_code", "user_id", unique=True),
        # SQLite treats NULLs as distinct in a unique index. Match SQL Server for anonymous events.
        Index("UX_platform_security_events_anonymous", "bucket", "category", "reason", "area",
              "status_code", unique=True, sqlite_where=text("user_id IS NULL")).ddl_if(dialect="sqlite"),
    )

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bucket: Mapped[datetime] = mapped_column(DateTime().with_variant(DATETIME2(precision=6), "mssql"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime().with_variant(DATETIME2(precision=6), "mssql"))
    user_id: Mapped[int | None] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(12))
    reason: Mapped[str] = mapped_column(String(32))
    area: Mapped[str] = mapped_column(String(32))
    status_code: Mapped[int] = mapped_column(Integer)
    count: Mapped[int] = mapped_column(Integer, server_default=text("1"))
