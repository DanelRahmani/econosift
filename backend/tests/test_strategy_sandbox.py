"""Phase 70 item 4: uploaded strategies run in a locked-down subprocess."""
import functools

import numpy as np
import pandas as pd
import pytest

from backend import store
from backend.services import strategy_engine as se
from backend.services.strategy_sandbox import SandboxRunner

TABLES = ("index_membership", "price_daily", "corporate_action", "fetch_queue", "fundamental")
DAYS = pd.bdate_range("2022-01-03", "2024-12-31")


@pytest.fixture(autouse=True)
def _store():
    def wipe():
        with store.connect() as conn:
            for t in TABLES:
                conn.execute(f"DELETE FROM {t}")
    store.init_schema()
    wipe()
    rng = np.random.default_rng(3)
    store.upsert("index_membership", [dict(index_name="sp500", symbol=f"S{i}", start="", end=None) for i in range(6)]
                 + [dict(index_name="sp500", symbol="UP", start="", end=None)], ("index_name", "symbol", "start"))
    bars = []
    for sym in [f"S{i}" for i in range(6)] + ["UP"]:
        # UP rises exactly 0.1% a day; the others are noise around flat.
        px = 100 * (1.001 ** np.arange(len(DAYS)) if sym == "UP"
                    else np.cumprod(1 + rng.normal(0, 0.01, len(DAYS))))
        bars += [dict(symbol=sym, date=d.date().isoformat(), open=p, high=p, low=p, close=p, adj_close=p, volume=1.0)
                 for d, p in zip(DAYS, px)]
    store.upsert("price_daily", bars, ("symbol", "date"))
    yield
    wipe()


def _run(source, **runner_kw):
    return se.backtest(source, start="2024-01-01", end="2024-06-30",
                       runner_factory=functools.partial(SandboxRunner, **runner_kw))


def _probe(body: str) -> str:
    """A strategy that runs ``body`` on its first rebalance, then holds cash."""
    return "def generate_weights(ctx):\n" + "".join(f"    {line}\n" for line in body.splitlines()) + "    return {}\n"


def test_the_child_environment_holds_no_keys(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "secret-for-test")
    monkeypatch.setenv("GEMINI_API_KEY", "secret-for-test")
    res = _run(_probe("import os\nassert not [k for k in os.environ if 'KEY' in k or 'TOKEN' in k], dict(os.environ)"))
    assert res["available"]


def test_network_is_refused():
    with pytest.raises(se.StrategyError, match="network access is disabled|Operation not permitted"):
        _run(_probe("import socket\nsocket.create_connection(('1.1.1.1', 53), timeout=2)"))


def test_a_runaway_strategy_is_stopped_at_the_timeout():
    with pytest.raises(se.StrategyError, match="longer than 5 s"):
        _run(_probe("while True:\n    pass"), timeout_s=5)
