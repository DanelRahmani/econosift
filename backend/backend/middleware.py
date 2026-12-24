"""Custom ASGI middleware for EconoSift."""
from __future__ import annotations

from urllib.parse import urlsplit

from starlette.responses import JSONResponse

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class SameOriginWritesMiddleware:
    """Refuse a state-changing request sent by a page on another site (CSRF).

    CORS only hides the reply; without this any website open in the browser
    could clear the cache or start downloads. Requests with no Origin (curl,
    tests) and pages on localhost at any port (an SSH tunnel) pass.
    """

    def __init__(self, app, allowed_origins):
        self.app = app
        self.allowed = frozenset(allowed_origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in _SAFE_METHODS:
            origin = dict(scope["headers"]).get(b"origin", b"").decode("latin-1")
            if origin and origin not in self.allowed and not _is_local(origin):
                await JSONResponse({"detail": f"requests from {origin} are not allowed"}, 403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _is_local(origin: str) -> bool:
    try:
        return urlsplit(origin).hostname in ("localhost", "127.0.0.1")
    except ValueError:
        return False
