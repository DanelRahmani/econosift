"""Audit M-01: ADR / cross-listing multiples must not mix statement and price currency.

Fixture: a USD-quoted ADR that reports in TWD, with 1 TWD = 0.5 USD so every
expected value below is hand-computable. No network: the FX lookup is patched.
"""
from __future__ import annotations

import pytest

from backend.routers.valuation import _kpis
from backend.services import dcf_engine, metrics

RATE = 0.5  # USD per TWD


def _info(**over) -> dict:
    info = {
        "currency": "USD", "financialCurrency": "TWD",
        "currentPrice": 100.0, "marketCap": 10_000.0,          # USD
        "enterpriseValue": 9_999.0,                              # Yahoo's mixed-currency value, must be ignored
        "freeCashflow": 400.0, "ebitda": 600.0, "totalRevenue": 2_000.0,   # TWD
        "totalDebt": 1_000.0, "totalCash": 3_000.0,              # TWD
        # Yahoo's pass-through multiples are wrong for an ADR
        "priceToSalesTrailing12Months": 5.0, "enterpriseToEbitda": 15.0,
        "enterpriseToRevenue": 5.0, "priceToBook": 2.5,
    }
    info.update(over)
    return info


def _bundle(info: dict | None = None) -> dict:
    return {
        "ticker": "ADR",
        "info": info if info is not None else _info(),
        "financials": {"EBIT": 1_000.0, "Total Revenue": 8_000.0},
        "balance_sheet": {
            "Total Assets": 10_000.0, "Current Assets": 5_000.0, "Current Liabilities": 2_000.0,
            "Retained Earnings": 3_000.0, "Total Liabilities Net Minority Interest": 4_000.0,
            "Stockholders Equity": 4_000.0,
        },
        "cashflow": {},
    }


@pytest.fixture
def fx_half(monkeypatch):
    monkeypatch.setattr(dcf_engine, "_fx_rate", lambda a, b: RATE)


class TestKpisCrossCurrency:
    def test_fcf_yield_converts_fcf(self, fx_half):
        # FCF 400 TWD * 0.5 = 200 USD; 200 / 10_000 mcap = 0.02 (unconverted would be 0.04)
        k = _kpis(_info())
        assert k["fcfYield"] == pytest.approx(0.02)

class TestRatiosCrossCurrency:
    def test_altman_z_converts_liabilities(self, fx_half):
        # x1 = (5000-2000)/10000 = .3 -> 0.36 ; x2 = 3000/10000 = .3 -> 0.42 ; x3 = 1000/10000 = .1 -> 0.33
        # x4 = mcap 10_000 USD / (TL 4_000 TWD * 0.5 = 2_000) = 5 -> 3.0 ; x5 = 8000/10000 = .8
        # Z = 0.36 + 0.42 + 0.33 + 3.0 + 0.8 = 4.91 (unconverted TL gives 3.41)
        r = metrics.compute_ratios(_bundle())
        assert r["zScore"] == pytest.approx(4.91)
