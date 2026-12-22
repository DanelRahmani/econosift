"""Bulk data downloader: World Bank, Fama-French, IMF WEO.

Downloads large historical datasets in bulk instead of making hundreds of
individual API calls.  The World Bank, IMF and Fama-French datasets are
stored in econosift.db (``macro_series``, Phase 66); the Factbook JSON stays
under data/bulk/.  Falls back to existing per-request API calls on failure.

Run weekly or manually from the admin panel.
"""
from __future__ import annotations

import io
import json
import logging
import pathlib
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx
import pandas as pd
from cachetools import TTLCache

from .. import store
from ..cache import mark_incomplete
from ..config import DATA_DIR as _APP_DATA_DIR

logger = logging.getLogger(__name__)

# Docker mounts persistent data at /app/data (docker-compose.yml); use it when
# present. Otherwise (local dev, desktop app) fall back to the app's own data
# dir instead of a path relative to this file — under the frozen desktop exe
# that would resolve inside the read-only bundled resources, not a writable
# location, which is why bulk downloads silently failed there.
DATA_DIR = pathlib.Path("/app/data/bulk") if pathlib.Path("/app/data").exists() else (_APP_DATA_DIR / "bulk")
DATA_DIR.mkdir(parents=True, exist_ok=True)

_STATUS_PATH = DATA_DIR / "_status.json"

# ---------------------------------------------------------------------------
# Status tracking
# ---------------------------------------------------------------------------

def _load_status() -> dict:
    if _STATUS_PATH.exists():
        try:
            return json.loads(_STATUS_PATH.read_text())
        except Exception:
            pass
    return {}


def _save_status(status: dict) -> None:
    _STATUS_PATH.write_text(json.dumps(status, default=str, indent=2))


# Guards refresh_all_bulk_data() against concurrent runs (e.g. a second click
# before the first finishes), which previously caused interleaved writes to
# _status.json with the second run's last-write silently clobbering progress
# from the first.
_run_lock = threading.Lock()
_running = False


def is_bulk_running() -> bool:
    return _running


def get_bulk_status() -> dict:
    s = _load_status()
    result = {}
    for key in ("worldbank", "famafrench", "imf_weo", "factbook", "factbook_profiles"):
        entry = s.get(key, {})
        result[key] = {
            "last_ok": entry.get("last_ok"),
            "last_attempt": entry.get("last_attempt"),
            "error": entry.get("error"),
            "rows": entry.get("rows"),
            "size_kb": entry.get("size_kb"),
        }
    return result


# ---------------------------------------------------------------------------
# World Bank - one CSV per indicator: every country, the full history
# ---------------------------------------------------------------------------

# The JSON API serves 1,000 rows a page and often hangs; the CSV is one small file.
WB_CSV_URL = "https://api.worldbank.org/v2/en/indicator/{}?downloadformat=csv"
# Used by pages but not selectable in the Macro indicator list (INDICATOR_MAP).
WB_EXTRA = {"reserves_total": "FI.RES.TOTL.CD", "ppp_factor": "PA.NUS.PPP",
            "cash_balance": "GC.BAL.CASH.GD.ZS"}
PAGE_TIMEOUT = 6.0    # a page waits at most this long for a series that is not stored yet
BULK_TIMEOUT = 30.0
_unavailable: TTLCache = TTLCache(maxsize=256, ttl=600)  # series that just failed: don't make the next page wait too


def _wb_codes() -> dict[str, str]:
    from ..sources.source_worldbank import INDICATOR_MAP
    return {**INDICATOR_MAP, **WB_EXTRA}


def _store_worldbank(key: str, timeout: float) -> int:
    """Download one World Bank indicator and store it whole."""
    code = _wb_codes()[key]
    resp = httpx.get(WB_CSV_URL.format(code), timeout=timeout, follow_redirects=True)
    resp.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        name = next(n for n in zf.namelist() if n.startswith("API_"))
        df = pd.read_csv(zf.open(name), skiprows=4)
    years = [c for c in df.columns if c.isdigit()]
    long = df.melt("Country Code", years, "year", "value").dropna()
    rows = list(zip(long["Country Code"], long["year"], long["value"].astype(float)))
    if not rows:
        raise ValueError(f"World Bank {code}: no data in the CSV")
    return store.replace_series(f"wb_{key}", rows, "World Bank")


def _store_imf(key: str, timeout: float) -> int:
    """Download one IMF WEO indicator (all countries, projections included) and store it whole."""
    code = IMF_INDICATORS[key]
    resp = httpx.get(f"{IMF_URL}/indicators/{code}", timeout=timeout)
    resp.raise_for_status()
    data = (resp.json().get("values") or {}).get(code) or {}
    rows = [(iso3, y, float(v)) for iso3, years in data.items() for y, v in (years or {}).items() if v is not None]
    if not rows:
        raise ValueError(f"IMF {code}: no data")
    return store.replace_series(f"imf_{key}", rows, "IMF WEO (DataMapper)")


