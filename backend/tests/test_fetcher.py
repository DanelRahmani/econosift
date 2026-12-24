"""Phase 66: the fetcher thread's queue, backfill and universe tasks."""
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from yfinance.exceptions import YFRateLimitError

from backend import fetcher, store

TABLES = ("fetch_queue", "security", "price_daily", "corporate_action", "index_membership",
          "source_health")


@pytest.fixture(autouse=True)
def _clean():
    store.init_schema()
    with store.connect() as conn:
        for t in TABLES:
            conn.execute(f"DELETE FROM {t}")
    yield
    with store.connect() as conn:  # other modules read the stored roster
        for t in TABLES:
            conn.execute(f"DELETE FROM {t}")


def _queue():
    with store.connect() as conn:
        return conn.execute("SELECT kind, key, attempts FROM fetch_queue ORDER BY priority, id").fetchall()


def _history_frame():
    idx = pd.DatetimeIndex(["2020-08-28", "2020-08-31"], tz="America/New_York")
    return pd.DataFrame({
        "Open": [500.0, 127.0], "High": [510.0, 131.0], "Low": [495.0, 126.0],
        "Close": [499.2, 129.0], "Adj Close": [120.0, 126.5], "Volume": [4.6e7, 2.2e8],
        "Dividends": [0.0, 0.0], "Stock Splits": [0.0, 4.0],
    }, index=idx)


def test_history_stores_bars_actions_and_marks_the_symbol_done():
    t = MagicMock()
    t.history.return_value = _history_frame()
    with patch("yfinance.Ticker", return_value=t):
        assert fetcher.run_history("ZZF") == 2
    t.history.assert_called_once_with(period="max", auto_adjust=False, actions=True)
    df = store.prices(["ZZF"], field="close")
    assert df["ZZF"].tolist() == [499.2, 129.0]
    assert store.prices(["ZZF"])["ZZF"].tolist() == [120.0, 126.5]  # adj_close is the default
    with store.connect() as conn:
        assert conn.execute("SELECT date, type, value FROM corporate_action").fetchall() == [
            ("2020-08-31", "split", 4.0)]
        assert conn.execute("SELECT history_at FROM security WHERE symbol='ZZF'").fetchone()[0]


def test_empty_history_stores_nothing_and_fails():
    t = MagicMock()
    t.history.return_value = pd.DataFrame()
    with patch("yfinance.Ticker", return_value=t), pytest.raises(RuntimeError):
        fetcher.run_history("ZZF")
    assert store.prices(["ZZF"]).empty


def test_enqueue_is_idempotent_and_failed_tasks_stop_after_max_attempts():
    fetcher.enqueue("history", "ZZF")
    fetcher.enqueue("history", "ZZF")
    assert _queue() == [("history", "ZZF", 0)]
    with patch.dict(fetcher.HANDLERS, {"history": MagicMock(side_effect=ValueError("boom"))}):
        for _ in range(fetcher.MAX_ATTEMPTS):
            assert fetcher.run_one()
        assert not fetcher.run_one()  # failed: no longer picked
    assert _queue() == [("history", "ZZF", fetcher.MAX_ATTEMPTS)]
    st = fetcher.status()
    assert st["queue"] == {"pending": 0, "failed": 1,
                           "errors": [{"kind": "history", "key": "ZZF", "error": "ValueError: boom"}]}
    fetcher.enqueue("history", "ZZF")  # re-queueing gives it fresh attempts
    assert _queue() == [("history", "ZZF", 0)]


def test_rate_limit_pauses_without_spending_attempts():
    fetcher.enqueue("history", "ZZF")
    with patch.dict(fetcher.HANDLERS, {"history": MagicMock(side_effect=YFRateLimitError())}), \
         patch.object(fetcher._stop, "wait") as wait:
        fetcher.run_one()
    wait.assert_called_once()
    assert _queue() == [("history", "ZZF", 0)]


def test_universe_with_a_missing_roster_fails_instead_of_storing_a_partial_one():
    with patch("backend.services.constituents.get_constituents", return_value=[]), \
         pytest.raises(RuntimeError):
        fetcher.run_universe("all")
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM security").fetchone()[0] == 0
