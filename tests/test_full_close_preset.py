"""The `full_close_1r` take-profit preset (one level at 1 R that closes the whole remaining position) and the audit of the paths it uses (Card N).
PROVES: the preset exists, validates, has one level at 1 R that closes everything, and is NOT the default; on a paper trade and on a demo/live Futures trade (fake exchange, long and short) it sends ONE closing order for
the quantity the exchange still holds and records the trade (status, exit price, result, close reason, exit order id, fees, rows); with a part already taken the result counts that part once; the stop is cancelled and no
resting order is left; a closing order that is refused or only partly filled leaves the trade `closing` with the position still held; what happens after a take-profit close on the SAME still-valid signal for EMA,
Donchian and RSI; the take-profit cooldown facts. DOES NOT PROVE what real Binance does (the closing path has only ever run against the fake exchange): ops/testnet/check_take_profit.py is the real check."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import ccxt
import pytest
from helpers_live import FakeNotifier, live_context, make_settings, new_account, run_cycle
from test_live_donchian import db, resting_stops  # noqa: F401  (db is the fixture)
from test_take_profit_live import BASE, L1, open_trade, row_states, rows, run_round, tp_orders
from test_take_profit_live import the_trade

from mba_bot import lifecycle, take_profit, take_profit_run
from mba_bot.config import load_settings
from mba_bot.db import session_scope
from mba_bot.models import NON_TERMINAL_TRADE_STATUSES, TP_FILLED, TP_PENDING, Trade, TradeTpLevel, TradingAccount

FULL = {"target_kind": "r", "levels": [{"target": 1, "close_pct": 0, "stop_action": "none"}]}
HALF_THEN_FULL = {"target_kind": "r", "levels": [{"target": 0.5, "close_pct": 30, "stop_action": "none"}, {"target": 1, "close_pct": 0, "stop_action": "none"}]}
L_HALF = 90.0 + 0.5 * 47.0  # 113.5: the first level of HALF_THEN_FULL (R = 47, entry 90)


@pytest.fixture(autouse=True)
def _clean():
    lifecycle._MOVE_FAILURES.clear()
    from mba_bot import protection_guard

    protection_guard._ALERTED.clear()
    take_profit_run._TRAIL_MOVES.clear()
    yield
    lifecycle._MOVE_FAILURES.clear()
    take_profit_run._TRAIL_MOVES.clear()


def reconcile(aid, client, settings):
    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings)
            await ctx.venue.prepare(managing=True)
            await lifecycle.reconcile_trade(ctx, session.get(Trade, the_trade(aid).id))

    asyncio.run(go())


def closing_orders_asked(client):
    """(amount asked for, reduceOnly flag) of every market order the bot sent to close: the amounts as REQUESTED, before the exchange trims anything."""
    return [(c[4], "reduceOnly" in c[6]) for c in client.calls if c[0] == "create_order" and c[2] != "limit" and c[1] and c[5] is None and "reduceOnly" in c[6]]


def make_short(client, aid, t):
    with session_scope() as s:
        tr = s.get(Trade, t.id)
        tr.side, tr.initial_stop_price, tr.stop_loss_price, tr.peak_price = "short", 137.0, 137.0, 90.0
    client.position = -0.212
    client.min_notional = 1.0
    for o in client.orders.values():
        o["side"] = "buy"
        o["trigger"] = 137.0


# ------------------------------------------------------------------------------------------------ 1. the preset
def test_the_preset_exists_validates_has_one_level_at_1r_that_closes_everything():
    cfg = take_profit.preset("full_close_1r")
    assert cfg is not None and cfg.target_kind == "r" and len(cfg.levels) == 1
    lv = cfg.levels[0]
    assert (lv.target, lv.close_pct, lv.stop_action) == (1, 0.0, take_profit.STOP_NONE)
    assert take_profit.parse_config(cfg.to_json()) == cfg  # round-trips through the validator
    assert take_profit.validate_config(FULL) == cfg


def test_the_default_preset_is_unchanged_and_nothing_switches_to_the_new_one(monkeypatch):
    monkeypatch.delenv("TAKE_PROFIT_PRESET", raising=False)
    monkeypatch.delenv("TAKE_PROFIT_MODE", raising=False)
    s = load_settings()
    assert s.take_profit_preset == "example_five_step" and s.take_profit_mode == "off"
    assert make_settings().take_profit_preset == "example_five_step"
    import dataclasses

    from mba_bot.config import Settings

    assert {f.name: f.default for f in dataclasses.fields(Settings)}["take_profit_preset"] == "example_five_step"  # the class default too, not only the environment default
    assert len(take_profit.preset(s.take_profit_preset).levels) == 5


# ------------------------------------------------------------------------------------------------ 2. the whole remainder, once
def paper_trade(side="long", qty=1.0, entry=100.0, stop=90.0):
    settings = make_settings(take_profit_mode="paper", take_profit_preset="full_close_1r")
    aid = new_account(settings, email=f"fc{side}{qty}@example.com")
    with session_scope() as s:
        a = s.get(TradingAccount, aid)
        a.paper_balance = 10_000.0
        t = Trade(account_id=aid, side=side, is_paper=True, entry_price=entry, quantity=qty, stop_loss_price=stop, initial_stop_price=stop, peak_price=entry, status="open", pair="BTC/USDT")
        s.add(t)
        s.flush()
        return settings, aid, t.id


def paper_round(settings, aid, tid, price):
    async def go():
        with session_scope(autoflush=False) as s:
            a, t = s.get(TradingAccount, aid), s.get(Trade, tid)
            t.peak_price = max(t.peak_price, price) if t.side == "long" else min(t.peak_price, price)
            s.commit()
            await take_profit_run.manage_paper(s, a, t, settings, FakeNotifier(), price=price, atr=2.0, now=BASE)

    asyncio.run(go())


@pytest.mark.parametrize("side,qty,entry,stop,price,gain", [("long", 1.0, 100.0, 90.0, 110.0, 10.0), ("short", 2.0, 100.0, 110.0, 90.0, 10.0)])
def test_on_paper_1r_closes_the_whole_quantity_once(db, side, qty, entry, stop, price, gain):
    settings, aid, tid = paper_trade(side, qty, entry, stop)
    paper_round(settings, aid, tid, price - 0.2 if side == "long" else price + 0.2)  # just short of 1 R (the target is 110 for the long, 90 for the short): nothing
    with session_scope() as s:
        assert s.get(Trade, tid).status == "open"
    paper_round(settings, aid, tid, price)
    paper_round(settings, aid, tid, price)  # a second round does not close again
    with session_scope() as s:
        t, a = s.get(Trade, tid), s.get(TradingAccount, aid)
        assert t.status == "closed" and t.close_reason == "take_profit" and t.exit_price == price
        assert t.pnl == pytest.approx(gain * qty) and a.paper_balance == pytest.approx(10_000.0 + gain * qty)  # credited once
        rs = take_profit_run.rows_of(s, tid)
        assert len(rs) == 1 and rs[0].state == TP_FILLED and rs[0].filled_qty == qty and rs[0].reason == "last_level"


def test_on_paper_a_trade_with_one_part_taken_counts_the_part_once(db):
    settings, aid, tid = paper_trade("long", 1.0, 100.0, 90.0)
    with session_scope() as s:
        from mba_bot.models import TakeProfitSetting

        s.add(TakeProfitSetting(account_id=aid, config=take_profit.validate_config(HALF_THEN_FULL).to_json()))
    paper_round(settings, aid, tid, 105.5)  # level 1 (0.5 R = 105): 30 percent
    with session_scope() as s:
        assert s.get(Trade, tid).quantity == pytest.approx(0.7) and s.get(Trade, tid).status == "open"
    paper_round(settings, aid, tid, 110.0)  # level 2 (1 R): the rest
    with session_scope() as s:
        t, a = s.get(Trade, tid), s.get(TradingAccount, aid)
        assert t.status == "closed" and t.close_reason == "take_profit"
        assert t.pnl == pytest.approx(0.3 * 5.5 + 0.7 * 10.0)  # the part once, the remainder once
        assert a.paper_balance == pytest.approx(10_000.0 + 0.3 * 5.5 + 0.7 * 10.0)


@pytest.mark.parametrize("kind,short", [("live", False), ("live", True), ("demo", False), ("demo", True)])
def test_on_a_demo_or_live_futures_trade_1r_sends_one_reduce_only_order_for_the_whole_position(monkeypatch, db, kind, short):
    client, settings, aid, t = open_trade(monkeypatch, mode="live" if kind == "live" else "paper", config=FULL)
    price = L1 + 1
    if short:
        make_short(client, aid, t)
        price = 90.0 - 47.0 - 1.0
    qty_before = abs(client.position)
    run_round(aid, client, settings, price=price, demo=(kind == "demo"))
    run_round(aid, client, settings, price=price, demo=(kind == "demo"), now=BASE + timedelta(minutes=6))
    exits = [o for o in client.orders.values() if not o["conditional"] and o["client_id"][27:28] in ("t", "x")]
    assert len(exits) == 1, [(o["client_id"], o["amount"]) for o in exits]
    o = exits[0]
    assert o["reduce_only"] is True and o["filled"] == pytest.approx(qty_before) and o["side"] == ("buy" if short else "sell")
    assert client.position == 0 and client.violations == []
    assert closing_orders_asked(client) == [(pytest.approx(qty_before), True)]  # one order, reduce-only, for the position the exchange held
    after = the_trade(aid)
    assert after.status == "closed" and after.close_reason == "take_profit"


# ------------------------------------------------------------------------------------------------ 3. the trade row after the close
def test_a_trade_with_no_earlier_part_is_recorded_whole_and_nothing_is_left_resting(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)
    notifier = run_round(aid, client, settings, price=L1 + 1)
    a = the_trade(aid)
    assert a.status == "closed" and a.status not in NON_TERMINAL_TRADE_STATUSES  # the live slot is free again (a slot is held only by a non-terminal trade)
    assert a.close_reason == "take_profit" and a.exit_price == pytest.approx(138.0) and a.exit_order_id
    assert a.pnl == pytest.approx((138.0 - 90.0) * 0.212)  # the whole gross result, once
    assert a.protection_status == "cancelled" and a.attention_reason is None
    assert a.exit_fee_quote == pytest.approx(138.0 * 0.212 * 0.001) and a.entry_fee_quote is not None
    assert resting_stops(client) == [] and client.position == 0 and client.violations == []  # no stop and no other order is left that could open or add to a position
    assert [o for o in client.orders.values() if o["status"] == "open"] == []
    r = rows(aid)
    assert len(r) == 1 and r[0][1] == TP_FILLED and r[0][2] == "last_level" and r[0][4] == pytest.approx(0.212) and r[0][10] == pytest.approx(a.pnl)
    assert len(notifier.texts) == 1 and "take profit" in notifier.texts[0] and "P&L" in notifier.texts[0]


def test_a_trade_with_one_part_already_taken_counts_the_part_once_and_closes_only_what_remains(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=HALF_THEN_FULL)
    run_round(aid, client, settings, price=L_HALF + 0.5)  # level 1 sells 30 percent
    part = 0.063
    assert client.position == pytest.approx(0.212 - part) and the_trade(aid).status == "open"
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6))  # level 2: the rest
    a = the_trade(aid)
    x = [o for o in client.orders.values() if o["client_id"][27:30] == "x1"]
    assert len(x) == 1 and x[0]["filled"] == pytest.approx(0.212 - part)  # the REMAINING quantity, not the original
    assert closing_orders_asked(client)[-1] == (pytest.approx(0.212 - part), True)  # and that is what was ASKED for, not the original size trimmed by the exchange
    assert a.status == "closed" and a.close_reason == "take_profit" and client.position == 0 and client.violations == []
    expected = (L_HALF + 0.5 - 90.0) * part + (138.0 - 90.0) * (0.212 - part)
    assert a.pnl == pytest.approx(expected)  # the part is in the result once, not twice
    assert sum(x[10] for x in rows(aid)) == pytest.approx(a.pnl)
    assert row_states(aid) == {1: TP_FILLED, 2: TP_FILLED}
    assert resting_stops(client) == []


def test_a_stop_that_fired_before_the_round_means_no_closing_order_and_the_next_reconcile_records_the_stop(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)

    def stop_fires(ctx, trade):
        client.move_price(40.0)  # through the stop at 43: the exchange closes the position

    run_round(aid, client, settings, price=L1 + 1, before=stop_fires)  # the layer's price says 138 (a stale read), the exchange says flat
    assert client.position == 0 and not [o for o in client.orders.values() if not o["conditional"] and o["client_id"][27:28] in ("t", "x")]  # nothing was sent
    reconcile(aid, client, settings)
    a = the_trade(aid)
    assert a.status == "closed" and a.close_reason == "exchange_stop_triggered" and a.pnl < 0  # the stop is named, not the take profit
    assert client.violations == [] and resting_stops(client) == []


# ------------------------------------------------------------------------------------------------ 4. a close that fails or fills in part
def test_a_refused_closing_order_leaves_the_trade_closing_with_the_position_still_held(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)
    client.fail("create_order", exc=ccxt.InvalidOrder("ReduceOnly Order is rejected"), role="exit", when="before", times=1)
    run_round(aid, client, settings, price=L1 + 1)
    a = the_trade(aid)
    assert a.status == "closing" and client.position == pytest.approx(0.212) and client.violations == []
    assert [o for o in client.orders.values() if not o["conditional"] and o["client_id"][27:28] == "x"] == []  # nothing was filled


def test_FINDING_the_stop_is_cancelled_before_the_closing_order_is_sent_so_a_failed_close_leaves_the_position_without_a_stop(monkeypatch, db):
    """Documents what the code does TODAY (lifecycle.execute_exit step 1 cancels the stop, step 3 sends the order). Every exit that uses execute_exit has this window, not only the take-profit close. If a later change
    makes the stop stay until the close is confirmed, this test fails on purpose and must then be rewritten to assert the safe order."""
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)
    client.fail("create_order", exc=ccxt.InvalidOrder("ReduceOnly Order is rejected"), role="exit", when="before", times=40)
    run_round(aid, client, settings, price=L1 + 1)
    assert client.position == pytest.approx(0.212) and resting_stops(client) == []  # a position and no stop
    assert the_trade(aid).protection_status == "protected"  # and the stored flag still says protected
    reconcile(aid, client, settings)  # 1st pass: the exit still fails: the trade goes to attention
    assert the_trade(aid).status == "attention" and resting_stops(client) == []
    reconcile(aid, client, settings)  # 2nd pass: protection is placed again
    after = the_trade(aid)
    assert after.status == "open" and len(resting_stops(client)) == 1 and client.position == pytest.approx(0.212)


def test_a_partly_filled_closing_order_is_finished_by_the_next_pass_with_a_fresh_order_and_never_oversells(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)
    client.partial_exit_fill = 0.5
    run_round(aid, client, settings, price=L1 + 1)
    assert the_trade(aid).status == "closing" and client.position == pytest.approx(0.106)
    reconcile(aid, client, settings)
    a = the_trade(aid)
    assert a.status == "closed" and client.position == 0 and client.violations == []
    sold = sum(o["filled"] for o in client.orders.values() if not o["conditional"] and o["client_id"][27:28] == "x")
    assert sold == pytest.approx(0.212)  # exactly the position, in two orders
    assert a.pnl == pytest.approx((138.0 - 90.0) * 0.212)


# ------------------------------------------------------------------------------------------------ 5. what happens after the close, on the SAME still-valid signal
# The research behind the preset assumed the bot waits for the next FRESH signal after a take-profit exit. These tests show what the code does. They assert today's behaviour, they do not change it.
# The environment values on the owner's server were NOT read: EMA_STOP_COOLDOWN_HOURS and DONCHIAN_STOP_COOLDOWN_HOURS are set here from the code defaults (0.0 and 4.0) or as stated in each test.
import ema_closed_helpers as EH  # noqa: E402
import test_donchian_integration as DI  # noqa: E402
import test_rsi_mr_integration as RI  # noqa: E402

from helpers_live import all_trades, install, spot_client  # noqa: E402
from mba_bot import strategy_guard_rules, trader  # noqa: E402
from mba_bot.db import init_db  # noqa: E402


def ema_poll_sequence(tmp_path, monkeypatch, *, overrides, close_reason):
    """EMA on a paper account. Candle 9 is a bullish crossover: the first poll (30 minutes into it) opens a trade. The trade is then closed with `close_reason` (a real take-profit close through the layer when it is
    'take_profit_layer', else a stored close with that reason), and the SAME candle is polled twice more. Returns the trades after each poll."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    init_db(f"sqlite:///{tmp_path}/r.db")
    st = make_settings(**dict(EH.KEYS, max_notional_multiplier=100.0, take_profit_mode="paper", take_profit_preset="full_close_1r", **overrides))
    series = EH.candles()
    client = spot_client(ohlcv=series[:1])
    install(monkeypatch, client)
    clock = EH.Clock()
    clock.install(monkeypatch)
    aid = EH.new_paper_account(st)
    notifier = FakeNotifier()

    def poll(k, minutes, ser):
        client._ohlcv = ser[: k + 1]
        clock.instant = datetime.fromtimestamp((ser[k][0] + minutes * 60_000) / 1000, tz=timezone.utc)

        async def go():
            with session_scope(autoflush=False) as s:
                await trader.process_account(s, s.get(TradingAccount, aid), st, notifier)

        asyncio.run(go())
        with session_scope() as s:
            return [(t.status, t.close_reason) for t in s.query(Trade).filter(Trade.account_id == aid).order_by(Trade.opened_at, Trade.id).all()]

    for k in range(8, 10):
        got = poll(k, 30, series)
    assert got == [("open", None)]  # the crossover candle opened one trade
    with session_scope() as s:
        for t in s.query(Trade).all():
            t.initial_stop_price = t.stop_loss_price  # a paper trade is stored without it (finding in the PR); the layer needs it to measure 1 R
    same_candle = series
    if close_reason == "take_profit_layer":
        same_candle = [list(r) for r in series]
        same_candle[9][4] = 111.0  # entry 98, stop 85.5: 1 R is 110.5
        same_candle[9][2] = 111.0
    else:
        with session_scope() as s:
            t = s.query(Trade).one()
            t.status, t.close_reason, t.exit_price, t.pnl, t.closed_at = "closed", close_reason, t.entry_price, 0.0, clock.instant
    return [poll(9, 35, same_candle), poll(9, 40, same_candle)], notifier.texts


