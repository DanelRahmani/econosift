"""Phase 66: World Bank / IMF / Fama-French / BIS downloads live in macro_series."""
import pytest

from backend import store

SERIES = ("wb_gdp_growth", "imf_gdp_growth", "ff_mkt_rf", "ff_smb", "ff_hml", "ff_rf", "zz_test")


@pytest.fixture(autouse=True)
def _clean():
    store.init_schema()
    with store.connect() as conn:
        for s in SERIES:
            conn.execute("DELETE FROM macro_series WHERE series = ?", (s,))
            conn.execute("DELETE FROM source_health WHERE source = ?", (f"series:{s}",))
    yield


def test_replace_series_swaps_the_whole_dataset_and_stamps_it():
    assert store.series_stored_at("zz_test") is None
    store.replace_series("zz_test", [("US", "2020", 1.0), ("US", "2021", 2.0)], "Test")
    store.replace_series("zz_test", [("US", "2021", 2.5)], "Test")
    assert store.read_series("zz_test").values.tolist() == [["US", "2021", 2.5]]
    assert store.series_stored_at("zz_test")


def test_an_empty_download_keeps_the_stored_data():
    store.replace_series("zz_test", [("US", "2020", 1.0)], "Test")
    assert store.replace_series("zz_test", [], "Test") == 0
    assert len(store.read_series("zz_test")) == 1
