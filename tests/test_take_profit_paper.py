"""The take-profit layer on a PAPER trade (simulated at the price of the round; no exchange, no fee, as everywhere in paper mode), the paper close sites that add the partials, the close hook, the migration and the
settings. PROVES: PAPER executes in paper and live modes and only journals in observe, nothing in off; partials reduce the quantity and are credited once; the final result equals the parts; another paper exit
after a partial adds the partials; rows are closed with the trade; the migration creates and drops exactly two new tables; the layer does nothing before the migration."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from helpers_live import FakeNotifier, make_settings, new_account
from test_live_donchian import db  # noqa: F401  (db is the fixture)

from mba_bot import take_profit, take_profit_run, trader
from mba_bot.db import session_scope
from mba_bot.models import TP_FILLED, TP_PENDING, TP_SKIPPED, Trade, TradeTpLevel, TradingAccount
from mba_bot.strategy import SignalType

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
TP_REVISION = "c5e8a2f4b7d1"  # the migration that adds the two take-profit tables (later migrations add other things)


@pytest.fixture(autouse=True)
def _clean():
    from mba_bot import protection_guard

    protection_guard._ALERTED.clear()
    yield


_N = [0]


def paper_trade(*, mode="paper", side="long", qty=1.0, entry=100.0, stop=90.0):
    settings = make_settings(take_profit_mode=mode)
    _N[0] += 1
    aid = new_account(settings, email=f"paper{_N[0]}@example.com")
    with session_scope() as s:
        a = s.get(TradingAccount, aid)
        a.paper_balance = 10_000.0
        t = Trade(account_id=aid, side=side, is_paper=True, entry_price=entry, quantity=qty, stop_loss_price=stop, initial_stop_price=stop, peak_price=entry, status="open", pair="BTC/USDT")
        s.add(t)
        s.flush()
        tid = t.id
    return settings, aid, tid


def round_(settings, aid, tid, price, *, notifier=None):
    notifier = notifier or FakeNotifier()

    async def go():
        with session_scope(autoflush=False) as s:
            a = s.get(TradingAccount, aid)
            t = s.get(Trade, tid)
            t.peak_price = max(t.peak_price or t.entry_price, price) if t.side == "long" else min(t.peak_price or t.entry_price, price)
            s.commit()
            await take_profit_run.manage_paper(s, a, t, settings, notifier, price=price, atr=2.0, now=NOW)

    asyncio.run(go())
    return notifier


def state(aid, tid):
    with session_scope() as s:
        t = s.get(Trade, tid)
        a = s.get(TradingAccount, aid)
        r = [(x.level, x.state, x.reason, x.filled_qty, x.avg_price, x.net_pnl, x.stop_state) for x in take_profit_run.rows_of(s, tid)]
        return dict(qty=t.quantity, stop=t.stop_loss_price, status=t.status, pnl=t.pnl, reason=t.close_reason, balance=a.paper_balance, rows=r)


def test_off_and_observe_change_nothing_and_observe_says_what_it_would_do(db, caplog):
    for mode in ("off", "observe"):
        settings, aid, tid = paper_trade(mode=mode)
        with caplog.at_level(logging.INFO):
            round_(settings, aid, tid, 125.0)
        st = state(aid, tid)
        assert st["qty"] == 1.0 and st["stop"] == 90.0 and st["rows"] == [] and st["balance"] == 10_000.0
    assert any("take_profit mode=observe kind=paper" in r.getMessage() and "what=would_close" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_a_paper_trade_executes_in_paper_and_in_live_mode(db, mode):
    settings, aid, tid = paper_trade(mode=mode)  # R = 10: targets at 110, 120, 130, 140, 150
    round_(settings, aid, tid, 111.0)
    st = state(aid, tid)
    assert st["qty"] == pytest.approx(0.7) and st["status"] == "open"
    assert st["balance"] == pytest.approx(10_000.0 + 0.3 * 11.0)          # the part's gross result, credited once
    assert st["rows"][0][1] == TP_FILLED and st["rows"][0][3] == pytest.approx(0.3) and st["rows"][0][5] == pytest.approx(3.3)
    assert st["stop"] > 100.0 and st["stop"] < 101.0 and st["rows"][0][6] == "done"   # breakeven plus the assumed cost buffer
    round_(settings, aid, tid, 111.5)
    assert state(aid, tid)["qty"] == pytest.approx(0.7) and state(aid, tid)["balance"] == pytest.approx(10_000.0 + 3.3)  # not credited twice


def test_a_gap_through_every_level_closes_in_order_and_the_result_equals_the_parts(db):
    settings, aid, tid = paper_trade()
    round_(settings, aid, tid, 155.0)
    st = state(aid, tid)
    assert st["status"] == "closed" and st["reason"] == "take_profit"
    expected = 0.3 * 55.0 + 0.25 * 55.0 + 0.2 * 55.0 + 0.15 * 55.0 + 0.1 * 55.0   # every part at 155
    assert st["pnl"] == pytest.approx(expected) and st["balance"] == pytest.approx(10_000.0 + expected)
    assert [r[1] for r in st["rows"]] == [TP_FILLED] * 5 and [round(r[3], 6) for r in st["rows"]] == [0.3, 0.25, 0.2, 0.15, 0.1]


def test_levels_are_taken_one_at_a_time_across_rounds_and_the_stop_ratchets(db):
    settings, aid, tid = paper_trade()
    stops = []
    for price in (111.0, 121.0, 131.0):
        round_(settings, aid, tid, price)
        stops.append(state(aid, tid)["stop"])
    assert stops[0] < 101.0 and stops[1] == pytest.approx(110.0) and stops[2] == pytest.approx(120.0)  # breakeven + buffer, then the previous level's target
    assert state(aid, tid)["qty"] == pytest.approx(1.0 - 0.3 - 0.25 - 0.2)


def test_a_short_paper_trade_mirrors_the_long_one(db):
    settings, aid, tid = paper_trade(side="short", stop=110.0)  # targets at 90, 80, ...
    round_(settings, aid, tid, 89.0)
    st = state(aid, tid)
    assert st["qty"] == pytest.approx(0.7) and st["balance"] == pytest.approx(10_000.0 + 0.3 * 11.0) and 99.0 < st["stop"] < 100.0


def test_a_stop_out_after_a_partial_adds_the_partial_to_the_trade_result(db):
    settings, aid, tid = paper_trade()
    round_(settings, aid, tid, 111.0)            # +3.3 realised, stop at about 100.7, 0.7 left
    with session_scope(autoflush=False) as s:
        a, t = s.get(TradingAccount, aid), s.get(Trade, tid)
        sig = SimpleNamespace(signal=SignalType.NONE)
        asyncio.run(trader._maybe_exit(s, a, None, t, sig, 100.0, FakeNotifier(), is_paper=True, now=NOW, settings=settings))
    st = state(aid, tid)
    assert st["status"] == "closed" and st["reason"] == "stop_loss"
    remainder = (st["stop"] - 100.0) * 0.7     # the stop fills at the stop price
    assert st["pnl"] == pytest.approx(3.3 + remainder)
    assert st["balance"] == pytest.approx(10_000.0 + 3.3 + remainder)          # the account was credited the partial once and the rest once
    assert [r[1] for r in st["rows"]][1:] == [TP_SKIPPED] * 4                 # the unreached levels are closed with the trade


def test_with_the_layer_off_the_paper_close_adds_nothing(db):
    settings, aid, tid = paper_trade(mode="off")
    with session_scope(autoflush=False) as s:
        a, t = s.get(TradingAccount, aid), s.get(Trade, tid)
        asyncio.run(trader._maybe_exit(s, a, None, t, SimpleNamespace(signal=SignalType.NONE), 89.0, FakeNotifier(), is_paper=True, now=NOW, settings=settings))
    st = state(aid, tid)
    assert st["pnl"] == pytest.approx(-10.0) and st["balance"] == pytest.approx(9_990.0)


def test_the_paper_close_site_that_gets_no_settings_adds_nothing(db):
    settings, aid, tid = paper_trade()
    assert take_profit_run.paper_partial_total(None, None, None) == 0.0


def test_nothing_is_done_before_the_migration(db):
    settings, aid, tid = paper_trade()
    from mba_bot import models

    take_profit_run._READY_ENGINES.clear()
    with session_scope() as s:
        models.TradeTpLevel.__table__.drop(s.get_bind())
    round_(settings, aid, tid, 125.0)
    st = state.__wrapped__(aid, tid) if hasattr(state, "__wrapped__") else None
    with session_scope() as s:
        t = s.get(Trade, tid)
        assert t.quantity == 1.0 and t.stop_loss_price == 90.0 and s.get(TradingAccount, aid).paper_balance == 10_000.0


def test_the_trader_calls_the_paper_layer_only_when_the_mode_is_on(monkeypatch, db):
    called = []

    async def spy(*a, **k):
        called.append(1)

    monkeypatch.setattr(take_profit_run, "manage_paper", spy)
    settings, aid, tid = paper_trade(mode="off")
    with session_scope(autoflush=False) as s:
        a, t = s.get(TradingAccount, aid), s.get(Trade, tid)
        asyncio.run(trader._maybe_exit(s, a, None, t, SimpleNamespace(signal=SignalType.NONE), 100.0, FakeNotifier(), is_paper=True, now=NOW, settings=settings))
    assert called == []


# ------------------------------------------------------------------------------------------------ the migration
def test_the_migration_adds_exactly_two_tables_and_changes_nothing_else(tmp_path, keep_logging):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    url = f"sqlite:///{tmp_path}/m.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    import os

    os.environ["DATABASE_URL"] = url
    command.upgrade(cfg, "a7d3e9f1c5b2")
    insp = inspect(create_engine(url))
    before = {t: {c["name"] for c in insp.get_columns(t)} for t in insp.get_table_names()}
    assert "trade_tp_levels" not in before and "take_profit_settings" not in before
    command.upgrade(cfg, TP_REVISION)
    insp = inspect(create_engine(url))
    after = {t: {c["name"] for c in insp.get_columns(t)} for t in insp.get_table_names()}
    assert set(after) - set(before) == {"trade_tp_levels", "take_profit_settings"}
    assert {t: cols for t, cols in after.items() if t in before} == before   # no existing table gained or lost a column
    assert {"trade_id", "level", "state", "client_order_id", "funding_alloc", "net_pnl", "stop_state"} <= after["trade_tp_levels"]
    command.upgrade(cfg, TP_REVISION)   # idempotent
    command.downgrade(cfg, "a7d3e9f1c5b2")
    assert set(inspect(create_engine(url)).get_table_names()) == set(before)


def test_the_model_and_the_migration_agree_on_the_columns(tmp_path, keep_logging):
    from sqlalchemy import create_engine, inspect

    from mba_bot.models import TakeProfitSetting
    from alembic import command
    from alembic.config import Config
    import os

    url = f"sqlite:///{tmp_path}/m2.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    os.environ["DATABASE_URL"] = url
    command.upgrade(cfg, "head")
    insp = inspect(create_engine(url))
    assert {c["name"] for c in insp.get_columns("trade_tp_levels")} == {c.name for c in TradeTpLevel.__table__.columns}
    assert {c["name"] for c in insp.get_columns("take_profit_settings")} == {c.name for c in TakeProfitSetting.__table__.columns}
