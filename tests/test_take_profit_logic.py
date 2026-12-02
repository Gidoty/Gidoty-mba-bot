"""The take-profit layer's pure decisions (docs/safety/take_profit_management.md, take_profit.py): modes by trade kind, config validation, targets, quantity plan under the exchange minimums, triggers,
stop levels and the split of funding. PROVES the arithmetic and the gates. DOES NOT PROVE anything about the exchange (see test_take_profit_live.py, which uses the fake exchange)."""
from __future__ import annotations

import json

import pytest

from mba_bot import take_profit as tp

CFG5 = tp.PRESETS["example_five_step"]


# ------------------------------------------------------------------------------------------------ modes and kinds
@pytest.mark.parametrize(
    "mode,live_enabled,kind,expected",
    [
        ("off", True, "live", "none"), ("off", True, "paper", "none"), ("off", True, "demo", "none"),
        ("observe", True, "live", "observe"), ("observe", True, "paper", "observe"), ("observe", True, "demo", "observe"),
        ("paper", True, "live", "observe"), ("paper", False, "live", "observe"), ("paper", False, "paper", "execute"), ("paper", False, "demo", "execute"),
        ("live", False, "live", "observe"), ("live", True, "live", "execute"), ("live", False, "paper", "execute"), ("live", False, "demo", "execute"),
    ],
)
def test_mode_by_trade_kind(mode, live_enabled, kind, expected):
    assert tp.mode_for(mode, live_enabled, kind) == expected


@pytest.mark.parametrize("mode", ["", "OFF", "on", "true", "1", "Live ", None, "paper2"])
def test_an_unknown_mode_does_nothing_for_every_kind(mode):
    for kind in ("live", "paper", "demo"):
        assert tp.mode_for(mode, True, kind) == "none"


@pytest.mark.parametrize("kind", ["", "Live", "real", None])
def test_an_unknown_kind_does_nothing(kind):
    assert tp.mode_for("live", True, kind) == "none"


@pytest.mark.parametrize("flag", [1, "true", "yes", None, 0])
def test_the_live_switch_must_be_exactly_true(flag):
    assert tp.mode_for("live", flag, "live") == "observe"


def test_kind_of():
    assert tp.kind_of(is_paper=True, is_demo=False) == "paper"
    assert tp.kind_of(is_paper=True, is_demo=True) == "paper"
    assert tp.kind_of(is_paper=False, is_demo=True) == "demo"
    assert tp.kind_of(is_paper=False, is_demo=False) == "live"


# ------------------------------------------------------------------------------------------------ validation
def good(**kw):
    base = {"target_kind": "r", "levels": [{"target": 1, "close_pct": 30, "stop_action": "breakeven"}, {"target": 2, "close_pct": 30, "stop_action": "previous_level"}, {"target": 3, "close_pct": 0, "stop_action": "trail"}]}
    base.update(kw)
    return base


def test_a_good_config_is_accepted_and_the_last_level_is_stored_as_rest():
    cfg = tp.validate_config(good())
    assert [l.target for l in cfg.levels] == [1.0, 2.0, 3.0] and cfg.levels[-1].close_pct == 0.0 and cfg.trail_atr == 2.0 and cfg.trail_floor_r == 0.5
    assert tp.validate_config(good(levels=[{"target": 1, "close_pct": 50}, {"target": 2, "close_pct": 99}])).levels[-1].close_pct == 0.0  # the last level's close_pct is ignored


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [{"target": 1}] * 6,
        [{"target": 2, "close_pct": 10}, {"target": 2, "close_pct": 10}],       # not strictly increasing
        [{"target": 2, "close_pct": 10}, {"target": 1.5, "close_pct": 10}],
        [{"target": 0.05, "close_pct": 10}],                                     # below the bound
        [{"target": 51, "close_pct": 10}],                                       # above the bound
        [{"target": 1, "close_pct": -1}, {"target": 2}],
        [{"target": 1, "close_pct": 101}, {"target": 2}],
        [{"target": 1, "close_pct": 60}, {"target": 2, "close_pct": 50}, {"target": 3}],  # closed percentages above 100 (all but the last)
        [{"target": float("nan"), "close_pct": 10}],
        [{"target": float("inf"), "close_pct": 10}],
        [{"target": True, "close_pct": 10}],
        [{"target": "1", "close_pct": 10}],
        [{"target": 1, "close_pct": 10, "stop_action": "market"}],
        [{"target": 1, "close_pct": 10, "colour": "red"}],
        ["x"],
    ],
)
def test_bad_levels_are_refused(bad):
    with pytest.raises(tp.ConfigError):
        tp.validate_config({"target_kind": "r", "levels": bad})


