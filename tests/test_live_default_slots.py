"""Live multi-position as a bot-wide feature (docs/safety/live_multi_position.md, "owner decisions"): one default slot count for every account (LIVE_DEFAULT_SLOTS) and an open-risk cap that grows with
the account's own risk. Percent of capital and percent of risk only: no balance appears here.

PROVES: the default applies only when an account's own setting is empty and the switch is on; an account's own setting still wins; Auto Select keeps one slot; the switch off keeps one slot whatever the
default says; every reader of the slot count goes through live_multi.slots_for; the cap is max(LIVE_TOTAL_RISK_CAP_PCT, risk x slots) capped at 100, for 2 percent x 3 slots = 6 and 1 percent x 3 = 3, and
the bot enforces exactly that. DOES NOT PROVE what Binance does with several positions or stops (see ops/testnet/check_multi_position.py)."""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers_live import all_trades, make_settings, new_account, run_cycle
from test_live_donchian import db  # noqa: F401  (db is the fixture)
from test_live_multi import decisions, live_pairs_of, multi_settings, rig

from mba_bot import live_multi
from mba_bot.config import load_settings
from mba_bot.db import session_scope
from mba_bot.models import TradingAccount

SRC = Path(__file__).resolve().parents[1] / "src" / "mba_bot"
_n = iter(range(1, 9999))


def account(settings, *, slots=None, pairs="ETH/USDT,BNB/USDT", risk=0.5, selection="manual", capital=5000.0):
    aid = new_account(settings, market_type="futures", email=f"ds{next(_n)}@example.com", allocated_capital=capital)
    with session_scope() as s:
        a = s.get(TradingAccount, aid)
        a.live_slots, a.pair_list, a.risk_pct, a.pair_selection_mode = slots, pairs, risk, selection
    return aid


# ------------------------------------------------------------------------------------------------ the default
def test_the_setting_is_read_and_clamped_and_defaults_to_one(monkeypatch):
    monkeypatch.delenv("LIVE_DEFAULT_SLOTS", raising=False)
    assert load_settings().live_default_slots == 1
    for raw, want in [("3", 3), ("2", 2), ("0", 1), ("-4", 1), ("9", 3), ("abc", 1), ("", 1)]:
        monkeypatch.setenv("LIVE_DEFAULT_SLOTS", raw)
        assert load_settings().live_default_slots == want, raw
    from mba_bot.config import Settings

    assert Settings.__dataclass_fields__["live_default_slots"].default == 1  # the dataclass default too


def test_the_default_applies_only_to_an_empty_setting_and_only_with_the_switch_on():
    on3 = SimpleNamespace(live_multi_position=True, live_default_slots=3)
    off3 = SimpleNamespace(live_multi_position=False, live_default_slots=3)
    empty = SimpleNamespace(live_slots=None, pair_selection_mode="manual")
    own1 = SimpleNamespace(live_slots=1, pair_selection_mode="manual")
    own2 = SimpleNamespace(live_slots=2, pair_selection_mode="manual")
    auto = SimpleNamespace(live_slots=None, pair_selection_mode="auto")
    assert live_multi.slots_for(empty, on3) == 3 and live_multi.slots_for(own1, on3) == 1 and live_multi.slots_for(own2, on3) == 2   # an account's own setting wins
    assert live_multi.slots_for(auto, on3) == 1                                                                                       # Auto Select trades one pair at a time
    assert live_multi.slots_for(empty, off3) == 1 and live_multi.slots_for(own2, off3) == 1                                           # the switch off: one slot, as today
    assert live_multi.slots_for(empty, SimpleNamespace(live_multi_position=True, live_default_slots=1)) == 1                          # the shipped default
    assert live_multi.slot_cap(None, switch_on=True) == 1 and live_multi.slot_cap("2", switch_on=True, default=3) == 1 and live_multi.slot_cap(True, switch_on=True, default=3) == 1
    assert live_multi.default_slots(SimpleNamespace(live_default_slots=7)) == 3 and live_multi.default_slots(SimpleNamespace(live_default_slots="x")) == 1


def test_two_accounts_with_empty_settings_get_the_same_slots_whatever_their_history(db, monkeypatch):
    settings = multi_settings(live_default_slots=3)
    rig(monkeypatch, settings)
    a, b = account(settings), account(settings, risk=1.5)
    run_cycle(a, settings)
    run_cycle(a, settings)
    run_cycle(a, settings)   # a now holds three trades
    with session_scope() as s:
        accs = [s.get(TradingAccount, x) for x in (a, b)]
        assert [live_multi.slots_for(x, settings) for x in accs] == [3, 3]


