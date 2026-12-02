"""reduceOnly is not evidence that a closePosition order is wrong (src/mba_bot/exchange_target.py target_mismatches).

Binance's own answers for FINISHED closePosition orders carry reduceOnly=true although the bot sent none (seen on Binance demo in the owner-run states check). If a RESTING closePosition target is reported the same way (unproven),
every healthy target would read as mismatched: cancelled, re-numbered and placed again on every round.
PROVES (fake exchange with reports_reduce_only_on_close_position): a healthy resting target keeps the same client id and sequence over five rounds of check() and five recovery passes, with no cancel and no placement after the
first; a quantity-based reduceOnly order (closePosition false) is still NOT the planned target and is replaced; a wrong type, side, trigger or working type is still a mismatch whatever reduceOnly says; the stop comparison.
DOES NOT PROVE: what Binance reports for a resting order (the owner-run check_exchange_target_states.py prints it)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from helpers_live import live_context  # noqa: E402
from test_exchange_take_profit import conditionals, open_direct, on, targets  # noqa: E402,F401
from test_live_donchian import db  # noqa: E402,F401  (the database fixture)

from mba_bot import exchange_target, lifecycle, scheduler, strategy_guards  # noqa: E402
from mba_bot.db import session_scope  # noqa: E402
from mba_bot.models import Trade  # noqa: E402
from mba_bot.venue import ConditionalOrder  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(db, monkeypatch):
    lifecycle._MOVE_FAILURES.clear()
    exchange_target._UNREADABLE.clear()
    exchange_target._REFUSAL_LOGGED.clear()

    async def _alert(settings, text):
        return True

    monkeypatch.setattr(strategy_guards, "alert_owner", _alert)
    yield


def writes(client):
    return [c for c in client.calls if c[0] in ("create_order", "cancel_order")]


def rounds(client, settings, account_id, n=5):
    """n rounds of check() and n recovery passes (the 15 second light check)."""
    async def go():
        for _ in range(n):
            with session_scope(autoflush=False) as session:
                trade = session.query(Trade).filter(Trade.account_id == account_id).one()
                ctx = live_context(session, account_id, client, settings)
                await ctx.venue.prepare(managing=True)
                assert await exchange_target.check(ctx, trade) == "ok"
        for _ in range(n):
            await scheduler.recover_once(settings)

    asyncio.run(go())


@pytest.mark.parametrize("flag", [False, True])
def test_a_healthy_resting_target_stays_put_for_five_rounds_of_check_and_of_the_recovery_pass(monkeypatch, flag):
    client, settings, account_id = open_direct(monkeypatch, reports_reduce_only_on_close_position=flag)
    (first,) = targets(client)
    cid = first["client_id"]
    placed_before = len(writes(client))
    rounds(client, settings, account_id)
    assert writes(client)[placed_before:] == []  # no cancel and no placement after the first
    (still,) = targets(client)
    assert still["client_id"] == cid and still["status"] == "open"
    with session_scope() as s:
        t = s.query(Trade).filter(Trade.account_id == account_id).one()
        assert t.target_seq == 1 and t.target_state == "active" and t.target_fails == 0


@pytest.mark.parametrize("flag", [False, True])
def test_the_fake_reports_reduce_only_on_close_position_orders_only_when_asked(monkeypatch, flag):
    client, _, _ = open_direct(monkeypatch, reports_reduce_only_on_close_position=flag)
    rows = asyncio.run(client.fetch_open_orders(client.symbol, None, None, {"trigger": True}))
    assert rows and all(r["info"]["closePosition"] is True and r["info"]["reduceOnly"] is flag for r in rows)


# --- the comparison itself -------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def trade(side="long"):
    return SimpleNamespace(side=side, target_price=110.0, stop_loss_price=90.0)


def order(**kw):
    base = dict(client_id="x", order_type="TAKE_PROFIT_MARKET", side="sell", trigger_price=110.0, close_position=True, reduce_only=True, working_type="CONTRACT_PRICE")
    base.update(kw)
    return ConditionalOrder(**base)


def test_reduce_only_alone_is_not_a_mismatch_for_a_close_position_target():
    assert exchange_target.target_mismatches(order(reduce_only=True), trade(), 0.01) == []
    assert exchange_target.target_mismatches(order(reduce_only=False), trade(), 0.01) == []
    assert exchange_target.target_mismatches(order(reduce_only=None), trade(), 0.01) == []


def test_a_quantity_based_reduce_only_order_is_not_the_planned_target():
    assert exchange_target.target_mismatches(order(close_position=False, reduce_only=True), trade(), 0.01) == ["not_close_position"]
    assert exchange_target.target_mismatches(order(close_position=False, reduce_only=False), trade(), 0.01) == ["not_close_position"]


@pytest.mark.parametrize(
    "kw,want",
    [
        (dict(order_type="STOP_MARKET"), "wrong_type"),
        (dict(side="buy"), "wrong_side"),
        (dict(trigger_price=111.0), "wrong_trigger"),
        (dict(working_type="MARK_PRICE"), "wrong_working_type"),
    ],
)
def test_the_other_fields_still_decide_whatever_reduce_only_says(kw, want):
    assert want in exchange_target.target_mismatches(order(reduce_only=True, **kw), trade(), 0.01)


def stop_order(**kw):
    base = dict(client_id="s", order_type="STOP_MARKET", side="sell", trigger_price=90.0, close_position=True, reduce_only=True, working_type="MARK_PRICE")
    base.update(kw)
    return ConditionalOrder(**base)


def test_the_stop_comparison_accepts_both_ways_the_bot_places_a_stop_and_rejects_a_plain_order():
    assert exchange_target.stop_mismatches(stop_order(close_position=True, reduce_only=True), trade(), 0.01) == []  # closePosition, reported with reduceOnly
    assert exchange_target.stop_mismatches(stop_order(close_position=False, reduce_only=True), trade(), 0.01) == []  # the reduceOnly fallback stop (a quantity)
    assert exchange_target.stop_mismatches(stop_order(close_position=False, reduce_only=False), trade(), 0.01) == ["not_close_position"]


def test_a_resting_quantity_based_reduce_only_order_in_the_targets_place_is_replaced_by_a_close_position_target(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch, reports_reduce_only_on_close_position=True)
    (t,) = targets(client)
    t["close_position"], t["reduce_only"], t["amount"] = False, True, 0.5  # what a quantity-based order would look like
    async def go():
        with session_scope(autoflush=False) as session:
            trade_row = session.query(Trade).filter(Trade.account_id == account_id).one()
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            return await exchange_target.check(ctx, trade_row)

    assert asyncio.run(go()) == "placed"
    (new,) = targets(client)
    assert new["close_position"] is True and new["client_id"] != t["client_id"]
