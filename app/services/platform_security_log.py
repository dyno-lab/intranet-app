"""Small, independent security journal. Never share the request's SQL transaction."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from threading import Event, Lock, Thread
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException
from sqlalchemy import BigInteger, case, cast, func, insert, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.security_audit import AREAS, CATEGORIES, REASONS, EventKey, SecurityAudit
from app.models.platform_security_event import PlatformSecurityEvent as SecurityEvent
from app.models.user import User


logger = logging.getLogger(__name__)
PAGE_SIZE = 50
PERIODS = {"1": "Últimas 24 horas", "7": "Últimos 7 días", "30": "Últimos 30 días",
           "90": "Últimos 90 días", "todos": "Todo el historial"}


def save_batch(db: Session, batch: dict[EventKey, tuple[datetime, int]]) -> None:
    table = SecurityEvent.__table__
    for key, (last, count) in batch.items():
        # SQL Server locks the indexed key range through the insert. OUTPUT also
        # works when the service account has SET NOCOUNT ON.
        changed = db.execute(
            update(table).with_hint("WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
            .where(*(table.c[name] == value for name, value in key._asdict().items()))
            .values(count=table.c.count + count,
                    occurred_at=case((table.c.occurred_at < last, last), else_=table.c.occurred_at))
            .returning(table.c.event_id)
        ).scalar_one_or_none()
        if changed is None:
            db.execute(insert(table).values(**key._asdict(), occurred_at=last, count=count))


class SecurityLog:
    """One bounded, coalescing buffer per service. A burst never opens a DB session per rejection."""

    def __init__(self, sessions: sessionmaker, capacity: int = 2048):
        self.sessions = sessions
        self.capacity = capacity
        self._pending: dict[EventKey, tuple[datetime, int]] = {}
        self._lock = Lock()
        self._stop = Event()
        self._worker: Thread | None = None
        self.incomplete = False

    def record(self, key: EventKey, now: datetime, count: int = 1) -> None:
        with self._lock:
            if key not in self._pending and len(self._pending) >= self.capacity:
                if not self.incomplete:
                    logger.warning("Se alcanzó el límite de la cola de la bitácora de seguridad.")
                self.incomplete = True
                return
            previous, total = self._pending.get(key, (now, 0))
            self._pending[key] = (max(previous, now), total + count)

    def flush(self) -> bool:
        with self._lock:
            batch, self._pending = self._pending, {}
        if not batch:
            return True
        try:
            with self.sessions.begin() as db:
                save_batch(db, batch)
        except Exception:
            # Never log driver diagnostics, session details or request values.
            if not self.incomplete:
                logger.warning("Se interrumpió la escritura de la bitácora de seguridad.")
            self.incomplete = True
            for key, (last, count) in batch.items():
                self.record(key, last, count)
            return False
        return True

    def _run(self) -> None:
        delay = 1
        while not self._stop.wait(delay):
            delay = 1 if self.flush() else 5
        self.flush()

    def start(self) -> None:
        self._stop.clear()
        self._worker = Thread(target=self._run, name="security-log", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        if self._worker:
            self._worker.join(timeout=5)
            if self._worker.is_alive():
                logger.warning("No se completó el cierre de la bitácora de seguridad.")


def install_security_log(app: FastAPI, sessions: sessionmaker) -> None:
    log = SecurityLog(sessions)
    app.state.security_log = log
    app.add_middleware(SecurityAudit, recorder=log)
    app.router.add_event_handler("startup", log.start)
    app.router.add_event_handler("shutdown", log.stop)


def history(db: Session, *, category: str, area: str, period: str,
            before: int | None, now: datetime | None = None) -> dict:
    if ((category and category not in CATEGORIES) or (area and area not in AREAS)
            or period not in PERIODS or (before is not None and not 1 <= before <= 2147483647)):
        raise HTTPException(400, "Selecciona filtros válidos para la bitácora.")
    event = SecurityEvent
    predicates = []
    if category:
        predicates.append(event.category == category)
    if area:
        predicates.append(event.area == area)
    if period != "todos":
        current = now or datetime.now(timezone.utc).replace(tzinfo=None)
        cutoff = current.replace(second=0, microsecond=0) - timedelta(days=int(period))
        predicates.append(event.bucket >= cutoff)

    totals = dict.fromkeys(CATEGORIES, 0)
    totals.update(db.execute(
        select(event.category, func.sum(cast(event.count, BigInteger)))
        .where(*predicates).group_by(event.category)
    ).all())
    if before is not None:
        # A retry may insert older minutes later. Use the immutable minute and
        # row id so subsequent increments never move a row between pages.
        minute = db.scalar(select(event.bucket).where(event.event_id == before))
        if minute is None:
            raise HTTPException(400, "La página solicitada ya no está disponible.")
        predicates.append(or_(event.bucket < minute, (event.bucket == minute) & (event.event_id < before)))
    page = db.execute(
        select(event, User.username).outerjoin(User, event.user_id == User.user_id)
        .where(*predicates).order_by(event.bucket.desc(), event.event_id.desc()).limit(PAGE_SIZE + 1)
    ).all()
    rows = [
        {"occurred_at": item.occurred_at, "category": item.category, "count": item.count,
         "reason": REASONS.get(item.reason, (None, "Otro evento"))[1],
         "area": AREAS.get(item.area, "Portal"), "status_code": item.status_code,
         "username": username}
        for item, username in page[:PAGE_SIZE]
    ]
    filters = {"tipo": category, "area": area, "periodo": period}
    cursor = page[PAGE_SIZE - 1][0].event_id if len(page) > PAGE_SIZE else None
    return {
        "categories": CATEGORIES, "areas": AREAS, "periods": PERIODS,
        "selected_type": category, "selected_area": area, "selected_period": period,
        "rows": rows, "totals": totals,
        "first_query": urlencode(filters) if before is not None else None,
        "next_query": urlencode({**filters, "antes": cursor}) if cursor else None,
    }
