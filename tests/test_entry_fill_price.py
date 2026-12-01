"""The entry price is the price the exchange's own fills say (volume weighted), not the signal price (docs/safety/entry_price_from_fills.md).

Binance showed fills at 562.40 for a trade the bot stored at 562.06, and 552.77 for one stored at 552.88: the row kept the SIGNAL price (the price the strategy saw) whenever the order response had no usable average,
and nothing ever read the fills back. Now, once the protective stop rests (a trade-history read never sits in front of the stop), the entry order's fills are read, their volume weighted price becomes `entry_price`, and the
commission comes from the same fills. Order of preference: the fills, the order's average, the signal price (one journal warning with the trade id, first 8 characters).

PROVES (fake exchange): a long and a short whose fill differs from the signal; a response with no average; fills split across two prices; fills not visible yet (one retry, then the fallback and its warning); a partial entry fill;
the stop is placed before any fills read and is never moved; R is the true distance from the fill to the initial stop; the customer is told the fill price; a trade closed before its entry was read back reads it at the close.
DOES NOT PROVE what Binance returns for the real orders."""
from __future__ import annotations

import logging

import pytest
from helpers_live import BEAR_PRICE, BEARISH_OHLCV, BULLISH_OHLCV, FakeNotifier, install, make_settings, new_account, run_cycle, the_trade
from helpers_live import futures_client
from test_live_donchian import db  # noqa: F401  (db is the fixture)

from mba_bot import lifecycle, venue as venue_mod
from mba_bot.db import session_scope
from mba_bot.models import Trade

SLIP = 0.37


def settings():
    return make_settings(max_notional_multiplier=100.0, protection_precheck_mode="off")


def entry_slips(client, delta):
    """The market order for the ENTRY fills `delta` away from the price the bot saw (the signal price): the fake fills at its own price at the moment of the order."""
    real = client.create_order

    async def create(symbol, type, side, amount, price=None, params=None):
        params = params or {}
        entry = not params.get("reduceOnly") and "stopLossPrice" not in params and not params.get("closePosition") and type == "market"
        if entry:
            seen = client.price
            client.price = seen + delta
            try:
                out = await real(symbol, type, side, amount, price, params)
            finally:
                client.price = seen
            return out
        return await real(symbol, type, side, amount, price, params)

    client.create_order = create


def blank_average(client):
    real = client.create_order

    async def create(symbol, type, side, amount, price=None, params=None):
        out = await real(symbol, type, side, amount, price, params)
        if type == "market" and not (params or {}).get("reduceOnly") and "stopLossPrice" not in (params or {}):
            out = dict(out, average=None, cost=None)
        return out

    client.create_order = create


def open_long(monkeypatch, *, configure=None, st=None, email=None):
    client = futures_client()
    if configure:
        configure(client)
    install(monkeypatch, client)
    st = st or settings()
    aid = new_account(st, market_type="futures", **({"email": email} if email else {}))
    note = run_cycle(aid, st)
    return client, st, aid, note


def open_short(monkeypatch, *, configure=None):
    client = futures_client(ohlcv=BEARISH_OHLCV, price=BEAR_PRICE)
    if configure:
        configure(client)
    install(monkeypatch, client)
    st = settings()
    aid = new_account(st, market_type="futures")
    note = run_cycle(aid, st)
    return client, st, aid, note


def entry_fills(client):
    return [f for f in client.fills if f["order"] is not None][:1]


# ------------------------------------------------------------------------------------------------ a fill that differs from the signal
def test_a_long_whose_fill_is_above_the_signal_stores_the_fill_not_the_signal(db, monkeypatch):
    client, st, aid, note = open_long(monkeypatch, configure=lambda c: entry_slips(c, +SLIP))
    t = the_trade(aid)
    fill = client.fills[0]["price"]
    signal = fill - SLIP
    assert t.status == "open" and t.protection_status == "protected"
    assert t.entry_price == pytest.approx(fill) and t.entry_price != pytest.approx(signal)
    assert t.entry_fee_quote == pytest.approx(client.fills[0]["fee"]["cost"])      # the commission of the same fills
    assert any(f"{fill:.4f}" in m for m in note.texts if "Entered" in m)             # the customer is told the price the exchange gave


def test_a_short_whose_fill_is_below_the_signal_stores_the_fill(db, monkeypatch):
    client, st, aid, note = open_short(monkeypatch, configure=lambda c: entry_slips(c, -SLIP))
    t = the_trade(aid)
    fill = client.fills[0]["price"]
    assert t.side == "short" and t.entry_price == pytest.approx(fill) and t.entry_price == pytest.approx(BEAR_PRICE - SLIP)


def test_the_stop_is_not_moved_and_r_is_the_distance_from_the_fill_to_the_initial_stop(db, monkeypatch):
    client, st, aid, _ = open_long(monkeypatch, configure=lambda c: entry_slips(c, +SLIP))
    t = the_trade(aid)
    resting = [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]
    assert len(resting) == 1 and resting[0]["trigger"] == pytest.approx(t.stop_loss_price) and t.stop_loss_price == t.initial_stop_price
    assert abs(t.entry_price - t.initial_stop_price) == pytest.approx(client.fills[0]["price"] - t.initial_stop_price)   # R is the true distance
    assert client.violations == []


# ------------------------------------------------------------------------------------------------ no average on the response
def test_an_order_response_with_no_average_still_gives_the_fills_price(db, monkeypatch):
    client, st, aid, _ = open_long(monkeypatch, configure=lambda c: (entry_slips(c, +SLIP), blank_average(c)))
    t = the_trade(aid)
    assert t.entry_price == pytest.approx(client.fills[0]["price"])