def _download_each(save, keys) -> dict:
    """Store several series, four at a time. One failure doesn't stop the rest."""
    def one(key):
        try:
            return save(key, BULK_TIMEOUT), None
        except Exception as exc:
            logger.warning("bulk %s %s failed: %s", save.__name__, key, exc)
            return 0, f"{key}: {type(exc).__name__}"
    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(one, keys))
    errors = [e for _, e in done if e]
    return {"rows": sum(n for n, _ in done), "error": "; ".join(errors) or None}


def _load(prefix: str, save, key: str, countries: list[str] | None, start: int, end: int) -> pd.DataFrame | None:
    """A stored series as columns iso3, year, value. One that isn't stored yet is
    downloaded with a short timeout; None (and the page marked incomplete) if that fails."""
    series = f"{prefix}_{key}"
    if store.series_stored_at(series) is None:
        try:
            if series in _unavailable:
                raise TimeoutError("failed a moment ago")
            save(key, PAGE_TIMEOUT)
        except Exception as exc:
            _unavailable[series] = True
            logger.warning("%s is not stored and could not be fetched: %s", series, exc)
            mark_incomplete()
            return None
    return _annual(series, countries, start, end)


def worldbank_stored_at(indicator_key: str) -> str | None:
    """When the World Bank download for an indicator key was stored, or None if it wasn't."""
    return store.series_stored_at(f"wb_{indicator_key}")


def _annual(series: str, countries: list[str] | None, start: int, end: int) -> pd.DataFrame | None:
    """A stored annual series as columns iso3, year, value; None when not downloaded."""
    if store.series_stored_at(series) is None:
        return None
    df = store.read_series(series, countries)
    df = df.rename(columns={"country": "iso3"})
    df["year"] = df["date"].astype(int)
    return df[(df["year"] >= start) & (df["year"] <= end)][["iso3", "year", "value"]]


def load_worldbank(indicator_key: str, iso3_list: list[str] | None,
                   start: int, end: int) -> pd.DataFrame | None:
    if indicator_key not in _wb_codes():
        return None
    return _load("wb", _store_worldbank, indicator_key, iso3_list, start, end)


def by_country(df: pd.DataFrame | None) -> dict[str, dict[int, float]]:
    """{iso3: {year: value}} from a loaded series."""
    out: dict[str, dict[int, float]] = {}
    if df is not None:
        for iso3, year, value in df.itertuples(index=False):
            out.setdefault(iso3, {})[int(year)] = float(value)
    return out


# ---------------------------------------------------------------------------
# Fama-French - ZIP from Ken French's website
# ---------------------------------------------------------------------------

FF_URL = ("https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/"
          "ftp/F-F_Research_Data_Factors_CSV.zip")
FF_FACTORS = ("mkt_rf", "smb", "hml", "rf")


def _download_famafrench(client: httpx.Client | None = None) -> dict:
    try:
        cl = client or httpx.Client(timeout=60)
        resp = cl.get(FF_URL)
        resp.raise_for_status()

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            csv_name = next(
                (n for n in zf.namelist() if "CSV" in n.upper() and "Factor" in n),
                zf.namelist()[0],
            )
            raw = zf.read(csv_name).decode("utf-8", errors="replace")

        # Monthly rows are keyed YYYYMM. The file's annual table follows, keyed
        # YYYY; reading those as YYYYMM turned 2001-2012 into months of "year 20".
        rows = []
        for line in raw.splitlines():
            parts = line.split(",")
            if len(parts) < 5 or not (parts[0].strip().isdigit() and len(parts[0].strip()) == 6):
                continue
            try:
                year_mon = int(parts[0].strip())
                year = year_mon // 100
                month = year_mon % 100
                if not (1 <= month <= 12):
                    continue
                rows.append({
                    "date": f"{year:04d}-{month:02d}-01",
                    "year": year, "month": month,
                    "mkt_rf": float(parts[1]) / 100 if parts[1].strip() else None,
                    "smb": float(parts[2]) / 100 if parts[2].strip() else None,
                    "hml": float(parts[3]) / 100 if parts[3].strip() else None,
                    "rf": float(parts[4]) / 100 if parts[4].strip() else None,
                })
            except (ValueError, IndexError):
                continue

        if not rows:
            raise Exception("no data rows parsed from FF CSV")

        n = 0
        for f in FF_FACTORS:
            n += store.replace_series(f"ff_{f}", [("US", r["date"][:7], r[f]) for r in rows if r[f] is not None],
                                      "Kenneth R. French Data Library")
        return {"rows": n, "error": None}
    except Exception as exc:
        logger.warning("Fama-French download failed: %s", exc)
        return {"rows": 0, "error": str(exc)}


