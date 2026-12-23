from __future__ import annotations

import secrets
from time import time
from collections.abc import MutableMapping
from hashlib import sha256
from typing import Any

from fastapi import Depends, HTTPException, Request
from sqlalchemy import case, delete, or_, select, update
from sqlalchemy.orm import Session
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.deps import get_db
from app.core.config import settings
from app.models.browser_session import BrowserSession
from app.models.user import User


SESSION_USER_ID_KEY = "user_id"
SESSION_VERSION_KEY = "session_version"
BROWSER_TOKEN_KEY = "browser_session"
LOGOUT_CSRF_KEY = "logout_csrf_token"

# Polls validate the same session but do not count as user activity.
_BACKGROUND_PATHS = frozenset((
    "/ui/notifications", "/community/alerts/feed", "/community/participants/next-number",
))


def _digest(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def prepare_browser_session(db: Session, session: MutableMapping[str, Any], user_id: int) -> str:
    """Stage rotation in the same transaction as the successful login event."""
    now = int(time())
    stale = BrowserSession.expires_at <= now
    previous = session.get(BROWSER_TOKEN_KEY)
    if isinstance(previous, str) and previous:
        stale = or_(stale, BrowserSession.token_digest == _digest(previous))
    db.execute(delete(BrowserSession).where(stale).execution_options(synchronize_session=False))
    token = secrets.token_urlsafe(32)
    absolute_end = now + settings.SESSION_MAX_HOURS * 3600
    db.add(BrowserSession(
        token_digest=_digest(token), user_id=user_id, absolute_end=absolute_end,
        expires_at=min(absolute_end, now + settings.SESSION_IDLE_MINUTES * 60),
    ))
    return token


def establish_authenticated_session(session: MutableMapping[str, Any], user: User, token: str) -> None:
    session.clear()
    session[SESSION_USER_ID_KEY] = user.user_id
    session[SESSION_VERSION_KEY] = user.session_version
    session[BROWSER_TOKEN_KEY] = token
    session[LOGOUT_CSRF_KEY] = secrets.token_urlsafe(32)


def revoke_browser_session(db: Session, session: MutableMapping[str, Any]) -> None:
    token = session.get(BROWSER_TOKEN_KEY)
    if isinstance(token, str) and token:
        db.execute(delete(BrowserSession).where(BrowserSession.token_digest == _digest(token)))
        db.commit()


def enforce_browser_session(request: Request, db: Session = Depends(get_db)) -> None:
    """Validate the signed browser cookie before any router resolves the current user."""
    session = request.session
    if SESSION_USER_ID_KEY not in session:
        return  # Includes the anonymous Google OAuth handshake.
    if (request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}):
        # The platform's interactive forms all live on the same origin.
        raise HTTPException(status_code=403, detail="Solicitud inválida.")
    token = session.get(BROWSER_TOKEN_KEY)
    user_id = session[SESSION_USER_ID_KEY]
    if type(user_id) is not int or user_id <= 0 or not isinstance(token, str) or not token:
        session.clear()
        return

    now = int(time())
    active = (
        BrowserSession.token_digest == _digest(token),
        BrowserSession.user_id == user_id,
        BrowserSession.expires_at > now,
        BrowserSession.absolute_end > now,
    )
    path = request.url.path.rstrip("/")
    passive = (
        request.method in {"HEAD", "OPTIONS"}
        or (request.method == "GET" and path in _BACKGROUND_PATHS)
        or path == "/logout"
    )
    if passive:
        found = db.scalar(select(BrowserSession.user_id).where(*active))
    else:
        # Only renew an existing, unexpired row. Concurrent requests can neither
        # restore a revoked session nor move the deadline beyond the original cap.
        deadline = now + settings.SESSION_IDLE_MINUTES * 60
        renewed = case(
            (BrowserSession.expires_at >= deadline, BrowserSession.expires_at),
            (BrowserSession.absolute_end < deadline, BrowserSession.absolute_end),
            else_=deadline,
        )
        found = db.scalar(
            update(BrowserSession).where(*active).values(expires_at=renewed)
            .returning(BrowserSession.user_id).execution_options(synchronize_session=False)
        )
        db.commit()
    if found is None:
        session.clear()


class SessionCacheControl:
    """Keep authenticated pages, login forms and OAuth responses out of HTTP caches."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "").rstrip("/")
        if (scope["type"] != "http" or path.startswith("/static/") or
                (SESSION_USER_ID_KEY not in scope.get("session", {}) and
                 path not in {"/login", "/logout", "/auth/google", "/auth/google/callback"})):
            await self.app(scope, receive, send)
            return

        async def mark_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "no-store" not in headers.get("cache-control", "").lower():
                    headers["Cache-Control"] = "private, no-store"
            await send(message)

        await self.app(scope, receive, mark_private)


def session_matches_user(session: MutableMapping[str, Any], user: User) -> bool:
    try:
        session_version = int(session.get(SESSION_VERSION_KEY))
        user_version = int(user.session_version)
    except (TypeError, ValueError):
        return False
    return session_version == user_version
