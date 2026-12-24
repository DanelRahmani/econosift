"""Tests for options_engine — Phase 40 (task A2).

Every assertion here is anchored to a closed-form property of Black-Scholes
rather than to output recorded from a previous run. Recorded-output tests only
prove the code still does what it did; they cannot tell you it was ever right.

Conventions this module must respect (see `bs_greeks`):
  * vega is per **1% IV** (raw vega x 0.01)
  * rho is per **1% rate** (raw rho x 0.01)
  * theta is per **calendar day** (annual theta / 365)
`crr_price` is always **American** — early exercise is checked at every node.
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from backend.services.options_engine import (
    bs_greeks,
    bs_price,
    crr_price,
    iv_backsolve,
    mc_option_price,
)

# Reference contract used throughout: at-the-money, 1y, 5% rates, 20% vol.
S, K, T, R, SIGMA = 100.0, 100.0, 1.0, 0.05, 0.20

# Textbook Black-Scholes value for the reference call.
REF_CALL = 10.450583572185565


# ── Black-Scholes price ──────────────────────────────────────────────────────

def test_bs_price_matches_textbook_value():
    assert bs_price(S, K, T, R, SIGMA, "call") == pytest.approx(REF_CALL, abs=1e-9)


def test_put_call_parity():
    """C - P == S - K*exp(-rT). The defining arbitrage relation."""
    call = bs_price(S, K, T, R, SIGMA, "call")
    put = bs_price(S, K, T, R, SIGMA, "put")
    assert call - put == pytest.approx(S - K * math.exp(-R * T), abs=1e-9)


# ── Greeks ───────────────────────────────────────────────────────────────────

def test_delta_numerically_matches_dPrice_dSpot():
    """Delta is dC/dS — verify against a central difference on the price."""
    h = 1e-4
    up = bs_price(S + h, K, T, R, SIGMA, "call")
    dn = bs_price(S - h, K, T, R, SIGMA, "call")
    numeric = (up - dn) / (2 * h)
    assert bs_greeks(S, K, T, R, SIGMA, "call")["delta"] == pytest.approx(numeric, abs=1e-6)


# ── Implied volatility ───────────────────────────────────────────────────────

def test_iv_backsolve_round_trips():
    for true_sigma in (0.10, 0.25, 0.40, 0.85):
        price = bs_price(S, K, T, R, true_sigma, "call")
        assert iv_backsolve(price, S, K, T, R, "call") == pytest.approx(true_sigma, abs=1e-5)


# ── CRR binomial tree (American) ─────────────────────────────────────────────

def test_crr_call_converges_to_black_scholes():
    """An American call on a non-dividend underlying is never exercised early
    (Merton), so the tree must converge to the European Black-Scholes value."""
    assert crr_price(S, K, T, R, SIGMA, "call", steps=2000) == pytest.approx(REF_CALL, abs=1e-2)


# ── Monte Carlo ──────────────────────────────────────────────────────────────

@pytest.fixture
def seeded_rng(monkeypatch):
    """`mc_option_price` calls np.random.default_rng() with no seed argument,
    so determinism has to be imposed from outside rather than by parameter.

    The original factory must be captured before patching — referring to
    `np.random.default_rng` inside the replacement would resolve to the patch
    itself and recurse.
    """
    original = np.random.default_rng
    monkeypatch.setattr(np.random, "default_rng", lambda *a, **k: original(20260822))


def test_mc_converges_to_black_scholes(seeded_rng):
    out = mc_option_price(S, K, T, R, SIGMA, "call", sims=200_000)
    assert out["price"] == pytest.approx(REF_CALL, rel=0.02)


# ── IV30 interpolation ───────────────────────────────────────────────────────
