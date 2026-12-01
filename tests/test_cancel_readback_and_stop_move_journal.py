"""Three things seen in the journal on 27, 29 and 30 November, and the line that makes the next review countable.

1. A cancelled protective stop is still reported as resting for a moment ("protective order still reads as resting after cancel", then ProtectionStillOpen). `cancel_protection` now reads the order up to 3 times,
   0.7 seconds apart (1.4 seconds in all), before it raises; a still-resting stop on a flat position still counts as gone.
2. On 29 November Binance refused a closePosition stop with code -4130 ("An open stop or take profit order with GTE and closePosition in the direction is existing.") and the code fell back to a reduceOnly stop, which
   worked. That path is pinned here with the exact refusal, the verified new stop, the old one cancelled, and the case where the old one cannot be cancelled and is cleared at the close.
3. Every attempted stop move writes ONE journal line: stop_move trade=<8 characters> old=<stop> new=<stop> result=success|failure reason=<why> and kind=<stop kind> or error_class=<class> code=<Binance code>.
DOES NOT PROVE what Binance reports after a cancel."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import re

import ccxt
import pytest
from helpers_live import BEARISH_OHLCV, FakeNotifier, live_context, run_cycle, the_trade
from test_live_donchian import db, resting_stops  # noqa: F401  (db is the fixture)
from test_stop_move_second_stop import _clean_failures, long_trade, run_moves  # noqa: F401

from mba_bot import lifecycle, venue
from mba_bot.db import session_scope

LINE = re.compile(r"stop_move trade=(\w{8}) old=(\S+) new=(\S+) result=(success|failure) reason=(\w+)(?: kind=(\S+))?(?: error_class=(\w+) code=(\S+))?")


def journal(caplog):
    return [m.group(0) for r in caplog.records if (m := LINE.search(r.getMessage()))]


def stage_reads(monkeypatch, old_cid, resting_reads):
    """After the cancel the fake reports the old stop as cancelled; this makes the first `resting_reads` reads of it say 'open' (resting), as Binance sometimes does."""
    real = venue.FuturesVenue.get_protection
    state = {"reads": 0}

    async def get(self, *, kind, client_id):
        out = await real(self, kind=kind, client_id=client_id)
        if client_id == old_cid and out is not None and not out.is_resting:
            state["reads"] += 1
            if state["reads"] <= resting_reads:
                return dataclasses.replace(out, state="open")
        return out

    monkeypatch.setattr(venue.FuturesVenue, "get_protection", get)
    return state, real


def cancel_old(client, settings, aid, cid):
    out = {}

    async def go():
        with session_scope(autoflush=False) as session:
            ctx = live_context(session, aid, client, settings, FakeNotifier())
            await ctx.venue.prepare(managing=True)
            try:
                out["final"] = await ctx.venue.cancel_protection(kind=venue.KIND_FUTURES_CLOSE, client_id=cid)
            except Exception as exc:  # noqa: BLE001
                out["exc"] = exc

    asyncio.run(go())
    return out


def record_sleeps(monkeypatch):
    slept = []

    async def nap(seconds):
        slept.append(seconds)

    monkeypatch.setattr(venue, "_sleep", nap)  # after install(), which silences every sleep
    return slept


# ------------------------------------------------------------------------------------------------ 1. the cancel read-back
def test_a_stop_read_as_resting_twice_and_cancelled_on_the_third_read_is_accepted(monkeypatch, db):
    client, settings, aid, t = long_trade(monkeypatch)
    old = lifecycle.client_id(t, "stop", t.protection_attempt)
    slept = record_sleeps(monkeypatch)
    state, _ = stage_reads(monkeypatch, old, resting_reads=2)
    out = cancel_old(client, settings, aid, old)
    assert "exc" not in out and out["final"].state == "canceled"
    assert state["reads"] == 3 and slept == [venue.CANCEL_READ_PAUSE_SECONDS] * 2
    assert sum(slept) < 3.0


def test_a_stop_that_reads_as_resting_on_every_read_raises_after_three_reads_and_two_short_pauses(monkeypatch, db):
    client, settings, aid, t = long_trade(monkeypatch)
    old = lifecycle.client_id(t, "stop", t.protection_attempt)
    slept = record_sleeps(monkeypatch)
    state, _ = stage_reads(monkeypatch, old, resting_reads=99)
    out = cancel_old(client, settings, aid, old)
    assert isinstance(out.get("exc"), venue.ProtectionStillOpen)
    assert state["reads"] == 3 and len(slept) == 2 and sum(slept) < 3.0


def test_a_flat_position_still_counts_a_resting_stop_as_gone_after_the_reads(monkeypatch, db):
    client, settings, aid, t = long_trade(monkeypatch)
    old = lifecycle.client_id(t, "stop", t.protection_attempt)
    client.externally_close_position()
    slept = record_sleeps(monkeypatch)
    state, _ = stage_reads(monkeypatch, old, resting_reads=99)
    out = cancel_old(client, settings, aid, old)
    assert "exc" not in out and out["final"] is None                      # gone, not ProtectionStillOpen
    assert state["reads"] == 3 and len(slept) == 2


def test_a_stop_that_reads_cancelled_at_once_costs_one_read_and_no_pause(monkeypatch, db):
    client, settings, aid, t = long_trade(monkeypatch)
    old = lifecycle.client_id(t, "stop", t.protection_attempt)
    slept = record_sleeps(monkeypatch)
    out = cancel_old(client, settings, aid, old)
    assert out["final"].state == "canceled" and slept == []


# ------------------------------------------------------------------------------------------------ 2. the -4130 fallback, as seen on 29 November
def test_the_29_november_refusal_falls_back_to_reduce_only_the_new_stop_rests_and_the_old_is_cancelled(monkeypatch, db, caplog):
    client, settings, aid, t = long_trade(monkeypatch)
    old = lifecycle.client_id(t, "stop", t.protection_attempt)
    client.reject_second_close_stop = True
    seen = []
    real = client.create_order

    async def create(symbol, type, side, amount, price=None, params=None):
        try:
            return await real(symbol, type, side, amount, price, params)
        except Exception as exc:  # noqa: BLE001
            seen.append((dict(params or {}), str(exc)))
            raise

    client.create_order = create
    with caplog.at_level(logging.INFO):
        results, _ = run_moves(aid, client, settings, [(0, t.entry_price * 1.01, client.price)])
    assert results == ["moved"]
    assert len(seen) == 1 and seen[0][0].get("closePosition") is True                      # the closePosition stop was refused, once ...
    assert '"code":-4130' in seen[0][1] and "closePosition in the direction is existing" in seen[0][1]   # ... with Binance's own words
    rest = resting_stops(client)
    assert len(rest) == 1 and rest[0]["reduce_only"] is True and rest[0]["close_position"] is False       # the fallback stop rests and was read back
    assert client.orders[old]["status"] == "canceled"
    after = the_trade(aid)
    assert after.protective_kind == venue.KIND_FUTURES_REDUCE and after.stop_loss_price == pytest.approx(rest[0]["trigger"])
    lines = journal(caplog)
    assert len(lines) == 1 and "result=success" in lines[0] and f"kind={venue.KIND_FUTURES_REDUCE}" in lines[0]


def test_when_the_old_stop_cannot_be_cancelled_both_rest_and_the_close_clears_them(monkeypatch, db):
    client, settings, aid, t = long_trade(monkeypatch)
    old = lifecycle.client_id(t, "stop", t.protection_attempt)
    client.reject_second_close_stop = True
    client.fail("cancel_order", role="stop", exc=ccxt.ExchangeError('binanceusdm {"code":-2011,"msg":"Unknown order sent."}'), times=1)
    record_sleeps(monkeypatch)
    results, _ = run_moves(aid, client, settings, [(0, t.entry_price * 1.01, client.price)])
    assert results == ["moved"]                                                          # the new stop is recorded; the leftover is not a failure
    assert client.orders[old]["status"] == "open" and len(resting_stops(client)) == 2   # two stops resting is safe
    client._ohlcv, client.price = BEARISH_OHLCV, client.price - 50
    run_cycle(aid, settings)
    assert the_trade(aid).status == "closed" and resting_stops(client) == []             # cleared at the close


# ------------------------------------------------------------------------------------------------ 3. the journal line of a stop move
def test_a_successful_move_writes_one_line_with_the_old_and_new_stop(monkeypatch, db, caplog):
    client, settings, aid, t = long_trade(monkeypatch)
    new = t.entry_price * 1.01
    with caplog.at_level(logging.INFO):
        results, _ = run_moves(aid, client, settings, [(0, new, client.price)], reason="profit_lock")
    assert results == ["moved"]
    lines = journal(caplog)
    assert len(lines) == 1
    m = LINE.search(lines[0])
    assert m.group(1) == t.id[:8] and t.id not in lines[0]
    assert float(m.group(2)) == pytest.approx(t.stop_loss_price) and float(m.group(3)) == pytest.approx(the_trade(aid).stop_loss_price) and m.group(4) == "success" and m.group(5) == "profit_lock"


def test_a_failed_move_writes_one_line_with_the_error_class_and_the_binance_code(monkeypatch, db, caplog):
    client, settings, aid, t = long_trade(monkeypatch)
    client.reject_second_close_stop = True
    client.reject_reduce_only_stop = True                                                 # both placements refused: the code is the reduceOnly refusal's
    with caplog.at_level(logging.INFO):
        results, _ = run_moves(aid, client, settings, [(0, t.entry_price * 1.01, client.price)], reason="take_profit")
    assert results == ["kept"]
    lines = journal(caplog)
    assert len(lines) == 1
    m = LINE.search(lines[0])
    assert m.group(4) == "failure" and m.group(5) == "take_profit" and m.group(7) == "ExchangeError" and m.group(8) == "-4130"
    assert float(m.group(2)) == pytest.approx(t.stop_loss_price)


def test_a_network_failure_is_a_failure_line_with_its_class_and_no_code(monkeypatch, db, caplog):
    client, settings, aid, t = long_trade(monkeypatch)
    client.fail("create_order", role="stop", exc=ccxt.RequestTimeout("timed out"), times=3)
    with caplog.at_level(logging.INFO):
        results, _ = run_moves(aid, client, settings, [(0, t.entry_price * 1.01, client.price)])
    assert results == ["kept"]
    lines = journal(caplog)
    assert len(lines) == 1 and "result=failure" in lines[0] and "error_class=RequestTimeout" in lines[0] and "code=None" in lines[0]


def test_a_move_that_is_not_attempted_writes_no_line(monkeypatch, db, caplog):
    client, settings, aid, t = long_trade(monkeypatch)
    with caplog.at_level(logging.INFO):
        results, _ = run_moves(aid, client, settings, [(0, t.stop_loss_price - 1.0, client.price)])   # a worse stop: never loosened, nothing sent
    assert results == ["skipped"] and journal(caplog) == []


def test_the_line_never_carries_a_message_a_key_or_the_full_trade_id():
    exc = ccxt.ExchangeError('binanceusdm POST https://x/fapi/v1/order?signature=cafebabe X-MBX-APIKEY: SECRETKEY {"code":-4130,"msg":"long secret text"}')
    line = lifecycle.stop_move_line("0123456789abcdef", 100.0, 101.5, False, reason="trailing_stop", exc=exc)
    assert line == "stop_move trade=01234567 old=100 new=101.5 result=failure reason=trailing_stop error_class=ExchangeError code=-4130"
    assert "SECRETKEY" not in line and "signature" not in line and "89abcdef" not in line
