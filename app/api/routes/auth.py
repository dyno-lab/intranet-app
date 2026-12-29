from __future__ import annotations

import logging
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

import httpx
from authlib.integrations.base_client.errors import OAuthError
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from joserfc.errors import JoseError
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.config import settings
from app.core.google_oauth import (
    GOOGLE_LOGIN_EVENT_SESSION_KEY,
    GOOGLE_NONCE_SESSION_KEY,
    GoogleDomainDenied,
    GoogleIdentityError,
    GoogleOAuthConfigurationError,
    clear_google_oauth_session,
    create_google_oauth_client,
    get_google_oauth_configuration,
    new_google_nonce,
    validate_google_identity,
)
from app.core.platform_permissions import (
    ACCESS_FARO,
    get_optional_current_user,
    user_has_platform_permission,
)
from app.core.residential_scope import (
    ACTIVE_RESIDENTIAL_SESSION_KEY,
    AVAILABLE_RESIDENTIAL_COUNT_SESSION_KEY,
    assigned_residentials,
    clear_active_residential,
    set_active_residential,
)
from app.core.roles import can_read_globally
from app.core.security import verify_password
from app.core.security_audit import mark_request
from app.core.session_security import (
    LOGOUT_CSRF_KEY,
    establish_authenticated_session,
    prepare_browser_session,
    revoke_browser_session,
)
from app.services.local_login_guard import local_login_retry_after
from app.models.platform_user_audit import PlatformUserAudit
from app.models.residential import Residential
from app.models.user import User
from app.services.platform_login_log import record_login_event, start_google_login_event


router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
_FARO_LOGIN_CSRF_SESSION_KEY = "faro_login_csrf_token"
_GOOGLE_ACCOUNT_SELECTION_SESSION_KEY = "google_account_selection_required"
_DEFAULT_FARO_NEXT_PATH = "/ui/new-list"
_PUERTO_RICO = timezone(timedelta(hours=-4))


def _safe_faro_next_path(value: str | None) -> str:
    candidate = (value or "").strip()
    path = candidate.split("?", 1)[0].rstrip("/") or "/"
    if (
        not candidate
        or candidate.startswith("//")
        or "\\" in candidate
        or (path != "/ui" and not path.startswith("/ui/"))
        or path == "/ui/context/residential"
    ):
        return _DEFAULT_FARO_NEXT_PATH
    return candidate


def _faro_login_csrf_token(request: Request) -> str:
    token = request.session.get(_FARO_LOGIN_CSRF_SESSION_KEY)
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        request.session[_FARO_LOGIN_CSRF_SESSION_KEY] = token
    return token


def _validate_login_csrf(
    request: Request, submitted_token: str, key: str = _FARO_LOGIN_CSRF_SESSION_KEY,
) -> None:
    expected_token = request.session.get(key)
    if (
        not isinstance(expected_token, str)
        or not expected_token
        or not isinstance(submitted_token, str)
        or not submitted_token.isascii()
        or not secrets.compare_digest(expected_token, submitted_token)
    ):
        mark_request(request, reason="login_csrf")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solicitud inválida.")


def _login_context(
    request: Request,
    *,
    error: str | None = None,
    current_user: User | None = None,
    can_access_faro: bool = False,
    residentials: list[Residential] | None = None,
    next_path: str = _DEFAULT_FARO_NEXT_PATH,
) -> dict[str, object]:
    try:
        active_residential_id = int(request.session.get(ACTIVE_RESIDENTIAL_SESSION_KEY))
    except (TypeError, ValueError):
        active_residential_id = None
    return {
        "request": request,
        "error": error,
        "current_user": current_user,
        "can_access_faro": can_access_faro,
        "residentials": residentials or [],
        "active_residential_id": active_residential_id,
        "next_path": next_path,
        "csrf_token": _faro_login_csrf_token(request),
    }