def test_an_account_with_an_empty_slot_setting_trades_up_to_three_pairs_under_the_default(db, monkeypatch):
    settings = multi_settings(live_default_slots=3)
    rig(monkeypatch, settings)
    aid = account(settings)
    for _ in range(4):
        run_cycle(aid, settings)
    assert live_pairs_of(aid) == ["BNB/USDT", "BTC/USDT", "ETH/USDT"]


def test_with_the_shipped_default_an_empty_account_still_holds_one_trade(db, monkeypatch):
    settings = multi_settings()   # LIVE_DEFAULT_SLOTS not set: 1
    rig(monkeypatch, settings)
    aid = account(settings)
    for _ in range(3):
        run_cycle(aid, settings)
    assert live_pairs_of(aid) == ["BTC/USDT"]


def test_an_accounts_own_slot_setting_beats_the_default(db, monkeypatch):
    settings = multi_settings(live_default_slots=3)
    rig(monkeypatch, settings)
    aid = account(settings, slots=2)
    for _ in range(4):
        run_cycle(aid, settings)
    assert len(live_pairs_of(aid)) == 2


def test_the_switch_off_keeps_one_slot_whatever_the_default_says(db, monkeypatch):
    settings = multi_settings(live_default_slots=3, live_multi_position=False)
    rig(monkeypatch, settings)
    aid = account(settings)
    for _ in range(3):
        run_cycle(aid, settings)
    assert live_pairs_of(aid) == ["BTC/USDT"]


def test_no_reader_decides_the_slot_count_from_the_raw_column_except_the_helper_and_the_save_checks():
    allowed = {"live_multi.py", "models.py", "schemas.py"}
    bad = []
    for path in SRC.rglob("*.py"):
        if path.name in allowed:
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"slot_cap\([^)]*live_slots", line) or re.search(r"slot_cap\(\s*(account|acct|a)\.live_slots", line):
                bad.append(f"{path.name}:{n}: {line.strip()[:110]}")
    assert bad == [], bad


# ------------------------------------------------------------------------------------------------ the cap
@pytest.mark.parametrize("base,risk,slots,want", [(3.0, 2.0, 3, 6.0), (3.0, 1.0, 3, 3.0), (3.0, 0.5, 3, 3.0), (3.0, 40.0, 3, 100.0), (0.0, 2.0, 3, 0.0), (3.0, None, 3, 3.0),
                                                  (3.0, 2.0, 1, 3.0), (3.0, 2.0, 2, 4.0), (-1.0, 2.0, 3, 0.0), (3.0, float("nan"), 3, 3.0)])
def test_the_cap_is_the_larger_of_the_setting_and_risk_times_slots_never_above_100(base, risk, slots, want):
    assert live_multi.open_risk_cap_pct(base, risk, slots) == pytest.approx(want)


def test_the_cap_of_an_account_uses_its_own_risk_and_its_effective_slots():
    st = SimpleNamespace(live_multi_position=True, live_default_slots=3, live_total_risk_cap_pct=3.0)
    two = SimpleNamespace(live_slots=None, pair_selection_mode="manual", risk_pct=2.0)
    one = SimpleNamespace(live_slots=None, pair_selection_mode="manual", risk_pct=1.0)
    own = SimpleNamespace(live_slots=2, pair_selection_mode="manual", risk_pct=2.0)
    assert live_multi.account_open_risk_cap_pct(two, st) == pytest.approx(6.0) and live_multi.account_open_risk_cap_pct(one, st) == pytest.approx(3.0) and live_multi.account_open_risk_cap_pct(own, st) == pytest.approx(4.0)


def test_the_bot_allows_three_trades_at_two_percent_risk_where_the_fixed_cap_would_have_refused_the_second(db, monkeypatch):
    settings = multi_settings(live_default_slots=3, live_total_risk_cap_pct=3.0)
    rig(monkeypatch, settings)
    aid = account(settings, risk=2.0)   # each trade risks 2 percent of capital: two trades are 4 percent, three are 6, the cap is 6
    for _ in range(4):
        run_cycle(aid, settings)
    assert len(live_pairs_of(aid)) == 3 and "live_total_open_risk_cap" not in decisions()


def test_the_bot_refuses_a_trade_that_would_take_the_open_risk_past_the_scaled_cap(db, monkeypatch):
    settings = multi_settings(live_default_slots=3, live_total_risk_cap_pct=3.0)
    rig(monkeypatch, settings)
    aid = account(settings, risk=2.0)
    run_cycle(aid, settings)
    run_cycle(aid, settings)   # two trades at 2 percent: 4 percent open
    with session_scope() as s:
        s.get(TradingAccount, aid).risk_pct = 1.0   # now the cap is max(3, 1 x 3) = 3 percent, below the 4 already open
    run_cycle(aid, settings)
    assert len(live_pairs_of(aid)) == 2 and "live_total_open_risk_cap" in decisions()


