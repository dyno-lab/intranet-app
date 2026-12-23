"""Revocable per-browser sessions. Never store the browser's raw secret."""
from sqlalchemy import BigInteger, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class BrowserSession(Base):
    __tablename__ = "platform_browser_sessions"
    __table_args__ = (Index("IX_browser_sessions_expires", "expires_at"),)

    token_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # UTC epoch seconds keep the idle and absolute checks independent of local time.
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    absolute_end: Mapped[int] = mapped_column(BigInteger, nullable=False)
