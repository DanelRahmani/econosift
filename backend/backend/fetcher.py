"""The fetcher: one background thread that fills econosift.db (Phase 66).

Work is a persisted queue (`fetch_queue`), so a restart resumes where it
stopped instead of starting over: the first-ever start backfills the full
daily history of every tracked symbol once, later starts find it stored.
Every Yahoo call still passes the per-endpoint token buckets and circuit
breakers in `rate_limit`, and runs in the bulk lane so a page's own request
is served first.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from yfinance.exceptions import YFRateLimitError

from . import rate_limit, store

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3        # a task that failed this often stays in the queue as failed
START_DELAY = 3.0       # seconds after boot, so the first page load goes first
PARALLEL = 6            # per-symbol downloads at once (the Yahoo buckets still cap the rate)
PER_SYMBOL = ("history", "earnings", "yahoo_info")
DOCUMENTS = ("yahoo_info", "earnings")  # the per-symbol downloads on Yahoo's slower limit
DOCUMENTS_IDLE = 2.0    # seconds between looks at an empty documents queue
WANTED_MAX = 30         # a page asking for more symbols than this is loading an index, not a ticker
IDLE_WAIT = 5.0         # seconds to sleep when the queue is empty
HEALTH_EVERY = 60.0     # seconds between request-log updates while idle (pages call Yahoo too)
UNIVERSE_MAX_AGE = timedelta(days=7)
UPKEEP_RETRY = 30.0     # seconds before a failed upkeep pass is tried again
STALE_CHECK_EVERY = 3600.0  # seconds between looks for symbols that missed a session's bar
ET = ZoneInfo("America/New_York")
INDEXES = ("sp500", "ndx", "dow")

# Priorities: lower runs first.
PRIORITY_SNAPSHOT = 0
PRIORITY_UNIVERSE = 1
PRIORITY_REFETCH = 2    # history whose stored closes no longer match (a split)
PRIORITY_ON_DEMAND = 3  # a symbol a page asked for that is not stored yet
PRIORITY_FACTS = 4      # SEC companyfacts (backfill and changed filers)
PRIORITY_HISTORY = 5
PRIORITY_FORMER = 6    # former index members, for point-in-time backtests (Phase 70)

# Index levels the dashboard shows intraday; yf.screen covers equities only,
# so these are filled by chart calls in every snapshot (4 calls a run).
INTRADAY_EXTRAS = {"^GSPC": "S&P 500", "^NDX": "Nasdaq 100", "^DJI": "Dow Jones Industrial Average",
                   "^VIX": "CBOE Volatility Index"}

# Page caches built from the store's intraday data: a snapshot clears them so
# pages show the new quotes instead of an hour-old computation.
SNAPSHOT_CACHES = ("treemap", "movers", "indices", "feargreed", "breadth", "sector_returns", "yf_info")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

def enqueue(kind: str, key: str, priority: int = PRIORITY_HISTORY, retry_failed: bool = True) -> None:
    """Queue a task once; a task already queued keeps its place. A failed one is
    retried only with ``retry_failed``, so pages asking for a symbol Yahoo
    doesn't have never re-trigger its fetch."""
    reset = "attempts = 0, last_error = NULL, " if retry_failed else ""
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO fetch_queue (kind, key, priority, created_at) VALUES (?, ?, ?, ?) "
            f"ON CONFLICT (kind, key) DO UPDATE SET {reset}priority = MIN(priority, excluded.priority)",
            (kind, key, priority, _now()),
        )
    _wake.set()


def _enqueue_wanted(kind: str, keys: list[str]) -> None:
    """Queue what a page is waiting for, in one transaction (a page can miss 500 symbols).

    The few symbols a user is looking at go ahead of a whole index, which a
    treemap or screener asks for: otherwise one ticker waits behind 500 others.
    """
    if not keys:
        return
    whole_index = len(keys) > WANTED_MAX or rate_limit.is_bulk()
    priority = PRIORITY_HISTORY if whole_index else PRIORITY_ON_DEMAND
    with store.connect() as conn:
        conn.executemany(
            "INSERT INTO fetch_queue (kind, key, priority, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (kind, key) DO UPDATE SET priority = excluded.priority "
            "WHERE excluded.priority < fetch_queue.priority",
            [(kind, k, priority, _now()) for k in keys])
    _wake.set()


