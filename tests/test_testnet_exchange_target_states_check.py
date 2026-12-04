"""The owner-run check of the final order states (ops/testnet/check_exchange_target_states.py), driven here against the FAKE exchange only.

PROVES: both cases run (the target fires, then the stop fires), each with orders placed through the bot's own venue methods; the final state of both orders is read through venue.get_protection and raw; the check says which
order filled and how it decided; it reports the bot's reason logic against the evidence, and a FAIL with a proposed fix when the fired order does not read filled or triggered; it refuses to start on a position or an open
order; it leaves the position flat with nothing resting; keys come only from the two environment variables and are never printed.
DOES NOT PROVE: anything about Binance. What Binance returns after an order fires is exactly what the owner's run answers."""
from __future__ import annotations

import asyncio
import inspect
import re
import sys
from pathlib import Path

import pytest
from helpers_live import futures_client

from mba_bot import venue as venue_mod

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops" / "testnet"))
import check_exchange_target_states as chk  # noqa: E402
from check_exchange_take_profit import Report  # noqa: E402

FAST = chk.Options(near=0.0004, far=0.03, fill_wait=60.0, recenter_every=0.0, settle=0.0)


def make(client):
    return venue_mod.build_venue(client, market_type="futures", pair="BTC/USDT", entries_allowed=True)


def mover(client, i):
    """Fire whichever order rests within 0.1 percent of the price; once flat, remove the other closePosition order, as Binance did in the owner's runs."""
    if client.position == 0:
        for o in client.orders.values():
            if o["conditional"] and o["status"] == "open":
                o["status"] = "canceled"
        return
    for o in client.orders.values():
        if o["conditional"] and o["status"] == "open" and abs(o["trigger"] - client.price) / client.price < 0.001:
            client.move_price(client.price * (1.002 if o.get("is_target") else 0.998))
            return


def run(client, *, opts=FAST):
    report = Report(say=lambda *_: None)

    async def sleep(_):
        mover(client, 0)

    ok = asyncio.run(chk.run_check(client, make(client), report, sleep=sleep, opts=opts))
    return ok, report


def table(report):
    return {s: (r, o) for s, r, o in report.rows}


def test_both_cases_run_and_the_bot_reads_filled_or_triggered():
    client = futures_client(price=100.0)
    ok, report = run(client)
    t = table(report)
    assert ok is True
    assert "target" in t["case 1 (target fires): which order filled"][1].split(".")[0]
    assert "stop" in t["case 2 (stop fires): which order filled"][1].split(".")[0]
    assert "state=triggered" in t["case 1 (target fires): target as the bot reads it"][1]
    assert "state=triggered" in t["case 2 (stop fires): stop as the bot reads it"][1]
    assert "state=canceled" in t["case 1 (target fires): stop as the bot reads it"][1]  # the other order, removed by the exchange
    assert t["case 1 (target fires): the bot's reason logic"] == ("PASS", "returns take_profit_market; the evidence says take_profit_market")
    assert t["case 2 (stop fires): the bot's reason logic"] == ("PASS", "returns exchange_stop_triggered; the evidence says exchange_stop_triggered")
    assert "status='closed'" in t["case 1 (target fires): target raw"][1] and "status='canceled'" in t["case 1 (target fires): stop raw"][1]
    assert "decided from" in t["case 1 (target fires): which order filled"][1].lower()
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]
    assert t["final"][1].startswith("position flat")


def test_orders_are_placed_through_the_bots_own_ids_and_routes():
    client = futures_client(price=100.0)
    run(client)
    creates = [c for c in client.calls if c[0] == "create_order" and c[2] == "market" and c[4] is None]
    assert creates and all("closePosition" in c[6] for c in creates)
    ids = [o["client_id"] for o in client.orders.values() if o["conditional"]]
    assert ids and all(i.startswith("mba") and i[27] in "sg" for i in ids)  # mba + 24 hex + role letter