def test_EMA_after_a_take_profit_full_close_the_same_crossover_opens_a_new_trade_in_the_next_round(tmp_path, monkeypatch):
    (after_close, next_round), texts = ema_poll_sequence(tmp_path, monkeypatch, overrides={}, close_reason="take_profit_layer")
    assert after_close == [("closed", "take_profit")]  # the layer closed the whole trade at 1 R in this round
    assert next_round == [("closed", "take_profit"), ("open", None)]  # and the next round, on the same candle and the same crossover, entered again
    assert [t.split("\n")[0] for t in texts] == ["[PAPER] Entered LONG BTC/USDT", "[PAPER] Exited LONG BTC/USDT (take profit 1)", "[PAPER] Entered LONG BTC/USDT"]


def test_EMA_a_stop_out_with_the_cooldown_on_blocks_the_same_signal_but_a_take_profit_close_does_not(tmp_path, monkeypatch):
    (_, again), _ = ema_poll_sequence(tmp_path / "a", monkeypatch, overrides={"ema_stop_cooldown_hours": 4.0, "strategy_guards_mode": "enforce"}, close_reason="stop_loss")
    assert again == [("closed", "stop_loss")]  # the cooldown (set to 4 hours here; its default is 0 = off) holds the re-entry back
    (_, again), _ = ema_poll_sequence(tmp_path / "b", monkeypatch, overrides={"ema_stop_cooldown_hours": 4.0, "strategy_guards_mode": "enforce"}, close_reason="take_profit")
    assert again == [("closed", "take_profit"), ("open", None)]  # a close with any other reason, take profit included, starts no cooldown


