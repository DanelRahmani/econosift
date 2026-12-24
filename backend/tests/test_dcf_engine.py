"""Offline unit tests for the two-stage DCF engine."""
from __future__ import annotations

from backend.services.dcf_engine import two_stage_dcf


def _make_bundle(
    freeCashflow=5_000_000_000,
    sharesOutstanding=1_000_000_000,
    totalDebt=10_000_000_000,
    totalCash=20_000_000_000,
    currentPrice=150.0,
    currency="USD",
) -> dict:
    """Synthetic bundle that mimics yfinance_service.get_info() output."""
    return {
        "ticker": "TEST",
        "info": {
            "freeCashflow": freeCashflow,
            "sharesOutstanding": sharesOutstanding,
            "totalDebt": totalDebt,
            "totalCash": totalCash,
            "currentPrice": currentPrice,
            "currency": currency,
        },
        "financials": {},
        "balance_sheet": {},
        "cashflow": {},
    }


class TestKnownGoodCase:
    """Base case with valid inputs — should return a positive intrinsic value."""

    def setup_method(self):
        self.bundle = _make_bundle()
        self.result = two_stage_dcf(
            self.bundle,
            fcf_growth=0.08,
            terminal_growth=0.025,
            wacc=0.09,
            stage1_years=10,
        )

    def test_scenario_ordering_bear_lt_base_lt_bull(self):
        """Bear intrinsic < Base < Bull (directionally)."""
        bear_iv = self.result["scenarios"][0]["intrinsicValue"]
        base_iv = self.result["scenarios"][1]["intrinsicValue"]
        bull_iv = self.result["scenarios"][2]["intrinsicValue"]
        assert bear_iv is not None and base_iv is not None and bull_iv is not None
        assert bear_iv < base_iv < bull_iv

class TestLockedCases:
    """All locked cases must return intrinsicValue=None and locked=True without raising."""

    def test_missing_shares(self):
        bundle = _make_bundle(sharesOutstanding=None)
        result = two_stage_dcf(bundle, fcf_growth=0.08, terminal_growth=0.025, wacc=0.09)
        assert result["locked"] is True
        assert result["intrinsicValue"] is None

    def test_wacc_equal_to_terminal_growth(self):
        bundle = _make_bundle()
        result = two_stage_dcf(bundle, fcf_growth=0.08, terminal_growth=0.05, wacc=0.05)
        assert result["locked"] is True
        assert result["intrinsicValue"] is None

class TestEdgeCases:
    """Numeric edge cases that should still produce valid results."""

    def test_negative_fcf_is_locked_not_a_negative_value(self):
        """Audit M-02: FCF <= 0 cannot be capitalised; lock instead of printing a negative price."""
        bundle = _make_bundle(freeCashflow=-1_000_000_000, totalCash=50_000_000_000)
        result = two_stage_dcf(bundle, fcf_growth=0.08, terminal_growth=0.025, wacc=0.09)
        assert result["locked"] is True
        assert result["intrinsicValue"] is None
        assert result["reason"] == "not meaningful: free cash flow ≤ 0"
        assert result["scenarios"] == []
