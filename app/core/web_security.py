"""Browser boundary for the portal served by Caddy."""
import re
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings
from app.core.data_privacy import RequireHTTPS, browser_headers
from app.core.rate_limits import LIMIT_MESSAGE, RequestLimits
from app.core.session_security import SessionCacheControl


PUBLIC_HOST = "servicios.csifpr.org"
_LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?")


def _allowed_host(headers: Headers, require_https: bool) -> str | None:
    hosts = headers.getlist("host")
    if len(hosts) != 1:
        return None
    host = hosts[0].lower()
    if host in (PUBLIC_HOST, PUBLIC_HOST + ":443"):
        return PUBLIC_HOST
    if not require_https and _LOCAL_HOST.fullmatch(host):
        return host
    return None


def _same_origin(headers: Headers, scheme: str, host: str) -> bool:
    if any(len(headers.getlist(name)) > 1 for name in ("origin", "referer", "sec-fetch-site")):
        return False
    site = headers.get("sec-fetch-site")
    if site in ("cross-site", "same-site"):
        return False
    expected = {f"{scheme}://{host}"}
    if scheme == "https" and host == PUBLIC_HOST:
        expected.add(f"https://{PUBLIC_HOST}:443")
    origin = headers.get("origin")
    if origin == "null":
        # Same-origin forms under Referrer-Policy: no-referrer can send this value.
        return site == "same-origin"
    if origin is not None:
        return origin.lower() in expected
    if "referer" in headers:
        try:
            ref = urlsplit(headers["referer"])
        except ValueError:
            return False
        return f"{ref.scheme}://{ref.netloc.lower()}" in expected
    # Allow non-browser requests without ambient cookies (e.g. token clients).
    return site == "same-origin" or (site is None and "cookie" not in headers)


class RequestGuard:
    def __init__(self, app: ASGIApp, config: Settings, limits: RequestLimits):
        self.app = app
        self.config = config
        self.limits = limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host = _allowed_host(headers, self.config.REQUIRE_HTTPS)
        method = scope["method"]
        preflight = method == "OPTIONS" and "access-control-request-method" in headers
        if host is None:
            scope["faro.security_reason"] = "host"
            response = JSONResponse({"detail": "Dominio no permitido."}, status_code=400)
        elif (method not in {"GET", "HEAD", "OPTIONS"} or preflight) and not _same_origin(
            headers, scope["scheme"], host
        ):
            scope["faro.security_reason"] = "origin"
            response = JSONResponse({"detail": "Origen no permitido."}, status_code=403)
        else:
            # Use the client resolved by Uvicorn, never a caller-provided header.
            client = scope.get("client")
            retry = self.limits.for_ip(method, scope["path"], client[0] if client else "unknown")
            if not retry:
                await self.app(scope, receive, send)
                return
            scope["faro.security_reason"] = "ip_limit"
            response = JSONResponse({"detail": LIMIT_MESSAGE}, status_code=429,
                                    headers={"Retry-After": str(retry)})
        response.headers.update(SessionCacheControl.PRIVACY_HEADERS)
        await response(scope, receive, send)


class BrowserHeaders:
    def __init__(self, app: ASGIApp, hsts_seconds: int):
        self.app = app
        self.hsts_seconds = hsts_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.hsts_seconds and _allowed_host(Headers(scope=scope), True):
            scope["faro.hsts_seconds"] = self.hsts_seconds

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                html = headers.get("content-type", "").split(";")[0].lower() == "text/html"
                for name, value in browser_headers(scope, html=html).items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def add_web_protection(app: FastAPI, config: Settings) -> None:
    # Last added is outermost. HTTP must still fail with 403 before checking Host.
    app.state.rate_limits = RequestLimits(config)
    app.add_middleware(RequestGuard, config=config, limits=app.state.rate_limits)
    if config.REQUIRE_HTTPS:
        app.add_middleware(RequireHTTPS)
    app.add_middleware(BrowserHeaders, hsts_seconds=config.HSTS_MAX_AGE_SECONDS if config.REQUIRE_HTTPS else 0)
