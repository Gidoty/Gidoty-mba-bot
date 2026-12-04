"""The exchange-held 1R take-profit (src/mba_bot/exchange_target.py, docs/safety/exchange_take_profit.md).

PROVES (fake exchange): the target is a conditional TAKE_PROFIT_MARKET with closePosition (no quantity, no reduceOnly), placed only after the stop is confirmed, at entry plus R (long) or minus R (short); the exact ccxt request;
the refusal table for the setting; a trade that is open when the setting is switched on never gets a target and a trade that owns one is validated whatever the setting says later; the every-round check repairs a missing or
wrong target by a new deterministic id and never before the stop; leftovers are cancelled on every close and on sight and read back; the stop wins a slot; a target that would trigger at once closes through the exit path;
three failed tries leave the stop and an owner alert; the same signal cannot re-enter after a take-profit close; no order the bot places can open or increase a position; the call cost of a healthy round.
DOES NOT PROVE: what real Binance does (two closePosition orders on one position, what happens to the other when one fills, the conditional order limit, CONTRACT_PRICE on a spike, a leftover that outlives its position):
that is what ops/testnet/check_exchange_take_profit.py must prove on Binance DEMO, run by the owner."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ccxt
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from helpers_live import FakeNotifier, all_trades, futures_client, install, live_context, make_settings, new_account, run_reconcile, the_trade  # noqa: E402
from test_live_donchian import db  # noqa: E402,F401  (the database fixture)

from mba_bot import exchange_target, lifecycle, scheduler, strategy_guards, take_profit_run  # noqa: E402
from mba_bot.db import session_scope  # noqa: E402
from mba_bot.models import Trade  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(db, monkeypatch):
    lifecycle._MOVE_FAILURES.clear()
    exchange_target._UNREADABLE.clear()
    exchange_target._REFUSAL_LOGGED.clear()
    from mba_bot import protection_guard

    protection_guard._ALERTED.clear()
    alerts: list[str] = []

    async def _alert(settings, text):
        alerts.append(text)
        return True

    monkeypatch.setattr(strategy_guards, "alert_owner", _alert)
    monkeypatch.setattr(lifecycle, "_sleep", _no_sleep, raising=False)
    _clean.alerts = alerts
    yield
    lifecycle._MOVE_FAILURES.clear()
    exchange_target._UNREADABLE.clear()
    exchange_target._REFUSAL_LOGGED.clear()


async def _no_sleep(_):
    return None


def alerts() -> list[str]:
    return _clean.alerts


def on(**kw):
    return make_settings(max_notional_multiplier=100.0, exchange_take_profit=True, take_profit_mode="off", **kw)


def variant(settings, **kw):
    """The same settings (same encryption key, so the stored credentials still decrypt) with some fields changed."""
    return dataclasses.replace(settings, **kw)


def open_direct(monkeypatch, *, side="long", price=100.0, stop=90.0, qty=0.5, settings=None, strategy_id="ema_cross_atr_v1", **client_kw):
    """A real entry through lifecycle.open_live_trade on the fake exchange: the stop is placed and confirmed, then (setting on) the target."""
    settings = settings or on()
    client = futures_client(price=price, **client_kw)
    install(monkeypatch, client)
    account_id = new_account(settings, market_type="futures")

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            await ctx.venue.prepare()
            return await lifecycle.open_live_trade(ctx, side=side, quantity=qty, signal_price=price, stop_price=stop, risk_text="", strategy_id=strategy_id)

    asyncio.run(go())
    return client, settings, account_id


def recover(settings):
    asyncio.run(scheduler.recover_once(settings))


def conditionals(client, *, open_only=True):
    return [o for o in client.orders.values() if o["conditional"] and (o["status"] == "open" or not open_only)]


def targets(client, *, open_only=True):
    return [o for o in conditionals(client, open_only=open_only) if o.get("is_target")]


def stops(client):
    return [o for o in conditionals(client) if not o.get("is_target")]


def call_counts(client) -> Counter:
    return Counter(c[0] for c in client.calls)


def target_creates(client) -> list[tuple]:
    return [c for c in client.calls if c[0] == "create_order" and "takeProfitPrice" in c[6]]


def assert_nothing_can_open_or_increase(client):
    """Every order the bot placed other than the entry is a closePosition or reduceOnly order; the fake recorded no breach."""
    assert not client.violations, client.violations
    for o in client.orders.values():
        if o["client_id"].endswith("e"):
            continue
        if o["conditional"]:
            assert o["close_position"] or o["reduce_only"], o["client_id"]
        else:
            assert o["reduce_only"], o["client_id"]


# --- 1. the order: type, parameters, sequence ----------------------------------------------------------------------------------------------------------------------------------------------------------------------


def test_long_target_is_placed_after_the_stop_at_entry_plus_one_r(monkeypatch):
    client, _, account_id = open_direct(monkeypatch, side="long", price=100.0, stop=90.0)
    trade = the_trade(account_id)
    (o,) = targets(client)
    assert o["status"] == "open" and o["close_position"] is True and o["reduce_only"] is False and o["amount"] == 0.0
    assert o["order_type"] == "TAKE_PROFIT_MARKET" and o["working_type"] == "CONTRACT_PRICE" and o["side"] == "sell"
    assert o["trigger"] == pytest.approx(110.0)
    assert trade.target_price == pytest.approx(110.0) and trade.target_state == "active" and trade.target_fails == 0 and trade.target_seq == 1
    (s,) = stops(client)
    assert s["working_type"] == "MARK_PRICE" and s["close_position"] is True  # the stop keeps MARK_PRICE
    order_calls = [c for c in client.calls if c[0] == "create_order"]
    kinds = ["target" if "takeProfitPrice" in c[6] else ("stop" if "stopLossPrice" in c[6] else "other") for c in order_calls]
    assert kinds.index("stop") < kinds.index("target")  # the stop first
    assert_nothing_can_open_or_increase(client)


def test_short_target_is_the_mirror(monkeypatch):
    client, _, account_id = open_direct(monkeypatch, side="short", price=100.0, stop=110.0)
    trade = the_trade(account_id)
    (o,) = targets(client)
    assert o["side"] == "buy" and o["trigger"] == pytest.approx(90.0) and o["close_position"] is True
    assert trade.target_price == pytest.approx(90.0)
    assert_nothing_can_open_or_increase(client)


def test_trigger_rounding_is_never_below_1r_for_a_long_and_mirrored_for_a_short(monkeypatch):
    client, _, account_id = open_direct(monkeypatch)
    from mba_bot.venue import build_venue

    venue = build_venue(client, market_type="futures", pair="BTC/USDT")
    asyncio.run(venue.prepare(managing=True))
    assert venue.round_target(109.991, side="long") == pytest.approx(110.00)  # up
    assert venue.round_target(109.999, side="long") == pytest.approx(110.00)
    assert venue.round_target(90.009, side="short") == pytest.approx(90.00)  # down
    assert venue.round_target(90.001, side="short") == pytest.approx(90.00)
    assert venue.round_target(110.00, side="long") == pytest.approx(110.00)


def test_exact_ccxt_request_fields_for_the_target_and_the_stop():
    """Real ccxt 4.5.88 (no network): takeProfitPrice becomes POST /fapi/v1/algoOrder with type TAKE_PROFIT_MARKET, closePosition true, no quantity and no reduceOnly. Dummy key and secret."""
    import ccxt.async_support as ccxt_async

    from mba_bot.venue import FuturesVenue, MarketRules

    seen: list[tuple[str, str, str]] = []

    class Stop(Exception):
        pass

    async def run():
        ex = ccxt_async.binanceusdm({"apiKey": "dummy", "secret": "dummy"})
        market = {
            "id": "BTCUSDT", "symbol": "BTC/USDT:USDT", "base": "BTC", "quote": "USDT", "settle": "USDT", "baseId": "BTC", "quoteId": "USDT", "settleId": "USDT", "type": "swap", "spot": False,
            "margin": False, "swap": True, "future": False, "option": False, "contract": True, "linear": True, "inverse": False, "contractSize": 1.0, "expiry": None, "strike": None, "optionType": None,
            "active": True, "taker": 0.0005, "maker": 0.0002, "precision": {"amount": 0.001, "price": 0.1}, "limits": {"amount": {"min": 0.001, "max": None}, "cost": {"min": 5}},
            "info": {"orderTypes": ["LIMIT", "MARKET", "STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET"]},
        }
        ex.markets = {"BTC/USDT:USDT": market}
        ex.markets_by_id = {"BTCUSDT": [market]}
        ex.symbols = ["BTC/USDT:USDT"]

        async def lm(*a, **k):
            return ex.markets

        async def fake_fetch(url, method="GET", headers=None, body=None):
            seen.append((method, url, body or ""))
            raise Stop()

        ex.load_markets = lm
        ex.fetch = fake_fetch
        venue = FuturesVenue(ex, "BTC/USDT")
        venue.rules = MarketRules(step=0.001, min_qty=0.001, max_qty=None, market_step=0.001, market_min_qty=0.001, market_max_qty=None, tick=0.1, min_notional=5.0, order_types=frozenset())
        for call in (
            lambda: venue.place_take_profit(side="long", trigger_price=110.0, client_id="mbaTARGETID", working_type="CONTRACT_PRICE"),
            lambda: venue.place_protection(side="long", quantity=0.5, stop_price=90.0, client_id="mbaSTOPID", entry_price=100.0),
        ):
            try:
                await call()
            except Stop:
                pass
            except Exception:  # noqa: BLE001
                pass
        await ex.close()

    asyncio.run(run())
    assert len(seen) >= 2
    tp = [x for x in seen if "clientAlgoId=mbaTARGETID" in x[2] or "clientAlgoId=mbaTARGETID" in x[1]][0]
    method, url, body = tp
    assert method == "POST" and url.endswith("/fapi/v1/algoOrder")
    fields = dict(p.split("=", 1) for p in (body if body else url.split("?", 1)[1]).split("&"))
    assert fields["type"] == "TAKE_PROFIT_MARKET" and fields["side"] == "SELL" and fields["algoType"] == "CONDITIONAL"
    assert fields["closePosition"] == "true" and fields["workingType"] == "CONTRACT_PRICE" and float(fields["triggerPrice"]) == 110.0
    assert "quantity" not in fields and "reduceOnly" not in fields and "timeInForce" not in fields and "priceProtect" not in fields
    st = [x for x in seen if "clientAlgoId=mbaSTOPID" in x[2] or "clientAlgoId=mbaSTOPID" in x[1]][0]
    sfields = dict(p.split("=", 1) for p in (st[2] if st[2] else st[1].split("?", 1)[1]).split("&"))
    assert sfields["type"] == "STOP_MARKET" and sfields["workingType"] == "MARK_PRICE" and sfields["closePosition"] == "true"


def test_stop_first_no_target_when_the_stop_cannot_be_placed(monkeypatch):
    client = futures_client(price=100.0)
    client.fail("create_order", role="stop", exc=ccxt.ExchangeError("boom"), times=20)
    install(monkeypatch, client)
    settings = on()
    account_id = new_account(settings, market_type="futures")

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            await ctx.venue.prepare()
            await lifecycle.open_live_trade(ctx, side="long", quantity=0.5, signal_price=100.0, stop_price=90.0, risk_text="")

    asyncio.run(go())
    assert not target_creates(client) and not targets(client)
    assert the_trade(account_id).target_price is None


def test_default_off_places_nothing_and_stores_no_plan(monkeypatch):
    client, _, account_id = open_direct(monkeypatch, settings=make_settings(max_notional_multiplier=100.0))
    trade = the_trade(account_id)
    assert trade.target_price is None and trade.target_state is None and not target_creates(client) and len(stops(client)) == 1
    assert make_settings().exchange_take_profit is False  # the setting defaults OFF


# --- 2. the refusal table (design section 12) ---------------------------------------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "setting, mode, preset, expected",
    [
        (False, "off", "example_five_step", None),  # OFF with any preset: today's behaviour
        (False, "live", "example_five_step", None),
        (False, "paper", "full_close_1r", None),
        (True, "live", "example_five_step", exchange_target.REFUSE_FIVE_STEP),  # ON with the ladder: REFUSED
        (True, "paper", "example_five_step", exchange_target.REFUSE_FIVE_STEP),
        (True, "live", "full_close_1r", exchange_target.REFUSE_FULL_CLOSE),  # ON with full_close_1r: REFUSED
        (True, "observe", "full_close_1r", exchange_target.REFUSE_FULL_CLOSE),
        (True, "live", "example_two_step", exchange_target.REFUSE_LAYER_ON),  # any other preset on a running layer: the same conflict
        (True, "off", "example_five_step", None),  # ON with the polled layer off: ALLOWED (the preset name is irrelevant)
        (True, "off", "full_close_1r", None),
    ],
)
def test_refusal_table_rows(setting, mode, preset, expected):
    s = make_settings(exchange_take_profit=setting, take_profit_mode=mode, take_profit_preset=preset)
    assert exchange_target.conflict_code(s) == expected
    assert exchange_target.active(s) == (setting and expected is None)
    assert (exchange_target.validate(s) == []) == (expected is None)


def test_a_refusal_is_logged_once_and_never_changes_a_setting(caplog):
    s = make_settings(exchange_take_profit=True, take_profit_mode="live", take_profit_preset="example_five_step")
    with caplog.at_level(logging.ERROR):
        assert exchange_target.active(s) is False and exchange_target.active(s) is False
    lines = [r for r in caplog.records if "REFUSED" in r.getMessage()]
    assert len(lines) == 1 and "polled_five_step_ladder" in lines[0].getMessage()
    assert s.take_profit_mode == "live" and s.exchange_take_profit is True  # nothing was changed


def test_with_the_layer_on_a_new_trade_gets_no_target_and_keeps_its_stop(monkeypatch):
    client, _, account_id = open_direct(monkeypatch, settings=make_settings(max_notional_multiplier=100.0, exchange_take_profit=True, take_profit_mode="live", take_profit_preset="example_five_step"))
    assert not target_creates(client) and the_trade(account_id).target_price is None and len(stops(client)) == 1


def test_the_setting_validator_is_wired_into_start_up(monkeypatch, caplog):
    called = []
    monkeypatch.setattr(exchange_target, "active", lambda s: called.append(s) or False)

    async def fake_recover(*a, **k):
        raise asyncio.CancelledError()

    monkeypatch.setattr(scheduler, "recover_once", fake_recover)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scheduler.run_forever(make_settings()))
    assert called


# --- 3. existing trades and the setting (design section 12, addendum 3) ---------------------------------------------------------------------------------------------------------------------------------------------


def test_a_trade_open_when_the_setting_is_switched_on_never_gets_a_target(monkeypatch):
    off = make_settings(max_notional_multiplier=100.0)
    client, _, account_id = open_direct(monkeypatch, settings=off)
    assert the_trade(account_id).target_price is None
    switched_on = variant(off, exchange_take_profit=True, take_profit_mode="off")
    recover(switched_on)
    run_reconcile(account_id, switched_on)
    assert not target_creates(client) and not targets(client) and the_trade(account_id).target_price is None



def test_a_trade_that_owns_a_target_is_validated_even_after_the_setting_is_switched_off(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (o,) = targets(client)
    o["status"] = "canceled"  # something removed it
    off = variant(settings, exchange_take_profit=False)
    recover(off)
    (n,) = targets(client)
    assert n["client_id"] != o["client_id"] and the_trade(account_id).target_seq == 2


def _run_polled_layer(client, settings, account_id, price):
    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            trade = session.get(Trade, the_trade(account_id).id)

            async def buf():
                return 0.0

            client.calls.clear()
            client.price = price  # set directly: no crossing event, so the target (110) stays on the book
            await take_profit_run.manage_live(ctx, trade, price=price, atr=2.0, now_ms=0, cost_buffer=buf)

    asyncio.run(go())


def _polled_sells(client):
    return [c for c in client.calls if c[0] == "create_order" and "reduceOnly" in c[6]]


def test_the_polled_layer_acts_on_a_trade_without_a_target_control(monkeypatch):
    """The control for the next test: the same layer, the same price, a trade that owns no target. It does place its reduce-only exit, so 'it sent nothing' below means something."""
    client, settings, account_id = open_direct(monkeypatch, settings=make_settings(max_notional_multiplier=100.0))
    layer = variant(settings, take_profit_mode="live", take_profit_live_enabled=True, take_profit_preset="example_five_step")
    _run_polled_layer(client, layer, account_id, 125.0)
    assert _polled_sells(client), "the control must show the layer acting at this price"


def test_a_setting_change_while_a_trade_is_open_does_not_change_that_trade(monkeypatch):
    """Stored rows govern: the trade that owns a target is skipped by the polled layer even after TAKE_PROFIT_MODE is switched to live, and the target stays."""
    client, settings, account_id = open_direct(monkeypatch)
    layer = variant(settings, exchange_take_profit=False, take_profit_mode="live", take_profit_live_enabled=True, take_profit_preset="example_five_step")
    _run_polled_layer(client, layer, account_id, 125.0)
    assert len(targets(client)) == 1 and len(stops(client)) == 1
    assert _polled_sells(client) == []  # the layer sent nothing
    t = the_trade(account_id)
    assert t.target_price == pytest.approx(110.0) and t.status == "open"


# --- 4. the stale-order cleanup keeps the target ------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def test_cleanup_stale_keeps_the_target_id(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (o,) = targets(client)
    run_reconcile(account_id, settings)
    run_reconcile(account_id, settings)
    assert o["status"] == "open" and len(targets(client)) == 1
    assert not [c for c in client.calls if c[0] == "cancel_order" and c[1].endswith("g1")]


# --- 5. the recovery loop: healthy trades, call cost -------------------------------------------------------------------------------------------------------------------------------------------------------------------


def test_recovery_checks_a_healthy_trade_with_one_open_orders_call_and_one_position_read(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    recover(settings)  # a first round warms the venue's account-mode cache
    client.calls.clear()
    recover(settings)
    c = call_counts(client)
    open_calls = [x for x in client.calls if x[0] == "fetch_open_orders"]
    assert len(open_calls) == 1 and open_calls[0][1] is True  # ONE open-orders call, conditional only
    assert c["fetch_positions"] <= 1 and c["create_order"] == 0 and c["cancel_order"] == 0
    assert len(targets(client)) == 1 and the_trade(account_id).status == "open"


def test_a_missing_target_is_replaced_within_one_recovery_round_by_a_new_id(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (o,) = targets(client)
    o["status"] = "canceled"
    recover(settings)
    (n,) = targets(client)
    assert n["client_id"] != o["client_id"] and n["trigger"] == pytest.approx(110.0)
    assert len(target_creates(client)) == 2 and the_trade(account_id).target_seq == 2


def test_a_wrong_trigger_is_replaced(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (o,) = targets(client)
    o["trigger"] = 120.0
    recover(settings)
    assert o["status"] == "canceled"
    (n,) = targets(client)
    assert n["trigger"] == pytest.approx(110.0)


def test_a_wrong_working_type_is_replaced(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (o,) = targets(client)
    o["working_type"] = "MARK_PRICE"
    recover(settings)
    (n,) = targets(client)
    assert n["working_type"] == "CONTRACT_PRICE" and o["status"] == "canceled"


def test_a_missing_stop_is_repaired_before_any_target_work(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (s,) = stops(client)
    (o,) = targets(client)
    s["status"] = "canceled"
    o["status"] = "canceled"
    client.calls.clear()
    recover(settings)
    creates = [c for c in client.calls if c[0] == "create_order"]
    kinds = ["target" if "takeProfitPrice" in c[6] else "stop" for c in creates]
    assert "stop" in kinds and ("target" not in kinds or kinds.index("stop") < kinds.index("target"))
    assert len(stops(client)) == 1


def test_the_check_never_places_a_target_while_the_stop_is_missing(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (s,) = stops(client)
    (o,) = targets(client)
    s["status"] = "canceled"
    o["status"] = "canceled"
    client.fail("create_order", role="stop", exc=ccxt.ExchangeError("down"), times=20)  # the stop cannot be re-placed
    client.calls.clear()
    asyncio.run(_check_once(account_id, client, settings))
    assert not target_creates(client) and not targets(client)


async def _check_once(account_id, client, settings):
    with session_scope(autoflush=False) as session:
        ctx = live_context(session, account_id, client, settings)
        await ctx.venue.prepare(managing=True)
        trade = session.get(Trade, the_trade(account_id).id)
        return await exchange_target.check(ctx, trade)


# --- 6. leftovers --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def test_the_target_fires_the_trade_is_booked_once_and_nothing_is_left(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)  # Binance triggers the target: a taker market fill
    assert client.position == 0
    recover(settings)
    t = the_trade(account_id)
    assert t.status == "closed" and t.close_reason == "take_profit_market" and t.exit_price == pytest.approx(110.0)
    assert t.pnl == pytest.approx((110.0 - 100.0) * 0.5) and t.protection_status == "cancelled"
    assert t.exit_fee_quote == pytest.approx(0.5 * 110.0 * client.fee_rate)  # read from the account's own fill, not assumed
    assert not conditionals(client)  # no order left
    from mba_bot.models import TRADE_CLOSED

    assert t.status == TRADE_CLOSED  # a terminal status frees the live slot
    recover(settings)
    again = the_trade(account_id)
    assert again.status == "closed" and again.closed_at == t.closed_at and again.pnl == t.pnl


def test_the_stop_fires_the_target_is_cancelled_and_read_back(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(90.0)
    assert client.position == 0 and targets(client)  # the target is still on the book after the stop closed the position
    recover(settings)
    t = the_trade(account_id)
    assert t.status == "closed" and t.close_reason == "exchange_stop_triggered"
    assert not conditionals(client)


def test_stop_and_target_in_the_same_round_book_one_close_with_the_stop_label(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)  # the target fires and closes the position ...
    (s,) = stops(client)
    s["status"] = "closed"  # ... and the stop is reported triggered in the same round
    recover(settings)
    rows = all_trades(account_id)
    assert len(rows) == 1 and rows[0].status == "closed" and rows[0].close_reason == "exchange_stop_triggered"
    assert not conditionals(client)


def test_closed_by_hand_cancels_the_leftover_and_a_new_position_is_not_closed(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch, leftover_survives_flat=True)
    client.externally_close_position(100.0)  # the customer closes by hand
    assert targets(client)  # the closePosition orders are still on the book
    recover(settings)
    assert the_trade(account_id).status == "closed" and not conditionals(client)
    client.position = 0.3  # the customer opens a NEW position by hand
    client.move_price(111.0)  # the old trigger is crossed
    assert client.position == 0.3  # nothing closed it


def test_without_the_cleanup_the_leftover_would_close_the_new_position(monkeypatch):
    """The control for the test above: the fake models a surviving closePosition order, and it does close a new position."""
    client, settings, account_id = open_direct(monkeypatch, leftover_survives_flat=True)
    client.externally_close_position(100.0)
    client.position = 0.3
    client.move_price(111.0)
    assert client.position == 0.0


def test_a_leftover_on_the_book_after_a_close_is_cancelled_on_sight_within_one_recovery_round(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)
    recover(settings)
    assert the_trade(account_id).status == "closed"
    # a leftover appears after the close (a late or repeated placement): the trade closed a moment ago, so the symbol is swept
    asyncio.run(client.create_order(client.symbol, "market", "sell", None, None, {"takeProfitPrice": 130.0, "workingType": "CONTRACT_PRICE", "clientOrderId": "mba" + the_trade(account_id).id.replace("-", "")[:24] + "g9", "closePosition": True}))
    assert len(targets(client)) == 1
    client.calls.clear()
    recover(settings)
    assert not conditionals(client)
    assert len([c for c in client.calls if c[0] == "fetch_open_orders"]) >= 2  # the sweep read the orders, cancelled, and read back


def test_a_stale_bot_order_next_to_a_healthy_trade_is_cancelled_on_sight(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    asyncio.run(client.create_order(client.symbol, "market", "sell", None, None, {"takeProfitPrice": 130.0, "workingType": "CONTRACT_PRICE", "clientOrderId": "mba" + the_trade(account_id).id.replace("-", "")[:24] + "g7", "closePosition": True}))
    assert len(targets(client)) == 2
    recover(settings)
    assert len(targets(client)) == 1 and targets(client)[0]["client_id"].endswith("g1")


def test_a_leftover_that_cannot_be_cancelled_alerts_the_owner(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.fail("cancel_order", role="target", exc=ccxt.RequestTimeout("timeout"), times=50)
    client.move_price(110.0)  # fired; position flat
    (o,) = [x for x in client.orders.values() if x.get("is_target")]
    o["status"] = "open"  # the exchange kept it (a leftover that will not cancel)
    recover(settings)
    assert any("leftover_not_cancelled" in a for a in alerts())


def test_a_second_close_attempt_on_a_closed_trade_changes_nothing(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)
    recover(settings)
    first = the_trade(account_id)
    stale = {"pnl": first.pnl, "closed_at": first.closed_at, "reason": first.close_reason, "price": first.exit_price}

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            tr = session.get(Trade, first.id)
            tr.status = "open"  # a stale object that still believes the trade is open
            session.expunge(tr)
            from mba_bot.models import Trade as T

            fresh = session.get(T, first.id)
            await lifecycle.finalize_exchange_close(ctx, fresh, reason="externally_closed")

    asyncio.run(go())
    again = the_trade(account_id)
    assert (again.pnl, again.closed_at, again.close_reason, again.exit_price) == (stale["pnl"], stale["closed_at"], stale["reason"], stale["price"])


# --- 7. a target that would trigger at once; failures; limits -------------------------------------------------------------------------------------------------------------------------------------------------------------


def _fail_first_target_placement(client):
    client.fail("create_order", role="target", exc=ccxt.RequestTimeout("timeout"), times=1)


@pytest.mark.parametrize("side, price, stop, beyond", [("long", 100.0, 90.0, 111.0), ("short", 100.0, 110.0, 89.0)])
def test_price_already_beyond_the_target_closes_through_the_exit_path(monkeypatch, side, price, stop, beyond):
    client = futures_client(price=price)
    _fail_first_target_placement(client)  # the first placement fails: the plan stays, the target is not on the book
    install(monkeypatch, client)
    settings = on()
    account_id = new_account(settings, market_type="futures")

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            await ctx.venue.prepare()
            await lifecycle.open_live_trade(ctx, side=side, quantity=0.5, signal_price=price, stop_price=stop, risk_text="")

    asyncio.run(go())
    assert the_trade(account_id).target_fails == 1 and not targets(client)
    client.move_price(beyond)  # a stale placement after an outage: price is past the target
    recover(settings)
    t = the_trade(account_id)
    assert t.status == "closed" and t.close_reason == "take_profit_immediate"
    assert not conditionals(client) and client.position == 0
    assert len(target_creates(client)) == 1  # no second placement: the target was never left on the book
    exits = [o for o in client.orders.values() if not o["conditional"] and o["reduce_only"]]
    assert len(exits) == 1  # booked once
    assert_nothing_can_open_or_increase(client)


@pytest.mark.parametrize("side, price, stop", [("long", 100.0, 90.0), ("short", 100.0, 110.0)])
def test_price_exactly_on_the_trigger_counts_as_reached(monkeypatch, side, price, stop):
    client = futures_client(price=price, allow_immediate_target=True)  # an exchange that would ACCEPT the order: the bot must not rely on a refusal
    _fail_first_target_placement(client)
    install(monkeypatch, client)
    settings = on()
    account_id = new_account(settings, market_type="futures")

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            await ctx.venue.prepare()
            await lifecycle.open_live_trade(ctx, side=side, quantity=0.5, signal_price=price, stop_price=stop, risk_text="")

    asyncio.run(go())
    trig = the_trade(account_id).target_price
    client.price = trig  # exactly on the trigger (no crossing event: the order is not on the book)
    recover(settings)
    assert the_trade(account_id).close_reason == "take_profit_immediate" and not targets(client)


@pytest.mark.parametrize("code, text", [(-2021, "Order would immediately trigger."), (-4142, "REJECT: take profit or stop order will be triggered immediately")])
def test_the_exchange_refusing_a_target_as_immediate_closes_through_the_exit_path(monkeypatch, code, text):
    client = futures_client(price=100.0)
    client.fail("create_order", role="target", exc=ccxt.InvalidOrder('binanceusdm {"code":%d,"msg":"%s"}' % (code, text)), times=1)
    install(monkeypatch, client)
    settings = on()
    account_id = new_account(settings, market_type="futures")

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            await ctx.venue.prepare()
            await lifecycle.open_live_trade(ctx, side="long", quantity=0.5, signal_price=100.0, stop_price=90.0, risk_text="")

    asyncio.run(go())
    t = the_trade(account_id)
    assert t.status == "closed" and t.close_reason == "take_profit_immediate" and not targets(client) and client.position == 0


def test_three_failed_tries_keep_the_stop_alert_the_owner_and_close_nothing(monkeypatch):
    client = futures_client(price=100.0)
    client.fail("create_order", role="target", exc=ccxt.ExchangeError("boom"), times=50)
    install(monkeypatch, client)
    settings = on()
    account_id = new_account(settings, market_type="futures")

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            await ctx.venue.prepare()
            await lifecycle.open_live_trade(ctx, side="long", quantity=0.5, signal_price=100.0, stop_price=90.0, risk_text="")

    asyncio.run(go())
    assert the_trade(account_id).target_fails == 1  # try 1 (at the entry)
    recover(settings)  # try 2
    assert the_trade(account_id).target_state == "planned" and not alerts()
    recover(settings)  # try 3
    t = the_trade(account_id)
    assert t.target_fails == 3 and t.target_state == "take_profit_unavailable"
    assert len(alerts()) == 1 and "take_profit_unavailable" in alerts()[0]
    n = len(target_creates(client))
    recover(settings)
    recover(settings)
    assert len(target_creates(client)) == n == 3  # no more tries
    assert t.status == "open" and client.position == 0.5 and len(stops(client)) == 1  # the stop stays, nothing was closed
    assert len(alerts()) == 1


def test_the_conditional_order_limit_is_handled_explicitly(monkeypatch):
    """-4045: the stop already uses the one allowed slot, the target is refused three times, the owner is told, the stop stays."""
    client, settings, account_id = open_direct(monkeypatch, max_conditional_orders=1)
    assert the_trade(account_id).target_fails == 1 and not targets(client)
    recover(settings)
    recover(settings)
    t = the_trade(account_id)
    assert t.target_state == "take_profit_unavailable" and any("slot_limit" in a for a in alerts()) and len(stops(client)) == 1 and t.status == "open"


def test_a_second_closeposition_order_refused_is_a_placement_failure_with_its_own_reason(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch, reject_second_close_stop=True)
    recover(settings)
    recover(settings)
    t = the_trade(account_id)
    assert not targets(client) and t.target_state == "take_profit_unavailable"
    assert any("coexist_refused" in a for a in alerts()) and len(stops(client)) == 1 and t.status == "open"


def test_a_stop_move_wins_the_slot_from_the_target(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch, max_conditional_orders=2)
    assert len(targets(client)) == 1 and len(stops(client)) == 1

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            trade = session.get(Trade, the_trade(account_id).id)
            return await lifecycle.move_stop(ctx, trade, new_stop=95.0, current_price=105.0, reason="profit_lock")

    assert asyncio.run(go()) == "moved"
    (s,) = stops(client)
    assert s["trigger"] == pytest.approx(95.0)
    assert the_trade(account_id).stop_loss_price == pytest.approx(95.0)
    recover(settings)  # the target is re-placed afterwards, with a new id
    (n,) = targets(client)
    assert n["client_id"].endswith("g2") and the_trade(account_id).target_seq == 2


def test_when_the_target_cannot_come_back_after_a_stop_move_the_stop_still_won(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch, max_conditional_orders=2)
    client.fail("create_order", role="target", exc=ccxt.ExchangeError("down"), times=50)

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            trade = session.get(Trade, the_trade(account_id).id)
            return await lifecycle.move_stop(ctx, trade, new_stop=95.0, current_price=105.0, reason="profit_lock")

    assert asyncio.run(go()) == "moved"
    for _ in range(3):
        recover(settings)
    t = the_trade(account_id)
    assert t.target_state == "take_profit_unavailable" and len(stops(client)) == 1 and stops(client)[0]["trigger"] == pytest.approx(95.0)


def test_a_partly_filled_market_order_after_the_trigger_is_finished_through_the_exit_path(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)
    client.position = 0.2  # Binance's market order filled only part of the position
    recover(settings)
    t = the_trade(account_id)
    assert t.status == "closed" and t.close_reason == "take_profit_market" and client.position == 0
    assert not conditionals(client)


def test_an_unreadable_exchange_is_not_a_finding_but_two_rounds_alert(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.fail("fetch_open_orders", exc=ccxt.RequestTimeout("t"), times=50)
    asyncio.run(_check_once(account_id, client, settings))
    assert not alerts()
    asyncio.run(_check_once(account_id, client, settings))
    assert any("orders_unreadable" in a for a in alerts())
    assert the_trade(account_id).status == "open" and len(stops(client)) == 1


def test_check_places_nothing_while_the_trade_is_not_open_and_protected(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    (o,) = targets(client)
    o["status"] = "canceled"
    with session_scope() as session:
        tr = session.get(Trade, the_trade(account_id).id)
        tr.protection_status = "pending"  # the stop is not confirmed
    client.calls.clear()
    assert asyncio.run(_check_once(account_id, client, settings)) == "stop_first"
    assert not target_creates(client) and not targets(client)


def test_check_itself_cancels_a_stale_bot_order_on_sight(monkeypatch):
    """Direct call of check() (no reconcile cleanup in front of it): a bot order that is neither the current stop nor the target is cancelled and read back."""
    client, settings, account_id = open_direct(monkeypatch)
    stale = "mba" + the_trade(account_id).id.replace("-", "")[:24] + "g7"
    asyncio.run(client.create_order(client.symbol, "market", "sell", None, None, {"takeProfitPrice": 130.0, "workingType": "CONTRACT_PRICE", "clientOrderId": stale, "closePosition": True}))
    assert len(targets(client)) == 2
    assert asyncio.run(_check_once(account_id, client, settings)) == "ok"
    assert [o["client_id"] for o in targets(client)] == [exchange_target.target_cid(the_trade(account_id))]


def test_a_sweep_that_cannot_cancel_alerts_the_owner(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)
    recover(settings)
    assert the_trade(account_id).status == "closed"
    asyncio.run(client.create_order(client.symbol, "market", "sell", None, None, {"takeProfitPrice": 130.0, "workingType": "CONTRACT_PRICE", "clientOrderId": "mba" + the_trade(account_id).id.replace("-", "")[:24] + "g9", "closePosition": True}))
    client.fail("cancel_order", role="target", exc=ccxt.RequestTimeout("timeout"), times=50)
    recover(settings)
    assert any("leftover_not_cancelled" in a for a in alerts())


# --- 7b. Card Q: a new trade on the same pair must never meet the leftover sweep ---------------------------------------------------------------------------------------------------------------------------------------


def _target_trade_closed_then_new_trade_without_a_plan(monkeypatch):
    """The reviewer's steps: (1) a target trade closes by its take-profit; (2) a fresh candle opens and a NEW trade opens on the same pair while the setting is off, so it owns no target."""
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)
    recover(settings)
    old = the_trade(account_id)
    assert old.status == "closed" and old.close_reason == "take_profit_market"
    off = variant(settings, exchange_take_profit=False)
    opened_at = old.opened_at if old.opened_at.tzinfo else old.opened_at.replace(tzinfo=timezone.utc)

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, off, entries_allowed=True)
            ctx.now = opened_at + timedelta(hours=2)  # a fresh candle
            await ctx.venue.prepare()
            return await lifecycle.open_live_trade(ctx, side="long", quantity=0.5, signal_price=110.0, stop_price=100.0, risk_text="")

    assert asyncio.run(go()) is not None
    new = the_trade(account_id)
    assert new.id != old.id and new.status == "open" and new.target_price is None
    assert len(stops(client)) == 1 and client.position == 0.5
    return client, settings, account_id, old, new


