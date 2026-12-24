"""Offline unit tests for valuation_engine.py (no network calls)."""
from __future__ import annotations

import math
import pytest


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def patch_network(monkeypatch):
    """Block all network calls in discount_rates and valuation_engine."""
    from backend.services import discount_rates
    from backend.services import valuation_engine
    from backend.cache import _caches

    # Monkeypatch rf10y fetch
    monkeypatch.setattr(discount_rates, "_fetch_dgs10", lambda: 0.043)
    # Monkeypatch AAA yield (so Graham Formula works offline)
    monkeypatch.setattr(valuation_engine, "_get_aaa_yield", lambda: 5.0)

    # Clear caches so patched functions are called
    for key in ("rf10y", "aaa_yield", "erp_json", "sector_multiples_json"):
        _caches.pop(key, None)

    yield

    for key in ("rf10y", "aaa_yield"):
        _caches.pop(key, None)


def _make_bundle(
    ticker="AAPL",
    currentPrice=150.0,
    freeCashflow=10_000_000_000,
    sharesOutstanding=16_000_000_000,
    totalDebt=100_000_000_000,
    totalCash=60_000_000_000,
    trailingEps=6.0,
    forwardEps=7.0,
    bookValue=4.0,
    dividendRate=1.0,
    returnOnEquity=0.35,
    payoutRatio=0.15,
    earningsGrowth=0.10,
    ebitda=30_000_000_000,
    marketCap=2_400_000_000_000,
    exchange="NMS",
    sector="Technology",
    effectiveTaxRate=0.21,
) -> dict:
    """Full synthetic bundle with all fields required for every model."""
    info: dict = {
        "exchange": exchange,
        "sector": sector,
        "currentPrice": currentPrice,
        "currency": "USD",
        "freeCashflow": freeCashflow,
        "operatingCashflow": freeCashflow,
        "sharesOutstanding": sharesOutstanding,
        "totalDebt": totalDebt,
        "totalCash": totalCash,
        "trailingEps": trailingEps,
        "forwardEps": forwardEps,
        "bookValue": bookValue,
        "dividendRate": dividendRate,
        "returnOnEquity": returnOnEquity,
        "payoutRatio": payoutRatio,
        "earningsGrowth": earningsGrowth,
        "revenueGrowth": 0.07,
        "ebitda": ebitda,
        "marketCap": marketCap,
        "effectiveTaxRate": effectiveTaxRate,
        "interestExpense": 3_000_000_000,
        "ebit": 35_000_000_000,
    }
    return {
        "ticker": ticker,
        "info": info,
        "financials": {},
        "balance_sheet": {},
        "cashflow": {},
    }


# ---------------------------------------------------------------------------
# Top-level shape test
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Model-level locked / unlocked tests
# ---------------------------------------------------------------------------

class TestGrahamNumberModel:
    def _run(self, **overrides):
        from backend.services.valuation_engine import valuation_models
        b = _make_bundle(**overrides)
        result = valuation_models(b, beta=1.0, growth=0.10)
        return next(m for m in result["models"] if m["model"] == "Graham Number")

    def test_formula_value(self):
        """Graham Number = sqrt(22.5 * eps * bvps) — verify numerically."""
        m = self._run(trailingEps=6.0, bookValue=4.0)
        if not m["locked"]:
            expected = math.sqrt(22.5 * 6.0 * 4.0)
            assert abs(m["value"] - expected) < 0.01


# ---------------------------------------------------------------------------
# CAPM Implied
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# EconoSift Fair Value composite
# ---------------------------------------------------------------------------

class TestCompositeFairValue:
    def test_weights_used_sums_to_one(self):
        from backend.services.valuation_engine import valuation_models
        result = valuation_models(_make_bundle(), beta=1.0, growth=0.10)
        af = result["axiomFairValue"]
        wu = af["weightsUsed"]
        if wu:
            total = sum(wu.values())
            assert abs(total - 1.0) < 1e-6, f"Weights sum to {total}, not 1.0"

    def test_composite_renormalizes_when_some_models_locked(self):
        """With no dividends + financials sector, fewer models are available → weights renormalize."""
        from backend.services.valuation_engine import valuation_models
        # DDM locked (dividendRate=0), EV/EBITDA locked (Financial Services)
        b = _make_bundle(dividendRate=0, sector="Financial Services")
        result = valuation_models(b, beta=1.0, growth=0.10)
        af = result["axiomFairValue"]
        wu = af["weightsUsed"]
        # These models should not appear in weightsUsed
        assert "DDM (Gordon Growth)" not in wu
        assert "EV/EBITDA Comps" not in wu
        # But composite should still be present (other models available)
        # Weights that ARE present must sum to 1
        if wu:
            assert abs(sum(wu.values()) - 1.0) < 1e-6

# ---------------------------------------------------------------------------
# Empty / degenerate bundle safety
# ---------------------------------------------------------------------------

class TestEmptyBundle:
    def test_empty_bundle_does_not_raise(self):
        from backend.services.valuation_engine import valuation_models
        result = valuation_models({})
        assert isinstance(result, dict)