def test_DONCHIAN_after_a_take_profit_close_there_is_no_cooldown_and_the_same_breakout_enters_again(DB_db, monkeypatch):
    st, client, aid = DI.setup(DB_db, monkeypatch, DI.with_last(DI.LONG_ROW))
    run_cycle(aid, st)
    first = [t for t in all_trades(aid) if t.status == "open"]
    assert [t.strategy_id for t in first] == ["donchian_breakout_v1"]
    _close_open_trades(aid, "take_profit")
    run_cycle(aid, st)  # the breakout candle closed a minute ago and is still the last closed candle
    assert [(t.strategy_id, t.status, t.close_reason) for t in all_trades(aid)] == [("donchian_breakout_v1", "closed", "take_profit"), ("donchian_breakout_v1", "open", None)]


def test_DONCHIAN_the_same_breakout_after_a_STOP_exit_is_held_back_by_the_four_hour_cooldown(DB_db, monkeypatch):
    st, client, aid = DI.setup(DB_db, monkeypatch, DI.with_last(DI.LONG_ROW))
    assert st.donchian_stop_cooldown_hours == 4.0  # the code default; the value on the owner's server was not read
    run_cycle(aid, st)
    _close_open_trades(aid, "stop_loss")
    run_cycle(aid, st)
    assert [(t.status, t.close_reason) for t in all_trades(aid)] == [("closed", "stop_loss")]