def test_a_fired_target_that_reads_canceled_is_a_fail_with_a_proposed_fix(monkeypatch):
    client = futures_client(price=100.0)
    original = client._fire_futures_stop

    def fire_then_forget(order):
        original(order)
        if order.get("is_target"):
            order["status"] = "canceled"  # what the bot must not rely on: a fired target that Binance reports as removed

    monkeypatch.setattr(client, "_fire_futures_stop", fire_then_forget)
    ok, report = run(client)
    t = table(report)
    assert ok is False
    assert t["case 1 (target fires): the bot's reason logic"][0] == "FAIL" and "returns externally_closed; the evidence says take_profit_market" in t["case 1 (target fires): the bot's reason logic"][1]
    assert t["case 1 (target fires): PROPOSED FIX"][0] == "FAIL" and "closing fill" in t["case 1 (target fires): PROPOSED FIX"][1] and "'canceled'" in t["case 1 (target fires): PROPOSED FIX"][1]
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_a_fired_stop_that_reads_expired_is_a_fail(monkeypatch):
    client = futures_client(price=100.0)
    original = client._fire_futures_stop

    def fire_then_expire(order):
        original(order)
        if not order.get("is_target"):
            order["status"] = "expired"

    monkeypatch.setattr(client, "_fire_futures_stop", fire_then_expire)
    ok, report = run(client)
    t = table(report)
    assert ok is False and t["case 2 (stop fires): the bot's reason logic"][0] == "FAIL" and "returns externally_closed; the evidence says exchange_stop_triggered" in t["case 2 (stop fires): the bot's reason logic"][1]


def test_decide_filled_from_the_closing_price():
    assert chk.decide_filled(101.0, 101.0, 97.0)[0] == "target"
    assert chk.decide_filled(97.1, 101.0, 97.0)[0] == "stop"
    assert chk.decide_filled(None, 101.0, 97.0)[0] == "unknown"
    assert chk.decide_filled(99.0, 101.0, 97.0)[0] == "unknown"  # equally near: it says so


def test_it_refuses_to_start_on_a_position_or_an_open_order_and_sends_nothing():
    client = futures_client(price=100.0)
    asyncio.run(client.create_order("BTC/USDT:USDT", "market", "buy", 0.01, None, {"clientOrderId": "pre-existing"}))
    before = len(client.calls)
    ok, report = run(client)
    assert ok is False and table(report)["start"][0] == "UNEXPECTED" and not any(c[0] == "create_order" for c in client.calls[before:])
    client2 = futures_client(price=100.0)
    asyncio.run(client2.create_order("BTC/USDT:USDT", "market", "sell", 0.01, None, {"stopLossPrice": 90.0, "clientOrderId": "someone-else", "reduceOnly": True, "workingType": "MARK_PRICE"}))
    before = len(client2.calls)
    ok, report = run(client2)
    assert ok is False and "conditional order" in table(report)["start"][1] and not any(c[0] == "create_order" for c in client2.calls[before:])


def test_a_fill_that_never_comes_is_inconclusive_and_cleaned_up():
    client = futures_client(price=100.0)
    report = Report(say=lambda *_: None)

    async def sleep(_):
        return None

    ok = asyncio.run(chk.run_check(client, make(client), report, sleep=sleep, opts=chk.Options(fill_wait=0.0, recenter_every=0.0, settle=0.0)))
    assert ok is False and client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_keys_come_only_from_the_environment_and_are_never_printed(monkeypatch, capsys):
    src = inspect.getsource(chk)
    assert "getpass" not in src and "--key" not in src and "--secret" not in src and "sandbox=True" in src and "build_exchange_client" in src
    monkeypatch.delenv(chk.KEY_VAR, raising=False)
    monkeypatch.delenv(chk.SECRET_VAR, raising=False)
    assert chk.main([]) == 2 and "Nothing was done" in capsys.readouterr().out
    monkeypatch.setenv(chk.KEY_VAR, "SECRETKEYVALUE123")
    monkeypatch.setenv(chk.SECRET_VAR, "SECRETSECRETVALUE456")

    def refuse(**kw):
        raise RuntimeError("stop before any network")

    monkeypatch.setattr("mba_bot.exchange.build_exchange_client", refuse)
    with pytest.raises(RuntimeError):
        chk.main([])
    out = capsys.readouterr().out
    assert "SECRETKEYVALUE123" not in out and "SECRETSECRETVALUE456" not in out


# --- the two options -----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("args", [["--near", "0.0001"], ["--near", "0.006"], ["--wait", "10"], ["--wait", "1000"], ["--near", "0"], ["--wait", "-5"]])
def test_values_outside_the_range_are_refused_before_any_request(monkeypatch, capsys, args):
    monkeypatch.setenv(chk.KEY_VAR, "SECRETKEYVALUE123")
    monkeypatch.setenv(chk.SECRET_VAR, "SECRETSECRETVALUE456")

    def boom(**kw):
        raise AssertionError("a client was built")

    monkeypatch.setattr("mba_bot.exchange.build_exchange_client", boom)
    assert chk.main(args) == 2
    out = capsys.readouterr().out
    assert "Nothing was done" in out and ("--near" in out or "--wait" in out) and "SECRETKEYVALUE123" not in out


