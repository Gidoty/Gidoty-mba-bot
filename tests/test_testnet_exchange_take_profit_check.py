"""The owner-run demo check (ops/testnet/check_exchange_take_profit.py), driven here against the FAKE exchange only.

PROVES: the script's sequence and its stop rule (a stop and a target as two closePosition orders; the design-does-not-ship line when the target is refused; the working types read back; the limit probe records the
refusal code; a hand close shows whether the orders survive; the fill step), that it leaves nothing resting and a flat position, that it refuses to start on an existing position, that it stops at the first unexpected
result and still cleans up, and that keys are read only from the two environment variables, never printed.
DOES NOT PROVE: anything about Binance. The script is for the owner to run on the demo system."""
from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

import pytest
from helpers_live import futures_client

from mba_bot import venue as venue_mod

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops" / "testnet"))
import check_exchange_take_profit as chk  # noqa: E402


def make(client):
    return venue_mod.build_venue(client, market_type="futures", pair="BTC/USDT", entries_allowed=True)


FAST = chk.Options(probe_cap=6, rate_calls=3, rate_gap=0.0, mark_samples=2, mark_gap=0.0, leftover_watch=0.0, fill_wait=60.0, recenter_every=0.0)


def run(client, *, mover=None, opts=FAST):
    """`mover(client, step)` is called on every simulated sleep: the fake price only moves when the test says so."""
    report = chk.Report(say=lambda *_: None)
    n = {"i": 0}

    async def sleep(_):
        n["i"] += 1
        if mover:
            mover(client, n["i"])

    ok = asyncio.run(chk.run_check(client, make(client), report, sleep=sleep, opts=opts))
    return ok, report


def table(report):
    return {s: (r, o) for s, r, o in report.rows}


def up_when_waiting_for_a_fill(client, i):
    """Only during step (b) (the position is open and a target rests within 0.1 percent): raise the price through the target."""
    if client.position > 0 and any(o["conditional"] and o["status"] == "open" and o.get("is_target") and o["trigger"] < client.price * 1.001 for o in client.orders.values()):
        client.move_price(client.price * 1.002)


def test_the_full_sequence_on_the_fake_exchange_finishes_clean():
    client = futures_client(price=100.0)
    ok, report = run(client, mover=up_when_waiting_for_a_fill)
    t = table(report)
    assert t["(a) stop and target coexist"][0] == "PASS"
    assert t["(e) working types read back"][0] == "PASS"
    assert t["(f) extra open-orders call"][0] in ("PASS", "INCOMPLETE")  # the fake has no used-weight header
    assert "(d) conditional order limit per symbol" in t and "(c) closePosition order after a hand close" in t and "(b) one fills" in t
    assert t["(b) one fills"][0] == "info" and "the target" in t["(b) one fills"][1]
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]
    assert t["final"][1].startswith("position flat")


def test_when_the_target_is_refused_next_to_the_stop_the_design_does_not_ship_and_it_stops_there():
    client = futures_client(price=100.0, reject_second_close_stop=True)
    ok, report = run(client)
    t = table(report)
    assert ok is False
    assert t["(a) stop and target coexist"][0] == "FAILED" and "THE DESIGN DOES NOT SHIP" in t["(a) stop and target coexist"][1] and "code=-4130" in t["(a) stop and target coexist"][1]
    assert not any(s.startswith(("(e)", "(f)", "(d)", "(c)", "(b)")) for s in t)  # stopped on the first unexpected result
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]  # and cleaned up


def test_the_limit_probe_records_the_refusal_code():
    client = futures_client(price=100.0, max_conditional_orders=4)
    ok, report = run(client, mover=up_when_waiting_for_a_fill)
    detail = table(report)["(d) conditional order limit per symbol"][1]
    assert "REFUSED" in detail and "code=-4045" in detail and "2 probe orders accepted" in detail  # 4 allowed, the stop and the target use 2


def test_a_surviving_order_is_reported_and_a_new_position_is_watched():
    client = futures_client(price=100.0, leftover_survives_flat=True)
    ok, report = run(client, mover=up_when_waiting_for_a_fill)
    t = table(report)
    assert "SURVIVED" in t["(c) closePosition order after a hand close"][1]
    assert "(c) a NEW position while the leftover rests" in t
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_it_refuses_to_start_on_an_existing_position_and_sends_nothing():
    client = futures_client(price=100.0)
    asyncio.run(client.create_order("BTC/USDT:USDT", "market", "buy", 0.01, None, {"clientOrderId": "pre-existing"}))
    before = len(client.calls)
    ok, report = run(client)
    assert ok is False and table(report)["start"][0] == "UNEXPECTED"
    assert not any(c[0] == "create_order" for c in client.calls[before:])


def test_a_fill_that_never_comes_is_reported_inconclusive_and_cleaned_up():
    client = futures_client(price=100.0)
    short = chk.Options(probe_cap=2, rate_calls=1, rate_gap=0.0, mark_samples=1, mark_gap=0.0, leftover_watch=0.0, fill_wait=0.0, recenter_every=0.0)
    ok, report = run(client, opts=short)
    t = table(report)
    assert ok is False and t["(b) one fills"][0] == "INCONCLUSIVE"
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_keys_come_only_from_the_environment_and_are_never_printed(monkeypatch, capsys):
    src = inspect.getsource(chk)
    assert "getpass" not in src and "--key" not in src and "--secret" not in src
    assert "build_exchange_client" in src and "sandbox=True" in src  # only the demo-routed client
    monkeypatch.delenv(chk.KEY_VAR, raising=False)
    monkeypatch.delenv(chk.SECRET_VAR, raising=False)
    assert chk.main([]) == 2  # no keys: nothing was done
    out = capsys.readouterr().out
    assert chk.KEY_VAR in out and "Nothing was done" in out
    monkeypatch.setenv(chk.KEY_VAR, "SECRETKEYVALUE123")
    monkeypatch.setenv(chk.SECRET_VAR, "SECRETSECRETVALUE456")

    def refuse(**kw):
        raise RuntimeError("stop before any network")

    monkeypatch.setattr("mba_bot.exchange.build_exchange_client", refuse)
    with pytest.raises(RuntimeError):
        chk.main([])
    out = capsys.readouterr().out
    assert "SECRETKEYVALUE123" not in out and "SECRETSECRETVALUE456" not in out
