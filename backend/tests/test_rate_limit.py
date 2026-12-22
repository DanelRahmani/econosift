"""Per-source token bucket + circuit breaker (Phase 65, item 4)."""
import pytest
from yfinance.exceptions import YFRateLimitError

from backend import rate_limit as rl


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept += s
        self.t += s


def _guard(clock, **kw):
    return rl.SourceGuard("test", rate=2.0, burst=4, clock=clock.now, sleep=clock.sleep, **kw)


def test_bucket_allows_burst_then_throttles_to_rate():
    c = FakeClock()
    g = _guard(c)
    for _ in range(4):
        g.call(lambda: None)
    assert c.slept == 0
    for _ in range(4):
        g.call(lambda: None)
    assert c.slept == pytest.approx(2.0, abs=0.01)  # 4 more at 2/s
    assert g.status()["requests"] == 8


def test_429_opens_circuit_with_exponential_cooldown():
    c = FakeClock()
    g = _guard(c)

    def limited():
        raise YFRateLimitError()

    with pytest.raises(YFRateLimitError):
        g.call(limited)
    assert g.status()["state"] == "open"
    first = g.status()["openForSeconds"]

    calls = []
    with pytest.raises(YFRateLimitError):  # fails fast, never reaches the source
        g.call(lambda: calls.append(1))
    assert calls == []

    c.t += first + 1
    with pytest.raises(YFRateLimitError):
        g.call(limited)
    assert g.status()["openForSeconds"] == pytest.approx(first * 2, abs=1)
