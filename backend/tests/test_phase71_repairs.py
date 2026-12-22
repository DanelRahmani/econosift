"""Phase 71: bugs found in the December 2026 audit."""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest

from backend import fetcher, store
from backend.routers import risk
from backend.services import event_study_service, indices_service, momentum_service, valuation_engine
from backend.services import yfinance_service as yfs

SYMS = ("P71A", "P71B")
NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)  # Tuesday 10:00 ET: Monday's session is the last complete one


@pytest.fixture
def clean_store():
    def clean():
        with store.connect() as conn:
            for t, col in (("price_daily", "symbol"), ("security", "symbol"), ("quote_latest", "symbol"),
                           ("fetch_queue", "key")):
                conn.execute(f"DELETE FROM {t} WHERE {col} IN (?, ?)", SYMS)
    clean()
    yield
    clean()


def _security(sym, last_bar, history_at):
    store.upsert("security", [dict(symbol=sym, name=sym, history_at=history_at)], ("symbol",))
    store.upsert("price_daily", [dict(symbol=sym, date=last_bar, open=10.0, high=10.0, low=10.0, close=10.0,
                                      adj_close=10.0, volume=1.0)], ("symbol", "date"))


def _queued():
    with store.connect() as conn:
        return {r[0] for r in conn.execute("SELECT key FROM fetch_queue WHERE kind = 'history' AND key IN (?, ?)", SYMS)}


def test_symbols_that_missed_a_session_are_refetched_and_current_ones_are_not(clean_store):
    _security("P71A", "2026-12-17", "2026-12-15T22:00:00Z")
    _security("P71B", "2026-12-21", "2026-12-15T22:00:00Z")
    fetcher.queue_stale_history(NOW)
    assert _queued() == {"P71A"}


def test_a_symbol_refetched_since_the_session_is_left_alone(clean_store):
    _security("P71A", "2026-12-18", "2026-12-22T01:00:00Z")  # Yahoo had no newer bar: a holiday
    fetcher.queue_stale_history(NOW)
    assert _queued() == set()


@pytest.mark.parametrize("error, attempts", [
    ("ConnectionError: no route", 0), ("DNSError: x", 0), ("ReadTimeout: x", 0), ("RuntimeError: no history", 3)])
def test_only_offline_failures_get_their_attempts_back(clean_store, error, attempts):
    fetcher.enqueue("history", "P71A")
    with store.connect() as conn:
        conn.execute("UPDATE fetch_queue SET attempts = 3, last_error = ? WHERE key = 'P71A'", (error,))
    fetcher.revive_offline_failures()
    with store.connect() as conn:
        assert conn.execute("SELECT attempts FROM fetch_queue WHERE key = 'P71A'").fetchone()[0] == attempts


def test_a_chart_quote_gets_its_change_from_the_previous_stored_close(clean_store):
    _security("P71A", "2026-12-18", "2026-12-20T00:00:00Z")
    ts = int(datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc).timestamp())
    store.upsert("quote_latest", [dict(symbol="P71A", ts=ts, price=11.0)], ("symbol",))
    assert yfs.get_quote("P71A")["changePercent"] == pytest.approx(10.0)


def test_correlation_leaves_out_a_symbol_without_stored_prices(monkeypatch):
    days = pd.bdate_range("2025-01-01", periods=60)
    frame = pd.DataFrame({"AAA": [100 + i % 7 for i in range(60)], "BBB": [50 + i % 5 for i in range(60)]}, index=days)
    monkeypatch.setattr(risk.yfs, "get_close_frame", lambda syms, period: frame)
    out = risk._correlation_sync("AAA,BBB,NEW", "3y", 20)
    assert out["tickers"] == ["AAA", "BBB"] and out["missing"] == ["NEW"] and out["snapshots"]


def test_index_ytd_starts_from_the_prior_year_end_close(monkeypatch):
    frame = pd.DataFrame({"^GSPC": [100.0, 110.0, 121.0]}, index=pd.to_datetime(["2025-12-31", "2026-01-02", "2026-01-05"]))
    monkeypatch.setattr(indices_service.yfs, "get_close_frame", lambda syms, period: frame)
    row = next(r for r in indices_service.global_indices()["indices"] if r["symbol"] == "^GSPC")
    assert row["changeYtd"] == 21.0


def test_momentum_offsets_count_whole_sessions():
    closes = list(range(300))  # value == session number, so a difference is a session count
    for signal, (near, far) in {"1m": (0, 21), "3m": (0, 63), "6m": (0, 126), "12m1m": (21, 252)}.items():
        num, den = momentum_service._SIGNAL_OFFSETS[signal]
        assert (299 - closes[num], 299 - closes[den]) == (near, far)


def test_fomc_dates_continue_past_2025():
    dates = event_study_service.FOMC_DECISION_DATES
    assert "2026-01-28" in dates and dates == sorted(set(dates))


def test_graham_formula_locks_without_a_bond_yield(monkeypatch):
    monkeypatch.setattr(valuation_engine, "_get_aaa_yield", lambda: None)
    ctx = type("C", (), {"eps": 5.0, "growth": 0.05})()
    assert valuation_engine._model_graham_formula(ctx)["locked"] is True


def _tx(type_, qty, price, id_=None):
    return dict(id=id_, ticker="P71A", date="2026-01-02" if type_ == "buy" else "2026-02-02", type=type_,
                quantity=qty, price=price, fees=0)


def test_return_is_measured_on_everything_invested(client):
    body = {"transactions": [_tx("buy", 100, 10), _tx("sell", 99, 20)], "current_prices": {"P71A": 20}}
    out = client.post("/api/portfolio/transactions/pnl", json=body).json()
    assert out["total_return_pct"] == 100.0 and out["items"][0]["total_return_pct"] == 100.0
    body["transactions"][1]["quantity"] = 100  # fully closed
    assert client.post("/api/portfolio/transactions/pnl", json=body).json()["total_return_pct"] == 100.0


def test_saving_transactions_twice_does_not_duplicate_them(client):
    from backend.database import SessionLocal
    from backend.db_models import PortfolioTransaction

    row = _tx("buy", 1, 10, id_=1_766_000_000_000_123)
    try:
        for _ in range(2):
            assert client.post("/api/portfolio/transactions/sync", json={"transactions": [row]}).status_code == 200
        rows = [t for t in client.get("/api/portfolio/transactions").json()["transactions"] if t["ticker"] == "P71A"]
        assert [t["id"] for t in rows] == [row["id"]]
    finally:
        with SessionLocal() as db:
            db.query(PortfolioTransaction).filter(PortfolioTransaction.ticker == "P71A").delete()
            db.commit()


@pytest.mark.parametrize("origin, status", [
    (None, 200), ("http://localhost", 200), ("http://localhost:8080", 200), ("tauri://localhost", 200),
    ("https://evil.example", 403), ("http://localhost.evil.example", 403), ("null", 403)])
def test_writes_from_other_sites_are_refused(client, origin, status):
    headers = {"Origin": origin} if origin else {}
    body = {"transactions": []}
    assert client.post("/api/portfolio/transactions/pnl", json=body, headers=headers).status_code == status
    assert client.get("/api/health", headers=headers).status_code == 200
