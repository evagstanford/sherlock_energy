"""Per-client-IP rate limits for the public sign-in endpoints.

/register, /authorize, /token, /oauth/consent and /oauth/google/callback must
be reachable without a token, so anyone can call them. These limits stop one
address from filling Firestore with client registrations or hammering Google
through the callback. They are per Cloud Run instance (in memory), so the real
ceiling is limit x --max-instances; Cloud Armor in front is the stronger,
shared version (DEPLOY.md, "Before real users").

/mcp is not limited here: it needs a valid access token, checked by signature
only, so it costs no database read. The exception is personal tokens from
/cli (shk_...), which cost one read each; Cloud Armor covers abuse of that.

Client IP: Cloud Run's front end appends the caller's address to
X-Forwarded-For, so the LAST entry is the one a client can't forge. Behind an
external load balancer (for Cloud Armor), the LB adds its own address after
it: set SHERLOCK_RATE_LIMIT_XFF_HOPS=2.

Settings (environment):
  SHERLOCK_RATE_LIMIT           "0" turns limits off (default on)
  SHERLOCK_RATE_LIMIT_XFF_HOPS  which X-Forwarded-For entry from the right is
                                the client (default 1)
"""

from __future__ import annotations

import json
import os
import time
from collections import OrderedDict

from . import audit


# path prefix -> (requests allowed, per seconds). Generous for real users: a
# full sign-in is ~1 register + 1 authorize + 2 consent + 1 callback + 1 token,
# and a client refreshes its token every 15 minutes.
LIMITS: dict[str, tuple[int, float]] = {
    "/register": (10, 3600.0),
    "/authorize": (30, 600.0),
    "/oauth/consent": (30, 600.0),
    "/oauth/google/callback": (30, 600.0),
    "/token": (60, 600.0),
    "/revoke": (30, 600.0),
    "/cli": (30, 600.0),          # also covers /cli/revoke
}
_MAX_TRACKED = 50_000      # addresses remembered per instance; oldest dropped first


class RateLimitMiddleware:
    """Pure ASGI middleware: sliding-window counter per (client IP, endpoint)."""

    def __init__(self, app, limits: dict[str, tuple[int, float]] | None = None,
                 xff_hops: int | None = None, clock=time.monotonic) -> None:
        self.app = app
        self.limits = LIMITS if limits is None else limits
        self.xff_hops = xff_hops if xff_hops is not None else int(
            os.environ.get("SHERLOCK_RATE_LIMIT_XFF_HOPS", "1"))
        self._clock = clock
        self._hits: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

    def _client_ip(self, scope) -> str:
        for name, value in scope.get("headers", []):
            if name == b"x-forwarded-for":
                parts = [p.strip() for p in value.decode("latin-1").split(",") if p.strip()]
                if parts:
                    return parts[-min(self.xff_hops, len(parts))]
        client = scope.get("client")
        return client[0] if client else "unknown"

    def _rule(self, path: str) -> tuple[str, int, float] | None:
        for prefix, (n, window) in self.limits.items():
            if path == prefix or path.startswith(prefix + "/"):
                return prefix, n, window
        return None

    def allow(self, ip: str, endpoint: str, n: int, window: float) -> float:
        """0 if allowed, else seconds until the next request would be."""
        now = self._clock()
        key = (ip, endpoint)
        hits = [t for t in self._hits.pop(key, []) if now - t < window]
        if len(hits) >= n:
            self._hits[key] = hits
            return window - (now - hits[0])
        hits.append(now)
        self._hits[key] = hits
        while len(self._hits) > _MAX_TRACKED:
            self._hits.popitem(last=False)
        return 0.0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        rule = self._rule(scope.get("path", ""))
        if rule is None:
            return await self.app(scope, receive, send)
        endpoint, n, window = rule
        ip = self._client_ip(scope)
        wait = self.allow(ip, endpoint, n, window)
        if not wait:
            return await self.app(scope, receive, send)
        audit.emit("rate_limited", "WARNING", f"rate limited ip={ip} endpoint={endpoint}",
                   ip=ip, endpoint=endpoint)
        body = json.dumps({"error": "rate_limited",
                           "error_description": "Too many requests; try again later."}).encode()
        await send({"type": "http.response.start", "status": 429, "headers": [
            (b"content-type", b"application/json"),
            (b"retry-after", str(int(wait) + 1).encode()),
            (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})


def enabled() -> bool:
    return os.environ.get("SHERLOCK_RATE_LIMIT", "1").strip() not in ("0", "false", "off")