def _authenticated_login_context(
    request: Request,
    db: Session,
    current_user: User,
    *,
    next_path: str,
) -> dict[str, object]:
    can_access_faro = user_has_platform_permission(db, current_user, ACCESS_FARO)
    residentials = []
    if can_access_faro:
        residentials = assigned_residentials(db, current_user)
    return _login_context(
        request,
        current_user=current_user,
        can_access_faro=can_access_faro,
        residentials=residentials,
        next_path=next_path,
    )


def _oauth_error_response(request: Request, status_code: int = 403):
    if status_code in (400, 403):
        mark_request(request, reason="google_failed")
    clear_google_oauth_session(request.session)
    return templates.TemplateResponse(
        request=request,
        name="auth/login.html",
        context=_login_context(
            request,
            error="No se pudo completar el acceso con Google. Verifica tu cuenta institucional.",
        ),
        status_code=status_code,
    )


def _oauth_access_denied_response(request: Request):
    mark_request(request, reason="google_failed")
    clear_google_oauth_session(request.session)
    # The denied page also offers Google's account selector via POST /logout.
    request.session.setdefault(LOGOUT_CSRF_KEY, secrets.token_urlsafe(32))
    return templates.TemplateResponse(
        request=request,
        name="portal/access_denied.html",
        context={
            "request": request,
            "current_user": None,
            "can_manage_platform_settings": False,
        },
        status_code=status.HTTP_403_FORBIDDEN,
    )


def _require_google_oauth_enabled():
    if not settings.GOOGLE_OAUTH_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    try:
        return get_google_oauth_configuration()
    except GoogleOAuthConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="El acceso con Google no está disponible temporalmente.",
        ) from exc


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next_path: str | None = Query(default=None, alias="next"),
    db: Session = Depends(get_db),
):
    safe_next_path = _safe_faro_next_path(next_path)
    current_user = get_optional_current_user(request, db)
    context = _login_context(request, next_path=safe_next_path)
    if current_user is not None:
        context = _authenticated_login_context(
            request,
            db,
            current_user,
            next_path=safe_next_path,
        )
    return templates.TemplateResponse(
        request=request,
        name="auth/login.html",
        context=context,
    )


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    _validate_login_csrf(request, csrf_token)
    username = username.strip()
    retry_after = local_login_retry_after(
        db, username, max_failures=settings.LOCAL_LOGIN_MAX_FAILURES,
        window_seconds=settings.LOCAL_LOGIN_WINDOW_SECONDS,
    )
    if retry_after:
        record_login_event(db, "local", "rate_limited", username)
        mark_request(request, reason="account_limit")
        return templates.TemplateResponse(
            request=request, name="auth/login.html",
            context=_login_context(request, error="Demasiados intentos. Espera unos minutos antes de volver a intentarlo."),
            status_code=429, headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )
    user = db.execute(
        select(User).where(User.username == username)
    ).scalar_one_or_none()

    if user is None:
        outcome = "unknown_account"
    elif not user.is_active:
        outcome = "inactive"
    elif not user.local_login_enabled:
        outcome = "local_disabled"
    elif not verify_password(password, user.password_hash):
        outcome = "invalid_password"
    else:
        outcome = "success"

    if outcome != "success":
        record_login_event(db, "local", outcome, username, user.user_id if user else None)
        mark_request(request, reason="login_failed")
        return templates.TemplateResponse(
            request=request,
            name="auth/login.html",
            context=_login_context(request, error="Credenciales incorrectas"),
        )

    browser_token = prepare_browser_session(db, request.session, user.user_id)
    record_login_event(db, "local", outcome, username, user.user_id)
    establish_authenticated_session(request.session, user, browser_token)

    return RedirectResponse("/home", status_code=303)