def request_history(symbols) -> list[str]:
    """Queue history for requested symbols that aren't stored; returns the ones
    still pending. A symbol whose fetch already failed (Yahoo has no data, e.g.
    a delisted former member) is known-missing, not pending.

    Called on the read path: it only writes the queue, never calls a source.
    """
    syms = list(dict.fromkeys(symbols))
    if not syms:
        return []
    marks = ", ".join("?" * len(syms))
    with store.connect() as conn:
        have = {r[0] for r in conn.execute(
            f"SELECT symbol FROM security WHERE history_at IS NOT NULL AND symbol IN ({marks})", syms)}
        failed = {r[0] for r in conn.execute(
            f"SELECT key FROM fetch_queue WHERE kind = 'history' AND attempts >= ? AND key IN ({marks})",
            (MAX_ATTEMPTS, *syms))}
    missing = [s for s in syms if s not in have and s not in failed]
    _enqueue_wanted("history", missing)
    return missing


def _request_docs(kind: str, symbols, doc_kind: str, max_age: timedelta | None = None) -> list[str]:
    from . import yahoo_info

    syms = list(dict.fromkeys(symbols))
    if not syms:
        return []
    have = yahoo_info.stored(syms, doc_kind)
    marks = ", ".join("?" * len(syms))
    with store.connect() as conn:
        failed = {r[0] for r in conn.execute(
            f"SELECT key FROM fetch_queue WHERE kind = ? AND attempts >= ? AND key IN ({marks})",
            (kind, MAX_ATTEMPTS, *syms))}
    missing = [s for s in syms if s not in have and s not in failed]
    old = []
    if max_age is not None:
        limit = (datetime.now(timezone.utc) - max_age).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = [s for s in syms if s in have and s not in failed and have[s][1] < limit]
    _enqueue_wanted(kind, missing + old)
    return missing


def request_yahoo_info(symbols) -> list[str]:
    """Queue Yahoo's company fields for requested symbols that have none stored;
    returns the ones still pending (a symbol whose fetch failed is not pending).
    Read path: writes the queue only."""
    return _request_docs("yahoo_info", symbols, "info")


def request_earnings(symbols) -> list[str]:
    """Queue earnings dates that are missing or over three days old; returns the missing ones."""
    return _request_docs("earnings", symbols, "earnings", max_age=timedelta(days=3))


def _next_tasks(documents: bool | None = None) -> list[tuple[int, str, str]]:
    """The next task, or up to PARALLEL of them when it is a per-symbol download.

    ``documents`` picks only company documents (True) or only the rest (False).
    """
    lane = "" if documents is None else f"AND (kind IN {DOCUMENTS}) = {int(documents)} "
    with store.connect() as conn:
        rows = conn.execute(
            f"SELECT id, kind, key FROM fetch_queue WHERE attempts < ? {lane}"
            "ORDER BY priority, kind <> 'history', id LIMIT ?", (MAX_ATTEMPTS, PARALLEL)).fetchall()
    if rows and rows[0][1] in PER_SYMBOL:
        return [r for r in rows if r[1] == rows[0][1]]
    return rows[:1]


def _finish(task_id: int) -> None:
    with store.connect() as conn:
        conn.execute("DELETE FROM fetch_queue WHERE id = ?", (task_id,))


def _fail(task_id: int, error: str) -> None:
    with store.connect() as conn:
        conn.execute(
            "UPDATE fetch_queue SET attempts = attempts + 1, last_error = ? WHERE id = ?",
            (error[:500], task_id),
        )


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

def membership_intervals(current: list[str], changes: list[dict]) -> list[tuple[str, str, str | None]]:
    """(symbol, start, end) intervals from today's roster and a newest-first change log.

    Walking back from today: a current member is in until NULL; a change that
    removed a symbol means it was in until that date; a change that added it
    is where that interval starts. An interval with no add in the log starts
    at '' (before the log's coverage).
    """
    open_end: dict[str, str | None] = {s: None for s in current}
    out: list[tuple[str, str, str | None]] = []
    for ch in changes:  # newest first
        day = ch["date"].isoformat()
        added, removed = ch.get("added"), ch.get("removed")
        if added and added in open_end:
            out.append((added, day, open_end.pop(added)))
        if removed:
            open_end[removed] = day
    out.extend((s, "", end) for s, end in open_end.items())
    return out