# ------------------------------------------------------------------------------------------------ fills split across two prices
def test_fills_split_across_two_prices_give_the_volume_weighted_price(db, monkeypatch):
    def configure(c):
        real = c.fetch_my_trades

        async def trades(symbol=None, since=None, limit=None, params=None):
            out = await real(symbol, since, limit, params)
            if (params or {}).get("orderId") is None or not out:
                return out
            whole = out[0]
            a, b = dict(whole), dict(whole)
            a["amount"], a["price"] = whole["amount"] * 0.25, whole["price"] + 1.0
            b["amount"], b["price"] = whole["amount"] * 0.75, whole["price"] + 3.0
            return [a, b]

        c.fetch_my_trades = trades

    client, st, aid, _ = open_long(monkeypatch, configure=configure)
    base = client.fills[0]["price"]
    assert the_trade(aid).entry_price == pytest.approx(0.25 * (base + 1.0) + 0.75 * (base + 3.0))


# ------------------------------------------------------------------------------------------------ fills not visible yet
def test_fills_not_visible_at_first_are_read_once_more_after_a_short_pause(db, monkeypatch):
    slept = []

    async def nap(seconds):
        slept.append(seconds)

    client = futures_client()
    calls = {"n": 0}
    real = client.fetch_my_trades

    async def trades(symbol=None, since=None, limit=None, params=None):
        if (params or {}).get("orderId") is not None:
            calls["n"] += 1
            if calls["n"] == 1:
                return []                                   # not visible yet
        return await real(symbol, since, limit, params)

    client.fetch_my_trades = trades
    entry_slips(client, +SLIP)
    install(monkeypatch, client)
    monkeypatch.setattr(lifecycle, "_sleep", nap)           # after install, which silences every sleep
    st = settings()
    aid = new_account(st, market_type="futures")
    run_cycle(aid, st)
    assert calls["n"] == 2 and slept == [lifecycle.ENTRY_FILL_PAUSE_SECONDS]
    assert the_trade(aid).entry_price == pytest.approx(client.fills[0]["price"])


def test_fills_that_never_appear_fall_back_to_the_average_and_then_to_the_signal_with_one_warning(db, monkeypatch, caplog):
    def never(c):
        async def trades(symbol=None, since=None, limit=None, params=None):
            return []

        c.fetch_my_trades = trades

    with caplog.at_level(logging.INFO):
        client, st, aid, _ = open_long(monkeypatch, configure=lambda c: (entry_slips(c, +SLIP), never(c)))
    t = the_trade(aid)
    assert t.entry_price == pytest.approx(client.fills[0]["price"])                   # the order's own average
    assert t.status == "open" and "the entry price is the order's average" in caplog.text and "SIGNAL price" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO):
        client2, st2, aid2, _ = open_long(monkeypatch, configure=lambda c: (never(c), blank_average(c)), email="second@example.com")
    t2 = the_trade(aid2)
    signal = client2.price                                                              # no fills and no average: the signal price, in the open
    assert t2.entry_price == pytest.approx(signal) and t2.status == "open"
    warnings = [r for r in caplog.records if "SIGNAL price" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING and t2.id[:8] in warnings[0].getMessage() and t2.id not in warnings[0].getMessage()


# ------------------------------------------------------------------------------------------------ a partial fill, ordering, the close
def test_a_partial_entry_fill_is_priced_from_its_own_fills_and_sized_by_what_filled(db, monkeypatch):
    def configure(c):
        c.partial_entry_fill = 0.5
        entry_slips(c, +SLIP)
        blank_average(c)                                                              # only the fills carry the price

    client, st, aid, _ = open_long(monkeypatch, configure=configure)
    t = the_trade(aid)
    filled = client.fills[0]["amount"]
    assert t.status == "open" and t.quantity == pytest.approx(filled) and t.entry_price == pytest.approx(client.fills[0]["price"])


def test_no_trade_history_is_read_before_the_protective_stop_and_exactly_one_read_follows(db, monkeypatch):
    client, st, aid, _ = open_long(monkeypatch)
    names = [c[0] for c in client.calls]
    orders = [i for i, c in enumerate(client.calls) if c[0] == "create_order"]
    stop = next(i for i in orders[1:] if "stopLossPrice" in client.calls[i][6])
    reads = [i for i, n in enumerate(names) if n == "fetch_my_trades"]
    assert len(reads) == 1 and reads[0] > stop


def test_a_trade_closed_before_its_entry_was_read_back_reads_it_at_the_close(db, monkeypatch):
    client, st, aid, _ = open_long(monkeypatch, configure=lambda c: entry_slips(c, +SLIP))
    fill = client.fills[0]["price"]
    with session_scope() as s:
        s.get(Trade, the_trade(aid).id).entry_price = fill - SLIP                      # as if the row still held the signal price (a restart, or an old trade)
    lifecycle._ENTRY_CORRECTED.clear()
    client._ohlcv, client.price = BEARISH_OHLCV, BEAR_PRICE
    run_cycle(aid, st)
    t = the_trade(aid)
    assert t.status == "closed" and t.entry_price == pytest.approx(fill)
    assert t.pnl == pytest.approx((t.exit_price - fill) * t.quantity)                  # the result is from the fill, as the exchange's own figure is


def test_a_failing_fills_read_never_stops_the_trade(db, monkeypatch):
    async def boom(self, order_id, *, since_ms):
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(venue_mod.Venue, "order_fills", boom)
    client, st, aid, _ = open_long(monkeypatch)
    t = the_trade(aid)
    assert t.status == "open" and t.protection_status == "protected" and t.entry_price == pytest.approx(client.fills[0]["price"])