def test_RSI_after_a_take_profit_close_the_same_cross_enters_again_and_a_stop_exit_does_not_stop_it_either(db, monkeypatch, tmp_path):
    st, client, aid = RI.setup(db, monkeypatch, RI.raw(RI.LONG))
    run_cycle(aid, st)
    assert [(t.strategy_id, t.status) for t in all_trades(aid)] == [("rsi_mr_v1", "open")]
    _close_open_trades(aid, "take_profit")
    run_cycle(aid, st)
    assert [(t.status, t.close_reason) for t in all_trades(aid)] == [("closed", "take_profit"), ("open", None)]
    d2 = tmp_path / "second"
    d2.mkdir()
    init_db(f"sqlite:///{d2}/t.db")
    st, client, aid = RI.setup(d2, monkeypatch, RI.raw(RI.LONG))
    run_cycle(aid, st)
    _close_open_trades(aid, "stop_loss")
    run_cycle(aid, st)  # RSI has no stop cooldown, only the two-loss pause: one loss does not pause it
    assert [(t.status, t.close_reason) for t in all_trades(aid)] == [("closed", "stop_loss"), ("open", None)]


def test_the_cooldown_counts_only_the_stop_loss_reason():
    assert strategy_guard_rules.STOP_REASON == "stop_loss" and "take_profit" != strategy_guard_rules.STOP_REASON


