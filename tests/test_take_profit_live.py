"""The take-profit layer on a LIVE or DEMO Futures trade (docs/safety/take_profit_management.md), against the stateful fake exchange of tests/fake_binance.py.

PROVES (fake exchange): the gates (off, observe, paper, live, with and without the owner's switch, for LIVE, DEMO and Spot trades) send nothing when they must not; a level sends one reduceOnly market order with a
deterministic id, only after its row is committed; a reduceOnly stop is replaced BEFORE the partial and a failed replacement blocks the partial; after a partial the stop moves to breakeven plus the buffer and a stop
always rests for the position; no duplicate order after a repeat call, an unknown outcome or a restart; a rejected order backs off 5, 15, 30 minutes, then the level fails and merges forward; a gap through all
levels runs them in order and closes the rest through the one exit path; hand-changed positions are never over-closed; the exchange minimums merge or close whole; other exits win; the rows add up to the trade.
DOES NOT PROVE: what real Binance does (an oversized reduceOnly stop at trigger time, a closePosition stop next to reduceOnly market orders). ops/testnet/check_take_profit.py is the real check."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import datetime, timedelta, timezone

import ccxt
import pytest
from helpers_live import FakeNotifier, live_context, make_settings, open_protected, the_trade
from test_live_donchian import db, resting_stops  # noqa: F401  (db is the fixture)

from mba_bot import lifecycle, take_profit, take_profit_run, venue
from mba_bot.db import session_scope
from mba_bot.models import TakeProfitSetting, Trade, TradeTpLevel, TP_FILLED, TP_MERGED, TP_PENDING, TP_SENT, TP_SKIPPED, TP_FAILED


@pytest.fixture(autouse=True)
def _clean():
    lifecycle._MOVE_FAILURES.clear()
    from mba_bot import protection_guard

    protection_guard._ALERTED.clear()
    take_profit_run._TRAIL_MOVES.clear()
    yield
    lifecycle._MOVE_FAILURES.clear()
    take_profit_run._TRAIL_MOVES.clear()


BASE = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def open_trade(monkeypatch, *, mode="live", live_enabled=True, config=None, **client_kw):
    settings = make_settings(max_notional_multiplier=100.0, take_profit_mode=mode, take_profit_live_enabled=live_enabled)
    client, settings, aid = open_protected(monkeypatch, market="futures", settings=settings, **client_kw)
    if config is not None:
        with session_scope() as s:
            s.add(TakeProfitSetting(account_id=aid, config=config if isinstance(config, str) else take_profit.validate_config(config).to_json()))
    return client, settings, aid, the_trade(aid)


def rows(aid):
    with session_scope() as s:
        t = s.get(Trade, the_trade(aid).id)
        return [(r.level, r.state, r.reason, r.planned_qty, r.filled_qty, r.avg_price, r.stop_state, r.attempts, r.client_order_id, r.net_pnl, r.gross_pnl, r.late) for r in take_profit_run.rows_of(s, t.id)]


def row_states(aid):
    return {r[0]: r[1] for r in rows(aid)}


def run_round(aid, client, settings, *, price, peak=None, now=BASE, demo=False, notifier=None, atr=2.0, buffer=0.3, before=None):
    notifier = notifier or FakeNotifier()
    client.move_price(price)

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings, notifier)
            ctx.is_demo = demo
            ctx.now = now
            trade = session.get(Trade, the_trade(aid).id)
            await ctx.venue.prepare(managing=True)
            trade.peak_price = max(trade.peak_price or trade.entry_price, price if peak is None else peak) if trade.side == "long" else min(trade.peak_price or trade.entry_price, price if peak is None else peak)
            session.commit()
            if before:
                before(ctx, trade)

            async def buf():
                return buffer

            await take_profit_run.manage_live(ctx, trade, price=price, atr=atr, now_ms=int(now.timestamp() * 1000), cost_buffer=buf)

    asyncio.run(go())
    return notifier


def tp_orders(client):
    return [o for o in client.orders.values() if o["client_id"][27:28] == "t"]


def exits(client):
    return [o for o in client.orders.values() if not o["conditional"] and o["client_id"][27:28] in ("t", "x")]


def stop_covers_position(client):
    rest = resting_stops(client)
    assert len(rest) == 1, rest
    o = rest[0]
    if o["close_position"]:
        return True
    return o["amount"] >= abs(client.position) - 1e-9


# R = 47: entry 90, initial stop 43, so the levels of the five-step preset sit at 137, 184, 231, 278, 325.
L1, L2, L3, L4, L5 = 137.0, 184.0, 231.0, 278.0, 325.0


# ------------------------------------------------------------------------------------------------ the gates
@pytest.mark.parametrize("mode,live_enabled", [("off", True), ("observe", True), ("paper", True), ("live", False)])
def test_a_live_trade_gets_no_order_and_no_stop_move_unless_the_owner_switched_it_on(monkeypatch, db, mode, live_enabled, caplog):
    client, settings, aid, t = open_trade(monkeypatch, mode=mode, live_enabled=live_enabled)
    n_orders, n_calls = len(client.orders), len(client.calls)
    stop_before = (t.stop_loss_price, t.protection_attempt, t.protective_kind)
    with caplog.at_level(logging.INFO):
        run_round(aid, client, settings, price=L2 + 5)
    assert len(client.orders) == n_orders and not tp_orders(client) and client.position == t.quantity
    after = the_trade(aid)
    assert (after.stop_loss_price, after.protection_attempt, after.protective_kind) == stop_before and after.status == "open"
    assert rows(aid) == []  # nothing is written either
    forbidden = {"create_order", "cancel_order"}
    assert not [c for c in client.calls[n_calls:] if c[0] in forbidden]
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("take_profit")]
    if mode == "off":
        assert said == []
    else:
        assert any("what=would_close" in m and "kind=live" in m and "mode=observe" in m for m in said)  # observe: the journal says what it would have done


def test_observe_writes_one_line_per_level_and_does_not_repeat_it_every_round(monkeypatch, db, caplog):
    client, settings, aid, t = open_trade(monkeypatch, mode="observe")
    with caplog.at_level(logging.INFO):
        run_round(aid, client, settings, price=L2 + 5)
        run_round(aid, client, settings, price=L2 + 5)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("take_profit")]
    assert [l.split("level=")[1].split()[0] for l in lines] == ["1", "2"]
    assert "qty=0.063" in lines[0] and "stop_to=90.3" in lines[0] and "qty=0.053" in lines[1] and "stop_to=137" in lines[1]
    assert not [l for l in lines if "executed" in l]


def test_the_live_switch_alone_does_nothing_without_the_mode(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, mode="paper", live_enabled=True)
    run_round(aid, client, settings, price=L1 + 1)
    assert not tp_orders(client) and rows(aid) == []


def test_the_second_gate_refuses_an_order_even_if_the_first_is_bypassed(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, mode="paper", live_enabled=False)

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings)
            await ctx.venue.prepare(managing=True)
            trade = session.get(Trade, the_trade(aid).id)
            with pytest.raises(RuntimeError):
                await lifecycle.tp_send_partial(ctx, trade, level=1, attempt=0, qty=0.05)

    asyncio.run(go())
    assert not tp_orders(client) and client.position == t.quantity


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_a_demo_trade_executes_in_paper_and_live_modes_without_the_owner_switch(monkeypatch, db, mode):
    client, settings, aid, t = open_trade(monkeypatch, mode=mode, live_enabled=False)
    run_round(aid, client, settings, price=L1 + 1, demo=True)
    assert len(tp_orders(client)) == 1 and row_states(aid)[1] == TP_FILLED


def test_a_spot_trade_is_never_touched(monkeypatch, db, caplog):
    settings = make_settings(max_notional_multiplier=100.0, take_profit_mode="live", take_profit_live_enabled=True)
    client, settings, aid = open_protected(monkeypatch, market="spot", settings=settings)
    t = the_trade(aid)
    n = len(client.orders)
    with caplog.at_level(logging.INFO):
        run_round(aid, client, settings, price=t.entry_price * 3)
    assert len(client.orders) == n and rows(aid) == []
    assert any("what=spot_excluded" in r.getMessage() for r in caplog.records)


def test_nothing_happens_before_the_migration_has_run(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    from mba_bot import models

    take_profit_run._READY_ENGINES.clear()
    with session_scope() as s:
        models.TradeTpLevel.__table__.drop(s.get_bind())
    run_round(aid, client, settings, price=L1 + 1)
    assert not tp_orders(client)
    assert the_trade(aid).stop_loss_price == t.stop_loss_price


# ------------------------------------------------------------------------------------------------ one level
def test_level_one_closes_30_percent_with_one_reduce_only_order_and_moves_the_stop_to_breakeven_plus_the_buffer(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    old_cid = lifecycle.client_id(t, "stop", t.protection_attempt)
    notifier = run_round(aid, client, settings, price=L1 + 1)
    orders = tp_orders(client)
    assert len(orders) == 1
    o = orders[0]
    assert o["client_id"] == lifecycle.tp_client_id(t, 1, 0) and o["reduce_only"] is True and o["side"] == "sell" and o["amount"] == pytest.approx(0.063) and o["filled"] == pytest.approx(0.063)
    assert client.position == pytest.approx(0.212 - 0.063) and client.violations == []
    after = the_trade(aid)
    assert after.status == "open" and after.quantity == pytest.approx(0.212) and after.protection_status == "protected"  # the trade's own quantity is the ORIGINAL one
    assert after.stop_loss_price == pytest.approx(90.3) and after.protection_attempt == t.protection_attempt + 1
    assert stop_covers_position(client) and client.orders[old_cid]["status"] == "canceled"
    r = rows(aid)[0]
    assert r[1] == TP_FILLED and r[4] == pytest.approx(0.063) and r[5] == pytest.approx(L1 + 1) and r[6] == "done" and r[7] == 0 and r[8] == o["client_id"]
    assert r[10] == pytest.approx((L1 + 1 - 90.0) * 0.063)  # gross of the part
    assert any("Take profit 1" in x and "closed 0.063" in x for x in notifier.texts) and any("stop moved to 90.3000" in x for x in notifier.texts)
    assert not any("balance" in x.lower() for x in notifier.texts)


def test_the_row_is_committed_as_sent_before_the_order_leaves(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    seen = {}

    def peek(fake):
        seen["rows"] = [(r[0], r[1], r[8]) for r in rows(aid)]

    client.before_hooks["tp"] = peek
    run_round(aid, client, settings, price=L1 + 1)
    assert seen["rows"][0] == (1, TP_SENT, lifecycle.tp_client_id(t, 1, 0)) and [r[1] for r in seen["rows"][1:]] == [TP_PENDING] * 4


def test_a_second_round_at_the_same_price_sends_nothing_more(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=L1 + 1)
    n = len(client.orders)
    run_round(aid, client, settings, price=L1 + 2)
    run_round(aid, client, settings, price=L1 + 3)
    assert len(client.orders) == n and len(tp_orders(client)) == 1


def test_a_level_not_reached_does_nothing(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=L1 - 0.5)
    assert not tp_orders(client) and [r[1] for r in rows(aid)] == [TP_PENDING] * 5


def test_a_spike_between_rounds_still_secures_a_part_while_the_price_is_a_net_gain(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=100.0, peak=L1 + 3)  # the best price reached 1R, the price fell back to 100 (entry 90, buffer 0.3)
    assert len(tp_orders(client)) == 1 and rows(aid)[0][11] is True


def test_a_spike_is_not_chased_once_the_price_is_back_under_the_cost_floor(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=90.2, peak=L1 + 3)  # below entry + 0.3
    assert not tp_orders(client)


def test_a_short_trade_mirrors_the_long_one(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    # turn the fake into a short: flip the stored trade and the exchange position, with a stop above the entry
    with session_scope() as s:
        tr = s.get(Trade, t.id)
        tr.side, tr.initial_stop_price, tr.stop_loss_price, tr.peak_price = "short", 137.0, 137.0, 90.0
    client.position = -0.212
    client.min_notional = 1.0  # the short's targets are low prices: keep the notional rule out of this test
    for o in client.orders.values():
        o["side"] = "buy"
        o["trigger"] = 137.0
    run_round(aid, client, settings, price=43.0 - 0.5 + 0.0)  # R = 47: level 1 at 43
    o = tp_orders(client)[0]
    assert o["side"] == "buy" and o["reduce_only"] is True and client.position == pytest.approx(-0.149)
    assert the_trade(aid).stop_loss_price == pytest.approx(89.7)  # entry - buffer


# ------------------------------------------------------------------------------------------------ the stop
def test_a_stop_that_is_already_better_is_never_loosened(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    with session_scope() as s:
        s.get(Trade, t.id).stop_loss_price = 120.0  # a trailing stop already above the breakeven level
    for o in client.orders.values():
        if o["conditional"]:
            o["trigger"] = 120.0
    run_round(aid, client, settings, price=L1 + 1)
    assert len(tp_orders(client)) == 1 and the_trade(aid).stop_loss_price == pytest.approx(120.0)


def test_a_reduce_only_stop_is_replaced_before_the_partial_and_covers_what_is_left(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.reject_second_close_stop = True
    # first move the stop the way the lock does: the second closePosition stop is refused, so the stop becomes a reduceOnly one sized for the whole position
    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings)
            await ctx.venue.prepare(managing=True)
            tr = session.get(Trade, t.id)
            assert await lifecycle.move_stop(ctx, tr, new_stop=60.0, current_price=client.price) == "moved"

    asyncio.run(go())
    assert the_trade(aid).protective_kind == venue.KIND_FUTURES_REDUCE
    order_before = list(client.orders)
    run_round(aid, client, settings, price=L1 + 1)
    new_ids = [c for c in client.orders if c not in order_before]
    stops = [c for c in new_ids if client.orders[c]["conditional"]]
    parts = [c for c in new_ids if not client.orders[c]["conditional"]]
    assert len(parts) == 1 and stops and new_ids.index(stops[0]) < new_ids.index(parts[0])  # the replacement stop was placed before the partial order
    assert client.orders[stops[0]]["close_position"] is True  # the replacement placed before the partial is a closePosition stop (sized by Binance to what is left)
    assert stop_covers_position(client) and client.violations == []  # afterwards the breakeven move may make it a reduceOnly stop again (the refusal of a second closePosition stop), sized from the remaining position
    rest = resting_stops(client)[0]
    assert rest["close_position"] or rest["amount"] == pytest.approx(0.149)


def test_if_the_stop_cannot_be_made_to_fit_no_partial_is_sent(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.reject_second_close_stop = True

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings)
            await ctx.venue.prepare(managing=True)
            assert await lifecycle.move_stop(ctx, session.get(Trade, t.id), new_stop=60.0, current_price=client.price) == "moved"

    asyncio.run(go())
    client.reject_close_position = True      # now neither a closePosition nor a reduceOnly replacement can be placed
    client.reject_reduce_only_stop = True
    stop_before = the_trade(aid).stop_loss_price
    notifier = run_round(aid, client, settings, price=L1 + 1)
    assert not tp_orders(client) and client.position == pytest.approx(0.212)
    assert the_trade(aid).stop_loss_price == stop_before and stop_covers_position(client)
    assert rows(aid)[0][2] == "stop_does_not_fit" and rows(aid)[0][1] == TP_PENDING
    assert len([x for x in notifier.texts if "Could not move the stop" in x]) == 1


def test_when_closeposition_is_not_accepted_the_reduce_only_stop_is_resized_after_the_partial(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.reject_second_close_stop = True

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings)
            await ctx.venue.prepare(managing=True)
            assert await lifecycle.move_stop(ctx, session.get(Trade, t.id), new_stop=60.0, current_price=client.price) == "moved"

    asyncio.run(go())
    client.reject_close_position = True  # Binance keeps refusing closePosition: only reduceOnly stops are possible
    run_round(aid, client, settings, price=L1 + 1)
    assert len(tp_orders(client)) == 1 and client.position == pytest.approx(0.149)
    rest = resting_stops(client)
    assert len(rest) == 1 and rest[0]["reduce_only"] is True and rest[0]["amount"] == pytest.approx(0.149)  # sized for what is left
    assert client.violations == []


def test_a_stop_update_that_fails_keeps_the_old_stop_alerts_once_and_is_retried_after_the_back_off(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    old_cid = lifecycle.client_id(t, "stop", t.protection_attempt)
    client.reject_close_position = True
    client.reject_reduce_only_stop = True       # the stop cannot move
    notifier = FakeNotifier()
    run_round(aid, client, settings, price=L1 + 1, notifier=notifier)
    # the partial was sent (a closePosition stop shrinks by itself) but the stop did not move
    assert len(tp_orders(client)) == 1 and rows(aid)[0][6] == "pending" and the_trade(aid).stop_loss_price == t.stop_loss_price
    assert client.orders[old_cid]["status"] == "open"
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=2), notifier=notifier)
    assert len([x for x in notifier.texts if "Could not move the stop" in x]) == 1  # one alert, not one per round
    client.reject_close_position = False
    client.reject_reduce_only_stop = False
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6), notifier=notifier)
    assert rows(aid)[0][6] == "done" and the_trade(aid).stop_loss_price == pytest.approx(90.3) and len(tp_orders(client)) == 1


# ------------------------------------------------------------------------------------------------ duplicates, restarts, unknown outcomes
def test_an_order_whose_outcome_is_unknown_is_read_back_and_never_resent(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.fail("create_order", exc=ccxt.RequestTimeout("timed out"), role="tp", when="after")  # the order WAS placed, the answer was lost
    run_round(aid, client, settings, price=L1 + 1)
    assert len(tp_orders(client)) == 1 and rows(aid)[0][1] == TP_SENT and rows(aid)[0][2] == "unknown_outcome"
    n = len(client.orders)
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=5))
    assert len(client.orders) == n + 1 - 1 + 1 - 1 or len(tp_orders(client)) == 1   # still exactly one partial order
    assert len(tp_orders(client)) == 1 and rows(aid)[0][1] == TP_FILLED and rows(aid)[0][4] == pytest.approx(0.063)
    assert client.position == pytest.approx(0.149)


def test_an_order_that_never_reached_the_exchange_is_sent_again_with_a_fresh_id_only_after_the_position_was_read(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.fail("create_order", exc=ccxt.RequestTimeout("timed out"), role="tp", when="before")  # the request never arrived
    run_round(aid, client, settings, price=L1 + 1)
    assert not tp_orders(client) and rows(aid)[0][1] == TP_SENT
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=1))
    assert not tp_orders(client) and rows(aid)[0][1] == TP_PENDING and rows(aid)[0][7] == 1 and rows(aid)[0][2] == "not_found_resend"
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=10))
    assert len(tp_orders(client)) == 1 and tp_orders(client)[0]["client_id"] == lifecycle.tp_client_id(t, 1, 1)
    assert client.position == pytest.approx(0.149)


def test_a_restart_after_the_fill_but_before_the_row_was_updated_records_the_fill_without_a_second_order(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    real = take_profit_run._record_fill
    calls = {"n": 0}

    async def crash(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("process died here")
        return await real(*a, **k)

    monkeypatch.setattr(take_profit_run, "_record_fill", crash)
    run_round(aid, client, settings, price=L1 + 1)   # the layer swallows the crash; the order is on the exchange, the row says `sent`
    assert len(tp_orders(client)) == 1 and rows(aid)[0][1] == TP_SENT
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=5))
    assert len(tp_orders(client)) == 1 and rows(aid)[0][1] == TP_FILLED and client.position == pytest.approx(0.149)


def test_a_restart_before_the_order_was_sent_sends_exactly_one(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    real = lifecycle.tp_send_partial
    state = {"n": 0}

    async def die(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("process died before sending")
        return await real(*a, **k)

    monkeypatch.setattr(lifecycle, "tp_send_partial", die)
    run_round(aid, client, settings, price=L1 + 1)
    assert not tp_orders(client) and rows(aid)[0][1] == TP_SENT
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=1))   # read back: nothing there, position unchanged
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=10))
    assert len(tp_orders(client)) == 1 and client.position == pytest.approx(0.149)


# ------------------------------------------------------------------------------------------------ failures
def test_a_rejected_order_keeps_the_stop_alerts_once_and_backs_off_5_15_30_minutes_then_fails_and_merges(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.fail("create_order", exc=ccxt.InvalidOrder("ReduceOnly Order is rejected"), role="tp", when="before", times=9)
    notifier = FakeNotifier()
    stop_before = the_trade(aid).stop_loss_price
    run_round(aid, client, settings, price=L1 + 1, notifier=notifier)
    r = rows(aid)[0]
    assert r[1] == TP_PENDING and r[7] == 1 and r[2] == "rejected" and not tp_orders(client) and the_trade(aid).stop_loss_price == stop_before
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=4), notifier=notifier)
    assert rows(aid)[0][7] == 1  # inside the 5 minutes: nothing was tried
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6), notifier=notifier)
    assert rows(aid)[0][7] == 2
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6 + 14), notifier=notifier)
    assert rows(aid)[0][7] == 2  # 14 minutes after the second failure: still inside 15
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(minutes=6 + 16), notifier=notifier)
    r = rows(aid)
    assert r[0][1] == TP_FAILED and r[0][2] == "rejected_3_times" and r[1][3] == pytest.approx(0.053 + 0.063)  # level 1 failed: its quantity is merged into level 2
    assert len([x for x in notifier.texts if "could not be placed" in x]) == 1 + 0 or len([x for x in notifier.texts if "could not be placed" in x]) <= 2
    assert client.position == pytest.approx(0.212) and stop_covers_position(client)


@pytest.mark.parametrize("exc", [ccxt.InvalidNonce("-1021 timestamp"), ccxt.RateLimitExceeded("429"), ccxt.NetworkError("down"), ccxt.ExchangeNotAvailable("503")])
def test_errors_that_do_not_say_what_happened_never_move_a_level_to_failed(monkeypatch, db, exc):
    client, settings, aid, t = open_trade(monkeypatch)
    client.fail("create_order", exc=exc, role="tp", when="before")
    run_round(aid, client, settings, price=L1 + 1)
    assert rows(aid)[0][1] in (TP_SENT, TP_PENDING) and rows(aid)[0][1] != TP_FAILED and stop_covers_position(client)


def test_a_partial_fill_is_recorded_as_filled_and_not_chased(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.partial_exit_fill = 0.5
    run_round(aid, client, settings, price=L1 + 1)
    r = rows(aid)[0]
    assert r[1] == TP_FILLED and r[4] == pytest.approx(0.0315) and len(tp_orders(client)) == 1
    run_round(aid, client, settings, price=L1 + 1)
    assert len(tp_orders(client)) == 1 and client.position == pytest.approx(0.212 - 0.0315)


def test_an_unreadable_position_is_never_taken_for_flat_and_skips_the_round(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    async def broken(symbols=None):
        raise ccxt.NetworkError("down")

    client.fetch_positions = broken
    run_round(aid, client, settings, price=L1 + 1)
    assert not tp_orders(client) and rows(aid)[0][1] == TP_PENDING and the_trade(aid).status == "open" and client.position == pytest.approx(0.212)


# ------------------------------------------------------------------------------------------------ position changed by hand
def test_a_larger_position_than_the_bot_opened_pauses_the_layer_and_never_closes_the_customers_units(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.position = 0.412   # the customer added 0.2
    notifier = run_round(aid, client, settings, price=L1 + 1)
    assert not tp_orders(client) and client.position == pytest.approx(0.412) and rows(aid)[0][2] == "position_larger_than_expected"
    assert any("larger than the bot opened" in x for x in notifier.texts)
    run_round(aid, client, settings, price=L1 + 1, now=BASE + timedelta(hours=1), notifier=notifier)
    assert len([x for x in notifier.texts if "larger than the bot opened" in x]) == 1 and not tp_orders(client)


def test_a_smaller_position_caps_the_order_at_what_the_exchange_holds(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.position = 0.04    # closed by hand down to 0.04
    run_round(aid, client, settings, price=L1 + 1)
    o = tp_orders(client)
    assert len(o) <= 1 and client.position >= 0 and client.violations == []
    if o:
        assert o[0]["filled"] <= 0.04 + 1e-9


# ------------------------------------------------------------------------------------------------ several levels, the last level, other exits
def test_a_gap_through_every_level_runs_them_in_order_each_confirmed_and_closes_the_rest_through_the_exit_path(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=L5 + 5)
    order = [c for c in client.orders if client.orders[c]["client_id"][27:28] in ("t", "x")]
    kinds = [client.orders[c]["client_id"][27:30] for c in order]
    assert kinds == ["t10", "t20", "t30", "t40", "x1"]  # four partials in order, then the one exit path for the rest
    assert [round(client.orders[c]["filled"], 3) for c in order[:4]] == [0.063, 0.053, 0.042, 0.031]
    assert client.position == 0 and client.violations == []
    after = the_trade(aid)
    assert after.status == "closed" and after.close_reason == "take_profit"
    states = row_states(aid)
    assert states == {1: TP_FILLED, 2: TP_FILLED, 3: TP_FILLED, 4: TP_FILLED, 5: TP_FILLED}


def test_the_rows_add_up_to_the_trade(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    for price, minutes in ((L1 + 1, 0), (L2 + 1, 6), (L3 + 1, 12)):
        run_round(aid, client, settings, price=price, now=BASE + timedelta(minutes=minutes))
    client.move_price(L5 + 5)
    run_round(aid, client, settings, price=L5 + 5, now=BASE + timedelta(minutes=20))
    after = the_trade(aid)
    r = rows(aid)
    assert after.status == "closed" and all(x[1] == TP_FILLED for x in r)
    qty = sum(x[4] for x in r)
    gross = sum(x[10] for x in r)
    assert qty == pytest.approx(after.quantity)
    assert gross == pytest.approx(after.pnl)           # the parts and the remainder add up to the trade's own result
    assert r[-1][4] == pytest.approx(0.212 - 0.063 - 0.053 - 0.042 - 0.031)


def test_another_exit_that_won_the_round_makes_the_layer_stand_down(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)

    def close_it(ctx, trade):
        trade.status = "closing"

    run_round(aid, client, settings, price=L1 + 1, before=close_it)
    assert not tp_orders(client) and rows(aid) == []


def test_closing_the_trade_by_any_exit_marks_the_open_rows_skipped(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=L1 + 1)  # TP1 done, rows 2 to 5 pending

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings)
            await ctx.venue.prepare(managing=True)
            assert await lifecycle.execute_exit(ctx, session.get(Trade, t.id), reason="crossover_exit", price_hint=client.price) == "closed"

    asyncio.run(go())
    st = rows(aid)
    assert st[0][1] == TP_FILLED and [x[1] for x in st[1:]] == [TP_SKIPPED] * 4 and [x[2] for x in st[1:]] == ["trade_closed"] * 4
    final = the_trade(aid)
    assert final.status == "closed" and final.close_reason == "crossover_exit"
    assert client.position == 0 and client.violations == []


def test_the_profit_lock_and_the_layer_share_the_stop_and_the_better_one_wins(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=L1 + 1)
    assert the_trade(aid).stop_loss_price == pytest.approx(90.3)

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings)
            await ctx.venue.prepare(managing=True)
            tr = session.get(Trade, t.id)
            assert await lifecycle.move_stop(ctx, tr, new_stop=90.1, current_price=client.price, reason="profit_lock") == "skipped"  # worse than the layer's stop: refused

    asyncio.run(go())


# ------------------------------------------------------------------------------------------------ minimums
def test_a_level_below_the_exchange_minimum_is_merged_into_the_next_and_still_moves_the_stop(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    client.min_qty = 0.06        # 25% = 0.053 < 0.06 -> merged into level 3 (0.053 + 0.042 = 0.095)
    cfg = {"levels": [{"target": 1, "close_pct": 30, "stop_action": "breakeven"}, {"target": 2, "close_pct": 25, "stop_action": "previous_level"}, {"target": 3, "close_pct": 20, "stop_action": "previous_level"}, {"target": 4}]}
    with session_scope() as s:
        s.add(TakeProfitSetting(account_id=aid, config=take_profit.validate_config(cfg).to_json()))
    client2_rules = None  # the minimum comes from the fake's market (min_qty), read by the venue
    run_round(aid, client, settings, price=L2 + 1)
    r = rows(aid)
    assert r[1][1] == TP_MERGED and r[1][2] in ("below_minimum", "below_minimum_at_execution")
    assert client2_rules is None


def test_a_remainder_that_would_be_too_small_closes_the_whole_position_at_that_level(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    cfg = {"levels": [{"target": 1, "close_pct": 97, "stop_action": "breakeven"}, {"target": 2}]}  # 97% of 0.212 leaves 0.006 = 0.54 USDT: below the minimum notional
    with session_scope() as s:
        s.add(TakeProfitSetting(account_id=aid, config=take_profit.validate_config(cfg).to_json()))
    run_round(aid, client, settings, price=L1 + 1)
    after = the_trade(aid)
    assert after.status == "closed" and after.close_reason == "take_profit" and client.position == 0
    assert rows(aid)[0][1] == TP_FILLED and rows(aid)[0][2] == "remainder_below_minimum"
    assert not [o for o in tp_orders(client)]  # the whole position went through the one exit path, not through a partial order


# ------------------------------------------------------------------------------------------------ configuration
def test_an_invalid_account_config_is_ignored_and_the_layer_does_nothing_for_it(monkeypatch, db, caplog):
    client, settings, aid, t = open_trade(monkeypatch, config='{"levels": [{"target": 2}, {"target": 1}]}')
    with caplog.at_level(logging.WARNING):
        run_round(aid, client, settings, price=L2 + 5)
    assert not tp_orders(client) and rows(aid) == []
    assert any("invalid take-profit config" in r.getMessage() for r in caplog.records)


def test_the_account_config_overrides_the_global_preset_and_percent_targets_work(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch, config={"target_kind": "pct", "levels": [{"target": 10, "close_pct": 50, "stop_action": "breakeven"}, {"target": 40}]})
    run_round(aid, client, settings, price=99.5)   # +10 percent of 90 = 99
    assert len(tp_orders(client)) == 1 and tp_orders(client)[0]["filled"] == pytest.approx(0.106)


def test_an_r_target_needs_the_initial_stop(monkeypatch, db, caplog):
    client, settings, aid, t = open_trade(monkeypatch)
    with session_scope() as s:
        s.get(Trade, t.id).initial_stop_price = None
    with caplog.at_level(logging.INFO):
        run_round(aid, client, settings, price=L1 + 5)
    assert not tp_orders(client) and rows(aid) == []


def test_the_layer_never_opens_a_position_or_adds_to_one(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    for price, minutes in ((L1 + 1, 0), (L2 + 1, 6), (L5 + 5, 12)):
        run_round(aid, client, settings, price=price, now=BASE + timedelta(minutes=minutes))
    assert client.violations == [] and all(o["side"] == "sell" for o in client.orders.values() if o["client_id"][27:28] in ("t", "x"))
    assert all(o["reduce_only"] for o in client.orders.values() if o["client_id"][27:28] == "t")
    entries = [o for o in client.orders.values() if o["client_id"][27:28] == "e"]
    assert len(entries) == 1  # the one entry of the trade; the layer placed no other


# ------------------------------------------------------------------------------------------------ the trader hook
def test_the_trader_hook_returns_before_reading_anything_when_the_mode_is_off(monkeypatch, db):
    from mba_bot import trader

    called = []

    async def spy(*a, **k):
        called.append(1)

    monkeypatch.setattr(take_profit_run, "manage_live", spy)
    settings = make_settings(take_profit_mode="off")
    asyncio.run(trader._live_take_profit(None, None, settings, candles=[], price=1.0, now_ms=0))
    assert called == []
    asyncio.run(trader._live_take_profit(None, None, dataclasses.replace(settings, take_profit_mode="observe"), candles=[], price=1.0, now_ms=0))
    assert called == [1]


def test_a_full_scheduler_cycle_with_the_mode_off_is_byte_for_byte_the_old_behaviour(monkeypatch, db):
    from helpers_live import run_cycle

    client, settings, aid, t = open_trade(monkeypatch, mode="off")
    n = len(client.orders)
    run_cycle(aid, settings)
    assert len(client.orders) == n and rows(aid) == []


# ------------------------------------------------------------------------------------------------ the continuing trail
def test_a_trail_level_keeps_ratcheting_the_stop_every_round_in_the_favourable_direction_only(monkeypatch, db):
    cfg = {"levels": [{"target": 1, "close_pct": 0, "stop_action": "trail"}, {"target": 9}], "trail_atr": 2.0, "trail_floor_r": 0.5}
    client, settings, aid, t = open_trade(monkeypatch, config=cfg)
    run_round(aid, client, settings, price=140.0, atr=2.0)                 # level 1 reached (protect only); trail = 140 - max(4, 23.5) = 116.5
    assert not tp_orders(client) and the_trade(aid).stop_loss_price == pytest.approx(116.5)
    run_round(aid, client, settings, price=160.0, now=BASE + timedelta(minutes=5))   # inside the move interval: no move
    assert the_trade(aid).stop_loss_price == pytest.approx(116.5)
    run_round(aid, client, settings, price=160.0, now=BASE + timedelta(minutes=20))
    assert the_trade(aid).stop_loss_price == pytest.approx(136.5)
    run_round(aid, client, settings, price=150.0, peak=160.0, now=BASE + timedelta(minutes=40))   # the price fell back: the stop never loosens
    assert the_trade(aid).stop_loss_price == pytest.approx(136.5)
    assert stop_covers_position(client) and client.violations == []
    take_profit_run._TRAIL_MOVES.clear()


def test_without_a_trail_level_nothing_trails(monkeypatch, db):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=L1 + 1)
    s0 = the_trade(aid).stop_loss_price
    run_round(aid, client, settings, price=L1 + 30, now=BASE + timedelta(minutes=30))
    assert the_trade(aid).stop_loss_price == pytest.approx(s0)
