"""Shared, time-limited throttling for the contingency login only."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import ceil

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models.platform_login_event import PlatformLoginEvent
from app.services.platform_login_log import login_event_identifier


def _lock_and_get_time(db: Session, identifier: str | None) -> datetime | None:
    """Serialize checks through the audit commit, even before the first event."""
    if db.get_bind().dialect.name != "mssql":
        return datetime.now(timezone.utc)

    # Keep usernames out of lock metadata and stay within the resource name limit.
    key = sha256((identifier or "").encode("utf-8")).hexdigest()
    result, now = db.execute(text("""
        DECLARE @result INT;
        EXEC @result = sys.sp_getapplock @Resource=:resource, @LockMode='Exclusive',
             @LockOwner='Transaction', @LockTimeout=3000;
        SELECT @result, SYSUTCDATETIME();
    """), {"resource": "faro:local-login:" + key}).one()
    if result is None or result < 0:
        return None
    return now.replace(tzinfo=timezone.utc)


def local_login_retry_after(
    db: Session, username: str, *, max_failures: int, window_seconds: int,
) -> int:
    """Return seconds to wait, or zero. Record the outcome in this same transaction."""
    identifier = login_event_identifier(username)
    key = identifier.lower() if identifier else None
    now = _lock_and_get_time(db, key)
    if now is None:
        return 1

    event = PlatformLoginEvent
    window = timedelta(seconds=window_seconds)
    # Blocked requests are audited but never prolong the wait. The event ID also
    # orders a successful login and a failure recorded at the same timestamp.
    attempts = db.execute(
        select(event.outcome, event.occurred_at)
        .where(
            event.method == "local",
            func.lower(event.identifier) == key,
            event.outcome != "rate_limited",
            event.occurred_at > now - window,
        )
        .order_by(event.event_id.desc())
        .limit(max_failures)
    ).all()
    if len(attempts) < max_failures or any(row.outcome == "success" for row in attempts):
        return 0

    oldest = attempts[-1].occurred_at
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=timezone.utc)
    return max(0, min(window_seconds, ceil((oldest + window - now).total_seconds())))
