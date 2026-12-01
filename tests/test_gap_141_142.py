"""Tests for four gaps found by mutation checks on #141 (entry price from fills) and #142 (BNB commission valued in USDT). Tests only: nothing under src/ changes.

GAP 1  the coverage tolerance of the fills read: fills that cover 99.95 percent of the order are accepted, 99.8 percent are not, 100 percent is (venue.fills_fee_quote, the fee read; lifecycle._entry_fill, the price read).
GAP 2  a trade already corrected from its fills is not read again at the close (lifecycle._entry_fill_for_close), and a trade that is not in the set (a restart) is read exactly once.
GAP 3  a failed BNB price lookup is remembered for _FAILED_RETRY_SECONDS (fee_value.bnb_usdt_price); a success is cached for its minute.
GAP 4  the journal warning when a BNB commission cannot be valued: one per trade, the first 8 characters of its id, none when the price is read.
No network (the autouse fixture in conftest stays), no key, no real order."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from test_entry_fill_price import open_long
from helpers_live import BEAR_PRICE, BEARISH_OHLCV, run_cycle, the_trade
from test_live_donchian import db  # noqa: F401  (db is the fixture)

from mba_bot import fee_value, lifecycle, venue as venue_mod

MINUTE = 60_000
T0 = 1_780_000_000_000 - (1_780_000_000_000 % MINUTE)
QTY = 10.0


def run(coro):
    return asyncio.run(coro)


class Stub:
    """A client that holds the account's trades and answers fetch_my_trades with them (as many times as it is asked)."""

    def __init__(self, fills):
        self.fills = fills
        self.reads = 0

    async def fetch_my_trades(self, symbol=None, since=None, limit=None, params=None):
        self.reads += 1
        return [dict(f) for f in self.fills]


def fill(amount, price=100.0, *, fee=None, ts=T0 + 5_000, side="buy", order="7"):
    entries = fee if fee is not None else [{"currency": "USDT", "cost": 0.5}]
    return {"side": side, "amount": amount, "price": price, "timestamp": ts, "order": order, "fees": entries, "fee": entries[0]}


def venue_for(fills, pair="XRP/USDT"):
    return venue_mod.build_venue(Stub(fills), market_type="futures", pair=pair)


# ---------------------------------------------------------------------------------------------- GAP 1: the coverage tolerance (1 part in 1000)
@pytest.mark.parametrize("share, accepted", [(0.9995, True), (1.0, True), (0.998, False)])
def test_gap1_the_fee_read_accepts_fills_covering_99_95_and_100_percent_and_rejects_99_8_percent(share, accepted):
    v = venue_for([fill(QTY * share)])
    got = run(v.fills_fee_quote(order_side="buy", since_ms=0, max_quantity=QTY))
    assert (got is not None) is accepted
    if accepted:
        assert got == pytest.approx(0.5)  # the commission of the fills that were read


def entry_ctx(fills, *, pair="XRP/USDT"):
    stub = Stub(fills)
    return SimpleNamespace(venue=venue_mod.build_venue(stub, market_type="futures", pair=pair)), stub


def entry_trade(tid="abcdef12-0000-0000-0000-000000000001"):
    return SimpleNamespace(id=tid, opened_at=datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc), entry_price=50.0)  # 50.0 is the SIGNAL price


@pytest.fixture
def no_pause(monkeypatch):
    async def instant(_):
        return None

    monkeypatch.setattr(lifecycle, "_sleep", instant)


def test_gap1_the_price_read_accepts_99_95_percent_and_returns_the_volume_weighted_price(no_pause):
    ctx, stub = entry_ctx([fill(5.0, 99.0), fill(QTY * 0.9995 - 5.0, 101.0)])
    got = run(lifecycle._entry_fill(ctx, entry_trade(), SimpleNamespace(order_id="7", filled=QTY, average=77.0, fee_quote=None)))
    assert got.source == "fills" and got.price == pytest.approx((5.0 * 99.0 + (QTY * 0.9995 - 5.0) * 101.0) / (QTY * 0.9995))
    assert stub.reads == 1  # accepted at the first read: no retry


