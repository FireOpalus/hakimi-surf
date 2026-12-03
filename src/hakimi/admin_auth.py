"""Bearer-only admin authentication. No URL tokens, cookies, or browser persistence."""

import hmac
import time
from collections import deque
from urllib.parse import urlsplit

from fastapi import HTTPException

_RATE_LIMIT_EVENT_COOLDOWN_SECONDS = 10.0


class AdminAuth:
    def __init__(self, settings):
        self.s = settings
        self.failures = deque(maxlen=60)
        self.actions = deque(maxlen=10)
        self._costly_buckets: dict[str, deque[float]] = {}
        self.failure_count: int = 0
        self._last_rate_limit_event_mono: float = float("-inf")

    def check(self, request):
        token = self.s.admin_token.get_secret_value()
        if not token.strip():
            raise HTTPException(403, "admin_disabled")
        host = request.url.hostname
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise HTTPException(403, "admin_loopback_host_required")
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            raise HTTPException(403, "cross_origin_forbidden")
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
                raise HTTPException(403, "cross_origin_forbidden")
        if request.query_params:
            raise HTTPException(400, "admin_query_forbidden")
        if request.url.path in {"/admin", "/admin/"} and request.method in {"HEAD", "GET"}:
            return
        expected = ("Bearer " + token).encode()
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected):
            now = time.monotonic()
            self.failures.append(now)
            self.failure_count += 1
            if len(self.failures) >= 10 and self.failures[-10] > now - 60:
                raise HTTPException(429, "login_rate_limited")
            raise HTTPException(
                401, "authentication_required", headers={"WWW-Authenticate": "Bearer"}
            )

    async def check_async(self, request) -> None:
        """Validate admin request and emit counting runtime audit event on auth failure."""
        try:
            self.check(request)
        except HTTPException as exc:
            if exc.status_code in {401, 429} or exc.detail in {
                "admin_loopback_host_required",
                "cross_origin_forbidden",
            }:
                await self._record_auth_failure(request, exc.status_code)
            raise

    async def _record_auth_failure(self, request, status_code: int) -> None:
        app_state = getattr(getattr(request, "app", None), "state", None)
        service_obj = getattr(app_state, "service", None)
        store = getattr(service_obj, "store", None)
        runtime = getattr(store, "runtime", None)
        if runtime is None or not hasattr(runtime, "event"):
            return
        if status_code == 429:
            now = time.monotonic()
            if (now - self._last_rate_limit_event_mono) < _RATE_LIMIT_EVENT_COOLDOWN_SECONDS:
                return
            self._last_rate_limit_event_mono = now
            code = "admin_auth_rate_limited"
        else:
            code = "admin_auth_failed"
        try:
            await runtime.event(code, "system")
        except Exception:
            pass

    def costly(self, *, bucket: str | None = None, limit: int = 5, window: float = 60.0):
        now = time.monotonic()
        cap = max(1, int(limit))
        if bucket is None:
            buf = self.actions
        else:
            buf = self._costly_buckets.get(bucket)
            if buf is None or buf.maxlen != max(cap, 10):
                buf = deque(maxlen=max(cap, 10))
                self._costly_buckets[bucket] = buf
        if len(buf) >= cap and buf[-cap] > now - window:
            raise HTTPException(429, "admin_action_rate_limited")
        buf.append(now)
