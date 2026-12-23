"""Translate HTTP decisions into bounded, non-sensitive security events."""
import logging
from datetime import datetime, timezone
from typing import NamedTuple

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send


CATEGORIES = {"denied": "Accesos denegados", "blocked": "Bloqueos", "limited": "Límites de uso"}
REASONS = {
    "unauthorized": ("denied", "Autenticación requerida o inválida"),
    "forbidden": ("denied", "Acceso o solicitud denegada"),
    "login_failed": ("denied", "Inicio de sesión local rechazado"),
    "google_failed": ("denied", "Acceso con Google rechazado"),
    "https": ("blocked", "Conexión sin HTTPS"),
    "host": ("blocked", "Dominio no permitido"),
    "origin": ("blocked", "Origen de solicitud no permitido"),
    "login_csrf": ("blocked", "No se pudo validar el formulario de sesión"),
    "account_limit": ("limited", "Límite de intentos de acceso por cuenta"),
    "ip_limit": ("limited", "Límite de solicitudes por IP"),
    "user_limit": ("limited", "Límite de solicitudes por usuario"),
    "rate_limit": ("limited", "Límite de solicitudes"),
}
AREAS = {
    "access": "Acceso local",
    "google": "Google",
    "settings": "Configuración de plataforma",
    "faro": "Faro",
    "community": "Comunidad",
    "farogpt": "FaroGPT",
    "reports": "Reportes de Faro",
    "institutional": "Informes institucionales",
    "automation": "Automatizaciones",
    "api": "API",
    "portal": "Portal",
}
_PREFIXES = (
    ("/auth/google", "google"), ("/login/faro", "faro"), ("/login", "access"),
    ("/platform/settings", "settings"),
    ("/ui/farogpt", "farogpt"), ("/ui/reports", "reports"), ("/ui", "faro"),
    ("/community", "community"), ("/reporteinstitucionales", "institutional"),
    ("/automatizaciones", "automation"), ("/api/automation", "automation"), ("/api", "api"),
)
_DEFAULT_REASONS = {401: "unauthorized", 403: "forbidden", 429: "rate_limit"}


class EventKey(NamedTuple):
    bucket: datetime
    category: str
    reason: str
    area: str
    status_code: int
    user_id: int | None


def mark_request(request: Request, *, reason: str | None = None, verified_user_id: int | None = None) -> None:
    """Only persist decision metadata in the HTTP scope, never in the session cookie."""
    scope = getattr(request, "scope", None)
    if scope is not None:
        if reason is not None:
            scope["faro.security_reason"] = reason
        if verified_user_id is not None:
            scope["faro.validated_user_id"] = verified_user_id


def security_event(scope: Scope, status: int, now: datetime) -> EventKey | None:
    reason = scope.get("faro.security_reason", _DEFAULT_REASONS.get(status))
    if reason not in REASONS:
        return None
    path = scope["path"]
    area = next((name for prefix, name in _PREFIXES
                 if path == prefix or path.startswith(prefix + "/")), "portal")
    # A submitted username, a token or an unvalidated cookie is not proof of identity.
    actor = scope.get("faro.validated_user_id")
    token_client = path.startswith("/api/automation/") and "x-automation-token" in Headers(scope=scope)
    if (area in ("google", "access") or token_client
            or actor != scope.get("session", {}).get("user_id")):
        actor = None
    return EventKey(now.replace(second=0, microsecond=0), REASONS[reason][0], reason, area, status, actor)


class SecurityAudit:
    """Observe one final decision per HTTP request, including pre-session blocks."""

    def __init__(self, app: ASGIApp, recorder):
        self.app = app
        self.recorder = recorder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def observe(message: Message) -> None:
            if message["type"] == "http.response.start":
                status = message["status"]
                if status in _DEFAULT_REASONS or "faro.security_reason" in scope:
                    try:
                        now = datetime.now(timezone.utc).replace(tzinfo=None)
                        event = security_event(scope, status, now)
                        if event is not None:
                            self.recorder.record(event, now)
                    except Exception:
                        # A journal failure must not replace the original denial or expose its context.
                        if not self.recorder.incomplete:
                            logging.getLogger(__name__).warning("No se pudo registrar un evento de seguridad.")
                        self.recorder.incomplete = True
            await send(message)

        await self.app(scope, receive, observe)
