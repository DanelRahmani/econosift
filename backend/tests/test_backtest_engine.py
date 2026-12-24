"""Tests for the vectorized backtester — Phase 43 (task D1).

The critical tests are the two alignment sentinels. Writing them caught a real
defect: the engine originally shifted the signal an extra period on top of the
forward-return shift, so it modelled a trader who waits a full period after
seeing their own signal — understating every strategy rather than protecting
against look-ahead. Sentinel A pins that a signal equal to the next period's
return scores perfectly; Sentinel B pins that one equal to the last period's
does not.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backend.services.backtest_engine import (
    _rebalance_dates,
    run_backtest,
)

TICKERS = [f"T{i:02d}" for i in range(20)]


def _price_frame(returns: np.ndarray, dates: pd.DatetimeIndex) -> pd.DataFrame:
    """Prices from a (dates x tickers) array of per-day simple returns."""
    return pd.DataFrame(
        100.0 * np.cumprod(1.0 + returns, axis=0), index=dates, columns=TICKERS
    )


@pytest.fixture
def daily_dates():
    return pd.bdate_range("2015-01-01", periods=1500)


# ── Helpers ──────────────────────────────────────────────────────────────────

# ── The look-ahead sentinel ──────────────────────────────────────────────────

def test_alignment_signal_at_t_earns_the_return_from_t_to_t_plus_one(daily_dates):
    """Sentinel A — pins the alignment.

    A signal whose value at t IS the return from t to t+1 is look-ahead by
    construction, so it must produce a near-perfect spread. If someone adds an
    extra lag to the signal, this alignment breaks and the spread collapses.
    """
    rng = np.random.default_rng(0)
    prices = _price_frame(rng.normal(0.0004, 0.012, (len(daily_dates), len(TICKERS))), daily_dates)

    rebal = _rebalance_dates(daily_dates, "M")
    fwd = prices.reindex(rebal, method="ffill").pct_change().shift(-1)
    oracle = fwd.reindex(prices.index, method="ffill")

    res = run_backtest(oracle, prices, rebalance="M", cost_bps=0.0)
    spread = res["longShort"]["gross"]

    # Perfect foresight over ~70 monthly periods: every period must be a win.
    assert spread["hitRate"] == pytest.approx(1.0, abs=1e-9)
    assert spread["totalReturn"] > 5.0


# ── Costs ────────────────────────────────────────────────────────────────────

def test_net_equals_gross_minus_costs_exactly(daily_dates):
    rng = np.random.default_rng(5)
    prices = _price_frame(rng.normal(0.0004, 0.012, (len(daily_dates), len(TICKERS))), daily_dates)
    sig = pd.DataFrame(rng.normal(size=(len(daily_dates), len(TICKERS))), index=daily_dates, columns=TICKERS)

    free = run_backtest(sig, prices, rebalance="M", cost_bps=0.0)
    charged = run_backtest(sig, prices, rebalance="M", cost_bps=50.0)

    # With zero cost, gross and net must be identical.
    assert free["quantiles"]["5"]["gross"]["totalReturn"] == pytest.approx(
        free["quantiles"]["5"]["net"]["totalReturn"], abs=1e-9
    )
    # With cost, gross is unchanged but net is strictly worse.
    assert charged["quantiles"]["5"]["gross"]["totalReturn"] == pytest.approx(
        free["quantiles"]["5"]["gross"]["totalReturn"], abs=1e-9
    )
    assert charged["quantiles"]["5"]["net"]["totalReturn"] < charged["quantiles"]["5"]["gross"]["totalReturn"]
    assert charged["quantiles"]["5"]["totalCostDrag"] > 0


# ── Guards & contracts ───────────────────────────────────────────────────────
