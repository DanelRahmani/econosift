"""Tests for the portfolio engine — Phase 40 (task A3).

`portfolio.py` carries the efficient frontier, Black-Litterman, Kelly, risk
contribution and drawdown maths and had no tests. A sign error or a stray
annualisation factor here produces a plausible-looking number that nobody
notices, so these assertions are anchored to analytic identities.

The `_price_frame` helper below constructs prices whose observed log returns
have **exactly** the requested annualised mean and covariance — the sample is
standardised before the target Cholesky factor is applied, and a flat base row
is prepended so the first difference is not lost. That turns what would be
approximate statistical checks into exact algebraic ones.
"""
from __future__ import annotations


import numpy as np
import pandas as pd
import pytest

from backend.services import portfolio as pf

TD = pf.TRADING_DAYS  # 252


# ── Synthetic data helper ────────────────────────────────────────────────────

def _price_frame(
    tickers: list[str],
    ann_mu: list[float],
    ann_cov: list[list[float]],
    n: int = 500,
    seed: int = 7,
) -> pd.DataFrame:
    """Prices whose log returns have exactly the given annualised mu and cov."""
    k = len(tickers)
    rng = np.random.default_rng(seed)
    Z = rng.standard_normal((n, k))

    # Force the sample to zero mean and identity covariance exactly.
    # Whitening needs inv(L) where C = L L'; cholesky(inv(C)) is a *different*
    # factorisation and does not satisfy A C A' = I.
    Z = Z - Z.mean(axis=0)
    C = np.atleast_2d(np.cov(Z, rowvar=False, ddof=1))
    Z = Z @ np.linalg.inv(np.linalg.cholesky(C)).T

    daily_cov = np.asarray(ann_cov, dtype=float) / TD
    daily_mu = np.asarray(ann_mu, dtype=float) / TD
    R = Z @ np.linalg.cholesky(daily_cov).T + daily_mu

    # Flat base row so log(px/px.shift(1)).dropna() reproduces R exactly.
    levels = np.vstack([np.full(k, 100.0), 100.0 * np.exp(np.cumsum(R, axis=0))])
    idx = pd.bdate_range("2020-01-02", periods=n + 1)
    return pd.DataFrame(levels, index=idx, columns=tickers)


def _holdings(tickers: list[str], weights: list[float]) -> list[dict]:
    return [{"ticker": t, "weight": w} for t, w in zip(tickers, weights)]


# ── Kelly criterion ──────────────────────────────────────────────────────────

# ── Risk contribution ────────────────────────────────────────────────────────

def test_percent_contributions_sum_to_one():
    tickers = ["A", "B", "C"]
    frame = _price_frame(tickers, [0.05, 0.07, 0.06],
                         [[0.04, 0.01, 0.005], [0.01, 0.09, 0.012], [0.005, 0.012, 0.0625]])
    rows = pf.risk_contribution(_holdings(tickers, [0.5, 0.3, 0.2]), frame)
    assert sum(r["pctContrib"] for r in rows) == pytest.approx(1.0, abs=1e-9)


# ── Correlation matrix ───────────────────────────────────────────────────────

# ── Efficient frontier ───────────────────────────────────────────────────────

@pytest.fixture
def fixed_rf(monkeypatch):
    """`efficient_frontier` calls risk_free_rate(), which reaches FRED."""
    monkeypatch.setattr(pf, "risk_free_rate", lambda: 0.03)
    return 0.03


@pytest.fixture
def three_asset_frame():
    return _price_frame(
        ["A", "B", "C"],
        [0.12, 0.08, 0.05],
        [[0.0625, 0.010, 0.004], [0.010, 0.040, 0.006], [0.004, 0.006, 0.0225]],
    )


def test_max_sharpe_weights_are_long_only_and_sum_to_one(fixed_rf, three_asset_frame):
    out = pf.efficient_frontier(_holdings(["A", "B", "C"], [0.4, 0.4, 0.2]), three_asset_frame)
    ws = [w["weight"] for w in out["maxSharpe"]["weights"]]
    assert sum(ws) == pytest.approx(1.0, abs=1e-6)
    assert all(-1e-9 <= w <= 1.0 + 1e-9 for w in ws)


# ── Black-Litterman ──────────────────────────────────────────────────────────

BL_TICKERS = ["A", "B", "C"]
BL_COV = [[0.0625, 0.010, 0.004],
          [0.010, 0.040, 0.006],
          [0.004, 0.006, 0.0225]]


@pytest.fixture
def bl_frame():
    return _price_frame(BL_TICKERS, [0.10, 0.07, 0.04], BL_COV)


def test_with_no_views_posterior_equals_the_equilibrium_prior(bl_frame):
    """The defining property: absent views, Black-Litterman returns the prior."""
    out = pf.black_litterman(_holdings(BL_TICKERS, [0.5, 0.3, 0.2]), bl_frame, views=[], rf=0.03)

    for row in out["blReturns"]:
        assert row["blReturn"] == pytest.approx(row["equilibriumReturn"], abs=1e-12)

    weights = [w["weight"] for w in out["optimalWeights"]]
    assert weights == pytest.approx([0.5, 0.3, 0.2], abs=1e-12)


# ── Drawdown ─────────────────────────────────────────────────────────────────

def test_drawdown_matches_a_hand_computed_peak_to_trough():
    # +25%, then -20%, -20%: wealth 1.25 -> 1.0 -> 0.8; trough is 0.8/1.25 - 1
    rets = pd.Series([0.25, -0.20, -0.20], index=pd.bdate_range("2024-01-01", periods=3))
    values = [p["value"] for p in pf.drawdown_series(rets)]

    assert values[0] == pytest.approx(0.0, abs=1e-12)
    assert values[1] == pytest.approx(1.0 / 1.25 - 1.0, abs=1e-12)
    assert values[2] == pytest.approx(0.8 / 1.25 - 1.0, abs=1e-12)


# ── Monte Carlo weights & stress test ────────────────────────────────────────
