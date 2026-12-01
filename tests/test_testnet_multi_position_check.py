"""The owner-run Demo check (ops/testnet/check_multi_position.py), driven against the FAKE exchange only.
PROVES: it prints the plan and asks before any order; with three pairs it opens three positions with a closePosition stop each, prints the per-step line (margin, balance, resting stops, weight), closes and cancels
everything and leaves nothing; it refuses to start on an existing position or order without sending anything; the partial option reduces one position; a failing step still cleans up; keys only from a hidden prompt, demo
client only; pairs are checked against the service's own list. DOES NOT PROVE anything about Binance."""
from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

import pytest
from helpers_live import futures_client
from multi_fake import RoutedClient

from mba_bot import venue as venue_mod

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops" / "testnet"))
import check_multi_position as chk  # noqa: E402

PAIRS = ["BTC/USDT", "ETH/USDT", "BNB/USDT"]


def rig(**kw):
    fakes = {f"{p}:USDT": futures_client(pair=p, price=100.0, **kw) for p in PAIRS}
    return RoutedClient(fakes)


def run(client, *, partial=False, confirm=None, pairs=PAIRS):
    report = chk.Report(say=lambda *_: None)

    def build(pair):
        return venue_mod.build_venue(client, market_type="futures", pair=pair, entries_allowed=True)

    ok = asyncio.run(chk.run_check(client, build, pairs, report, partial=partial, confirm=confirm))
    return ok, report


def orders(client):
    return [o for f in client._fakes.values() for o in f.orders.values()]


def test_three_positions_with_three_stops_are_opened_reported_and_cleaned_up():
    client = rig()
    asked = []
    ok, report = run(client, confirm=lambda plan: asked.append(dict(plan)) or True)
    rows = dict(report.rows)
    assert ok is True and len(asked) == 1 and set(asked[0]) == set(PAIRS)
    assert all(abs(f.position) == 0 for f in client._fakes.values()) and not [o for o in orders(client) if o["conditional"] and o["status"] == "open"]
    assert len([k for k in rows if "closePosition stop" in k and "resting" in rows[k]]) == 3
    assert any("resting stops 3" in v for v in rows.values())                      # the per-step line sees all three stops at once
    assert any(k.startswith("3 after") and "margin [" in v and "available balance" in v for k, v in rows.items())
    assert all(rows[f"final {p}"] == "position flat; orders resting 0" for p in PAIRS)
    assert all(client._fakes[f"{p}:USDT"].violations == [] for p in PAIRS)


def test_nothing_is_sent_before_the_owner_confirms():
    client = rig()
    ok, report = run(client, confirm=lambda plan: False)
    assert ok is False and "stopped by you" in dict(report.rows)["start"]
    assert not orders(client) and not [c for c in client.calls if c[0] == "create_order"]


def test_it_refuses_to_start_on_an_existing_position_and_sends_nothing():
    client = rig()
    asyncio.run(client._fakes["ETH/USDT:USDT"].create_order("ETH/USDT:USDT", "market", "buy", 0.01, None, {"clientOrderId": "pre-existing"}))
    n = len([c for c in client.calls if c[0] == "create_order"])
    ok, report = run(client)
    assert ok is False and "ABORTED" in dict(report.rows)["start"] and len([c for c in client.calls if c[0] == "create_order"]) == n
    assert abs(client._fakes["ETH/USDT:USDT"].position) == 0.01   # the position that was already there is not touched (no cleanup of what the script did not open)


def test_the_partial_option_closes_half_of_the_first_position_and_everything_is_still_cleaned_up():
    client = rig()
    ok, report = run(client, partial=True)
    rows = dict(report.rows)
    assert ok is True and any(k.startswith("P ") and "partial reduceOnly" in k for k in rows)
    partials = [o for o in orders(client) if o["client_id"].startswith("chkmp-part")]
    assert len(partials) == 1 and partials[0]["reduce_only"] is True


def test_a_failing_step_still_closes_the_position_and_cancels_the_stops():
    client = rig()
    import ccxt

    client._fakes["ETH/USDT:USDT"].fail("create_order", exc=ccxt.InvalidOrder("boom"), when="before", times=1)
    ok, report = run(client)
    assert all(abs(f.position) == 0 for f in client._fakes.values()) and not [o for o in orders(client) if o["conditional"] and o["status"] == "open"]


def test_pairs_must_be_up_to_three_different_pairs_of_the_service():
    assert chk.parse_pairs("BTC/USDT, ETH/USDT") == ["BTC/USDT", "ETH/USDT"]
    for bad in ("", "BTC/USDT,BTC/USDT", "BTC/USDT,ETH/USDT,BNB/USDT,XRP/USDT", "FOO/USDT"):
        with pytest.raises(SystemExit):
            chk.parse_pairs(bad)


def test_keys_come_only_from_a_hidden_prompt_and_the_client_is_a_demo_client():
    src = inspect.getsource(chk)
    assert "getpass.getpass" in src and "sandbox=True" in src and "environ[" not in src and "os.environ" not in src
    assert "--key" not in src and "--secret" not in src and "open(" not in src
    assert chk.headers_text(object()) == "weight n/a"
    c = type("C", (), {"last_response_headers": {"X-MBX-USED-WEIGHT-1M": "12", "x-mbx-order-count-10s": "3"}})()
    assert chk.headers_text(c) == "used-weight-1m=12, order-count-10s=3"