def test_a_new_trade_without_a_plan_keeps_its_stop_when_the_recovery_round_runs_inside_the_sweep_window(monkeypatch):
    client, settings, account_id, old, new = _target_trade_closed_then_new_trade_without_a_plan(monkeypatch)
    recover(settings)  # still inside 10 minutes of the close
    assert len(stops(client)) == 1 and stops(client)[0]["client_id"].endswith(f"s{new.protection_attempt}") and client.position == 0.5
    recover(settings)
    assert len(stops(client)) == 1 and the_trade(account_id).status == "open"


def test_the_recovery_pass_does_not_even_call_the_sweep_for_a_pair_with_any_open_trade(monkeypatch):
    """Fix 1 on its own: check_targets_account skips the pair, so sweep_leftovers is never reached."""
    client, settings, account_id, old, new = _target_trade_closed_then_new_trade_without_a_plan(monkeypatch)
    calls = []
    real = exchange_target.sweep_leftovers

    async def spy(ctx, trade):
        calls.append(trade.id)
        return await real(ctx, trade)

    monkeypatch.setattr(exchange_target, "sweep_leftovers", spy)
    recover(settings)
    assert calls == []


def test_the_sweep_itself_never_cancels_the_current_stop_of_a_trade_open_on_the_symbol(monkeypatch):
    """Fix 2 on its own: sweep_leftovers is called directly for the closed trade while the new trade rests on the same symbol. Its stop is spared; a real leftover next to it is cancelled."""
    client, settings, account_id, old, new = _target_trade_closed_then_new_trade_without_a_plan(monkeypatch)
    leftover = "mba" + old.id.replace("-", "")[:24] + "g9"
    asyncio.run(client.create_order(client.symbol, "market", "sell", None, None, {"takeProfitPrice": 130.0, "workingType": "CONTRACT_PRICE", "clientOrderId": leftover, "closePosition": True}))

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            return await exchange_target.sweep_leftovers(ctx, session.get(Trade, old.id))

    assert asyncio.run(go()) == "leftover_cancelled"
    assert [o["client_id"] for o in stops(client)] == [lifecycle.client_id(new, "stop", new.protection_attempt)] and not targets(client) and client.position == 0.5


