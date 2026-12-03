"""The recovery paths (scheduler.recover_once -> trader.reconcile_account / trader.check_targets_account) use each trade's OWN environment.

PROVES (fake exchanges, one LIVE and one DEMO client): a demo trade (trades.is_demo) is recovered through the demo credential and a sandbox client and never touches the live client; a live trade is recovered through the live
credential and never touches the demo client; an account with trades in both environments gets one client per environment, each closed; a missing or undecryptable credential for a trade's own environment skips that trade with one
log line and never falls back to the other environment's credential; a live trade's exchange call sequence is unchanged.
DOES NOT PROVE: anything about Binance."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from helpers_live import FakeNotifier, all_trades, futures_client, install, make_settings, new_account  # noqa: E402
from test_live_donchian import db  # noqa: E402,F401  (the database fixture)

from mba_bot import exchange, exchange_target, lifecycle, scheduler, strategy_guards  # noqa: E402
from mba_bot.crypto_utils import encrypt  # noqa: E402
from mba_bot.db import session_scope  # noqa: E402
from mba_bot.models import ApiCredential, DemoCredential, Trade, TradingAccount  # noqa: E402
from mba_bot.venue import build_venue  # noqa: E402

LIVE_PAIR, DEMO_PAIR = "BTC/USDT", "ETH/USDT"
DEMO_KEY, DEMO_SECRET = "synthetic-demo-key-0001", "synthetic-demo-secret-0001"


@pytest.fixture(autouse=True)
def _clean(db, monkeypatch):
    lifecycle._MOVE_FAILURES.clear()
    exchange_target._UNREADABLE.clear()
    exchange_target._REFUSAL_LOGGED.clear()

    async def _alert(settings, text):
        return True

    monkeypatch.setattr(strategy_guards, "alert_owner", _alert)
    yield


def on(**kw):
    return make_settings(max_notional_multiplier=100.0, exchange_take_profit=True, take_profit_mode="off", **kw)


class World:
    """One LIVE fake and one DEMO fake behind exchange.build_exchange_client, and a record of every client the bot built."""

    def __init__(self, monkeypatch, *, demo_pair=DEMO_PAIR, live_pair=LIVE_PAIR):
        self.live = futures_client(pair=live_pair, price=100.0, sandbox=False)
        self.demo = futures_client(pair=demo_pair, price=100.0, sandbox=True)
        self.builds: list[tuple[bool, str]] = []  # (sandbox, api_key) per build
        install(monkeypatch, self.live)

        def build(**kw):
            self.builds.append((bool(kw.get("sandbox")), kw.get("api_key")))
            client = self.demo if kw.get("sandbox") else self.live
            client.closed = False
            return client

        monkeypatch.setattr(exchange, "build_exchange_client", build)

    def clear(self):
        self.live.calls.clear()
        self.demo.calls.clear()
        self.builds.clear()
        self.live.closed = self.demo.closed = None


def add_demo_credential(account_id, settings):
    with session_scope() as s:
        s.add(DemoCredential(account_id=account_id, encrypted_api_key=encrypt(DEMO_KEY, key=settings.encryption_key), encrypted_api_secret=encrypt(DEMO_SECRET, key=settings.encryption_key)))


def drop_live_credential(account_id):
    with session_scope() as s:
        for c in s.query(ApiCredential).filter(ApiCredential.account_id == account_id).all():
            s.delete(c)


def drop_demo_credential(account_id):
    with session_scope() as s:
        for c in s.query(DemoCredential).filter(DemoCredential.account_id == account_id).all():
            s.delete(c)


def open_trade(world, account_id, settings, *, demo: bool, pair: str, stop=90.0, qty=0.5):
    client = world.demo if demo else world.live

    async def go():
        with session_scope(autoflush=False) as session:
            account = session.get(TradingAccount, account_id)
            venue = build_venue(client, market_type="futures", pair=pair, entries_allowed=True)
            ctx = lifecycle.LiveContext(session=session, account=account, venue=venue, settings=settings, notifier=FakeNotifier(), now=__import__("datetime").datetime.now(__import__("datetime").timezone.utc), is_demo=demo, slot_cap=2)
            await ctx.venue.prepare()
            return await lifecycle.open_live_trade(ctx, side="long", quantity=qty, signal_price=100.0, stop_price=stop, risk_text="", pair=pair)

    asyncio.run(go())


def trades_of(account_id):
    return all_trades(account_id)


def recover(settings, *, include_healthy=False):
    asyncio.run(scheduler.recover_once(settings, include_healthy=include_healthy))


def resting(client, *, target=None):
    return [o for o in client.orders.values() if o["conditional"] and o["status"] == "open" and (target is None or bool(o.get("is_target")) == target)]


def delete_resting(client, *, target: bool):
    for o in resting(client, target=target):
        o["status"] = "canceled"


def mixed_account(monkeypatch, *, live_trade=False, demo_trade=True, both_credentials=True, demo_pair=DEMO_PAIR):
    settings = on()
    world = World(monkeypatch, demo_pair=demo_pair)
    account_id = new_account(settings, market_type="futures", pair=LIVE_PAIR)
    add_demo_credential(account_id, settings)
    if not both_credentials:
        drop_live_credential(account_id)
    if live_trade:
        open_trade(world, account_id, settings, demo=False, pair=LIVE_PAIR)
    if demo_trade:
        open_trade(world, account_id, settings, demo=True, pair=demo_pair)
    return world, settings, account_id


# --- helpers for the scenarios ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def writes(client):
    return [c for c in client.calls if c[0] in ("create_order", "cancel_order")]


def symbols_touched(client):
    """Every symbol a call on this fake named (the fake records them for symbol-bearing calls)."""
    return {part for c in client.calls for part in c[1:] if isinstance(part, str) and "/" in part} | {sym for c in client.calls for part in c[1:] if isinstance(part, tuple) for sym in part if isinstance(sym, str) and "/" in sym}


def leave_one_stale_live_order(world):
    """A bot-prefixed conditional order on the LIVE book for the symbol: whatever else happens, it must survive the recovery of a DEMO trade."""
    asyncio.run(world.live.create_order(world.live.symbol, "market", "sell", None, None, {"stopLossPrice": 80.0, "workingType": "MARK_PRICE", "clientOrderId": "mba" + "0" * 24 + "s1", "closePosition": True}))


def live_book(world):
    return [o for o in world.live.orders.values() if o["conditional"] and o["status"] == "open"]


# --- 1. the reproduction (these failed on the unchanged code; see the PR body for the call log) ---------------------------------------------------------------------------------------------------


def test_demo_trade_with_both_credentials_never_touches_the_live_client(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    (trade,) = trades_of(account_id)
    assert trade.is_demo is True and trade.is_paper is False and trade.target_price is not None
    delete_resting(world.demo, target=True)
    world.clear()
    recover(settings)
    assert world.live.calls == []  # on the unchanged code: a live client was built with the live key and load_markets, open orders, positions, fetch_order, fetch_my_trades were sent to the LIVE exchange
    assert world.builds == [(True, DEMO_KEY)]
    assert len(resting(world.demo, target=True)) == 1  # re-placed on the demo exchange
    (t,) = trades_of(account_id)
    assert t.status == "open"  # on the unchanged code the demo trade was booked externally_closed because the LIVE exchange showed no position


def test_demo_only_credential_recovers_the_target_through_the_demo_client(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, both_credentials=False, demo_pair=LIVE_PAIR)
    delete_resting(world.demo, target=True)
    world.clear()
    recover(settings)
    assert world.live.calls == [] and world.builds == [(True, DEMO_KEY)]
    assert len(resting(world.demo, target=True)) == 1  # on the unchanged code: nothing happened at all


def test_a_bot_order_on_the_live_book_survives_the_recovery_of_a_demo_trade(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    leave_one_stale_live_order(world)
    delete_resting(world.demo, target=True)
    world.clear()
    recover(settings)
    assert len(live_book(world)) == 1 and writes(world.live) == []  # on the unchanged code the leftover sweep CANCELLED it on the live book


def test_a_deleted_stop_of_a_demo_trade_is_re_placed_through_the_demo_client(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    delete_resting(world.demo, target=False)
    world.clear()
    recover(settings)
    assert world.live.calls == [] and world.builds == [(True, DEMO_KEY)]
    assert len(resting(world.demo, target=False)) == 1
    (t,) = trades_of(account_id)
    assert t.status == "open" and t.is_demo is True


def test_the_start_up_recovery_handles_a_demo_trade_through_the_demo_client_too(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    delete_resting(world.demo, target=True)
    world.clear()
    recover(settings, include_healthy=True)
    assert world.live.calls == [] and set(world.builds) == {(True, DEMO_KEY)}
    assert len(resting(world.demo, target=True)) == 1


# --- 2. both environments on one account ------------------------------------------------------------------------------------------------------------------------------------------------------------


def test_each_trade_is_handled_only_by_its_own_client(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, live_trade=True, demo_trade=True)
    delete_resting(world.live, target=True)
    delete_resting(world.demo, target=True)
    world.clear()
    recover(settings)
    assert symbols_touched(world.live) == {"BTC/USDT:USDT"} and symbols_touched(world.demo) == {"ETH/USDT:USDT"}
    assert len(resting(world.live, target=True)) == 1 and len(resting(world.demo, target=True)) == 1
    assert sorted(world.builds) == sorted([(False, "synthetic-live@example.com-key"), (True, DEMO_KEY)])  # one client per environment, never one shared client
    assert world.live.closed is True and world.demo.closed is True  # each closed
    assert {(t.is_demo, t.status) for t in trades_of(account_id)} == {(False, "open"), (True, "open")}


def test_a_live_trade_with_both_credentials_present_never_touches_the_demo_client(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, live_trade=True, demo_trade=False)
    delete_resting(world.live, target=True)
    world.clear()
    recover(settings)
    assert world.demo.calls == [] and world.builds == [(False, "synthetic-live@example.com-key")]
    assert len(resting(world.live, target=True)) == 1 and world.live.closed is True


def test_a_demo_key_that_can_withdraw_never_blocks_the_account(monkeypatch):
    """The withdrawal check is for real keys. A flag set by a demo trade's recovery would block the account's LIVE entries."""
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    world.demo.can_withdraw = True
    delete_resting(world.demo, target=True)
    world.clear()
    recover(settings, include_healthy=True)
    with session_scope() as s:
        assert s.get(TradingAccount, account_id).withdrawal_blocked_at is None


def test_a_closed_demo_target_trade_is_swept_on_the_demo_book_only(monkeypatch):
    from datetime import datetime, timezone

    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    leave_one_stale_live_order(world)
    with session_scope() as s:  # the demo trade closed a moment ago; its target still rests on the demo book
        t = s.query(Trade).filter(Trade.account_id == account_id).one()
        t.status, t.closed_at, t.close_reason = "closed", datetime.now(timezone.utc), "take_profit_market"
    world.clear()
    recover(settings)
    assert world.live.calls == [] and len(live_book(world)) == 1
    assert [o for o in world.demo.orders.values() if o["conditional"] and o["status"] == "open"] == []  # the demo leftover was swept, through the demo client
    assert world.builds == [(True, DEMO_KEY)]


# --- 3. no fallback across environments --------------------------------------------------------------------------------------------------------------------------------------------------------------


def skip_lines(caplog):
    return [r for r in caplog.records if "recovery skipped" in r.getMessage()]


def test_a_missing_demo_credential_skips_the_trade_with_one_log_line_and_no_live_call(monkeypatch, caplog):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    drop_demo_credential(account_id)
    delete_resting(world.demo, target=True)
    world.clear()
    with caplog.at_level(logging.WARNING, logger="mba_bot"):
        recover(settings)
    lines = skip_lines(caplog)
    assert len(lines) == 1 and account_id in lines[0].getMessage() and "demo" in lines[0].getMessage() and "no demo credential" in lines[0].getMessage()
    assert str(trades_of(account_id)[0].id)[:8] in lines[0].getMessage()
    assert world.live.calls == [] and world.demo.calls == [] and world.builds == []  # no client of either kind was built


def test_an_undecryptable_demo_credential_skips_the_trade_with_one_log_line_and_no_secret(monkeypatch, caplog):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    with session_scope() as s:
        c = s.query(DemoCredential).filter(DemoCredential.account_id == account_id).one()
        c.encrypted_api_key = "not-a-valid-token"
    delete_resting(world.demo, target=True)
    world.clear()
    with caplog.at_level(logging.DEBUG):
        recover(settings)
    lines = skip_lines(caplog)
    assert len(lines) == 1 and "could not be decrypted" in lines[0].getMessage()
    assert all(DEMO_KEY not in r.getMessage() and DEMO_SECRET not in r.getMessage() and "not-a-valid-token" not in r.getMessage() and "synthetic-live" not in r.getMessage() for r in caplog.records)
    assert world.live.calls == [] and world.demo.calls == [] and world.builds == []


def test_a_missing_demo_credential_never_makes_a_live_trade_wait(monkeypatch, caplog):
    """The demo trade is skipped with its line; the live trade of the same account is still recovered through the live client."""
    world, settings, account_id = mixed_account(monkeypatch, live_trade=True, demo_trade=True)
    drop_demo_credential(account_id)
    delete_resting(world.live, target=True)
    world.clear()
    with caplog.at_level(logging.WARNING, logger="mba_bot"):
        recover(settings)
    assert len(skip_lines(caplog)) == 1 and world.demo.calls == []
    assert len(resting(world.live, target=True)) == 1 and symbols_touched(world.live) == {"BTC/USDT:USDT"}


def test_a_missing_live_credential_never_borrows_the_demo_one_for_a_live_trade(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, live_trade=True, demo_trade=False)
    drop_live_credential(account_id)
    delete_resting(world.live, target=True)
    world.clear()
    recover(settings)
    assert world.live.calls == [] and world.demo.calls == [] and world.builds == []


# --- 4. a live trade is handled exactly as before -------------------------------------------------------------------------------------------------------------------------------------------------------

GOLDEN_SCENARIOS = ("live target deleted", "live healthy light check", "live start-up healthy", "live closed sweep")
GOLDEN: dict[str, list] = {
    'live target deleted': [
        ('load_markets',),
        ('fetch_position_mode',),
        ('multi_assets',),
        ('fetch_open_orders', True),
        ('fetch_positions', ('BTC/USDT:USDT',)),
        ('fetch_positions', ('BTC/USDT:USDT',)),
        ('fetch_order', 'mbaTs1', True),
        ('fetch_open_orders', True),
        ('fetch_open_orders', False),
        ('fetch_open_orders', True),
        ('fetch_order', 'mbaTg1', True),
        ('fetch_ticker', 'BTC/USDT:USDT'),
        ('fetch_order', 'mbaTg2', True),
        ('fetch_open_orders', True),
        ('create_order', 'BTC/USDT:USDT', 'market', 'sell', None, None, ('clientOrderId', 'closePosition', 'takeProfitPrice', 'workingType')),
        ('fetch_order', 'mbaTg2', True),
    ],
    'live healthy light check': [
        ('load_markets',),
        ('fetch_position_mode',),
        ('multi_assets',),
        ('fetch_open_orders', True),
        ('fetch_positions', ('BTC/USDT:USDT',)),
    ],
    'live start-up healthy': [
        ('api_restrictions',),
        ('load_markets',),
        ('fetch_position_mode',),
        ('multi_assets',),
        ('fetch_positions', ('BTC/USDT:USDT',)),
        ('fetch_order', 'mbaTs1', True),
        ('fetch_open_orders', True),
        ('fetch_open_orders', False),
        ('fetch_open_orders', True),
    ],
    'live closed sweep': [
        ('load_markets',),
        ('fetch_position_mode',),
        ('multi_assets',),
        ('fetch_open_orders', True),
        ('cancel_order', 'mbaTs1', True),
        ('cancel_order', 'mbaTg1', True),
        ('fetch_open_orders', True),
    ],
}  # recorded from the UNCHANGED trader.py (ec6bc66) with GOLDEN_RECORDING=1; the ids are normalised (mba + 24 hex becomes mbaT)


def normalised(calls):
    return [tuple(re.sub(r"mba[0-9a-f]{24}", "mbaT", x) if isinstance(x, str) else x for x in c) for c in calls]


def golden_run(monkeypatch, scenario: str) -> list:
    from datetime import datetime, timezone

    settings = on()
    world = World(monkeypatch)
    account_id = new_account(settings, market_type="futures", pair=LIVE_PAIR)
    open_trade(world, account_id, settings, demo=False, pair=LIVE_PAIR)
    include_healthy = False
    if scenario == "live target deleted":
        delete_resting(world.live, target=True)
    elif scenario == "live start-up healthy":
        include_healthy = True
    elif scenario == "live closed sweep":
        with session_scope() as s:
            t = s.query(Trade).filter(Trade.account_id == account_id).one()
            t.status, t.closed_at, t.close_reason = "closed", datetime.now(timezone.utc), "take_profit_market"
    world.clear()
    recover(settings, include_healthy=include_healthy)
    return normalised(world.live.calls)


@pytest.mark.parametrize("scenario", GOLDEN_SCENARIOS)
def test_a_live_trades_exchange_call_sequence_is_identical_to_the_unchanged_code(monkeypatch, scenario):
    got = golden_run(monkeypatch, scenario)
    if os.environ.get("GOLDEN_RECORDING"):
        print("GOLDEN", scenario, repr(got))
        return
    assert got == GOLDEN[scenario]


# --- 5. the full reconcile path (an unhealthy trade) and the context ------------------------------------------------------------------------------------------------------------------------------------


def make_unhealthy(account_id, *, demo: bool):
    """protection_status 'missing' puts the trade on the full reconcile path (reconcile_account), not the light target check."""
    with session_scope() as s:
        for t in s.query(Trade).filter(Trade.account_id == account_id, Trade.is_demo.is_(demo)).all():
            t.protection_status = "missing"


def test_an_unhealthy_demo_trade_is_reconciled_through_the_demo_client_and_the_client_is_closed(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    make_unhealthy(account_id, demo=True)
    world.clear()
    recover(settings)
    assert world.live.calls == [] and world.builds == [(True, DEMO_KEY)]
    assert world.demo.calls and world.demo.closed is True
    (t,) = trades_of(account_id)
    assert t.status == "open"  # still open on the demo exchange: it was judged against the DEMO position, not the live one


def test_unhealthy_live_and_demo_trades_each_use_their_own_client_and_both_are_closed(monkeypatch):
    world, settings, account_id = mixed_account(monkeypatch, live_trade=True, demo_trade=True)
    make_unhealthy(account_id, demo=True)
    make_unhealthy(account_id, demo=False)
    world.clear()
    recover(settings)
    assert symbols_touched(world.live) == {"BTC/USDT:USDT"} and symbols_touched(world.demo) == {"ETH/USDT:USDT"}
    assert sorted(world.builds) == sorted([(False, "synthetic-live@example.com-key"), (True, DEMO_KEY)])
    assert world.live.closed is True and world.demo.closed is True


def test_every_context_carries_its_own_environment(monkeypatch):
    seen: list[tuple[str, bool]] = []
    original = lifecycle.LiveContext

    class Spy(original):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            seen.append((self.venue.pair, bool(self.is_demo)))

    world, settings, account_id = mixed_account(monkeypatch, live_trade=True, demo_trade=True)
    delete_resting(world.live, target=True)
    delete_resting(world.demo, target=True)
    monkeypatch.setattr(lifecycle, "LiveContext", Spy)
    recover(settings)
    assert seen and {(p, d) for p, d in seen} == {(LIVE_PAIR, False), (DEMO_PAIR, True)}


def test_a_demo_leftover_is_swept_even_while_a_live_trade_is_open_on_the_same_pair(monkeypatch):
    """The sweep guard is per environment: an open LIVE trade on a pair says nothing about the DEMO book."""
    from datetime import datetime, timezone

    settings = on()
    world = World(monkeypatch, demo_pair=LIVE_PAIR)
    account_id = new_account(settings, market_type="futures", pair=LIVE_PAIR)
    add_demo_credential(account_id, settings)
    open_trade(world, account_id, settings, demo=True, pair=LIVE_PAIR)
    with session_scope() as s:
        t = s.query(Trade).filter(Trade.account_id == account_id).one()
        t.status, t.closed_at, t.close_reason = "closed", datetime.now(timezone.utc), "externally_closed"
    open_trade(world, account_id, settings, demo=False, pair=LIVE_PAIR)
    assert len([t for t in trades_of(account_id) if t.status == "open"]) == 1  # the live trade is open on the same pair
    live_orders_before = len(live_book(world))
    world.clear()
    recover(settings)
    assert [o for o in world.demo.orders.values() if o["conditional"] and o["status"] == "open"] == []
    assert len(live_book(world)) == live_orders_before and writes(world.live) == []


# --- A3: the re-placed protective stop is logged ---------------------------------------------------------------------------------------------------------------------------------------------------------


def test_a_re_placed_stop_logs_one_info_line_without_secrets(monkeypatch, caplog):
    world, settings, account_id = mixed_account(monkeypatch, demo_pair=LIVE_PAIR)
    delete_resting(world.demo, target=False)
    world.clear()
    caplog.set_level(logging.INFO, logger="mba_bot.lifecycle")
    recover(settings)
    lines = [r for r in caplog.records if r.levelno == logging.INFO and "protective stop placed" in r.getMessage()]
    assert len(lines) == 1
    text = lines[0].getMessage()
    (t,) = trades_of(account_id)
    assert text.startswith(f"trade {t.id[:8]}: protective stop placed at ") and "(client id ..." in text
    assert DEMO_KEY not in text and DEMO_SECRET not in text