def test_the_defaults_are_unchanged_and_the_limits_are_accepted():
    assert chk.Options.near == 0.0004 and chk.Options.fill_wait == 180.0
    for near, wait in ((0.0002, 30), (0.005, 900), (0.0004, 180)):
        assert chk.validate_options(near, wait) is None


def test_the_values_used_are_printed_in_the_results_table():
    client = futures_client(price=100.0)
    ok, report = run(client, opts=chk.Options(near=0.0007, fill_wait=60.0, recenter_every=0.0, settle=0.0))
    assert "--near 0.0007" in table(report)["options"][1] and "--wait 60" in table(report)["options"][1]


def test_no_trigger_is_ever_placed_closer_than_two_ticks():
    t, s, changed = chk.guard_triggers(100.0, 100.001, 99.999, 0.01)
    assert changed and t == pytest.approx(100.02) and s == pytest.approx(99.98)
    t, s, changed = chk.guard_triggers(100.0, 100.04, 97.0, 0.01)
    assert not changed and (t, s) == (100.04, 97.0)


def test_with_the_smallest_near_every_placed_trigger_stays_away_from_the_price():
    client = futures_client(price=100.0)
    placed = []
    original = client.create_order

    async def spy(symbol, type_, side, amount, price=None, params=None):
        params = params or {}
        if params.get("closePosition"):
            placed.append((params.get("takeProfitPrice") or params.get("stopLossPrice"), client.price))
        return await original(symbol, type_, side, amount, price, params)

    client.create_order = spy
    ok, report = run(client, opts=chk.Options(near=0.0002, fill_wait=60.0, recenter_every=0.0, settle=0.0))
    assert placed
    for trig, price in placed:
        assert abs(trig - price) / price > 0.0001  # never at the price itself


# --- fresh prices, retries, and the resting orders ----------------------------------------------------------------------------------------------------------------------------------------------------


def disturb_near_stops(client, times):
    """For the next `times` stop orders that sit close to the price (None: every one), the market drops through the trigger just before the order reaches the exchange, so Binance refuses it as already met; then it comes back.
    The bot's own reduceOnly fallback is one more order, so one placement uses two of the `times`."""
    original = client.create_order
    state = {"left": times, "refused": 0}

    async def create(symbol, type_, side, amount, price=None, params=None):
        params = params or {}
        trig = params.get("stopLossPrice")
        if trig is not None and abs(trig - client.price) / client.price < 0.001 and (state["left"] is None or state["left"] > 0):
            before = client.price
            client.price = trig - 0.5
            try:
                return await original(symbol, type_, side, amount, price, params)
            except Exception:
                state["refused"] += 1
                raise
            finally:
                client.price = before
                if state["left"] is not None:
                    state["left"] -= 1
        return await original(symbol, type_, side, amount, price, params)

    client.create_order = create
    return state


def test_a_price_that_moves_through_the_stop_trigger_once_is_retried_from_a_fresh_price():
    client = futures_client(price=100.0)
    state = disturb_near_stops(client, 2)  # the closePosition attempt and the bot's reduceOnly fallback of the FIRST placement are refused; the market then recovers
    ok, report = run(client)
    t = table(report)
    assert state["refused"] == 2 and ok is True
    assert t["case 2 (stop fires): the bot's reason logic"][0] == "PASS"
    assert not any(r == "INCONCLUSIVE" for r, _ in t.values())
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]


def test_a_price_that_keeps_moving_is_inconclusive_with_three_prices_and_the_run_is_cleaned_up():
    client = futures_client(price=100.0)
    disturb_near_stops(client, None)  # every near stop is refused
    ok, report = run(client)
    t = table(report)
    assert ok is False
    result, detail = t["case 2 (stop fires)"]
    assert result == "INCONCLUSIVE" and len(re.findall(r"try \d: last [\d.]+, mark .*?, code", detail)) == 3 and "refused the stop trigger as already met 3 times" in detail
    assert not any(r == "UNEXPECTED" and s != "start" for s, (r, _) in t.items() if s.startswith("ERROR"))
    assert client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]
    assert t["final"][1].startswith("position flat")