def _finish_faro_entry(request: Request, db: Session, user_id: int, destination: str):
    request.session.pop("faro_postcard_user_id", None)
    if settings.FARO_CHRISTMAS_POSTCARD_ENABLED:
        today = datetime.now(_PUERTO_RICO).date()
        # One conditional write arbitrates simultaneous entries from different browsers.
        try:
            claimed = db.execute(
                update(User)
                .where(
                    User.user_id == user_id,
                    or_(User.faro_postcard_on.is_(None), User.faro_postcard_on < today),
                )
                .values(faro_postcard_on=today)
                .returning(User.user_id)
                .execution_options(synchronize_session=False)
            ).scalar_one_or_none()
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            logging.getLogger(__name__).warning("No se pudo registrar la postal de Faro.")
        else:
            if claimed is not None:
                request.session["faro_postcard_user_id"] = user_id
    return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/login/faro")
def enter_faro(
    request: Request,
    residential_id: int | None = Form(default=None),
    next_path: str | None = Form(default=None, alias="next"),
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    _validate_login_csrf(request, csrf_token)
    current_user = get_optional_current_user(request, db)
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/home"},
        )
    if not user_has_platform_permission(db, current_user, ACCESS_FARO):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Acceso denegado.")

    safe_next_path = _safe_faro_next_path(next_path)
    residentials = assigned_residentials(db, current_user)
    if can_read_globally(current_user) and residential_id is None:
        clear_active_residential(request.session)
        request.session[AVAILABLE_RESIDENTIAL_COUNT_SESSION_KEY] = len(residentials) + 1
        return _finish_faro_entry(request, db, current_user.user_id, safe_next_path)

    if not residentials:
        clear_active_residential(request.session)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tiene residenciales activos asignados.",
        )

    selected_residential = (
        residentials[0]
        if not can_read_globally(current_user) and len(residentials) == 1
        else next(
            (
                residential
                for residential in residentials
                if residential.residential_id == residential_id
            ),
            None,
        )
    )
    if selected_residential is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Seleccione un residencial asignado y activo.",
        )

    set_active_residential(request.session, selected_residential)
    request.session[AVAILABLE_RESIDENTIAL_COUNT_SESSION_KEY] = len(residentials) + (
        1 if can_read_globally(current_user) else 0
    )
    return _finish_faro_entry(request, db, current_user.user_id, safe_next_path)


@router.get("/auth/google")
async def google_login(request: Request, db: Session = Depends(get_db)):
    configuration = _require_google_oauth_enabled()
    require_account_selection = bool(
        request.session.pop(_GOOGLE_ACCOUNT_SELECTION_SESSION_KEY, False)
    )
    nonce = new_google_nonce()
    clear_google_oauth_session(request.session)
    request.session[GOOGLE_NONCE_SESSION_KEY] = nonce
    client = create_google_oauth_client(configuration)
    authorization_parameters = {"nonce": nonce}
    if require_account_selection:
        authorization_parameters["prompt"] = "select_account"
    try:
        response = await client.authorize_redirect(
            request,
            configuration.redirect_uri,
            **authorization_parameters,
        )
    except (OAuthError, httpx.HTTPError):
        return _oauth_error_response(request, status_code=503)

    request.session[GOOGLE_LOGIN_EVENT_SESSION_KEY] = start_google_login_event(db)
    return response