def test_a_second_trade_with_a_target_is_spared_too(monkeypatch):
    """The spared ids include the target id of an open trade."""
    client, settings, account_id, old, new = _target_trade_closed_then_new_trade_without_a_plan(monkeypatch)
    with session_scope() as session:
        tr = session.get(Trade, new.id)
        tr.target_price, tr.target_seq, tr.target_state, tr.target_fails = 120.0, 1, "active", 0
    tcid = lifecycle.client_id(new, "target", 1)
    asyncio.run(client.create_order(client.symbol, "market", "sell", None, None, {"takeProfitPrice": 120.0, "workingType": "CONTRACT_PRICE", "clientOrderId": tcid, "closePosition": True}))

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            return await exchange_target.sweep_leftovers(ctx, session.get(Trade, old.id))

    assert asyncio.run(go()) == "clean" and [o["client_id"] for o in targets(client)] == [tcid] and len(stops(client)) == 1


def test_the_cleanup_after_a_close_spares_another_trade_open_on_the_symbol(monkeypatch):
    """Every place that cancels bot orders by symbol: _clear_leftover_orders (close time) spares the ids of another open trade, and never spares the trade being closed."""
    client, settings, account_id, old, new = _target_trade_closed_then_new_trade_without_a_plan(monkeypatch)

    async def go(closing):
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings)
            await ctx.venue.prepare(managing=True)
            await lifecycle._clear_leftover_orders(ctx, account_id, owns_target=True, closing_trade_id=closing)

    asyncio.run(go(old.id))
    assert len(stops(client)) == 1 and client.position == 0.5  # the new trade's stop survived the old trade's cleanup
    asyncio.run(go(new.id))  # the trade being closed is not spared: its own stop goes
    assert not stops(client)


