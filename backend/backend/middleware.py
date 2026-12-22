"""Custom ASGI middleware for EconoSift."""
from __future__ import annotations

import threading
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


class PageActivity:
    """Knows whether a page request is being answered, so background downloads can step aside.

    Parsing a price history holds Python's lock; six at once tripled the dashboard's load time.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self.idle = threading.Event()
        self.idle.set()

    def change(self, by: int) -> None:
        with self._lock:
            self._active += by
            if self._active:
                self.idle.clear()
            else:
                self.idle.set()


page_activity = PageActivity()
WARM_UP = ("warm-up", 0)  # client address of the app reading its own pages after boot: nobody is waiting


class PageActivityMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("client") == WARM_UP:
            return await self.app(scope, receive, send)
        page_activity.change(1)
        try:
            await self.app(scope, receive, send)
        finally:
            page_activity.change(-1)