def run_universe(_key: str) -> int:
    """Store index rosters and membership, then queue history for symbols without it."""
    from .services import constituents

    securities: dict[str, dict] = {}
    membership: list[dict] = []
    for index in INDEXES:
        members = constituents.get_constituents(index, live=True)
        if not members:
            raise RuntimeError(f"no constituents for {index}")
        for m in members:
            securities.setdefault(m["symbol"], dict(
                symbol=m["symbol"], name=m.get("name"), sector=m.get("sector"),
                industry=m.get("industry")))
        changes = constituents.get_membership_changes(index, live=True)
        for sym, start, end in membership_intervals([m["symbol"] for m in members], changes):
            membership.append(dict(index_name=index, symbol=sym, start=start, end=end))

    for sym, name in INTRADAY_EXTRAS.items():
        securities.setdefault(sym, dict(symbol=sym, name=name, sector=None, industry=None))
    store.upsert("security", list(securities.values()), ("symbol",))
    with store.connect() as conn:
        conn.execute("DELETE FROM index_membership")
    store.upsert("index_membership", membership, ("index_name", "symbol", "start"))
    _mark_success("constituents")
    queue_ciks()  # new members need their CIK for SEC fundamentals
    queue_missed_quotes()  # first start: quotes before the long history backfill

    with store.connect() as conn:
        missing = [r[0] for r in conn.execute(
            "SELECT symbol FROM security WHERE history_at IS NULL ORDER BY symbol")]
    for sym in missing:
        enqueue("history", sym, PRIORITY_HISTORY)
    # Former members: Yahoo still has history for some. A symbol it had none for
    # keeps its failed attempts (retry_failed=False) instead of being retried weekly.
    with store.connect() as conn:
        former = [r[0] for r in conn.execute(
            "SELECT m.symbol FROM index_membership m LEFT JOIN security s USING (symbol) "
            "WHERE s.history_at IS NULL GROUP BY m.symbol HAVING SUM(m.end IS NULL) = 0 ORDER BY m.symbol")]
    for sym in former:
        enqueue("history", sym, PRIORITY_FORMER, retry_failed=False)
    return len(securities)


def run_history(symbol: str) -> int:
    """Store a symbol's full daily history (raw + adjusted close) and its splits/dividends."""
    import yfinance as yf

    df = yf.Ticker(symbol).history(period="max", auto_adjust=False, actions=True)
    if df is None or df.empty:
        raise RuntimeError(f"no history for {symbol}")  # never store an empty result

    # Whole columns at once: row by row took longer than the download and held the GIL.
    def column(name: str) -> list:
        if name not in df:
            return [None] * len(df)
        return [None if v != v else v for v in df[name].astype(float).tolist()]

    days = [d.isoformat() for d in df.index.date]
    fields = ("Open", "High", "Low", "Close", "Adj Close", "Volume")
    bars = list(zip([symbol] * len(df), days, *(column(f) for f in fields)))
    actions = [dict(symbol=symbol, date=day, type=kind, value=v)
               for name, kind in (("Dividends", "dividend"), ("Stock Splits", "split"))
               for day, v in zip(days, column(name)) if v]
    with store.connect() as conn:
        # 2,000 rows per statement: executemany hands over Python's lock on every row, so
        # 10,000 rows each waited behind whatever a page was computing.
        for i in range(0, len(bars), 2000):
            chunk = bars[i:i + 2000]
            conn.execute(
                "INSERT INTO price_daily (symbol, date, open, high, low, close, adj_close, volume) VALUES "
                + ", ".join(["(?, ?, ?, ?, ?, ?, ?, ?)"] * len(chunk))
                + " ON CONFLICT (symbol, date) DO UPDATE SET open=excluded.open, "
                "high=excluded.high, low=excluded.low, close=excluded.close, adj_close=excluded.adj_close, "
                "volume=excluded.volume WHERE excluded.adj_close IS NOT price_daily.adj_close "
                "OR excluded.close IS NOT price_daily.close OR excluded.volume IS NOT price_daily.volume",
                [v for bar in chunk for v in bar])
    store.upsert("corporate_action", actions, ("symbol", "date", "type"))
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO security (symbol, history_at) VALUES (?, ?) "
            "ON CONFLICT (symbol) DO UPDATE SET history_at = excluded.history_at",
            (symbol, _now()))
    return len(bars)


