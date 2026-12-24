"""IMF World Economic Outlook source (stored DataMapper downloads, see bulk_data_service)."""
from __future__ import annotations

import asyncio
from datetime import date

from ..cache import async_cached
from ..config import COUNTRY_NAMES, iso2_to_iso3
from ..models import SeriesResult, make_series

SOURCE_LABEL = "IMF (World Economic Outlook)"

INDICATOR_MAP = {
    "gdp_growth": "NGDP_RPCH",
    "inflation": "PCPIPCH",
    "unemployment": "LUR",
    "debt_gdp": "GGXWDG_NGDP",
    "current_account": "BCA_NGDPD",
    "gdp_per_capita": "NGDPDPC",
}


@async_cached("imf_fetch")
async def fetch(indicator_key: str, countries: tuple[str, ...],
                start: int, end: int) -> list[SeriesResult]:
    if indicator_key not in INDICATOR_MAP:
        return []
    from ..services.bulk_data_service import by_country, load_imf
    iso2 = {iso2_to_iso3(c): c for c in countries}
    df = await asyncio.to_thread(load_imf, indicator_key, list(iso2), start, end)
    parsed = {iso2[iso3]: sorted(years.items()) for iso3, years in by_country(df).items()}

    results: list[SeriesResult] = []
    for iso2, points in parsed.items():
        if iso2 not in countries:
            continue
        # WEO values for the current year onward are IMF projections.
        results.append(make_series(
            iso2, COUNTRY_NAMES.get(iso2, iso2), points, SOURCE_LABEL,
            estimate_from=date.today().year))
    return results
