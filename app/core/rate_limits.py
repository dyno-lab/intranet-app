"""Short, process-local request windows for the single Uvicorn service."""
from collections import OrderedDict, deque
from math import ceil
from threading import Lock
from time import monotonic
from typing import Callable

from fastapi import HTTPException, Request

from app.core.config import Settings
from app.core.security_audit import mark_request
from app.core.session_security import SESSION_USER_ID_KEY


LIMIT_MESSAGE = "Demasiadas solicitudes. Vuelve a intentarlo en unos segundos."


class SlidingWindow:
    def __init__(self, limit: int, *, max_keys: int = 4096, clock: Callable[[], float] = monotonic):
        self.limit = limit
        self.max_keys = max_keys
        self.clock = clock
        self.requests: OrderedDict[str | int, deque[float]] = OrderedDict()
        self.lock = Lock()

    def retry_after(self, key: str | int) -> int:
        """Record an accepted request, or return the wait in whole seconds."""
        with self.lock:
            now = self.clock()
            # Keys stay ordered by last accepted request. Never evict live limits.
            while self.requests and next(iter(self.requests.values()))[-1] + 60 <= now:
                self.requests.popitem(last=False)
            if key not in self.requests and len(self.requests) >= self.max_keys:
                oldest = next(iter(self.requests.values()))
                return max(1, ceil(oldest[-1] + 60 - now))
            times = self.requests.setdefault(key, deque())
            while times and times[0] + 60 <= now:
                times.popleft()
            if len(times) >= self.limit:
                return max(1, ceil(times[0] + 60 - now))
            times.append(now)
            self.requests.move_to_end(key)
            return 0


class RequestLimits:
    def __init__(self, config: Settings):
        self.network = {
            ("POST", "/login"): SlidingWindow(config.LOGIN_REQUESTS_PER_MINUTE),
            ("GET", "/auth/google"): SlidingWindow(config.GOOGLE_REQUESTS_PER_MINUTE),
        }
        chat = SlidingWindow(config.FAROGPT_REQUESTS_PER_MINUTE)
        self.users = {
            ("POST", "/ui/farogpt/consulta"): chat,
            ("GET", "/ui/farogpt/informe"): chat,
            ("GET", "/reporteinstitucionales/farodeesperanza/data"):
                SlidingWindow(config.INSTITUTIONAL_REQUESTS_PER_MINUTE),
            ("POST", "/ui/reports/completo/pdf"): SlidingWindow(config.MONTHLY_PDF_REQUESTS_PER_MINUTE),
            ("GET", "/ui/reports/consolidado"): SlidingWindow(config.INSTITUTIONAL_REQUESTS_PER_MINUTE),
            ("POST", "/ui/reports/consolidado/pdf"): SlidingWindow(config.MONTHLY_PDF_REQUESTS_PER_MINUTE),
        }

    def for_ip(self, method: str, path: str, ip: str) -> int:
        window = self.network.get((method, path))
        return window.retry_after(ip) if window else 0

    def for_user(self, method: str, path: str, user_id: int) -> int:
        window = self.users.get((method, path))
        return window.retry_after(user_id) if window else 0


async def enforce_user_rate_limit(request: Request) -> None:
    """Runs after enforce_browser_session validates or clears the cookie."""
    user_id = request.session.get(SESSION_USER_ID_KEY)
    if user_id is None:
        return
    limits = request.app.state.rate_limits
    retry = limits.for_user(request.method, request.scope["path"], user_id)
    if retry:
        mark_request(request, reason="user_limit")
        raise HTTPException(429, LIMIT_MESSAGE, headers={"Retry-After": str(retry)})