def test_gap1_the_price_read_accepts_exactly_100_percent(no_pause):
    ctx, stub = entry_ctx([fill(QTY, 100.0)])
    got = run(lifecycle._entry_fill(ctx, entry_trade(), SimpleNamespace(order_id="7", filled=QTY, average=77.0, fee_quote=None)))
    assert got.source == "fills" and got.price == pytest.approx(100.0) and stub.reads == 1


def test_gap1_at_99_8_percent_the_fills_are_rejected_and_the_order_average_is_used_with_a_warning(no_pause, caplog):
    caplog.set_level(logging.WARNING)
    ctx, stub = entry_ctx([fill(QTY * 0.998, 100.0)])
    got = run(lifecycle._entry_fill(ctx, entry_trade(), SimpleNamespace(order_id="7", filled=QTY, average=77.0, fee_quote=None)))
    assert got.source == "response" and got.price == 77.0 and stub.reads == lifecycle.ENTRY_FILL_READS  # the read was repeated once, then the fallback
    assert any("abcdef12" in r.getMessage() and "order's average" in r.getMessage() for r in caplog.records)


def test_gap1_at_99_8_percent_with_no_order_average_the_signal_price_is_used_with_a_warning(no_pause, caplog):
    caplog.set_level(logging.WARNING)
    ctx, stub = entry_ctx([fill(QTY * 0.998, 100.0)])
    got = run(lifecycle._entry_fill(ctx, entry_trade(), SimpleNamespace(order_id="7", filled=QTY, average=None, fee_quote=None)))
    assert got.source == "signal" and got.price == 50.0
    assert any("abcdef12" in r.getMessage() and "SIGNAL price" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------------------------- GAP 2: a corrected trade is not read again at the close
def entry_reads(client, order_id):
    """The calls that read the fills of the ENTRY order (the user trades filtered by its order id)."""
    return [p for p in client.entry_param_log if str(p.get("orderId")) == str(order_id)]


def watch_trade_reads(client):
    client.entry_param_log = []
    real = client.fetch_my_trades

    async def counting(symbol=None, since=None, limit=None, params=None):
        client.entry_param_log.append(dict(params or {}))
        return await real(symbol, since, limit, params)

    client.fetch_my_trades = counting


def close_it(client, st, aid):
    client._ohlcv, client.price = BEARISH_OHLCV, BEAR_PRICE
    run_cycle(aid, st)
    return the_trade(aid)


def test_gap2_a_trade_corrected_from_its_fills_is_not_read_again_at_the_close(db, monkeypatch):
    client, st, aid, _ = open_long(monkeypatch, configure=watch_trade_reads)
    t = the_trade(aid)
    assert t.id in lifecycle._ENTRY_CORRECTED  # the entry was recorded from the fills in this process
    before, price = len(entry_reads(client, t.entry_order_id)), t.entry_price
    assert before == 1  # exactly the one read at the entry
    closed = close_it(client, st, aid)
    assert closed.status == "closed"
    assert len(entry_reads(client, t.entry_order_id)) == before  # the close did not read the entry's fills again
    assert closed.entry_price == pytest.approx(price)  # and no second price write


def test_gap2_a_trade_that_is_not_in_the_set_as_after_a_restart_is_read_exactly_once_at_the_close(db, monkeypatch):
    client, st, aid, _ = open_long(monkeypatch, configure=watch_trade_reads)
    t = the_trade(aid)
    before = len(entry_reads(client, t.entry_order_id))
    lifecycle._ENTRY_CORRECTED.clear()  # a restart empties it
    closed = close_it(client, st, aid)
    assert closed.status == "closed" and len(entry_reads(client, t.entry_order_id)) == before + 1
    assert closed.id in lifecycle._ENTRY_CORRECTED  # remembered: a further close path would not read it again


# ---------------------------------------------------------------------------------------------- GAP 3: a failed BNB price lookup is remembered for 60 seconds
@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(fee_value, "time", SimpleNamespace(monotonic=lambda: now[0]))  # only fee_value sees this clock; asyncio's own is untouched
    return now


def counting_fetch(monkeypatch, *, price=None):
    calls: list[int] = []

    async def fetch(minute_ms):
        calls.append(minute_ms)
        if price is None:
            raise ConnectionError("down")
        return price

    monkeypatch.setattr(fee_value, "_fetch_close", fetch)
    return calls


def test_gap3_a_failed_lookup_is_not_asked_again_inside_60_seconds(clock, monkeypatch):
    calls = counting_fetch(monkeypatch)
    assert run(fee_value.bnb_usdt_price(T0 + 1)) is None
    clock[0] += 59.9
    assert run(fee_value.bnb_usdt_price(T0 + 30_000)) is None
    assert len(calls) == 1  # two calls for the minute, the lookup was made once


def test_gap3_after_60_seconds_a_failed_lookup_is_asked_again(clock, monkeypatch):
    calls = counting_fetch(monkeypatch)
    run(fee_value.bnb_usdt_price(T0 + 1))
    clock[0] += fee_value._FAILED_RETRY_SECONDS
    run(fee_value.bnb_usdt_price(T0 + 1))
    assert len(calls) == 2
    assert fee_value._FAILED_RETRY_SECONDS == 60.0


def test_gap3_a_failed_minute_can_recover_when_asked_again(clock, monkeypatch):
    counting_fetch(monkeypatch)
    assert run(fee_value.bnb_usdt_price(T0 + 1)) is None
    clock[0] += 61.0
    counting_fetch(monkeypatch, price=612.5)
    assert run(fee_value.bnb_usdt_price(T0 + 1)) == 612.5


def test_gap3_a_successful_price_is_cached_for_the_minute_and_never_asked_again(clock, monkeypatch):
    calls = counting_fetch(monkeypatch, price=612.5)
    assert run(fee_value.bnb_usdt_price(T0 + 1)) == 612.5
    clock[0] += 10_000.0  # far beyond the retry window
    assert run(fee_value.bnb_usdt_price(T0 + 59_999)) == 612.5
    assert len(calls) == 1
    assert run(fee_value.bnb_usdt_price(T0 + MINUTE + 1)) == 612.5 and len(calls) == 2  # the next minute is its own lookup


# ---------------------------------------------------------------------------------------------- GAP 4: the journal warning for a BNB commission that cannot be valued
BNB_FILL = lambda: fill(QTY, 100.0, fee=[{"currency": "BNB", "cost": 0.001}])  # noqa: E731


def fresh_warnings():
    lifecycle._BNB_WARNED.clear()


def bnb_lines(caplog):
    return [r for r in caplog.records if "commission paid in BNB could not be valued" in r.getMessage()]


def test_gap4_one_warning_per_trade_across_two_entry_reads_with_the_first_8_characters_of_the_id(no_pause, monkeypatch, caplog):
    fresh_warnings()
    caplog.set_level(logging.WARNING)

    async def down(minute_ms):
        raise ConnectionError("down")

    monkeypatch.setattr(fee_value, "_fetch_close", down)
    ctx, _ = entry_ctx([BNB_FILL()])
    trade = entry_trade("deadbeef-1111-2222-3333-444455556666")
    order = SimpleNamespace(order_id="7", filled=QTY, average=None, fee_quote=None)
    first = run(lifecycle._entry_fill(ctx, trade, order))
    second = run(lifecycle._entry_fill(ctx, trade, order))
    assert first.fee_quote is None and second.fee_quote is None and first.fee_asset == "BNB"  # unvalued, as paid
    lines = bnb_lines(caplog)
    assert len(lines) == 1  # exactly one for the trade, however many entry reads
    assert "deadbeef" in lines[0].getMessage() and "deadbeef-1111" not in lines[0].getMessage()
    other = entry_trade("cafe0123-aaaa-bbbb-cccc-ddddeeeeffff")  # another trade gets its own line
    run(lifecycle._entry_fill(ctx, other, order))
    assert len(bnb_lines(caplog)) == 2


def test_gap4_no_warning_when_the_bnb_price_is_read(no_pause, monkeypatch, caplog):
    fresh_warnings()
    caplog.set_level(logging.WARNING)

    async def ok(minute_ms):
        return 600.0

    monkeypatch.setattr(fee_value, "_fetch_close", ok)
    ctx, _ = entry_ctx([BNB_FILL()])
    got = run(lifecycle._entry_fill(ctx, entry_trade("0badc0de-1111-2222-3333-444455556666"), SimpleNamespace(order_id="7", filled=QTY, average=None, fee_quote=None)))
    assert got.fee_quote == pytest.approx(0.001 * 600.0) and got.fee_asset == "BNB"
    assert bnb_lines(caplog) == []