def test_every_trigger_is_placed_from_a_price_read_right_before_it():
    client = futures_client(price=100.0)
    order = []
    original_ticker, original_create = client.fetch_ticker, client.create_order

    async def ticker(symbol, params=None):
        order.append("price")
        return await original_ticker(symbol, params) if params else await original_ticker(symbol)

    async def create(symbol, type_, side, amount, price=None, params=None):
        if (params or {}).get("closePosition"):
            order.append("place")
        return await original_create(symbol, type_, side, amount, price, params)

    client.fetch_ticker, client.create_order = ticker, create
    run(client)
    first = order.index("place")
    assert order[first - 1] == "price"  # a price read directly before the first trigger
    second = order.index("place", first + 1)
    assert order[second - 1] == "price"  # and again directly before the second (the stop's and the target's own)


def test_the_resting_orders_are_printed_raw_and_checked_with_the_bots_own_comparison():
    client = futures_client(price=100.0)
    ok, report = run(client)
    t = table(report)
    raw = t["case 1 (target fires): resting target (raw)"][1]
    assert "closePosition=True" in raw and "reduceOnly=" in raw and "workingType='CONTRACT_PRICE'" in raw and "Whole raw info:" in raw and "(cut)" not in raw
    assert "close_position=True" in t["case 1 (target fires): resting target as the bot lists it"][1]
    assert t["case 1 (target fires): target_mismatches on the healthy resting order"][0] == "PASS"
    assert t["case 1 (target fires): stop_mismatches on the healthy resting order"][0] == "PASS"


def test_a_resting_order_reported_with_reduce_only_is_judged_by_the_bots_own_function(monkeypatch):
    """Binance reports reduceOnly=true on finished closePosition orders. If it does so on resting ones, the row says what the bot's comparison makes of it (FAIL if the comparison calls it wrong)."""
    from mba_bot import exchange_target as et
    from mba_bot.venue import ConditionalOrder

    client = futures_client(price=100.0)
    real_view = client._view

    def view(o):
        v = real_view(o)
        if isinstance(v.get("info"), dict) and v["info"].get("closePosition"):
            v["info"] = {**v["info"], "reduceOnly": True}
        return v

    monkeypatch.setattr(client, "_view", view)
    ok, report = run(client)
    t = table(report)
    probe = ConditionalOrder(client_id="x", order_type="TAKE_PROFIT_MARKET", side="sell", trigger_price=110.0, close_position=True, reduce_only=True, working_type="CONTRACT_PRICE")
    expected = "PASS" if not et.target_mismatches(probe, SimpleNamespaceTrade(), 0.01) else "FAIL"
    assert t["case 1 (target fires): target_mismatches on the healthy resting order"][0] == expected
    assert ok is (expected == "PASS")


class SimpleNamespaceTrade:
    side = "long"
    target_price = 110.0


# --- Card V part B: the mark price, the wording, --case -------------------------------------------------------------------------------------------------------------------------------------------------


def with_mark(client, mark_of):
    """Give the fake exchange a mark price reader (ccxt's fetch_mark_price): `mark_of(client)` is read on every call. The fake itself has none, so a test installs one on the instance."""
    calls = []

    async def fetch_mark_price(symbol, params=None):
        calls.append(symbol)
        return {"markPrice": mark_of(client), "info": {}}

    client.fetch_mark_price = fetch_mark_price
    return calls


def spy_triggers(client):
    placed = []
    original = client.create_order

    async def spy(symbol, type_, side, amount, price=None, params=None):
        params = params or {}
        if params.get("closePosition"):
            placed.append(("stop" if params.get("stopLossPrice") is not None else "target", params.get("stopLossPrice") or params.get("takeProfitPrice"), client.price))
        return await original(symbol, type_, side, amount, price, params)

    client.create_order = spy
    return placed


def test_the_mark_price_is_read_on_every_try_and_printed_next_to_the_last_price():
    client = futures_client(price=100.0)
    calls = with_mark(client, lambda c: c.price - 0.05)
    disturb_near_stops(client, 2)  # the first stop try is refused, the second is placed
    ok, report = run(client)
    tries = [d for s, r, d in report.rows if " try " in d and d.startswith(("stop try", "target try"))]
    assert tries and all(re.search(r"last [\d.]+, mark [\d.]+;", d) for d in tries)
    assert len(calls) == len(tries)  # one mark read per try, no more, no fewer
    assert any(d.startswith("stop try 2") for d in tries)  # the retry read it again


def test_the_stop_is_placed_below_the_lower_of_mark_and_last_and_the_target_keeps_the_last_price():
    client = futures_client(price=100.0)
    with_mark(client, lambda c: c.price - 0.05)  # the mark price sits below the last price
    placed = spy_triggers(client)
    run(client)
    stops = [(t, price) for role, t, price in placed if role == "stop"]
    targets = [(t, price) for role, t, price in placed if role == "target"]
    near_stop, price_then = stops[-1]  # the case 2 stop is the one that rests near the price; the case 1 stop rests far away
    assert near_stop < price_then - 0.05  # below the MARK (last minus 0.05), not just below the last price
    first_target, price_then = targets[0]  # case 1: the target is the firing order, a fraction `near` above the LAST price (not above the lower mark)
    assert first_target == pytest.approx(price_then * (1 + 0.0004), abs=0.011)


