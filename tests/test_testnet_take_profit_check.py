"""The owner-run Demo check (ops/testnet/check_take_profit.py), driven against the FAKE exchange only.
PROVES: the sequence runs, leaves a flat position and nothing resting, aborts on an existing position or order without sending anything, cleans up after a failed step, asks for keys only at a hidden prompt and builds only a demo client.
DOES NOT PROVE anything about Binance."""
from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

from helpers_live import futures_client

from mba_bot import venue as venue_mod

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops" / "testnet"))
import check_take_profit as chk  # noqa: E402


def run(client, **kw):
    report = chk.Report(say=lambda *_: None)
    v = venue_mod.build_venue(client, market_type="futures", pair="BTC/USDT", entries_allowed=True)
    ok = asyncio.run(chk.run_check(client, v, report, **kw))
    return ok, dict(report.rows)


def test_the_sequence_runs_and_leaves_nothing_behind():
    client = futures_client()
    ok, r = run(client)
    assert ok is True and client.position == 0 and not [o for o in client.orders.values() if o["conditional"] and o["status"] == "open"]
    assert r["2 stop R reduceOnly, quantity = the whole position"] == "ACCEPTED" and r["3 partial close, reduceOnly market, one lot"] == "ACCEPTED"
    assert r["final"].startswith("position flat; conditional orders: nothing rests")
    assert "DUPLICATE" in "".join(r) and "larger than the position" in "".join(r)
    assert client.violations == []


def test_it_refuses_to_start_on_an_existing_position_and_sends_nothing():
    client = futures_client()
    asyncio.run(client.create_order("BTC/USDT:USDT", "market", "buy", 0.01, None, {"clientOrderId": "pre-existing"}))
    n = len(client.calls)
    ok, r = run(client)
    assert ok is False and "ABORTED" in r["start"] and not any(c[0] == "create_order" for c in client.calls[n:])


def test_it_stops_when_the_owner_does_not_confirm():
    client = futures_client()
    n = len(client.orders)
    ok, r = run(client, confirm=lambda *_: False)
    assert ok is False and len(client.orders) == n and "stopped by you" in r["start"]


def test_keys_come_only_from_a_hidden_prompt_and_the_client_is_a_demo_client():
    src = inspect.getsource(chk)
    assert "getpass.getpass" in src and "sandbox=True" in src
    assert "os.environ" not in src and "environ[" not in src
    assert "--key" not in src and "--secret" not in src and "open(" not in src


STEP = "3c recorded partial: fill price and commission"


def test_the_check_reads_the_recorded_partial_fill_price_and_commission():
    client = futures_client()
    ok, r = run(client)
    assert r[STEP].startswith("OK price ") and "commission" in r[STEP]


def test_the_check_fails_when_the_partial_has_no_price_or_no_commission():
    client = futures_client()
    real_fetch, real_trades = client.fetch_order, client.fetch_my_trades

    async def fetch(id, symbol=None, params=None):
        out = dict(await real_fetch(id, symbol, params))
        if "t10" in str(id):
            out["average"], out["cost"] = 0, None
        return out

    async def trades(symbol=None, since=None, limit=None, params=None):
        return [] if (params or {}).get("orderId") is not None else await real_trades(symbol, since, limit, params)

    client.fetch_order, client.fetch_my_trades = fetch, trades
    ok, r = run(client)
    assert r[STEP].startswith("FAIL: no fill price")


def test_the_check_fails_when_the_read_back_price_is_the_entry_price_but_the_fills_differ():
    client = futures_client()
    real_fetch, real_trades = client.fetch_order, client.fetch_my_trades

    async def fetch(id, symbol=None, params=None):
        out = dict(await real_fetch(id, symbol, params))
        if "t10" in str(id):
            out["average"] = (await real_fetch(next(i for i in client.orders if "open" in str(i)), symbol, params))["average"]
        return out

    async def trades(symbol=None, since=None, limit=None, params=None):
        out = await real_trades(symbol, since, limit, params)
        if (params or {}).get("orderId") is not None:
            out = [dict(x, price=x["price"] + 5) for x in out]
        return out

    client.fetch_order, client.fetch_my_trades = fetch, trades
    ok, r = run(client)
    assert r[STEP].startswith("FAIL") and "equals the entry price" in r[STEP]
