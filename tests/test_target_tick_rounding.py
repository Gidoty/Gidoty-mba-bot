"""The exchange-held target is exactly 1R from entry on the tick grid: float noise in R must not move it one tick too far.

PROVES: the planned trigger (exchange_target.planned_trigger -> venue.round_target) for eight arithmetic examples (inputs and expected values below are float arithmetic examples, not trades); a value that is a whole number of ticks up to float noise is
that tick; a value genuinely between ticks still rounds in the old direction (long up, short down); ticks 0.01, 0.001, 0.1 and 1 return exact multiples; 1500 pseudo-random price and tick pairs; the stop rounding is unchanged.
DOES NOT PROVE: anything about Binance, or about quantity rounding (not changed here)."""
from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from mba_bot import exchange_target
from mba_bot.venue import FuturesVenue, ceil_to_step, floor_to_step, snap_to_step


def venue(tick=0.01):
    v = object.__new__(FuturesVenue)
    v.rules = SimpleNamespace(tick=tick)
    return v


def planned(side, fill, stop, tick=0.01):
    trade = SimpleNamespace(entry_price=fill, initial_stop_price=stop, side=side)
    return exchange_target.planned_trigger(venue(tick), trade)


EXAMPLES = [
    ("long", 501.74, 496.77, 506.71),
    ("short", 555.67, 562.85, 548.49),
    ("short", 559.43, 560.0, 558.86),
    ("long", 560.34, 558.34, 562.34),
    ("short", 543.76, 552.27, 535.25),
    ("long", 509.07, 506.42, 511.72),
    ("long", 561.42, 558.57, 564.27),
    ("long", 506.55, 501.49, 511.61),
]


@pytest.mark.parametrize("side,fill,stop,expected", EXAMPLES)
def test_the_planned_target_is_exactly_one_r_on_the_tick_grid(side, fill, stop, expected):
    assert planned(side, fill, stop) == expected


def test_the_two_documented_noise_cases_really_carry_noise():
    assert abs(501.74 - 496.77) != 4.97 and 501.74 + abs(501.74 - 496.77) != 506.71  # why the examples fail without the strip
    assert ceil_to_step(506.71000000000004, 0.01) == 506.72 and floor_to_step(548.4899999999999, 0.01) == 548.48  # the old helpers, unchanged


def test_a_value_genuinely_between_ticks_still_rounds_in_the_old_direction():
    v = venue()
    assert v.round_target(506.7101, side="long") == 506.72
    assert v.round_target(548.4899, side="short") == 548.48
    assert v.round_target(109.991, side="long") == pytest.approx(110.00) and v.round_target(90.009, side="short") == pytest.approx(90.00)


@pytest.mark.parametrize("tick", [0.01, 0.001, 0.1, 1.0])
def test_exact_tick_multiples_return_themselves(tick):
    v = venue(tick)
    for n in (1, 7, 123, 50671, 999999):
        price = float(__import__("decimal").Decimal(n) * __import__("decimal").Decimal(str(tick)))
        assert v.round_target(price, side="long") == price and v.round_target(price, side="short") == price


def test_a_thousand_pseudo_random_multiples_computed_in_floats_return_that_multiple():
    from decimal import Decimal

    rng = random.Random(20260704)
    ticks = [0.01, 0.001, 0.1, 1.0, 0.0001, 0.05, 0.5]
    for i in range(1500):
        tick = rng.choice(ticks)
        n = rng.randint(1, 5_000_000)
        want = float(Decimal(n) * Decimal(str(tick)))
        noisy = n * tick  # float arithmetic: often carries noise
        if i % 3 == 0:
            noisy = n * tick + rng.choice([1, -1]) * 4e-15 * max(1.0, abs(n * tick))  # a few ulps either way
        v = venue(tick)
        assert v.round_target(noisy, side="long") == want, (n, tick, noisy)
        assert v.round_target(noisy, side="short") == want, (n, tick, noisy)


def test_snap_refuses_a_value_between_ticks_and_a_bad_step():
    assert snap_to_step(506.7101, 0.01) is None and snap_to_step(1.0, 0) is None
    assert snap_to_step(506.71000000000004, 0.01) == 506.71


def test_the_stop_rounding_is_unchanged():
    v = venue()
    assert v.round_stop(496.77000000000004, side="long") == ceil_to_step(496.77000000000004, 0.01)
    assert v.round_stop(562.8499999999999, side="short") == floor_to_step(562.8499999999999, 0.01)
    assert v.round_stop(496.771, side="long") == 496.78 and v.round_stop(562.849, side="short") == 562.84