def test_with_the_mark_above_the_last_price_the_stop_stays_below_the_last_price():
    client = futures_client(price=100.0)
    with_mark(client, lambda c: c.price + 0.05)
    placed = spy_triggers(client)
    run(client)
    assert all(t < price for role, t, price in placed if role == "stop")


def test_a_mark_price_that_cannot_be_read_never_stops_the_check_and_the_last_price_is_used():
    client = futures_client(price=100.0)

    async def broken(symbol, params=None):
        raise RuntimeError("no such route")

    client.fetch_mark_price = broken
    ok, report = run(client)
    tries = [d for s, r, d in report.rows if d.startswith(("stop try", "target try"))]
    assert ok is True and tries and all("mark unreadable (RuntimeError)" in d and "relative to last (the mark price could not be read)" in d for d in tries if d.startswith("stop try"))


def test_the_basis_rule():
    assert chk.stop_basis(100.0, 99.7, side="long")[0] == 99.7
    assert chk.stop_basis(100.0, 100.4, side="long")[0] == 100.0
    assert chk.stop_basis(100.0, 100.4, side="short")[0] == 100.4
    assert chk.stop_basis(100.0, 99.7, side="short")[0] == 100.0
    assert chk.stop_basis(100.0, None)[0] == 100.0 and "could not be read" in chk.stop_basis(100.0, None)[1]


def test_when_the_last_price_did_not_change_between_tries_the_text_does_not_claim_that_the_market_moved():
    client = futures_client(price=100.0)
    with_mark(client, lambda c: c.price - 0.05)
    disturb_near_stops(client, None)  # every near stop is refused; the last price read is the same every time
    ok, report = run(client)
    detail = table(report)["case 2 (stop fires)"][1]
    assert ok is False and "INCONCLUSIVE" == table(report)["case 2 (stop fires)"][0]
    assert "the last price did not move between the reads and the orders" in detail
    assert "moved through the trigger between the price read and the order" not in detail
    assert "Hypothesis, NOT verified" in detail and len(re.findall(r"mark \d+\.\d+,", detail)) == 3  # the three mark prices are listed


def test_when_the_last_price_changed_between_tries_the_text_says_so():
    text = chk.describe_refusals([(565.9, "565.7", -2021), (565.6, "565.5", -2021), (565.1, "565.0", -2021)])
    assert "The last price changed between tries (from 565.1 to 565.9)" in text and "did not move" not in text
    same = chk.describe_refusals([(565.9, "565.7", -2021)] * 3)
    assert "same on every try (565.9)" in same and "changed between tries" not in same


def test_the_near_help_says_that_a_smaller_value_fires_sooner(capsys):
    with pytest.raises(SystemExit):
        chk.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "A SMALLER value fires sooner" in out and "A larger value fires sooner" not in out and "--case" in out


def test_case_stop_runs_only_the_stop_case():
    client = futures_client(price=100.0)
    ok, report = run(client, opts=chk.Options(near=0.0004, far=0.03, fill_wait=60.0, recenter_every=0.0, settle=0.0, cases=chk.CASES["stop"]))
    t = table(report)
    assert ok is True
    assert any(s.startswith("case 2 (stop fires)") for s in t) and not any(s.startswith("case 1") for s in t)
    assert "cases: stop" in t["options"][1]
    assert [side for _, side, _ in client.market_orders] == ["buy"]  # exactly one position was opened; the stop closed it (a conditional order, not a market order)


def test_case_target_runs_only_the_target_case_and_both_is_the_default():
    client = futures_client(price=100.0)
    ok, report = run(client, opts=chk.Options(near=0.0004, far=0.03, fill_wait=60.0, recenter_every=0.0, settle=0.0, cases=chk.CASES["target"]))
    t = table(report)
    assert ok is True and any(s.startswith("case 1") for s in t) and not any(s.startswith("case 2") for s in t)
    assert chk.CASES["both"] == ("target", "stop") and chk.Options().cases == ("target", "stop")


def test_an_unknown_case_is_refused_by_the_parser(capsys):
    with pytest.raises(SystemExit) as e:
        chk.main(["--case", "neither"])
    assert e.value.code == 2