def famafrench_stored_at() -> str | None:
    """When the Fama-French factors were stored, or None if they weren't."""
    return store.series_stored_at("ff_mkt_rf")


def load_famafrench(start_year: int = 2000) -> pd.DataFrame | None:
    """Monthly factors (decimals) as columns date ('YYYY-MM-01'), year, month, mkt_rf, smb, hml, rf."""
    if famafrench_stored_at() is None:
        return None
    try:
        wide = pd.concat({f: store.read_series(f"ff_{f}").set_index("date")["value"] for f in FF_FACTORS},
                         axis=1).sort_index()
        df = wide.reset_index(names="month_key")
        df["date"] = df["month_key"] + "-01"
        df["year"] = df["month_key"].str[:4].astype(int)
        df["month"] = df["month_key"].str[5:7].astype(int)
        df = df[["date", "year", "month", *FF_FACTORS]]
        return df[df["year"] >= start_year].reset_index(drop=True)
    except Exception as exc:
        logger.warning("load_famafrench failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# IMF WEO - bulk via DataMapper API
# ---------------------------------------------------------------------------

IMF_URL = "https://www.imf.org/external/datamapper/api/v1"

IMF_INDICATORS = {
    "gdp_growth":      "NGDP_RPCH",
    "inflation":       "PCPIPCH",
    "unemployment":    "LUR",
    "debt_gdp":        "GGXWDG_NGDP",
    "current_account": "BCA_NGDPD",
    "gdp_per_capita":  "NGDPDPC",
    "fiscal_balance":  "GGXCNL_NGDP",
}


def imf_stored_at(indicator_key: str) -> str | None:
    """When the IMF WEO download for an indicator key was stored, or None if it wasn't."""
    return store.series_stored_at(f"imf_{indicator_key}")


def load_imf(indicator_key: str, iso3_list: list[str] | None,
             start: int, end: int) -> pd.DataFrame | None:
    if indicator_key not in IMF_INDICATORS:
        return None
    return _load("imf", _store_imf, indicator_key, iso3_list, start, end)


# ---------------------------------------------------------------------------
# OpenFactbook — CIA World Factbook country profiles
# ---------------------------------------------------------------------------

FACTBOOK_URL = "https://raw.githubusercontent.com/mledoze/countries/master/dist/countries.json"
FACTBOOK_PATH = DATA_DIR / "factbook.json"


def _download_factbook() -> dict:
    """Download countries JSON (REST Countries format), validate, and store locally."""
    try:
        resp = httpx.get(FACTBOOK_URL, timeout=120)
        resp.raise_for_status()
        data = resp.json()
        count = len(data) if isinstance(data, list) else 0
        if count == 0:
            return {"rows": 0, "error": "empty or invalid JSON structure"}
        FACTBOOK_PATH.write_text(resp.text, encoding="utf-8")
        return {"rows": count, "error": None}
    except Exception as exc:
        logger.warning("Factbook download failed: %s", exc)
        return {"rows": 0, "error": str(exc)}


# ---------------------------------------------------------------------------
# Reinhart & Rogoff — Historical Sovereign Default Dataset
# ---------------------------------------------------------------------------
#
# The sovereign-default model (sovereign_default_service.py) ships with the
# Reinhart & Rogoff training data BUNDLED in-code, so there is no runtime
# download. A previous bulk download pointed at a personal GitHub CSV that no
# longer exists (404) and whose parquet output was never read by anything —
# it has been removed to stop the noisy 404 on every bulk refresh (P3-12).


# ---------------------------------------------------------------------------
# CIA World Factbook country profiles (factbook/factbook.json)
# ---------------------------------------------------------------------------

FACTBOOK_ZIP_URL = "https://github.com/factbook/factbook.json/archive/refs/heads/master.zip"
FACTBOOK_DIR = DATA_DIR / "factbook"


def _download_factbook_profiles() -> dict:
    """Download and extract CIA World Factbook country profiles from GitHub ZIP.

    Extracts ~260 country JSON files from regional folders into data/bulk/factbook/.
    """
    try:
        resp = httpx.get(FACTBOOK_ZIP_URL, timeout=180, follow_redirects=True)
        resp.raise_for_status()

        import zipfile as _zf, tempfile as _tf

        FACTBOOK_DIR.mkdir(parents=True, exist_ok=True)

        with _tf.TemporaryDirectory() as tmp:
            zip_path = pathlib.Path(tmp) / "factbook.zip"
            zip_path.write_bytes(resp.content)
            with _zf.ZipFile(zip_path) as zf:
                # Files are at factbook.json-master/{region}/{code}.json
                # Extract all .json files, flatten into factbook/ directory
                json_count = 0
                for name in zf.namelist():
                    if not name.endswith(".json"):
                        continue
                    # name format: factbook.json-master/europe/gm.json
                    parts = name.split("/")
                    if len(parts) >= 3:
                        region = parts[1]  # e.g., "europe"
                        filename = parts[-1]  # e.g., "gm.json"
                        # Also keep regional subfolders for easier lookup
                        region_dir = FACTBOOK_DIR / region
                        region_dir.mkdir(parents=True, exist_ok=True)
                        with zf.open(name) as src:
                            (region_dir / filename).write_bytes(src.read())
                        json_count += 1

            if json_count == 0:
                return {"rows": 0, "error": "no JSON files found in ZIP"}

        return {"rows": json_count, "error": None}
    except Exception as exc:
        logger.warning("Factbook profiles download failed: %s", exc)
        return {"rows": 0, "error": str(exc)}


# ---------------------------------------------------------------------------
# Master refresh
# ---------------------------------------------------------------------------

def refresh_all_bulk_data() -> dict:
    """Download all bulk datasets sequentially.

    Guarded by a lock so a duplicate trigger (e.g. clicking Refresh again
    before the first run finishes) is a no-op instead of starting a second,
    concurrent run whose interleaved writes to _status.json could clobber
    the first run's progress. Status is always saved in `finally` so a run
    that fails outside the per-dataset try/excepts below never leaves the
    frontend polling a stale "running" state forever.
    """
    global _running
    if not _run_lock.acquire(blocking=False):
        logger.info("Bulk data refresh already running; ignoring duplicate trigger.")
        return _load_status()

    _running = True
    status = _load_status()
    try:
        _download_all_bulk_datasets(status)
    finally:
        _save_status(status)
        logger.info("Bulk data refresh: %s", {k: f"{v.get('rows',0)} rows" for k, v in status.items()})
        _running = False
        _run_lock.release()
    return status


def _download_all_bulk_datasets(status: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()

    with httpx.Client(timeout=120) as client:
        try:
            wb = _download_each(_store_worldbank, _wb_codes())
            status["worldbank"] = {
                "last_attempt": now,
                "last_ok": now if not wb["error"] else status.get("worldbank", {}).get("last_ok"),
                "error": wb["error"], "rows": wb["rows"],
            }
        except Exception as exc:
            status["worldbank"] = {**status.get("worldbank", {}), "last_attempt": now, "error": str(exc)}

        try:
            ff = _download_famafrench(client)
            status["famafrench"] = {
                "last_attempt": now,
                "last_ok": now if not ff["error"] else status.get("famafrench", {}).get("last_ok"),
                "error": ff["error"], "rows": ff["rows"],
            }
        except Exception as exc:
            status["famafrench"] = {**status.get("famafrench", {}), "last_attempt": now, "error": str(exc)}

        try:
            imf = _download_each(_store_imf, IMF_INDICATORS)
            status["imf_weo"] = {
                "last_attempt": now,
                "last_ok": now if not imf["error"] else status.get("imf_weo", {}).get("last_ok"),
                "error": imf["error"], "rows": imf["rows"],
            }
        except Exception as exc:
            status["imf_weo"] = {**status.get("imf_weo", {}), "last_attempt": now, "error": str(exc)}

        # Factbook
        try:
            fb = _download_factbook()
            status["factbook"] = {
                "last_attempt": now,
                "last_ok": now if not fb["error"] else status.get("factbook", {}).get("last_ok"),
                "error": fb["error"], "rows": fb["rows"],
                "size_kb": _file_size(FACTBOOK_PATH),
            }
        except Exception as exc:
            status["factbook"] = {**status.get("factbook", {}), "last_attempt": now, "error": str(exc)}

        # Reinhart & Rogoff data is bundled in sovereign_default_service — no
        # download step (see note above).

        # Factbook Profiles (CIA World Factbook)
        try:
            fbp = _download_factbook_profiles()
            status["factbook_profiles"] = {
                "last_attempt": now,
                "last_ok": now if not fbp["error"] else status.get("factbook_profiles", {}).get("last_ok"),
                "error": fbp["error"], "rows": fbp["rows"],
                "size_kb": _dir_size(FACTBOOK_DIR, ""),
            }
        except Exception as exc:
            status["factbook_profiles"] = {**status.get("factbook_profiles", {}), "last_attempt": now, "error": str(exc)}


def _dir_size(directory: pathlib.Path, prefix: str) -> int | None:
    try:
        total = sum(f.stat().st_size for f in directory.iterdir()
                    if f.is_file() and f.name.startswith(prefix))
        return round(total / 1024, 1)
    except Exception:
        return None


def _file_size(path: pathlib.Path) -> int | None:
    try:
        return round(path.stat().st_size / 1024, 1) if path.exists() else None
    except Exception:
        return None