@router.get("/auth/google/callback")
async def google_callback(request: Request, db: Session = Depends(get_db)):
    configuration = _require_google_oauth_enabled()
    # Authlib consumes its session state during token exchange. Check the association first.
    pending_id = request.session.get(GOOGLE_LOGIN_EVENT_SESSION_KEY)
    if pending_id is not None:
        state = request.query_params.get("state")
        if not state or f"_state_google_{state}" not in request.session:
            pending_id = None

    def record(outcome: str, identifier: str | None = None, user_id: int | None = None):
        record_login_event(db, "google", outcome, identifier, user_id, pending_google_id=pending_id)

    expected_nonce = request.session.get(GOOGLE_NONCE_SESSION_KEY)
    if not isinstance(expected_nonce, str) or not expected_nonce:
        if pending_id is not None:
            record("unverified")
        return _oauth_error_response(request, status_code=400)

    client = create_google_oauth_client(configuration)
    try:
        token = await client.authorize_access_token(request)
    except (OAuthError, JoseError, httpx.HTTPError):
        record("unverified")
        return _oauth_error_response(request, status_code=400)

    claims = token.get("userinfo") if isinstance(token, Mapping) else None
    if not isinstance(claims, Mapping):
        record("unverified")
        return _oauth_error_response(request, status_code=400)

    try:
        google_sub, normalized_email = validate_google_identity(
            claims,
            configuration=configuration,
            expected_nonce=expected_nonce,
        )
    except GoogleDomainDenied as exc:
        record("denied_domain", exc.email)
        return _oauth_error_response(request)
    except GoogleIdentityError:
        record("unverified")
        return _oauth_error_response(request)

    def reject(outcome: str, user_id: int | None = None):
        record(outcome, normalized_email, user_id)
        if outcome == "unknown_account":
            return _oauth_access_denied_response(request)
        return _oauth_error_response(request)

    users_by_sub = db.execute(
        select(User).where(User.google_sub == google_sub)
    ).scalars().all()
    if len(users_by_sub) > 1:
        return reject("identity_conflict")

    if users_by_sub:
        user = users_by_sub[0]
        if not user.is_active:
            return reject("inactive", user.user_id)
    else:
        users_by_email = db.execute(
            select(User).where(
                func.lower(func.ltrim(func.rtrim(User.email))) == normalized_email
            )
        ).scalars().all()
        if not users_by_email:
            return reject("unknown_account")
        if len(users_by_email) > 1:
            return reject("identity_conflict")

        user = users_by_email[0]
        if not user.is_active:
            return reject("inactive", user.user_id)
        if user.google_sub and user.google_sub != google_sub:
            return reject("identity_conflict", user.user_id)
        if user.google_linked_at is not None:
            return reject("identity_conflict", user.user_id)

        if not user.google_sub:
            link_result = db.execute(
                update(User)
                .where(
                    User.user_id == user.user_id,
                    User.google_sub.is_(None),
                    User.google_linked_at.is_(None),
                    User.is_active == True,  # noqa: E712
                    func.lower(func.ltrim(func.rtrim(User.email))) == normalized_email,
                )
                .values(
                    google_sub=google_sub,
                    google_linked_at=func.sysutcdatetime(),
                    session_version=User.session_version + 1,
                )
                .execution_options(synchronize_session=False)
            )
            if link_result.rowcount == 0:
                db.rollback()
                return reject("identity_conflict", user.user_id)

            linked_user_count = db.execute(
                select(func.count())
                .select_from(User)
                .where(
                    User.user_id == user.user_id,
                    User.google_sub == google_sub,
                    User.google_linked_at.is_not(None),
                    User.is_active == True,  # noqa: E712
                    func.lower(func.ltrim(func.rtrim(User.email))) == normalized_email,
                )
            ).scalar_one()
            if linked_user_count != 1:
                db.rollback()
                return reject("identity_conflict", user.user_id)
            db.add(
                PlatformUserAudit(
                    actor_user_id=user.user_id,
                    target_user_id=user.user_id,
                    action="google_linked",
                )
            )

    try:
        # Commit the link, browser session and successful event together.
        browser_token = prepare_browser_session(db, request.session, user.user_id)
        record("success", normalized_email, user.user_id)
    except IntegrityError:
        db.rollback()
        return _oauth_error_response(request)
    if not users_by_sub:
        db.refresh(user)

    establish_authenticated_session(request.session, user, browser_token)
    return RedirectResponse("/home", status_code=303)


@router.post("/logout")
def logout(
    request: Request,
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    if "user_id" not in request.session and LOGOUT_CSRF_KEY not in request.session:
        # A tab left open after timeout no longer has a session to revoke.
        return RedirectResponse("/home", status_code=303)
    _validate_login_csrf(request, csrf_token, LOGOUT_CSRF_KEY)
    revoke_browser_session(db, request.session)
    request.session.clear()
    request.session[_GOOGLE_ACCOUNT_SELECTION_SESSION_KEY] = True
    return RedirectResponse("/home", status_code=303)