@pytest.mark.parametrize("extra", [{"target_kind": "ticks"}, {"trail_atr": 0.4}, {"trail_atr": 21}, {"trail_floor_r": -0.1}, {"trail_floor_r": 11}, {"trail_atr": float("nan")}, {"colour": 1}])
def test_bad_top_level_fields_are_refused(extra):
    with pytest.raises(tp.ConfigError):
        tp.validate_config(good(**extra))


def test_the_closed_percentages_may_sum_to_exactly_100():
    tp.validate_config({"levels": [{"target": 1, "close_pct": 60}, {"target": 2, "close_pct": 40}, {"target": 3}]})


def test_percent_targets_use_their_own_bounds():
    tp.validate_config({"target_kind": "pct", "levels": [{"target": 0.5, "close_pct": 10}, {"target": 150}]})
    with pytest.raises(tp.ConfigError):
        tp.validate_config({"target_kind": "pct", "levels": [{"target": 0.05, "close_pct": 10}]})
    with pytest.raises(tp.ConfigError):
        tp.validate_config({"target_kind": "pct", "levels": [{"target": 201, "close_pct": 10}]})


def test_parse_config_json_round_trip_and_bad_json():
    cfg = tp.validate_config(good())
    assert tp.parse_config(cfg.to_json()) == cfg
    for text in (None, "", "{", "[1]", "null", json.dumps({"levels": "x"})):
        with pytest.raises(tp.ConfigError):
            tp.parse_config(text)


def test_the_presets_are_valid_and_the_example_matches_the_note():
    assert set(tp.PRESETS) == {"example_five_step", "example_three_step", "example_two_step", "example_protect_only", "full_close_1r"}
    five = tp.PRESETS["example_five_step"]
    assert [(l.target, l.close_pct) for l in five.levels] == [(1, 30), (2, 25), (3, 20), (4, 15), (5, 0)]
    assert [l.stop_action for l in five.levels] == ["breakeven", "previous_level", "previous_level", "previous_level", "previous_level"]
    assert tp.preset("nope") is None and tp.preset("") is None and tp.preset(" example_three_step ") is tp.PRESETS["example_three_step"]


# ------------------------------------------------------------------------------------------------ targets
def test_target_prices_for_a_long_and_a_short_in_r():
    assert tp.risk_distance(100.0, 90.0) == 10.0 and tp.risk_distance(100.0, 110.0) == 10.0
    assert tp.risk_distance(100.0, None) is None and tp.risk_distance(100.0, 100.0) is None and tp.risk_distance(0.0, 5.0) is None
    assert [tp.target_price("long", 100.0, 10.0, CFG5, l) for l in CFG5.levels] == [110.0, 120.0, 130.0, 140.0, 150.0]
    assert [tp.target_price("short", 100.0, 10.0, CFG5, l) for l in CFG5.levels] == [90.0, 80.0, 70.0, 60.0, 50.0]
    assert tp.target_price("long", 100.0, None, CFG5, CFG5.levels[0]) is None


def test_target_prices_in_percent_need_no_r():
    cfg = tp.validate_config({"target_kind": "pct", "levels": [{"target": 1.5, "close_pct": 50}, {"target": 3}]})
    assert tp.target_price("long", 200.0, None, cfg, cfg.levels[0]) == pytest.approx(203.0)
    assert tp.target_price("short", 200.0, None, cfg, cfg.levels[1]) == pytest.approx(194.0)


# ------------------------------------------------------------------------------------------------ quantities and minimums
def plan(original, cfg=CFG5, prices=(110, 120, 130, 140, 150), step=0.001, min_qty=0.001, min_notional=5.0):
    return tp.plan_quantities(original, cfg, list(prices), step=step, min_qty=min_qty, min_notional=min_notional)


def test_quantities_follow_the_percentages_of_the_original_rounded_down():
    p = plan(1.0)
    assert [(x.level, x.qty, x.state) for x in p] == [(1, 0.3, "pending"), (2, 0.25, "pending"), (3, 0.2, "pending"), (4, 0.15, "pending"), (5, 0.0, "pending")]
    p = plan(0.212, min_notional=None)
    assert [x.qty for x in p[:4]] == [0.063, 0.053, 0.042, 0.031]  # 30%, 25%, 20%, 15% of 0.212 floored to 0.001


def test_a_level_below_the_minimum_quantity_is_merged_into_the_next_level():
    p = plan(0.005, min_qty=0.002, min_notional=None)  # 30% = 0.001 < 0.002 -> merged; 25% = 0.001 + 0.001 carried = 0.002 -> placed
    assert p[0].state == "merged" and p[0].reason == "below_minimum" and p[0].qty == 0.0
    assert p[1].state == "pending" and p[1].qty == pytest.approx(0.002)