def run_ciks(_key: str) -> int:
    """Map every stored security to its SEC CIK (``company_tickers.json``, one request)."""
    from .sources import source_sec

    ciks = source_sec.ticker_ciks()
    if not ciks:
        raise RuntimeError("SEC company_tickers.json returned no tickers")  # never store an empty result
    with store.connect() as conn:
        syms = [r[0] for r in conn.execute("SELECT symbol FROM security")]
        rows = [(ciks[s], s) for s in syms if s in ciks]
        conn.executemany("UPDATE security SET cik = ? WHERE symbol = ?", rows)
    _mark_success("sec_ciks")
    queue_facts_backfill()
    return len(rows)


def run_facts(cik: str) -> int:
    """Store one company's SEC companyfacts (every symbol sharing the CIK) into `fundamental`."""
    from . import cache, fundamentals_store, sec_fundamentals
    from .sources import source_sec

    with store.connect() as conn:
        syms = [r[0] for r in conn.execute("SELECT symbol FROM security WHERE cik = ? ORDER BY symbol", (cik,))]
    if not syms:
        return 0  # no tracked symbol has this CIK any more
    doc = source_sec.companyfacts(cik)
    rows = [r for s in syms for r in sec_fundamentals.rows(doc or {}, s)]
    if not rows:
        raise RuntimeError(f"no usable SEC facts for CIK {cik}")  # e.g. an IFRS filer; Yahoo fills in
    store.replace_fundamentals(syms, rows, "sec:")
    store.upsert("sec_filing", [dict(cik=cik, accn=a, filed=f, form=fm)
                                for a, (f, fm) in sec_fundamentals.filings(doc).items()], ("cik", "accn"))
    with store.connect() as conn:
        conn.executemany("UPDATE security SET facts_at = ? WHERE symbol = ?", [(_now(), s) for s in syms])
    _mark_success("sec_facts")
    fundamentals_store.store_summaries(syms)
    cache.clear_all("yf_info")  # bundles built before these facts were stored
    return len(rows)


def run_frames(day: str) -> int:
    """Nightly: ~10 SEC frames calls; queue companyfacts for every tracked CIK
    that has filed something not stored yet. Returns the number queued."""
    from datetime import date

    from . import sec_fundamentals
    from .sources import source_sec

    with store.connect() as conn:
        tracked = {r[0] for r in conn.execute("SELECT DISTINCT cik FROM security WHERE cik IS NOT NULL")}
        known = set(conn.execute("SELECT cik, accn FROM sec_filing"))
    changed: set[str] = set()
    answered = 0
    for call in sec_fundamentals.frame_calls(date.fromisoformat(day)):
        doc = source_sec.frame(*call)
        if doc is None:
            continue  # a frame with no filings yet
        answered += 1
        for row in doc.get("data") or []:
            if row.get("cik") is None or not row.get("accn"):
                continue
            cik = source_sec.cik10(row["cik"])
            if cik in tracked and (cik, row["accn"]) not in known:
                changed.add(cik)
    if not answered:
        raise RuntimeError("no SEC frame answered")
    for cik in sorted(changed):
        enqueue("facts", cik, PRIORITY_FACTS)
    _mark_success("sec_frames")
    return len(changed)


def run_summaries(_key: str) -> int:
    """Build the per-company summaries missing for stored statements (once, after an upgrade)."""
    from . import fundamentals_store
    with store.connect() as conn:
        syms = [r[0] for r in conn.execute(
            "SELECT DISTINCT symbol FROM fundamental WHERE symbol NOT IN (SELECT symbol FROM fundamental_summary)")]
    return fundamentals_store.store_summaries(syms)


def run_yahoo_info(symbol: str) -> int:
    from . import cache, yahoo_info
    rows = yahoo_info.fetch(symbol)
    cache.clear_all("yf_info")
    return rows