def _close_open_trades(aid, reason):
    with session_scope() as s:
        now = datetime.now(timezone.utc)
        for t in s.query(Trade).filter(Trade.account_id == aid, Trade.status == "open").all():
            t.status, t.close_reason, t.exit_price, t.pnl, t.closed_at = "closed", reason, t.entry_price, 0.0, now


@pytest.fixture
def DB_db(tmp_path):
    init_db(f"sqlite:///{tmp_path}/don.db")
    return tmp_path


# ------------------------------------------------------------------------------------------------ 6. the configuration changes while a trade is open
# Rule: an open trade follows its STORED level rows (their targets, quantities and stop actions); the configuration only decides trades that have no rows yet.
from mba_bot.models import TakeProfitSetting  # noqa: E402
from test_take_profit_live import L2, L3, L4, L5  # noqa: E402


def set_account_config(aid, config):
    with session_scope() as s:
        row = s.get(TakeProfitSetting, aid)
        text = take_profit.validate_config(config).to_json()
        if row is None:
            s.add(TakeProfitSetting(account_id=aid, config=text))
        else:
            row.config = text


def drop_account_config(aid):
    with session_scope() as s:
        row = s.get(TakeProfitSetting, aid)
        if row is not None:
            s.delete(row)


def test_rows_written_under_the_five_step_preset_keep_working_after_the_config_becomes_full_close_1r(monkeypatch, db, caplog):
    client, settings, aid, t = open_trade(monkeypatch)  # the default preset: five levels
    run_round(aid, client, settings, price=95.0)  # nothing reached: the five rows are written
    assert len(rows(aid)) == 5
    set_account_config(aid, FULL)  # the owner (or an account setting) changes the config while the trade is open
    caplog.set_level(logging.INFO)
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6))
    after1 = the_trade(aid)
    assert after1.status == "open" and client.position == pytest.approx(0.212 - 0.063)  # level 1 sold ITS stored 30 percent, not everything
    assert after1.stop_loss_price > 90.0  # and its stored stop action (breakeven) ran, not the new config's "none"
    for price, minutes in ((L2 + 1, 12), (L3 + 1, 18), (L4 + 1, 24), (L5 + 5, 30)):
        run_round(aid, client, settings, price=price, now=BASE + timedelta(minutes=minutes))
    final = the_trade(aid)
    assert final.status == "closed" and final.close_reason == "take_profit" and client.position == 0 and client.violations == []
    assert row_states(aid) == {1: TP_FILLED, 2: TP_FILLED, 3: TP_FILLED, 4: TP_FILLED, 5: TP_FILLED}
    assert not [r for r in caplog.records if "round failed" in r.getMessage()]  # no round was lost to an exception


