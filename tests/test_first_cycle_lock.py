"""The first scheduler round after a restart must not lock the database (docs/safety/lock_watch.md, "the first round after a restart").

Journal, deploy 10: with three strategies enabled and five accounts, the first round logged 26 "database is locked" errors; one write transaction held the database for 121 s, started by the ledger's
once-per-day retention DELETE. Cause: that DELETE ran through the account's own session, so its write transaction stayed open across the rest of that account's cycle (candle fetches for three strategies
and several pairs). Every other cycle's first write then sat in sqlite's busy handler, which waits SYNCHRONOUSLY and freezes the event loop, so the holder could not resume to release the lock: 15 s per
waiting write (the eight "15.0 s ... ended by ROLLBACK" lines are waiters, timed from the statement that started to wait), then a failed commit, then the failure record on a fresh session waited again.

PROVES (real SQLite file, small busy timeout, slow fake exchange, three strategies, several accounts, the day's first ledger write): the round has no failed account and no locked error, the old rows are
still pruned (in their own short transaction), the prune never runs on the trading session, no write transaction stays open across an exchange call. DOES NOT PROVE the production timings."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from helpers_live import install, make_settings, new_account, spot_client
from test_audit_h2_m1_opt_in import NO_EMA, raw
from test_donchian import with_last
from test_opportunity_ledger import KEYS

from mba_bot import opportunity, scheduler, telemetry, trader
from mba_bot.db import init_db, session_scope
from mba_bot.models import DecisionLog, TradingAccount

DON = with_last((100.0, 100.4, 99.6, 100.0, 100.0))  # no breakout: no entry, no commit: the cycle only reads and writes ledger rows (like an account with a trade already open)
PAIRS = ("BTC/USDT", "ETH/USDT", "BNB/USDT", "XRP/USDT")
N_ACCOUNTS = 5


@pytest.fixture
def db(tmp_path):
    init_db(f"sqlite:///{tmp_path}/test.db", wal=True, busy_timeout_ms=150)  # the deployed mode (WAL), a short busy timeout so the test is fast
    telemetry.reset_for_tests()
    opportunity.reset_for_tests()
    yield tmp_path
    telemetry.reset_for_tests()
    opportunity.reset_for_tests()


def build(monkeypatch, *, delay=0.3):
    st = make_settings(**KEYS, rsi_mr_enabled=True, donchian_enabled=True, enabled_strategies="ema,donchian,rsi", strategy_guards_mode="off", new_strategy_guards_mode="enforce",
                       fee_guard_margin=0.5, strategy_expectancy_window=0, max_total_risk_pct=5.0, max_notional_multiplier=100.0, opportunity_ledger=True, max_open_positions=3,
                       max_concurrent_cycles=N_ACCOUNTS, cycle_watchdog_seconds=60)
    data = raw(DON)
    client = spot_client(ohlcv_by_pair={p: data for p in PAIRS}, ohlcv=data)
    install(monkeypatch, client)
    monkeypatch.setattr(trader, "generate_signal", lambda *a, **k: NO_EMA)
    real = client.fetch_ohlcv
    calls = [0]  # (reads before the first ledger write of the day are quick; the ones after it are slow)

    async def slow(*a, **k):
        calls[0] += 1
        # The first reads are quick, so every account reaches its first ledger write early (as the first strategies' verdicts are written);
        # the later reads are slow, as a real exchange read is: an account that holds a write transaction across them starves the others.
        await asyncio.sleep(delay if opportunity._pruned_day[0] is not None else 0.005)
        return await real(*a, **k)

    client.fetch_ohlcv = slow
    order = {}
    real_process = scheduler.process_account

    async def staggered(session, account, settings, notifier):
        # Accounts reach their first write at different moments (the kill-switch read, the withdrawal check and the account's own reads before it differ): the first starts at once, the others later.
        k = order.setdefault(account.id, len(order))
        await asyncio.sleep(0.1 * k)
        return await real_process(session, account, settings, notifier)

    monkeypatch.setattr(scheduler, "process_account", staggered)
    ids = []
    for i in range(N_ACCOUNTS):
        aid = new_account(st, email=f"first{i}@example.com")
        with session_scope() as s:
            a = s.get(TradingAccount, aid)
            a.bot_started_at = None  # PAPER, multi-trade: the path that scans several pairs and strategies
            a.pair_list = "ETH/USDT,BNB/USDT,XRP/USDT"
            a.pair_selection_mode = "manual"
        ids.append(aid)
    with session_scope() as s:  # old ledger rows: the restart-day retention pass has something to delete
        old = datetime.now(timezone.utc) - timedelta(days=90)
        for i in range(50):
            s.add(DecisionLog(ts=old, account_id=ids[0], mode="paper", market_type="spot", pair="BTC/USDT", strategy_id="ema_cross_atr_v1", stage=opportunity.STAGE, outcome="no_signal",
                              reason_code="ema_no_cross", candle_ts=i))
    return st, client, ids


def old_rows():
    with session_scope() as s:
        return s.query(DecisionLog).filter(DecisionLog.stage == opportunity.STAGE, DecisionLog.ts < datetime.now(timezone.utc) - timedelta(days=60)).count()


def test_the_first_round_after_a_restart_has_no_locked_error_and_no_failed_account(db, monkeypatch, caplog):
    st, client, ids = build(monkeypatch)
    with caplog.at_level(logging.INFO):
        asyncio.run(scheduler.run_once(st))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "database is locked" not in text and "OperationalError" not in text, text[:600]
    done = [r.getMessage() for r in caplog.records if "scheduler round complete" in r.getMessage()]
    assert done and f"{N_ACCOUNTS} ok, 0 failed" in done[0], done
    with session_scope() as s:
        assert all(s.get(TradingAccount, a).last_error is None for a in ids)
    assert old_rows() == 0  # the retention pass still ran (in its own short transaction)
    assert getattr(client, "closed", True)


def test_a_second_round_the_same_day_is_just_as_clean_and_prunes_nothing_more(db, monkeypatch, caplog):
    st, client, ids = build(monkeypatch)
    asyncio.run(scheduler.run_once(st))
    with caplog.at_level(logging.INFO):
        asyncio.run(scheduler.run_once(st))
    assert "database is locked" not in "\n".join(r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------------------------------------ no write transaction across an exchange call, anywhere in a cycle
class WriteProbe:
    """Tracks which SQLite connections have an open WRITE transaction (a write statement run, no commit or rollback yet) and fails an exchange call made while one is open."""

    def __init__(self, engine, client):
        from sqlalchemy import event

        self.open: dict[int, str] = {}
        self.violations: list[str] = []

        @event.listens_for(engine, "before_cursor_execute")
        def _w(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
            if statement.lstrip()[:7].upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
                import sys

                f, names = sys._getframe(1), []
                while f is not None and len(names) < 5:
                    if "mba_bot/" in f.f_code.co_filename and not f.f_code.co_filename.endswith("lock_watch.py"):
                        names.append(f.f_code.co_name)
                    f = f.f_back
                self.open.setdefault(id(conn.connection), "<-".join(names))

        @event.listens_for(engine, "commit")
        def _c(conn):  # noqa: ANN001
            self.open.pop(id(conn.connection), None)

        @event.listens_for(engine, "rollback")
        def _r(conn):  # noqa: ANN001
            self.open.pop(id(conn.connection), None)

        for name in ("fetch_ohlcv", "fetch_ticker", "fetch_balance", "fetch_positions", "fetch_open_orders", "create_order", "fetch_order", "cancel_order", "fetch_my_trades",
                     "sapiGetAccountApiRestrictions", "fetch_funding_history", "fetch_trading_fee", "fetch_leverage_tiers"):
            real = getattr(client, name, None)
            if real is None:
                continue
            setattr(client, name, self._wrap(name, real))

    def _wrap(self, name, real):
        async def inner(*a, **k):
            if self.open:
                self.violations.append(f"{name} while a write transaction was open (started in {sorted(set(self.open.values()))})")
            return await real(*a, **k)

        return inner


def test_no_write_transaction_is_open_during_an_exchange_call_in_the_first_round(db, monkeypatch):
    import mba_bot.db as dbm

    st, client, ids = build(monkeypatch)
    probe = WriteProbe(dbm._engine, client)
    asyncio.run(scheduler.run_once(st))
    assert probe.violations == [], probe.violations[:5]


@pytest.mark.parametrize("market", ["spot", "futures"])
def test_a_live_cycle_with_its_equity_reading_and_foreign_order_check_holds_no_write_transaction_across_an_exchange_call(db, monkeypatch, market):
    """The end-of-cycle equity sample and the foreign-order check read the exchange: neither may do it with a write transaction open."""
    import mba_bot.db as dbm
    from helpers_live import open_protected, run_cycle
    from mba_bot import foreign_orders

    settings = make_settings(max_notional_multiplier=100.0, foreign_order_alarm=foreign_orders.MODE_ALERT, foreign_order_check_minutes=0)
    client, settings, aid = open_protected(monkeypatch, market=market, settings=settings)
    probe = WriteProbe(dbm._engine, client)
    for _ in range(2):
        run_cycle(aid, settings)
    assert probe.violations == [], probe.violations[:5]


# ------------------------------------------------------------------------------------------------ every exchange client the scheduler builds is closed (the journal's "Unclosed client session")
def test_every_client_a_cycle_builds_is_closed_whatever_the_cycle_does(db, monkeypatch):
    """The journal showed ccxt's "Unclosed client session" once, a few seconds before a clean round. Every construction site in the scheduler paths (a cycle, a failing cycle, the paper multi path,
    reconciliation, the recovery pass) was read and none lacks a close; this test pins that for each path with a fresh client per build."""
    import ccxt
    from helpers_live import futures_client, run_cycle, run_reconcile
    from mba_bot import exchange

    st = make_settings(max_notional_multiplier=100.0)
    built = []
    mode = {"fail": False}

    def build(**kw):
        c = futures_client()
        if mode["fail"]:
            async def boom(*a, **k):
                raise ccxt.NetworkError("down")

            c.fetch_ohlcv = boom
        built.append(c)
        return c

    install(monkeypatch, futures_client())
    monkeypatch.setattr(exchange, "build_exchange_client", build)
    aid = new_account(st, market_type="futures", email="close@example.com")
    run_cycle(aid, st)                       # a normal cycle that opens a protected trade
    mode["fail"] = True
    run_cycle(aid, st, swallow=True)         # a cycle that fails in the middle
    mode["fail"] = False
    run_reconcile(aid, st)                   # reconciliation of the open trade
    asyncio.run(scheduler.recover_once(st, include_healthy=True))   # the start-up and recovery pass
    asyncio.run(scheduler.run_once(st))      # a whole round
    assert len(built) >= 3 and all(c.closed for c in built), [c.closed for c in built]


@pytest.mark.parametrize("market", ["spot", "futures"])
def test_the_daily_loss_and_total_stop_checks_hold_no_write_transaction_across_an_exchange_read_or_an_alert(db, monkeypatch, market):
    """The entry gate and the end-of-cycle tick sample the equity (a write) and then read the exchange again and send alerts: the sample's write is committed first."""
    import mba_bot.db as dbm
    from helpers_live import futures_client, run_cycle

    settings = make_settings(max_notional_multiplier=100.0, account_daily_loss_limit=True, account_total_loss_stop=True)
    client = (futures_client if market == "futures" else spot_client)()
    install(monkeypatch, client)
    aid = new_account(settings, market_type=market, email="loss@example.com")
    probe = WriteProbe(dbm._engine, client)
    for _ in range(2):
        run_cycle(aid, settings, swallow=True)
    assert probe.violations == [], probe.violations[:5]