def run_analyst(symbol: str) -> int:
    """Store the Markets analyst panel (targets, ratings, surprises, estimates) for one symbol."""
    from . import yahoo_info
    from .services import analyst_service

    doc = analyst_service.fetch_analyst(symbol)
    if not analyst_service.has_data(doc):
        raise RuntimeError(f"Yahoo returned no analyst data for {symbol}")  # never store an empty result
    yahoo_info.put("analyst", symbol, doc)
    return 1


def run_earnings(symbol: str) -> int:
    """Store one symbol's earnings dates with EPS estimate, reported EPS and surprise."""
    from . import yahoo_info
    from .services import calendar_service

    events = calendar_service.fetch_earnings(symbol)
    yahoo_info.put("earnings", symbol, {"events": events})
    return len(events)


# Scheduled jobs that call Yahoo: APScheduler queues them, this thread runs them (plan §2.2).
def _scheduled_jobs() -> dict[str, Callable[[], object]]:
    from .services import jobs, screener_service
    return {
        "record_daily_snapshots": jobs.record_daily_snapshots,  # SPY put/call + IV30 (options chains)
        "screener_warm_all": screener_service.warm_all,         # store-only since Phase 68
    }


def run_job(name: str) -> int:
    job = _scheduled_jobs().get(name)
    if job is None:
        raise RuntimeError(f"unknown scheduled job {name!r}")
    job()
    return 0


def queue_job(name: str) -> None:
    """APScheduler entry point for a scheduled job: queue it for this thread."""
    enqueue("job", name, PRIORITY_ON_DEMAND)


def run_snapshot(key: str) -> int:
    from . import cache, snapshot
    rows = snapshot.run(key)
    for name in SNAPSHOT_CACHES:
        cache.clear_all(name)
    return rows


HANDLERS: dict[str, Callable[[str], int]] = {
    "universe": run_universe,
    "history": run_history,
    "snapshot": run_snapshot,
    "ciks": run_ciks,
    "facts": run_facts,
    "frames": run_frames,
    "yahoo_info": run_yahoo_info,
    "analyst": run_analyst,
    "earnings": run_earnings,
    "job": run_job,
    "summaries": run_summaries,
}


# ---------------------------------------------------------------------------
# Scheduled entry points (APScheduler only enqueues; this thread does the calls)
# ---------------------------------------------------------------------------

def queue_history_rotation(today: datetime | None = None) -> None:
    """Re-fetch a fifth of the universe's history each weekday, so every symbol
    gets fresh adjusted closes (dividends, splits) once a week."""
    day = (today or datetime.now(timezone.utc)).weekday()
    if day > 4:
        return
    with store.connect() as conn:
        syms = [r[0] for r in conn.execute(
            "SELECT symbol FROM security WHERE history_at IS NOT NULL AND symbol NOT IN ("
            "SELECT symbol FROM index_membership GROUP BY symbol HAVING SUM(end IS NULL) = 0) "
            "ORDER BY symbol")]  # a former member's history no longer changes
    for sym in syms[day::5]:
        enqueue("history", sym, PRIORITY_HISTORY)


def last_session_end(now: datetime | None = None) -> datetime:
    """18:00 ET on the last weekday whose close passes are done."""
    due = (now or datetime.now(timezone.utc)).astimezone(ET)
    due = (due if due.hour >= 18 else due - timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0)
    while due.weekday() > 4:
        due -= timedelta(days=1)
    return due