def test_rows_written_under_full_close_1r_still_close_everything_at_1r_after_the_config_becomes_the_five_step_preset(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)
    run_round(aid, client, settings, price=95.0)
    assert len(rows(aid)) == 1
    drop_account_config(aid)  # back to the default five-step preset
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6))
    a = the_trade(aid)
    assert a.status == "closed" and a.close_reason == "take_profit" and client.position == 0  # the stored single level is the last level
    assert closing_orders_asked(client) == [(pytest.approx(0.212), True)]
    assert row_states(aid) == {1: TP_FILLED}


def test_a_trade_with_no_rows_yet_is_decided_by_the_current_config(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    set_account_config(aid, FULL)  # changed before the layer ever saw this trade
    run_round(aid, client, settings, price=95.0)
    assert len(rows(aid)) == 1 and rows(aid)[0][3] == 0.0  # one level (planned quantity 0: the last level closes whatever remains)
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6))
    assert the_trade(aid).status == "closed" and client.position == 0


def test_the_same_rule_holds_on_paper(db):
    settings, aid, tid = paper_trade("long", 1.0, 100.0, 90.0)  # preset full_close_1r in the settings
    with session_scope() as s:
        s.add(TakeProfitSetting(account_id=aid, config=take_profit.preset("example_five_step").to_json()))
    paper_round(settings, aid, tid, 101.0)  # nothing reached: five rows written
    with session_scope() as s:
        assert len(take_profit_run.rows_of(s, tid)) == 5
        s.delete(s.get(TakeProfitSetting, aid))
        s.add(TakeProfitSetting(account_id=aid, config=take_profit.validate_config(FULL).to_json()))
    for price in (110.5, 120.5, 130.5, 140.5, 155.0):
        paper_round(settings, aid, tid, price)
    with session_scope() as s:
        t = s.get(Trade, tid)
        assert t.status == "closed" and t.close_reason == "take_profit"
        assert [r.state for r in take_profit_run.rows_of(s, tid)] == [TP_FILLED] * 5
        assert t.pnl == pytest.approx(0.3 * 10.5 + 0.25 * 20.5 + 0.2 * 30.5 + 0.15 * 40.5 + 0.1 * 55.0)


# ------------------------------------------------------------------------------------------------ the polling limit (known limitation, not changed)
def test_LIMIT_a_touch_of_1r_between_two_rounds_is_not_closed_when_the_price_is_back_under_the_entry_plus_the_cost_buffer(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)
    run_round(aid, client, settings, price=85.0, peak=L1 + 5)  # the best price touched 1 R (137) between two rounds; now it is under the entry (90)
    assert the_trade(aid).status == "open" and client.position == pytest.approx(0.212)
    assert not [o for o in client.orders.values() if not o["conditional"] and o["client_id"][27:28] in ("t", "x")]  # nothing was sent: no close happens


def test_LIMIT_a_touch_between_two_rounds_is_closed_late_at_the_market_only_while_the_price_is_still_above_the_entry_plus_the_cost_buffer(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config=FULL)
    run_round(aid, client, settings, price=100.0, peak=L1 + 5)  # back to 100: still above 90 plus the 0.3 buffer
    a = the_trade(aid)
    assert a.status == "closed" and a.exit_price == pytest.approx(100.0) and rows(aid)[0][11] is True  # closed at the market of that moment (not at 137), marked late
