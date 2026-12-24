"""Phase 66: the 15-minute yf.screen snapshot and the daily bar it writes."""
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from backend import snapshot, store

ET = ZoneInfo("America/New_York")
TS = int(datetime(2026, 10, 14, 16, 0, tzinfo=ET).timestamp())


@pytest.fixture(autouse=True)
def _clean():
    store.init_schema()
    with store.connect() as conn:
        for t in ("fetch_queue", "security", "price_daily", "quote_latest", "quote_intraday",
                  "index_membership"):
            conn.execute(f"DELETE FROM {t}")
        conn.executemany("INSERT INTO security (symbol, history_at) VALUES (?, 'x')",
                         [("AAA",), ("BBB",), ("CCC",)])
        conn.executemany("INSERT INTO index_membership (index_name, symbol, start) VALUES ('sp500', ?, '')",
                         [("AAA",), ("BBB",), ("CCC",)])
    yield
    with store.connect() as conn:  # other modules read the stored roster
        for t in ("security", "index_membership", "quote_latest", "quote_intraday", "fetch_queue"):
            conn.execute(f"DELETE FROM {t}")


def _quote(sym, price, prev=None):
    return {"symbol": sym, "regularMarketPrice": price, "regularMarketOpen": price - 1,
            "regularMarketDayHigh": price + 1, "regularMarketDayLow": price - 2,
            "regularMarketVolume": 1000, "regularMarketPreviousClose": prev,
            "regularMarketTime": TS, "sharesOutstanding": 5e6, "trailingPE": None,
            "marketState": "POST"}


def _fake_screen(pages):
    calls = []

    def screen(query, offset, size, sortField, sortAsc):
        calls.append(offset)
        return {"quotes": pages[offset // size], "total": sum(map(len, pages)) * 0 + 1000}
    return screen, calls


def test_close_snapshot_writes_quotes_intraday_bar_and_fills_missing_members():
    fake, _ = _fake_screen([[_quote("AAA", 10), _quote("BBB", 20)], []])
    filled = [dict({c: None for c in snapshot.FIELDS}, symbol="CCC", price=30.0, open=29.0,
                   high=31.0, low=28.0, volume=500.0, ts=TS, market_state=None, source="yahoo_chart",
                   currency=None, name=None)]
    with patch("yfinance.screen", side_effect=fake), \
         patch.object(snapshot, "INTRADAY_KEEP", timedelta(days=36500)), \
         patch.object(snapshot, "download_quotes", return_value=filled) as dl:
        assert snapshot.run("close") == 3
    dl.assert_called_once_with(["CCC"])
    with store.connect() as conn:
        assert conn.execute("SELECT symbol, price, source FROM quote_latest ORDER BY symbol").fetchall() == [
            ("AAA", 10.0, "yahoo_screen"), ("BBB", 20.0, "yahoo_screen"), ("CCC", 30.0, "yahoo_chart")]
        assert conn.execute("SELECT COUNT(*) FROM quote_intraday").fetchone()[0] == 3
        assert conn.execute("SELECT shares_outstanding FROM security WHERE symbol='AAA'").fetchone()[0] == 5e6
    bars = store.prices(["AAA", "CCC"], field="close")
    assert bars.index.tolist() == [pd.Timestamp("2026-10-14")]
    assert bars.iloc[0].tolist() == [10.0, 30.0]