def test_the_screens_report_the_same_cap_and_slots_the_bot_enforces():
    from mba_bot import setup_advice as sa

    f = sa.Facts(switch_multi=True, risk_pct_max=40.0, max_notional_multiplier=3.0, futures_max_leverage=5, live_total_risk_cap_pct=3.0, donchian_risk_pct=0.5, rsi_risk_pct=0.5, rsi_live=True,
                 donchian_live=True, daily_limit_now=None, reference_value=None, pair_min_notional={}, default_slots=3)
    acct = SimpleNamespace(market_type="futures", pair="BTC/USDT", risk_pct=2.0, allocated_capital=100.0, live_slots=None, pair_selection_mode="manual", max_leverage=5, pair_list="ETH/USDT,SOL/USDT",
                           extra_strategies=None, daily_loss_limit_usd=None)
    ids = {n["id"] for n in sa.advise(acct, f)}
    assert "slots_pairs" not in ids   # three slots from the default and three pairs: nothing to warn about
    acct2 = dataclasses.replace(f, default_slots=1)
    assert "slots_capital" not in {n["id"] for n in sa.advise(acct, acct2)}   # one slot: no second-trade notes


# ------------------------------------------------------------------------------------------------ the portfolio guard reads the slot count through live_multi.slots_for
def _portfolio_refusal(aid, settings):
    """Whether strategy_guards.evaluate (the portfolio and open-risk guard path, a LIVE entry) refuses one more trade for this account right now."""
    from datetime import datetime, timezone

    from mba_bot import strategy_guards as g
    from mba_bot.strategy_guard_rules import R_PORTFOLIO_CAP

    sig = SimpleNamespace(gap_atr=None, atr_pct=None)
    with session_scope() as s:
        hits = g.evaluate(s, s.get(TradingAccount, aid), settings, signal=sig, is_paper=False, now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc), pair="NEW/USDT")
    return [h for h in hits if h.code == R_PORTFOLIO_CAP]


def _add_open_live_trade(aid, i):
    from mba_bot.models import Trade

    with session_scope() as s:
        s.add(Trade(account_id=aid, side="long", is_paper=False, entry_price=100.0, quantity=1.0, stop_loss_price=95.0, status="open", pair=f"P{i}/USDT", live_slot=i, protection_status="protected"))


def _refusals_by_open_count(aid, settings, upto):
    """Ask the guard before each trade is added: {open trades: refused?} for 0..upto open trades."""
    out = {}
    for n_open in range(upto + 1):
        out[n_open] = bool(_portfolio_refusal(aid, settings))
        _add_open_live_trade(aid, n_open)
    return out


def test_with_default_slots_3_and_an_empty_live_slots_the_guard_allows_three_trades_and_refuses_the_fourth(db):
    """The guard must read the slot count through live_multi.slots_for, so an empty live_slots falls back to LIVE_DEFAULT_SLOTS (3 here). A line that read only account.live_slots would give one slot and refuse
    the second trade. 0.5 percent risk keeps the open-risk cap out of the way (4 x 0.5 = 2.0, within MAX_TOTAL_RISK_PCT)."""
    st = make_settings(live_multi_position=True, live_default_slots=3)
    aid = account(st, slots=None, risk=0.5)
    with session_scope() as s:
        assert s.get(TradingAccount, aid).live_slots is None
    assert _refusals_by_open_count(aid, st, 3) == {0: False, 1: False, 2: False, 3: True}   # with 0, 1 and 2 open trades another passes; with 3 open the fourth is refused


def test_with_the_default_of_one_slot_and_an_empty_live_slots_the_second_trade_is_refused(db):
    st = make_settings(live_multi_position=True)   # LIVE_DEFAULT_SLOTS stays at its default, 1
    assert st.live_default_slots == 1
    aid = account(st, slots=None, risk=0.5)
    assert _refusals_by_open_count(aid, st, 1) == {0: False, 1: True}


def test_an_accounts_own_live_slots_still_wins_over_the_default_in_the_guard(db):
    st = make_settings(live_multi_position=True, live_default_slots=3)
    aid = account(st, slots=2, risk=0.5)
    assert _refusals_by_open_count(aid, st, 2) == {0: False, 1: False, 2: True}