# --- 8. a fresh signal is needed after a take-profit close (design section 10) ---------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("strategy_id", ["ema_cross_atr_v1", "donchian_breakout_v1", "rsi_mr_v1"])
def test_the_same_signal_cannot_re_enter_after_a_take_profit_close_but_a_fresh_one_can(monkeypatch, strategy_id):
    client, settings, account_id = open_direct(monkeypatch, strategy_id=strategy_id)
    client.move_price(110.0)
    recover(settings)
    t = the_trade(account_id)
    assert t.status == "closed" and t.close_reason == "take_profit_market"
    client.move_price(100.0)
    n_orders = len(client.orders)

    async def enter(now):
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            ctx.now = now
            await ctx.venue.prepare()
            return await lifecycle.open_live_trade(ctx, side="long", quantity=0.5, signal_price=100.0, stop_price=90.0, risk_text="", strategy_id=strategy_id)

    opened_at = t.opened_at if t.opened_at.tzinfo else t.opened_at.replace(tzinfo=timezone.utc)
    assert asyncio.run(enter(opened_at + timedelta(minutes=1))) is None  # the same candle: the same signal
    assert len(client.orders) == n_orders  # no order was sent
    fresh = asyncio.run(enter(opened_at + timedelta(hours=2)))  # a later candle
    assert fresh is not None and fresh.status in ("open", "protecting")


