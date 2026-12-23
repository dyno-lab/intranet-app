"""Return safe validation details without reflecting form values or arbitrary JSON keys."""
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.session_security import SessionCacheControl


def browser_headers(scope: Scope, *, html: bool = False) -> dict[str, str]:
    headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    }
    if html:
        headers["Content-Security-Policy"] = (
            "base-uri 'self'; frame-ancestors 'self'; form-action 'self'; object-src 'none'"
        )
    max_age = scope.get("faro.hsts_seconds", 0)
    if max_age and scope.get("scheme") == "https":
        headers["Strict-Transport-Security"] = f"max-age={max_age}"
    return headers


class RequireHTTPS:
    """The server must already know the scheme from TLS or a trusted proxy."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("scheme") != "https":
            scope["faro.security_reason"] = "https"
            response = JSONResponse({"detail": "Se requiere HTTPS."}, status_code=403,
                                    headers=SessionCacheControl.PRIVACY_HEADERS)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def validation_error(request: Request, exc: RequestValidationError):
    dependant = getattr(request.scope.get("route"), "dependant", None)
    sources = ("path", "query", "body", "header", "cookie")
    fields = {
        (source, field.alias)
        for source in sources
        for field in getattr(dependant, f"{source}_params", ())
    }
    details = []
    for error in exc.errors():
        location = error.get("loc", ())
        source = location[0] if location and location[0] in sources else "request"
        loc = [source]
        if len(location) > 1 and (source, location[1]) in fields:
            loc.append(location[1])
        message = "Campo requerido." if error["type"] == "missing" else "Valor inválido."
        details.append({"type": error["type"], "loc": loc, "msg": message})
    return JSONResponse({"detail": details}, status_code=422, headers=SessionCacheControl.PRIVACY_HEADERS)


async def unexpected_error(request: Request, exc: Exception):
    return JSONResponse({"detail": "No se pudo completar la solicitud."}, status_code=500,
                        headers={**SessionCacheControl.PRIVACY_HEADERS, **browser_headers(request.scope)})