def queue_missed_quotes(now: datetime | None = None) -> bool:
    """Fetch quotes when the stored ones predate the last close, whatever the hour.

    The scheduled snapshots only run in US market hours; someone who opens the
    app at other times would otherwise never get a quote or a market cap.
    """
    done_at = last_session_end(now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store.connect() as conn:
        ready, latest = conn.execute("SELECT EXISTS (SELECT 1 FROM index_membership), "
                                     "(SELECT MAX(fetched_at) FROM quote_latest)").fetchone()
    if not ready or (latest and latest >= done_at):
        return False
    enqueue("snapshot", "intraday", PRIORITY_SNAPSHOT)
    return True


def queue_stale_history(now: datetime | None = None) -> int:
    """Re-fetch symbols that missed the last completed session's bar.

    The close snapshot only runs if the app is up around 16:20-17:30 ET, so a PC
    that was off or asleep then would keep a gap. A session counts as complete at
    18:00 ET, after the regular close passes. A symbol already re-fetched since is
    skipped: Yahoo has no newer bar for it (a holiday, a delisting).
    """
    due = last_session_end(now)
    done_at = due.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store.connect() as conn:
        syms = [r[0] for r in conn.execute(
            "SELECT s.symbol FROM security s WHERE s.history_at < ? AND s.symbol NOT IN ("
            "SELECT symbol FROM index_membership GROUP BY symbol HAVING SUM(end IS NULL) = 0) "
            "AND COALESCE((SELECT MAX(date) FROM price_daily p WHERE p.symbol = s.symbol), '') < ? "
            "ORDER BY s.symbol", (done_at, due.date().isoformat()))]
    for sym in syms:
        enqueue("history", sym, PRIORITY_HISTORY, retry_failed=False)
    if syms:
        logger.info("fetcher: %d symbols missed the %s bar; re-fetching", len(syms), due.date())
    return len(syms)


def revive_offline_failures() -> int:
    """Give tasks that failed only because the network was down their attempts back."""
    with store.connect() as conn:
        return conn.execute(
            "UPDATE fetch_queue SET attempts = 0 WHERE attempts >= ? AND (last_error LIKE '%ConnectionError:%' "
            "OR last_error LIKE 'DNSError:%' OR last_error LIKE '%Timeout:%')", (MAX_ATTEMPTS,)).rowcount


def queue_universe() -> None:
    enqueue("universe", "all", PRIORITY_UNIVERSE)


def sec_enabled() -> bool:
    from .sources import source_sec
    return source_sec.identity() is not None


def queue_facts_backfill() -> None:
    """Queue companyfacts for every CIK not stored yet (resumable: stored ones are skipped).
    A CIK whose fetch failed (no XBRL facts) is not retried until something re-queues it."""
    with store.connect() as conn:
        ciks = [r[0] for r in conn.execute(
            "SELECT DISTINCT cik FROM security WHERE cik IS NOT NULL AND facts_at IS NULL ORDER BY cik")]
    for cik in ciks:
        enqueue("facts", cik, PRIORITY_FACTS, retry_failed=False)


def queue_yahoo_rotation() -> None:
    """Daily: refresh Yahoo's company fields for the ~75 symbols stored longest ago
    (plus the sector ETFs when they are due), so every one is refreshed weekly."""
    from . import yahoo_info
    from .services.sector_service import SECTOR_ETFS

    for sym in yahoo_info.rotation(extra=tuple(SECTOR_ETFS)):
        enqueue("yahoo_info", sym, PRIORITY_HISTORY)


def queue_frames(today: datetime | None = None) -> None:
    """Nightly: check SEC frames for new filings (skipped without an EDGAR identity)."""
    if sec_enabled():
        day = (today or datetime.now(timezone.utc)).date().isoformat()
        enqueue("frames", day, PRIORITY_FACTS)


def queue_ciks() -> None:
    """Refresh the ticker -> CIK map; skipped without an EDGAR identity (Admin says so)."""
    if sec_enabled():
        enqueue("ciks", "all", PRIORITY_UNIVERSE)


def queue_snapshot(now: datetime | None = None) -> None:
    """Every 15 min: queue a snapshot while the US market is open."""
    from .snapshot import in_market_hours
    if in_market_hours(now):
        enqueue("snapshot", "intraday", PRIORITY_SNAPSHOT)


def queue_close_snapshot() -> None:
    """After the close: a snapshot that also writes today's daily bar."""
    enqueue("snapshot", "close", PRIORITY_SNAPSHOT)


# ---------------------------------------------------------------------------
# Bookkeeping: source_health
# ---------------------------------------------------------------------------

_seen_requests: dict[str, int] = {}


def _mark_success(source: str) -> None:
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO source_health (source, last_success) VALUES (?, ?) "
            "ON CONFLICT (source) DO UPDATE SET last_success = excluded.last_success",
            (source, _now()))


def _last_success(source: str) -> datetime | None:
    with store.connect() as conn:
        row = conn.execute("SELECT last_success FROM source_health WHERE source = ?",
                           (source,)).fetchone()
    return datetime.fromisoformat(row[0].replace("Z", "+00:00")) if row and row[0] else None


