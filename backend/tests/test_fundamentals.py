"""Offline unit tests for the extended fundamentals service.

All tests use synthetic bundles — no network calls are made.
"""
from __future__ import annotations

import pytest

from backend.services.fundamentals import (
    roic,
    dupont,
    cash_conversion_cycle,
    extended_fundamentals,
)


# ---------------------------------------------------------------------------
# Synthetic bundle helpers
# ---------------------------------------------------------------------------

def _make_bundle(
    # info
    effectiveTaxRate: float | None = 0.21,
    totalDebt: float | None = 10_000,
    totalCash: float | None = 2_000,
    totalStockholderEquity: float | None = None,
    # financials
    total_revenue: float | None = 100_000,
    gross_profit: float | None = 40_000,
    operating_income: float | None = 20_000,
    pretax_income: float | None = 18_000,
    net_income: float | None = 14_000,
    cost_of_revenue: float | None = 60_000,
    # balance_sheet
    total_assets: float | None = 80_000,
    total_liabilities: float | None = 50_000,
    current_assets: float | None = 30_000,
    current_liabilities: float | None = 15_000,
    stockholders_equity: float | None = 30_000,
    inventory: float | None = 10_000,
    accounts_receivable: float | None = 8_000,
    accounts_payable: float | None = 5_000,
    # cashflow
    operating_cf: float | None = 16_000,
) -> dict:
    """Construct a synthetic yfinance-style bundle."""
    info: dict = {"currency": "USD"}  # an unknown quote currency is no longer assumed to be USD (P2-34)
    if effectiveTaxRate is not None:
        info["effectiveTaxRate"] = effectiveTaxRate
    if totalDebt is not None:
        info["totalDebt"] = totalDebt
    if totalCash is not None:
        info["totalCash"] = totalCash
    if totalStockholderEquity is not None:
        info["totalStockholderEquity"] = totalStockholderEquity

    fin: dict = {}
    if total_revenue is not None:
        fin["Total Revenue"] = total_revenue
    if gross_profit is not None:
        fin["Gross Profit"] = gross_profit
    if operating_income is not None:
        fin["Operating Income"] = operating_income
    if pretax_income is not None:
        fin["Pretax Income"] = pretax_income
    if net_income is not None:
        fin["Net Income"] = net_income
    if cost_of_revenue is not None:
        fin["Cost Of Revenue"] = cost_of_revenue

    bs: dict = {}
    if total_assets is not None:
        bs["Total Assets"] = total_assets
    if total_liabilities is not None:
        bs["Total Liabilities Net Minority Interest"] = total_liabilities
    if current_assets is not None:
        bs["Current Assets"] = current_assets
    if current_liabilities is not None:
        bs["Current Liabilities"] = current_liabilities
    if stockholders_equity is not None:
        bs["Stockholders Equity"] = stockholders_equity
    if totalDebt is not None:
        bs["Total Debt"] = totalDebt
    if inventory is not None:
        bs["Inventory"] = inventory
    if accounts_receivable is not None:
        bs["Accounts Receivable"] = accounts_receivable
    if accounts_payable is not None:
        bs["Accounts Payable"] = accounts_payable
    # Cash for ROIC
    if totalCash is not None:
        bs["Cash And Cash Equivalents"] = totalCash

    cf: dict = {}
    if operating_cf is not None:
        cf["Operating Cash Flow"] = operating_cf

    return {
        "ticker": "TEST",
        "info": info,
        "financials": fin,
        "balance_sheet": bs,
        "cashflow": cf,
    }


_FULL = _make_bundle()
# ===========================================================================
# ROIC
# ===========================================================================

class TestROIC:
    def test_known_case(self):
        """ROIC = NOPAT / Invested Capital with known numbers."""
        bundle = _make_bundle(
            effectiveTaxRate=0.25,
            operating_income=20_000,
            totalDebt=10_000,
            stockholders_equity=30_000,
            totalCash=2_000,
        )
        result = roic(bundle)
        nopat_expected = 20_000 * (1 - 0.25)          # 15 000
        ic_expected = 10_000 + 30_000 - 2_000          # 38 000
        roic_expected = nopat_expected / ic_expected    # ≈ 0.3947...

        assert result["nopat"] == pytest.approx(nopat_expected, rel=1e-6)
        assert result["investedCapital"] == pytest.approx(ic_expected, rel=1e-6)
        assert result["roic"] == pytest.approx(roic_expected, rel=1e-6)

# ===========================================================================
# DuPont
# ===========================================================================

class TestDuPont:
    def test_three_and_five_factor_roe_consistent(self):
        """Both decompositions should produce the same ROE (same underlying data)."""
        result = dupont(_FULL)
        roe3 = result["threeFactor"]["roe"]
        roe5 = result["fiveFactor"]["roe"]
        if roe3 is not None and roe5 is not None:
            assert roe3 == pytest.approx(roe5, rel=1e-4)

# ===========================================================================
# Piotroski F-Score
# ===========================================================================

# ===========================================================================
# Beneish M-Score
# ===========================================================================

# ===========================================================================
# Ohlson O-Score
# ===========================================================================

# ===========================================================================
# Cash Conversion Cycle
# ===========================================================================

class TestCCC:
    def test_known_case(self):
        """Verify CCC = DSO + DIO - DPO with controlled numbers."""
        bundle = _make_bundle(
            total_revenue=100_000,
            cost_of_revenue=60_000,
            accounts_receivable=8_000,
            inventory=10_000,
            accounts_payable=5_000,
        )
        result = cash_conversion_cycle(bundle)
        dso_exp = 8_000 / 100_000 * 365      # 29.2
        dio_exp = 10_000 / 60_000 * 365      # 60.833...
        dpo_exp = 5_000 / 60_000 * 365       # 30.416...
        ccc_exp = dso_exp + dio_exp - dpo_exp

        assert result["dso"] == pytest.approx(dso_exp, rel=1e-5)
        assert result["dio"] == pytest.approx(dio_exp, rel=1e-5)
        assert result["dpo"] == pytest.approx(dpo_exp, rel=1e-5)
        assert result["ccc"] == pytest.approx(ccc_exp, rel=1e-5)

# ===========================================================================
# extended_fundamentals — aggregator
# ===========================================================================

class TestExtendedFundamentals:
    _TOP_KEYS = {"roic", "dupont", "piotroski", "beneish", "ohlson",
                 "cashConversionCycle"}

    def test_empty_bundle_does_not_raise(self):
        result = extended_fundamentals({})
        assert isinstance(result, dict)