def test_merging_carries_through_several_levels_and_the_last_level_never_merges():
    p = plan(0.003, min_qty=0.05, min_notional=None)
    assert [x.state for x in p] == ["merged", "merged", "merged", "merged", "pending"] and p[4].qty == 0.0


def test_a_level_below_the_minimum_notional_is_merged():
    p = plan(0.1, prices=(10, 20, 30, 40, 50), min_notional=5.0)  # 30% = 0.03 * 10 = 0.3 < 5 -> merged; 0.055*20 = 1.1 < 5 -> merged; 0.075 * 30 = 2.25 -> merged ...
    assert p[0].state == "merged"
    assert p[0].qty == 0.0
    big = plan(100.0, prices=(10, 20, 30, 40, 50), min_notional=5.0)
    assert all(x.state == "pending" for x in big)


def test_a_protection_only_level_has_no_quantity():
    p = plan(1.0, cfg=tp.PRESETS["example_protect_only"], prices=(110, 120, 130, 600))
    assert [(x.qty, x.reason) for x in p] == [(0.0, "protect_only"), (0.0, "protect_only"), (0.0, "protect_only"), (0.0, None)]


def test_the_remainder_rule():
    assert tp.remainder_too_small(0.0004, 100.0, min_qty=0.001, min_notional=5.0) is True
    assert tp.remainder_too_small(0.001, 100.0, min_qty=0.001, min_notional=5.0) is True    # 0.1 USDT notional < 5: too small
    assert tp.remainder_too_small(0.1, 100.0, min_qty=0.001, min_notional=5.0) is False
    assert tp.remainder_too_small(0.05, 100.0, min_qty=0.001, min_notional=5.0) is False    # exactly 5.0 is fine
    assert tp.remainder_too_small(0.0499, 100.0, min_qty=0.001, min_notional=5.0) is True
    assert tp.remainder_too_small(0.0, 100.0, min_qty=0.001, min_notional=5.0) is False     # nothing left is not "too small": it is a full close already
    assert tp.remainder_too_small(0.01, 100.0, min_qty=0.001, min_notional=None) is False


def test_the_partial_quantity_is_never_more_than_the_bot_holds_or_the_exchange_holds():
    assert tp.partial_quantity(planned=0.063, expected_remaining=0.212, position=0.212, step=0.001) == pytest.approx(0.063)
    assert tp.partial_quantity(planned=0.063, expected_remaining=0.05, position=0.212, step=0.001) == pytest.approx(0.05)
    assert tp.partial_quantity(planned=0.063, expected_remaining=0.212, position=0.04, step=0.001) == pytest.approx(0.04)
    assert tp.partial_quantity(planned=0.0639, expected_remaining=0.212, position=0.212, step=0.001) == pytest.approx(0.063)
    assert tp.partial_quantity(planned=0.063, expected_remaining=0.212, position=0.0, step=0.001) == 0.0
    assert tp.partial_quantity(planned=-1.0, expected_remaining=0.212, position=0.2, step=0.001) == 0.0


# ------------------------------------------------------------------------------------------------ triggers
def test_a_level_is_reached_when_the_price_is_at_or_beyond_the_target():
    assert tp.level_reached("long", price=110.0, peak=110.0, target=110.0, floor_price=100.5) == (True, False)
    assert tp.level_reached("long", price=109.99, peak=109.99, target=110.0, floor_price=100.5) == (False, False)
    assert tp.level_reached("short", price=90.0, peak=90.0, target=90.0, floor_price=99.5) == (True, False)
    assert tp.level_reached("short", price=90.01, peak=90.01, target=90.0, floor_price=99.5) == (False, False)


def test_a_spike_between_rounds_counts_only_while_the_price_is_still_a_net_gain():
    assert tp.level_reached("long", price=105.0, peak=111.0, target=110.0, floor_price=100.5) == (True, True)
    assert tp.level_reached("long", price=100.5, peak=111.0, target=110.0, floor_price=100.5) == (False, False)   # exactly at the floor is not beyond it
    assert tp.level_reached("long", price=100.0, peak=111.0, target=110.0, floor_price=100.5) == (False, False)
    assert tp.level_reached("short", price=95.0, peak=89.0, target=90.0, floor_price=99.5) == (True, True)
    assert tp.level_reached("short", price=99.6, peak=89.0, target=90.0, floor_price=99.5) == (False, False)
    assert tp.level_reached("long", price=105.0, peak=None, target=110.0, floor_price=100.5) == (False, False)
    assert tp.level_reached("long", price=105.0, peak=109.0, target=110.0, floor_price=100.5) == (False, False)  # the best price never reached it
    assert tp.level_reached("long", price=0.0, peak=111.0, target=110.0, floor_price=100.5) == (False, False)