def record_source_health() -> None:
    """Persist each Yahoo bucket's request count for today, circuit state and last error.

    Counts every Yahoo request the process made (pages included), so Admin has
    one daily request log to check the budget against.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    now = datetime.now(timezone.utc)
    for name, st in rate_limit.status().items():
        delta = st["requests"] - _seen_requests.get(name, 0)
        _seen_requests[name] = st["requests"]
        failures = st["consecutiveErrors"] + st["consecutive429"]
        open_until = None
        if st["state"] == "open":
            open_until = (now + timedelta(seconds=st["openForSeconds"])).strftime("%Y-%m-%dT%H:%M:%SZ")
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO source_health (source, day, requests_today, failures, open_until, "
                "last_error, last_error_at, last_success) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (source) DO UPDATE SET "
                "requests_today = CASE WHEN day = excluded.day "
                "  THEN requests_today + excluded.requests_today ELSE excluded.requests_today END, "
                "day = excluded.day, failures = excluded.failures, open_until = excluded.open_until, "
                "last_error = COALESCE(excluded.last_error, last_error), "
                "last_error_at = COALESCE(excluded.last_error_at, last_error_at), "
                "last_success = COALESCE(excluded.last_success, last_success)",
                (name, today, delta, failures, open_until, st["lastError"] if failures else None,
                 stamp if failures else None, stamp if delta and not failures else None),
            )


# ---------------------------------------------------------------------------
# The thread
# ---------------------------------------------------------------------------

_wake = threading.Event()
_stop = threading.Event()
_thread: threading.Thread | None = None
_current: str | None = None


def run_one(documents: bool | None = None) -> bool:
    """Run the next queued task; per-symbol downloads run several at a time. False when the queue is empty."""
    global _current
    tasks = _next_tasks(documents)
    if not tasks:
        return False
    _current = f"{tasks[0][1]}:{tasks[0][2]}"
    try:
        if len(tasks) == 1:
            waits = [_run_task(tasks[0])]
        else:
            with ThreadPoolExecutor(len(tasks), thread_name_prefix="fetch") as pool:
                waits = list(pool.map(_run_task, tasks))
    finally:
        _current = None
    record_source_health()
    if any(waits):
        _stop.wait(max(waits))
    return True


def _run_task(task: tuple[int, str, str]) -> float:
    """Run one task. Returns the seconds to pause first when its source's circuit is open, else 0."""
    task_id, kind, key = task
    handler = HANDLERS.get(kind)
    if handler is None:
        _fail(task_id, f"unknown task kind {kind!r}")
        return 0.0
    try:
        with rate_limit.bulk():
            rows = handler(key)
        _finish(task_id)
        logger.info("fetcher: %s %s -> %d rows", kind, key, rows)
    except YFRateLimitError:
        # A circuit (Yahoo or SEC) is open: wait it out without spending the task's attempts.
        wait = max((st["openForSeconds"] for st in rate_limit.status().values()), default=30.0)
        logger.warning("fetcher: %s rate-limited; pausing %.0f s", kind, wait)
        return max(wait, 1.0)
    except Exception as exc:
        _fail(task_id, f"{type(exc).__name__}: {exc}")
        logger.warning("fetcher: %s %s failed: %s", kind, key, exc)
    return 0.0


def _queue_startup_work() -> None:
    with store.connect() as conn:  # nobody is waiting any more for what was asked for last time
        conn.execute("UPDATE fetch_queue SET priority = ? WHERE priority = ? AND kind IN ('history', 'yahoo_info', 'earnings')",
                     (PRIORITY_HISTORY, PRIORITY_ON_DEMAND))
    queue_snapshot()  # in market hours: don't wait for the next quarter hour
    universe_at = _last_success("constituents")
    if universe_at is None or datetime.now(timezone.utc) - universe_at > UNIVERSE_MAX_AGE:
        queue_universe()
    with store.connect() as conn:
        unsummarised = conn.execute("SELECT EXISTS (SELECT 1 FROM fundamental WHERE symbol NOT IN "
                                    "(SELECT symbol FROM fundamental_summary))").fetchone()[0]
    if unsummarised:
        enqueue("summaries", "missing", PRIORITY_FACTS)
    ciks_at = _last_success("sec_ciks")
    if ciks_at is None or datetime.now(timezone.utc) - ciks_at > UNIVERSE_MAX_AGE:
        queue_ciks()


