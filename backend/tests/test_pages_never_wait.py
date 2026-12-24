"""Pages read stored data. Opening one must not wait on Yahoo, the World Bank or the IMF."""
import httpx
import pytest

from backend import fetcher, store, yahoo_info
from backend.services import bulk_data_service as bulk
from backend.services import calendar_service, constituents


@pytest.fixture
def clean():
    with store.connect() as conn:
        for table in ("fetch_queue", "yahoo_doc", "macro_series", "source_health"):
            conn.execute(f"DELETE FROM {table}")
    bulk._unavailable.clear()


def test_calendar_queues_what_is_missing_and_shows_what_is_stored(clean, monkeypatch):
    monkeypatch.setattr(constituents, "get_constituents",
                        lambda index: [{"symbol": "AAA", "name": "Aaa"}, {"symbol": "BBB", "name": "Bbb"}])
    monkeypatch.setattr(calendar_service.yf, "Ticker", lambda s: pytest.fail("the page called Yahoo"))
    yahoo_info.put("earnings", "AAA", {"events": [calendar_service._event(date="2026-12-22", ticker="AAA")]})
    got = calendar_service.earnings_events("dow", "2026-12-21", "2026-12-27")
    assert [e["title"] for e in got] == ["Aaa Earnings"]
    with store.connect() as conn:
        assert conn.execute("SELECT key FROM fetch_queue WHERE kind = 'earnings'").fetchall() == [("BBB",)]


def test_a_source_that_is_down_is_tried_once_not_by_every_page(clean, monkeypatch):
    calls = []

    def down(url, **kw):
        calls.append(kw["timeout"])
        raise httpx.ReadTimeout("no answer")
    monkeypatch.setattr(bulk.httpx, "get", down)
    assert bulk.load_worldbank("inflation", None, 2000, 2025) is None
    assert bulk.load_worldbank("inflation", None, 2000, 2025) is None
    assert calls == [bulk.PAGE_TIMEOUT]


def test_a_viewed_ticker_goes_ahead_of_a_whole_index(clean):
    fetcher.request_history([f"IDX{i}" for i in range(100)])
    fetcher.request_history(["VIEWED"])
    assert fetcher._next_tasks()[0][2] == "VIEWED"


def test_quotes_are_fetched_at_any_hour_when_the_last_close_was_missed(clean):
    with store.connect() as conn:
        conn.execute("DELETE FROM quote_latest")
        conn.execute("INSERT OR IGNORE INTO index_membership (index_name, symbol, start) VALUES ('dow', 'AAA', '2020-01-01')")
    assert fetcher.queue_missed_quotes() is True


def test_saving_removes_the_transactions_deleted_locally(client):
    tx = lambda i: dict(id=i, ticker="AAPL", date="2026-01-02", type="buy", quantity=1, price=10)  # noqa: E731
    client.post("/api/portfolio/transactions/sync", json={"transactions": [tx(1), tx(2)]})
    r = client.post("/api/portfolio/transactions/sync", json={"transactions": [tx(1)]})
    assert r.json() == {"saved": 1, "deleted": 1}
    assert [t["id"] for t in client.get("/api/portfolio/transactions").json()["transactions"]] == [1]
    client.post("/api/portfolio/transactions/sync", json={"transactions": []})
