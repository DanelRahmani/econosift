"""Tests for HybridCache and the existing @cached decorator."""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch



# ---------------------------------------------------------------------------
# HybridCache — core get/set
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# HybridCache — stats
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# HybridCache — invalidate
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# DB helper — graceful degradation
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Existing @cached decorator — backward-compatibility check
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Empty/failed results must NOT be cached (poison-prevention)
# ---------------------------------------------------------------------------

def test_empty_result_is_not_cached():
    """An empty dict result must be recomputed every call, never cached."""
    from backend import cache as cache_mod

    calls = {"n": 0}

    @cache_mod.cached("test_empty_skip")
    def fn():
        calls["n"] += 1
        return {}

    with patch.object(cache_mod.HybridCache, "_set_in_db"), \
         patch.object(cache_mod.HybridCache, "_get_from_db", return_value=None):
        assert fn() == {}
        assert fn() == {}

    assert calls["n"] == 2  # recomputed each time — not cached


# ---------------------------------------------------------------------------
# DB tier enforces TTL (previously served forever, poisoning the cache)
# ---------------------------------------------------------------------------

def test_clear_all_flushes_memory_tiers():
    from backend import cache as cache_mod

    c = cache_mod._get_cache("test_clear_mem")
    c["k"] = 1
    hc = cache_mod.HybridCache("test_clear_hc")
    hc._memory["x"] = 2

    db = MagicMock()
    with patch("backend.database.SessionLocal", return_value=db):
        cache_mod.clear_all()

    assert len(c) == 0
    assert len(hc._memory) == 0


# ---------------------------------------------------------------------------
# Single-flight is per key (P1-14): one slow upstream call must not hold up
# unrelated calls to the same cached function.
# ---------------------------------------------------------------------------

def test_sync_cached_same_key_computes_once():
    import threading
    from backend import cache as cache_mod

    calls = {"n": 0}
    started = threading.Event()

    @cache_mod.cached("test_sync_single_flight")
    def fn(x):
        calls["n"] += 1
        started.set()
        time.sleep(0.2)
        return {"x": x}

    with patch.object(cache_mod.HybridCache, "_set_in_db"), \
         patch.object(cache_mod.HybridCache, "_get_from_db", return_value=None):
        t = threading.Thread(target=fn, args=(1,))
        t.start()
        started.wait(5)
        assert fn(1) == {"x": 1}  # waits for the in-flight call, then hits
        t.join(5)

    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# Stale-while-revalidate (Phase 52): an entry past its 60-min TTL but under a
# day old is served at once and refreshed in the background.
# ---------------------------------------------------------------------------

HOUR = 3600


def _stale_db(value, age_sec):
    """Patch HybridCache._read_db to return one row of the given age."""
    from backend import cache as cache_mod
    return patch.object(cache_mod.HybridCache, "_read_db",
                        return_value=(value, time.time() - age_sec))


def test_async_stale_entry_served_then_refreshed():
    import asyncio
    from backend import cache as cache_mod

    calls = {"n": 0}
    stale_hits = []

    async def main():
        gate = asyncio.Event()

        @cache_mod.async_cached("test_swr_async")
        async def fn(x):
            calls["n"] += 1
            await gate.wait()
            return {"x": x, "fresh": True}

        cache_mod.start_fetch_log(on_stale=stale_hits.append)
        t = time.perf_counter()
        first = await fn(1)
        elapsed = time.perf_counter() - t
        # A second caller while the refresh is still in flight also gets the
        # stale value without waiting, and does not start another refresh.
        second = await fn(1)
        oldest = cache_mod.oldest_fetch()
        gate.set()
        await asyncio.gather(*cache_mod._refresh_tasks)
        third = await fn(1)
        return first, second, third, elapsed, oldest

    with _stale_db({"x": 1, "fresh": False}, 2 * HOUR),          patch.object(cache_mod.HybridCache, "_set_in_db") as set_db:
        first, second, third, elapsed, oldest = asyncio.run(main())

    assert first == second == {"x": 1, "fresh": False}
    assert elapsed < 0.5
    assert third == {"x": 1, "fresh": True}
    assert calls["n"] == 1
    set_db.assert_called_once()
    # The response's fetch time is the stale entry's, not "now".
    assert abs(oldest - (time.time() - 2 * HOUR)) < 10
    assert len(stale_hits) == 2 and abs(stale_hits[0] - (time.time() - 2 * HOUR)) < 10


def test_sync_stale_entry_served_then_refreshed():
    import threading
    from backend import cache as cache_mod

    gate = threading.Event()
    calls = {"n": 0}

    @cache_mod.cached("test_swr_sync")
    def fn():
        calls["n"] += 1
        gate.wait(5)
        return {"fresh": True}

    with _stale_db({"fresh": False}, 3 * HOUR), \
         patch.object(cache_mod.HybridCache, "_set_in_db"):
        assert fn() == {"fresh": False}
        assert fn() == {"fresh": False}
        gate.set()
        for t in list(cache_mod._refresh_threads):
            t.join(5)
        assert fn() == {"fresh": True}

    assert calls["n"] == 1


def test_result_built_from_stale_input_is_not_cached_as_fresh():
    """An outer cached value computed while an inner input is being refreshed
    is itself stale: it is served (dated by the inner's fetch time) and
    rebuilt once the inner refresh has landed, not held for a full TTL."""
    import asyncio
    from backend import cache as cache_mod

    inner_calls = {"n": 0}
    outer_calls = {"n": 0}
    old = time.time() - 2 * HOUR

    def read_db(self, key):
        return ({"v": "old"}, old) if self._name == "test_swr_inner" else None

    @cache_mod.async_cached("test_swr_inner")
    async def inner():
        inner_calls["n"] += 1
        return {"v": "new"}

    @cache_mod.async_cached("test_swr_outer")
    async def outer():
        outer_calls["n"] += 1
        return {"inner": (await inner())["v"]}

    stale_hits = []

    async def main():
        cache_mod.start_fetch_log(on_stale=stale_hits.append)
        first = await outer()
        first_fetch = cache_mod.oldest_fetch()
        second = await outer()           # held as stale: not recomputed yet
        await asyncio.gather(*cache_mod._refresh_tasks)
        cache_mod._stale[("test_swr_outer", ())].retry_at = 0  # retry window elapsed
        await outer()                    # schedules the rebuild
        await asyncio.gather(*cache_mod._refresh_tasks)
        cache_mod.start_fetch_log()
        last = await outer()
        return first, second, last, first_fetch

    with patch.object(cache_mod.HybridCache, "_read_db", read_db), \
         patch.object(cache_mod.HybridCache, "_set_in_db"):
        first, second, last, first_fetch = asyncio.run(main())

    assert first == second == {"inner": "old"}
    assert abs(first_fetch - old) < 5
    assert stale_hits  # the response that used stale input is flagged
    assert last == {"inner": "new"}
    assert outer_calls["n"] == 2 and inner_calls["n"] == 1
    assert ("test_swr_outer", ()) not in cache_mod._stale
