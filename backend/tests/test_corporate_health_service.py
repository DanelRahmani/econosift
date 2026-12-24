"""Corporate health (Altman / Piotroski / Beneish) — audit C-12, C-13, C-14."""
from __future__ import annotations

import pandas as pd

from backend.services import corporate_health_service as ch


def _annual(values: dict[str, float], date="2025-12-31") -> pd.DataFrame:
    """One annual column only (as for a recent IPO)."""
    return pd.DataFrame({pd.Timestamp(date): values})


def test_piotroski_missing_prior_is_not_a_pass():
    fin = _annual({"Net Income": 10.0, "Total Revenue": 100.0, "Gross Profit": 40.0})
    bs = _annual({"Total Assets": 100.0, "Current Assets": 50.0, "Current Liabilities": 25.0,
                  "Long Term Debt": 20.0, "Ordinary Shares Number": 10.0})
    cf = _annual({"Operating Cash Flow": 15.0})
    r = ch._piotroski(fin, bs, cf)
    # Only the three single-period criteria (NI > 0, CFO > 0, CFO > NI) can
    # be evaluated — all pass; the six year-over-year ones are not scored.
    assert r["score"] == 3 and r["maxScore"] == 3
    assert r["criteria"]["roaIncreasing"] is None
    assert r["criteria"]["noShareDilution"] is None