# ------------------------------------------------------------------------------------------------ stop levels
def stop(action, index, side="long", peak=125.0, atr=2.0, cfg=CFG5, buffer=0.4):
    targets = [110.0, 120.0, 130.0, 140.0, 150.0] if side == "long" else [90.0, 80.0, 70.0, 60.0, 50.0]
    return tp.stop_level(side, action, index=index, targets=targets, entry=100.0, buffer=buffer, peak=peak, atr=atr, r=10.0, cfg=cfg)


def test_breakeven_is_the_entry_plus_the_buffer_on_the_profit_side():
    assert stop("breakeven", 1) == pytest.approx(100.4)
    assert stop("breakeven", 1, side="short") == pytest.approx(99.6)
    assert stop("breakeven", 1, buffer=-5.0) == pytest.approx(100.0)  # a negative buffer is never used


def test_previous_level_ratchets_to_the_previous_target_and_breakeven_for_the_first_level():
    assert stop("previous_level", 1) == pytest.approx(100.4)
    assert stop("previous_level", 2) == 110.0 and stop("previous_level", 3) == 120.0 and stop("previous_level", 5) == 140.0
    assert stop("previous_level", 3, side="short") == 80.0


def test_the_trail_uses_the_larger_of_the_atr_distance_and_the_floor():
    cfg = tp.validate_config({"levels": [{"target": 1, "close_pct": 0}], "trail_atr": 2.0, "trail_floor_r": 0.5})
    assert stop("trail", 1, peak=125.0, atr=2.0, cfg=cfg) == pytest.approx(125.0 - 5.0)   # floor 0.5 R = 5 > 2 ATR = 4
    assert stop("trail", 1, peak=125.0, atr=4.0, cfg=cfg) == pytest.approx(125.0 - 8.0)   # 2 ATR = 8 > 5
    assert stop("trail", 1, side="short", peak=75.0, atr=4.0, cfg=cfg) == pytest.approx(75.0 + 8.0)
    assert stop("trail", 1, peak=125.0, atr=None, cfg=cfg) == pytest.approx(120.0)        # no ATR: the floor alone
    assert stop("trail", 1, peak=None, atr=2.0, cfg=cfg) is None
    flat = tp.validate_config({"levels": [{"target": 1, "close_pct": 0}], "trail_floor_r": 0.0})
    assert tp.stop_level("long", "trail", index=1, targets=[110.0], entry=100.0, buffer=0.0, peak=120.0, atr=None, r=None, cfg=flat) is None  # no distance at all: no action


def test_none_and_unknown_actions_do_nothing():
    assert stop("none", 1) is None and stop("bogus", 1) is None


# ------------------------------------------------------------------------------------------------ records
def test_funding_is_shared_by_quantity_and_the_final_close_takes_the_rest():
    a1, mark = tp.allocate_funding(-0.30, 0.0, 1.0, 0.3)            # 0.30 paid so far on 1.0; the 0.3 part's share is 30 percent
    assert a1 == pytest.approx(-0.09) and mark == -0.30
    a2, mark = tp.allocate_funding(-0.50, mark, 0.7, 0.2)           # 0.20 more accrued on the 0.7 that was open
    assert a2 == pytest.approx(-0.2 * 0.2 / 0.7) and mark == -0.50
    remainder = -0.50 - (a1 + a2)
    assert a1 + a2 + remainder == pytest.approx(-0.50)               # parts and remainder add up to the whole


def test_funding_that_could_not_be_read_is_never_guessed():
    assert tp.allocate_funding(None, 0.0, 1.0, 0.3) == (None, 0.0)
    assert tp.allocate_funding(-1.0, 0.0, 0.0, 0.3) == (None, 0.0)
    assert tp.allocate_funding(-1.0, None, 1.0, 5.0)[0] == pytest.approx(-1.0)  # a part can never take more than all that accrued


def test_part_result_needs_both_the_fee_and_the_funding_for_a_net():
    assert tp.part_result("long", 100.0, 110.0, 0.5, 0.01, -0.02) == (pytest.approx(5.0), pytest.approx(5.0 - 0.01 - 0.02))
    assert tp.part_result("short", 100.0, 90.0, 0.5, 0.01, 0.02) == (pytest.approx(5.0), pytest.approx(5.0 - 0.01 + 0.02))
    assert tp.part_result("long", 100.0, 110.0, 0.5, None, 0.0) == (pytest.approx(5.0), None)
    assert tp.part_result("long", 100.0, 110.0, 0.5, 0.01, None) == (pytest.approx(5.0), None)


def test_the_journal_line_has_no_customer_data_and_a_short_trade_code():
    line = tp.journal_line(mode="observe", kind="live", trade="0123456789abcdef", level=2, what="would_close", qty=0.25, price=123.456789012)
    assert line == "take_profit mode=observe kind=live trade=01234567 level=2 what=would_close qty=0.25 price=123.45679"