def test_a_stop_loss_close_does_not_arm_the_gate_and_another_strategy_is_not_blocked(monkeypatch):
    client, settings, account_id = open_direct(monkeypatch)
    client.move_price(110.0)
    recover(settings)
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        assert exchange_target.signal_already_used(session, settings, account_id=account_id, pair="BTC/USDT", strategy_id="ema_cross_atr_v1", now=now)
        assert not exchange_target.signal_already_used(session, settings, account_id=account_id, pair="BTC/USDT", strategy_id="donchian_breakout_v1", now=now)
        assert not exchange_target.signal_already_used(session, settings, account_id=account_id, pair="ETH/USDT", strategy_id="ema_cross_atr_v1", now=now)
    client2, settings2, account2 = open_direct_second(monkeypatch)
    client2.move_price(90.0)
    recover(settings2)
    with session_scope() as session:
        assert not exchange_target.signal_already_used(session, settings2, account_id=account2, pair="BTC/USDT", strategy_id="ema_cross_atr_v1", now=datetime.now(timezone.utc))


def open_direct_second(monkeypatch):
    settings = on()
    client = futures_client(price=100.0)
    install(monkeypatch, client)
    account_id = new_account(settings, market_type="futures", email="second@example.com")

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, account_id, client, settings, entries_allowed=True)
            await ctx.venue.prepare()
            await lifecycle.open_live_trade(ctx, side="long", quantity=0.5, signal_price=100.0, stop_price=90.0, risk_text="")

    asyncio.run(go())
    return client, settings, account_id


# --- 9. the plan columns and the migration ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def test_the_migration_adds_and_removes_the_four_columns(tmp_path, monkeypatch, keep_logging):
    from alembic import command
    from alembic.config import Config
    import sqlalchemy as sa

    root = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    cols = {c["name"] for c in sa.inspect(sa.create_engine(url)).get_columns("trades")}
    assert {"target_price", "target_seq", "target_fails", "target_state"} <= cols
    command.downgrade(cfg, "f6c1d8a3b9e2")
    cols = {c["name"] for c in sa.inspect(sa.create_engine(url)).get_columns("trades")}
    assert not ({"target_price", "target_seq", "target_fails", "target_state"} & cols)
    command.upgrade(cfg, "head")  # idempotent