def _documents_loop() -> None:
    """Company documents get their own thread: Yahoo allows 2 requests/s for them and 8/s
    for prices, so in one line a page of company details held up every price."""
    while not _stop.is_set():
        try:
            busy = run_one(documents=True)
        except Exception as exc:  # the DB itself failed; don't spin
            logger.error("fetcher documents loop error: %s", exc)
            busy = False
        if not busy:
            _stop.wait(DOCUMENTS_IDLE)


def _loop(start_delay: float) -> None:
    if _stop.wait(start_delay):
        return
    logged = time.monotonic()
    started = False
    next_upkeep = 0.0
    while not _stop.is_set():
        if time.monotonic() >= next_upkeep:
            # Its own guard: a failing check (or a DB locked at boot) must not stop the downloads.
            try:
                if not started:
                    _queue_startup_work()
                    started = True
                    threading.Thread(target=_documents_loop, name="fetcher-documents", daemon=True).start()
                revive_offline_failures()
                queue_missed_quotes()
                queue_stale_history()
                next_upkeep = time.monotonic() + STALE_CHECK_EVERY
            except Exception:
                logger.exception("fetcher upkeep failed; retrying in %.0f s", UPKEEP_RETRY)
                next_upkeep = time.monotonic() + UPKEEP_RETRY
        try:
            busy = run_one(documents=False)
            if not busy and time.monotonic() - logged > HEALTH_EVERY:
                record_source_health()
                logged = time.monotonic()
        except Exception as exc:  # the DB itself failed; don't spin
            logger.error("fetcher loop error: %s", exc)
            _stop.wait(IDLE_WAIT)
            continue
        if not busy:
            _wake.wait(IDLE_WAIT)
            _wake.clear()


def start(start_delay: float) -> threading.Thread:
    """Start the fetcher thread once."""
    global _thread
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _thread = threading.Thread(target=_loop, args=(start_delay,), name="fetcher", daemon=True)
        _thread.start()
    return _thread


def stop() -> None:
    _stop.set()
    _wake.set()


def status() -> dict:
    """Backfill progress and queue state, for Admin."""
    with store.connect() as conn:
        total, done = conn.execute(
            "SELECT COUNT(*), COUNT(history_at) FROM security").fetchone()
        pending, failed = conn.execute(
            "SELECT COALESCE(SUM(attempts < ?), 0), COALESCE(SUM(attempts >= ?), 0) FROM fetch_queue",
            (MAX_ATTEMPTS, MAX_ATTEMPTS)).fetchone()
        errors = [dict(kind=k, key=key, error=e) for k, key, e in conn.execute(
            "SELECT kind, key, last_error FROM fetch_queue WHERE attempts >= ? ORDER BY id LIMIT 20",
            (MAX_ATTEMPTS,))]
        health = [dict(source=r[0], day=r[1], requestsToday=r[2], lastSuccess=r[3],
                       lastError=r[4], openUntil=r[5]) for r in conn.execute(
            "SELECT source, day, requests_today, last_success, last_error, open_until "
            "FROM source_health WHERE source NOT LIKE 'series:%' ORDER BY source")]
    return {
        "running": _thread is not None and _thread.is_alive(),
        "current": _current,
        "backfill": {"total": total, "done": done},
        "queue": {"pending": pending, "failed": failed, "errors": errors},
        "universeAt": next((h["lastSuccess"] for h in health if h["source"] == "constituents"), None),
        "sources": health,
        "sec": sec_status(),
    }


def sec_status() -> dict:
    """SEC fundamentals for Admin: whether an EDGAR identity is set, and CIK coverage."""
    with store.connect() as conn:
        ciks, total, done = conn.execute(
            "SELECT COUNT(cik), COUNT(DISTINCT cik), COUNT(DISTINCT CASE WHEN facts_at IS NOT NULL THEN cik END) "
            "FROM security").fetchone()
        stamps = dict(conn.execute(
            "SELECT source, last_success FROM source_health WHERE source IN ('sec_ciks', 'sec_facts', 'sec_frames')"))
    return {"identity": sec_enabled(), "ciks": ciks, "ciksAt": stamps.get("sec_ciks"),
            "framesAt": stamps.get("sec_frames"),
            "facts": {"total": total, "done": done, "lastAt": stamps.get("sec_facts")}}
