"""Display dates in Comunidad without changing stored values or form payloads."""
from datetime import date, datetime


def community_date(value: date | str | None) -> str:
    if not value:
        return "—"
    if isinstance(value, str):
        value = date.fromisoformat(value)
    return f"{value.month:02d}/{value.day:02d}/{value.year:04d}"


def community_datetime(value: datetime | str | None) -> str:
    if not value:
        return "—"
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return f"{community_date(value)} {value:%H:%M}"
