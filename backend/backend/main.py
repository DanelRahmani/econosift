"""EconoSift FastAPI application entrypoint."""
from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from . import cache, rate_limit

STALE_HEADER = "X-Data-Stale"
# Sent by a page's Refresh button (P1-20): this GET recomputes the cached data
# it reads instead of serving it (see cache.set_refresh).
REFRESH_HEADER = "X-Cache-Refresh"

from .middleware import PageActivityMiddleware, SameOriginWritesMiddleware
from .routers import (
    admin,
    ai,
    atlas,
    calendar,
    corporate,
    credit,
    crossborder,
    dashboard,
    dividend,
    factbook,
    insider,
    macro,
    market,
    market_data,
    mergers,
    options,
    policy,
    portfolio,
    ratios,
    research,
    risk,
    scenario,
    screener,
    search,
    sector,
    snowflake,
    sovereign,
    stability,
    strategies,
    technicals,
    treemap,
    valuation,
    wiki,
    yield_curve,
)

# Threads behind asyncio.to_thread. Python's default, min(32, cpu + 4), is sized
# for CPU work, but nearly every call here waits on the network (yfinance, World
# Bank, FRED) for seconds to minutes — and the cache reads its SQLite tier through
# the same pool. On a 4-core host that was 8 threads: a handful of slow fetches
# took them all and even cache hits stopped answering until they finished.
IO_THREADS = 64


def install_io_executor() -> None:
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=IO_THREADS, thread_name_prefix="io")
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    install_io_executor()
    from .database import init_db
    from .services import errorlog
    from .services.jobs import start_scheduler
    # Capture source failures in memory so the Admin page can surface them;
    # every service degrades quietly by design, which otherwise makes a broken
    # provider indistinguishable from a genuinely empty result.
    errorlog.install()
    # Every yfinance request now passes one global token bucket + circuit
    # breaker, so no burst of page loads or jobs can flood Yahoo into 429s.
    rate_limit.install_yfinance_guard()
    init_db()
    scheduler = start_scheduler()
    # The fetcher fills econosift.db in the background (first run: a one-time
    # history backfill; later runs resume or find it done).
    from . import fetcher
    if os.getenv("FETCHER_ENABLED", "true").lower() == "true":
        fetcher.start(fetcher.START_DELAY)
    warm = None
    if scheduler:
        from .services.prefetch_service import warm_slow_pages
        warm = asyncio.create_task(warm_slow_pages(app))
    yield
    if warm:
        warm.cancel()
    fetcher.stop()
    if scheduler:
        scheduler.shutdown(wait=False)


async def _start_fetch_log(request: Request, response: Response) -> None:
    # Must be async: it runs in the request's own task, so the log it opens is
    # the one the endpoint and its threads report cache reads to.
    def on_stale(fetched_at: float) -> None:
        # Data past its TTL was served while it refreshes in the background;
        # the header carries the oldest such fetch time for the UI's badge.
        stamp = datetime.fromtimestamp(fetched_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        prev = response.headers.get(STALE_HEADER)
        if prev is None or stamp < prev:
            response.headers[STALE_HEADER] = stamp

    cache.start_fetch_log(on_stale)
    cache.set_refresh(request.method == "GET" and request.headers.get(REFRESH_HEADER) == "1")


app = FastAPI(title="EconoSift API", version="1.0.0", lifespan=lifespan,
              dependencies=[Depends(_start_fetch_log)])

# EconoSift has no authentication by design — it is a single-user, self-hosted app.
# That makes the CORS policy load-bearing: with allow_origins=["*"] any page you
# happened to visit could preflight and PUT /api/admin/config, which writes API
# keys to .env. Binding nginx to loopback does not help there, because a browser
# on this machine can reach loopback. So the origin list is explicit.
#
# The Tauri desktop build serves a static export, so its page origin is
# tauri://localhost (macOS/Linux) or http://tauri.localhost (Windows) while it
# calls the backend on 127.0.0.1:8000 — both must stay allowed or the desktop
# app breaks. ECONOSIFT_CORS_ORIGINS (legacy AXIOM_CORS_ORIGINS also works)
# extends the list for anyone
# tunnelling in from another host.
_DEFAULT_ORIGINS = [
    "http://localhost",
    "http://localhost:80",
    "http://localhost:3000",
    "http://localhost:8000",
    "http://127.0.0.1",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8000",
    "tauri://localhost",
    "http://tauri.localhost",
]
_extra_origins = [
    o.strip()
    for o in (
        os.getenv("ECONOSIFT_CORS_ORIGINS")
        or os.getenv("AXIOM_CORS_ORIGINS", "")
    ).split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_DEFAULT_ORIGINS + _extra_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # The desktop build calls the backend cross-origin; without this the
    # browser hides the header from fetch().
    expose_headers=[STALE_HEADER],
)
app.add_middleware(PageActivityMiddleware)
app.add_middleware(SameOriginWritesMiddleware, allowed_origins=_DEFAULT_ORIGINS + _extra_origins)
app.state.allowed_origins = frozenset(_DEFAULT_ORIGINS + _extra_origins)  # strategies.same_origin_only


@app.get("/health")
@app.get("/api/health")
async def health():
    return {"status": "ok"}


app.include_router(market.router)
app.include_router(valuation.router)
app.include_router(ratios.router)
app.include_router(search.router)
app.include_router(macro.router)
app.include_router(portfolio.router)
app.include_router(screener.router)
app.include_router(admin.router)
app.include_router(dashboard.router)
app.include_router(treemap.router)
app.include_router(calendar.router)
app.include_router(risk.router)
app.include_router(options.router)
app.include_router(market_data.router)
app.include_router(snowflake.router)
app.include_router(sector.router)
app.include_router(technicals.router)
app.include_router(atlas.router)
app.include_router(research.router)
app.include_router(credit.router)
app.include_router(yield_curve.router)
app.include_router(policy.router)
app.include_router(sovereign.router)
app.include_router(scenario.router)
app.include_router(wiki.router)
app.include_router(corporate.router)
app.include_router(dividend.router)
app.include_router(insider.router)
app.include_router(mergers.router)
app.include_router(factbook.router)
app.include_router(crossborder.router)
app.include_router(stability.router)
app.include_router(ai.router)
app.include_router(strategies.router)
