"""The worst price reached since the entry (trades.trough_price, docs/safety/trough_price.md). OBSERVATION ONLY.

PROVES: the pure function moves only in the adverse direction for a long and for a short, never counts a candle that started before the entry, counts the forming candle and the live price, and is never better than the
entry price; a live Futures trade on the fake exchange records it round by round for a long and for a short and a recovery never raises it; it is written with every profit rule off and changes no order; a paper trade
records it; a failed write never stops trade management; nothing in the entry path reads it; the migration adds one nullable column, is idempotent and reversible. DOES NOT PROVE: anything about profit. It is a measurement."""
from __future__ import annotations

import importlib.util
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers_live import make_settings, open_protected, run_cycle, the_trade
from helpers_profit import HOUR, candles, live

from mba_bot import profit_trough, trader
from mba_bot.db import init_db, session_scope
from mba_bot.models import Trade

U = timezone.utc


@pytest.fixture
def db(tmp_path):
    init_db(f"sqlite:///{tmp_path}/test.db")


def cd(ts, h, lo):
    return SimpleNamespace(timestamp=ts, high=h, low=lo, open=h, close=lo)


# ---------------------------------------------------------------------------------------------- pure
def test_the_trough_only_moves_in_the_adverse_direction_for_a_long_and_a_short():
    assert profit_trough.advance_trough("long", 100.0, 95.0) == 95.0
    assert profit_trough.advance_trough("long", 95.0, 99.0) == 95.0  # a recovery never raises a long's trough
    assert profit_trough.advance_trough("short", 100.0, 106.0) == 106.0
    assert profit_trough.advance_trough("short", 106.0, 101.0) == 106.0  # a fall never lowers a short's trough
    assert profit_trough.advance_trough("long", None, 90.0) == 90.0
    for bad in (None, 0.0, -1.0, float("nan"), float("inf"), True):
        assert profit_trough.advance_trough("long", 100.0, bad) == 100.0
        assert profit_trough.advance_trough("short", 100.0, bad) == 100.0
    assert profit_trough.is_worse("long", 1.0, 2.0) and not profit_trough.is_worse("long", 1.0, 1.0)
    assert profit_trough.is_worse("short", 2.0, 1.0) and not profit_trough.is_worse("short", 2.0, 2.0)


def test_a_candle_from_before_the_entry_is_never_counted_but_the_forming_candle_and_the_price_are():
    entry, opened = 100.0, 1000
    before = cd(500, 500.0, 1.0)
    after = cd(1000, 120.0, 85.0)
    assert profit_trough.trough_from_candles("long", entry, opened, [before, after], None, None) == 85.0
    assert profit_trough.trough_from_candles("long", entry, opened, [before], None, None) == 100.0  # nothing after the entry: the entry price
    assert profit_trough.trough_from_candles("long", entry, opened, [before, after], 80.0, None) == 80.0  # the live price counts
    assert profit_trough.trough_from_candles("long", entry, opened, [after], 95.0, 70.0) == 70.0  # a stored trough is never raised
    assert profit_trough.trough_from_candles("short", entry, opened, [cd(1000, 130.0, 99.0), before], None, None) == 130.0
    assert profit_trough.trough_from_candles("short", entry, opened, [cd(1000, 101.0, 99.0)], 80.0, None) == 101.0  # a better price does nothing for a short
    assert profit_trough.trough_from_candles("long", entry, opened, [cd(1000, 130.0, 101.0)], 120.0, None) == 100.0  # never better than the entry
    assert profit_trough.trough_from_candles("short", entry, opened, [cd(1000, 99.0, 90.0)], 95.0, None) == 100.0


def test_a_stored_trough_that_is_better_than_the_entry_is_never_kept_better_than_the_entry():
    """When the entry price is replaced by the real fill (entry_price from the exchange's fills), a trough stored earlier can sit on the BETTER side of the new entry: above it for a long, below it for a short. The
    result must still never be better than the entry, whatever the candles and the live price say."""
    opened = 1000
    # a long: entry 100, stored trough 103 (above the entry), later candles and price only above the entry too
    assert profit_trough.trough_from_candles("long", 100.0, opened, [cd(1000, 130.0, 105.0)], 120.0, 103.0) == 100.0
    assert profit_trough.trough_from_candles("long", 100.0, opened, [], None, 103.0) == 100.0                     # nothing else to read: the entry price
    assert profit_trough.trough_from_candles("long", 100.0, opened, [cd(1000, 130.0, 95.0)], None, 103.0) == 95.0  # a real fall below the entry still counts
    # a short: entry 100, stored trough 97 (below the entry)
    assert profit_trough.trough_from_candles("short", 100.0, opened, [cd(1000, 95.0, 80.0)], 90.0, 97.0) == 100.0
    assert profit_trough.trough_from_candles("short", 100.0, opened, [], None, 97.0) == 100.0
    assert profit_trough.trough_from_candles("short", 100.0, opened, [cd(1000, 105.0, 80.0)], None, 97.0) == 105.0
    # the stored value on the worse side of the entry is kept (it is a real worst price)
    assert profit_trough.trough_from_candles("long", 100.0, opened, [cd(1000, 130.0, 105.0)], None, 92.0) == 92.0
    assert profit_trough.trough_from_candles("short", 100.0, opened, [cd(1000, 95.0, 80.0)], None, 108.0) == 108.0


def test_a_trade_whose_entry_moved_to_the_fill_never_has_a_trough_better_than_the_new_entry(db):
    from helpers_live import make_settings, new_account

    now = datetime.now(U)
    aid = new_account(make_settings(), market_type="futures", email="trough-fill@x.com")
    ms = lambda h: int((now - timedelta(hours=h)).timestamp() * 1000)  # noqa: E731
    with session_scope() as s:
        long_t = Trade(account_id=aid, side="long", is_paper=False, entry_price=100.0, quantity=1.0, stop_loss_price=90.0, initial_stop_price=90.0, status="open", opened_at=now - timedelta(hours=3), pair="BTC/USDT", trough_price=103.0, live_slot=0)
        short_t = Trade(account_id=aid, side="short", is_paper=False, entry_price=100.0, quantity=1.0, stop_loss_price=110.0, initial_stop_price=110.0, status="open", opened_at=now - timedelta(hours=3), pair="ETH/USDT", trough_price=97.0, live_slot=1)
        s.add_all([long_t, short_t])
        s.flush()
        now_ms = int(now.timestamp() * 1000)
        trader._track_peak(s, long_t, [cd(ms(1), 130.0, 106.0)], 120.0, now_ms=now_ms)
        trader._track_peak(s, short_t, [cd(ms(1), 94.0, 80.0)], 90.0, now_ms=now_ms)
        assert long_t.trough_price == 100.0 and short_t.trough_price == 100.0   # moved back to the entry, never above (long) or below (short) it


# ---------------------------------------------------------------------------------------------- live, the fake exchange: a long
def test_a_live_long_records_the_trough_and_a_recovery_never_raises_it(db, monkeypatch):
    client, settings, aid, base = live(monkeypatch)            # a long, entry 90
    assert the_trade(aid).trough_price is None                 # opened before any round managed it
    candles(client, base, [(95, 100, 92, 99), (99, 140, 98, 120)])
    run_cycle(aid, settings)
    assert the_trade(aid).trough_price == 90.0                 # every low is above the entry: the entry price, never better than it
    candles(client, base, [(95, 100, 92, 99), (99, 140, 88, 120)])
    run_cycle(aid, settings)
    assert the_trade(aid).trough_price == 88.0
    candles(client, base, [(95, 100, 92, 99), (99, 140, 88, 120), (120, 150, 110, 140)])
    run_cycle(aid, settings)
    assert the_trade(aid).trough_price == 88.0                 # a recovery: unchanged
    candles(client, base, [(95, 100, 92, 99), (99, 140, 88, 120), (120, 150, 80, 140)])
    run_cycle(aid, settings)
    assert the_trade(aid).trough_price == 80.0 and the_trade(aid).peak_price == 150.0  # the peak is recorded as before, next to it


def test_the_trough_is_written_with_every_profit_rule_off_and_changes_no_order(db, monkeypatch):
    client, settings, aid, base = live(monkeypatch)
    candles(client, base, [(95, 100, 85, 99), (99, 140, 98, 139)])
    before = [x[0] for x in client.calls if x[0] == "create_order"]
    run_cycle(aid, settings)
    t = the_trade(aid)
    assert t.trough_price == 85.0 and t.stop_loss_price == 43.0 and t.status == "open"
    assert [x[0] for x in client.calls if x[0] == "create_order"] == before


# ---------------------------------------------------------------------------------------------- a short (the fake exchange, a Futures short entered by the bot)
def test_a_live_short_records_the_highest_price_and_a_fall_never_lowers_it(db, monkeypatch):
    from helpers_live import BEAR_PRICE, BEARISH_OHLCV
    from helpers_profit import NO_EMA

    settings = make_settings(max_notional_multiplier=100.0)
    client, settings, aid = open_protected(monkeypatch, market="futures", settings=settings, ohlcv=BEARISH_OHLCV, price=BEAR_PRICE)   # a bearish crossover: the bot enters a SHORT
    t0 = the_trade(aid)
    assert t0.side == "short"
    monkeypatch.setattr(trader, "generate_signal", lambda *a, **k: NO_EMA)
    entry = t0.entry_price
    base = (int(datetime.now(U).timestamp() * 1000) // HOUR) * HOUR - 8 * HOUR
    with session_scope() as s:
        s.get(Trade, t0.id).opened_at = datetime.fromtimestamp((base - 1_800_000) / 1000, tz=U)

    def rows(*r):
        client._ohlcv = BEARISH_OHLCV + [[base + i * HOUR, o, h, lo, cl, 1.0] for i, (o, h, lo, cl) in enumerate(r)]
        client.price = r[-1][3]

    rows((entry - 1, entry - 0.5, entry - 4, entry - 3))              # only lower prices: the trough is the entry price, never better than it
    run_cycle(aid, settings)
    assert the_trade(aid).trough_price == entry
    rows((entry - 1, entry + 2, entry - 4, entry - 3))                # the highest price since the entry is entry + 2
    run_cycle(aid, settings)
    assert the_trade(aid).trough_price == entry + 2
    rows((entry - 1, entry + 2, entry - 4, entry - 3), (entry - 3, entry - 1, entry - 9, entry - 8))   # a fall: unchanged
    run_cycle(aid, settings)
    assert the_trade(aid).trough_price == entry + 2 and the_trade(aid).peak_price <= entry - 9    # the peak (the lowest price) is recorded as before, next to it


def test_a_paper_short_and_a_paper_long_record_the_trough(db):
    from helpers_live import make_settings, new_account

    now = datetime.now(U)
    aid = new_account(make_settings(), market_type="futures", email="paper-trough@x.com")
    ms = lambda h: int((now - timedelta(hours=h)).timestamp() * 1000)  # noqa: E731
    with session_scope() as s:
        long_t = Trade(account_id=aid, side="long", is_paper=True, entry_price=100.0, quantity=1.0, stop_loss_price=90.0, initial_stop_price=90.0, status="open", opened_at=now - timedelta(hours=3), pair="BTC/USDT")
        short_t = Trade(account_id=aid, side="short", is_paper=True, entry_price=100.0, quantity=1.0, stop_loss_price=110.0, initial_stop_price=110.0, status="open", opened_at=now - timedelta(hours=3), pair="ETH/USDT")
        s.add_all([long_t, short_t])
        s.flush()
        now_ms = int(now.timestamp() * 1000)
        trader._track_peak(s, long_t, [cd(ms(2), 130.0, 94.0)], 120.0, now_ms=now_ms)
        trader._track_peak(s, short_t, [cd(ms(2), 106.0, 70.0)], 80.0, now_ms=now_ms)
        assert long_t.trough_price == 94.0 and long_t.peak_price == 130.0
        assert short_t.trough_price == 106.0 and short_t.peak_price == 70.0
        trader._track_peak(s, long_t, [cd(ms(1), 135.0, 99.0)], 110.0, now_ms=now_ms)
        trader._track_peak(s, short_t, [cd(ms(1), 101.0, 60.0)], 65.0, now_ms=now_ms)
        assert long_t.trough_price == 94.0 and short_t.trough_price == 106.0   # a recovery and a fall do not move them


def test_a_failed_trough_write_never_stops_trade_management(db, monkeypatch):
    from helpers_live import BEAR_PRICE, BEARISH_OHLCV

    client, settings, aid = open_protected(monkeypatch, market="futures")

    def boom(*a, **k):
        raise RuntimeError("disk")

    monkeypatch.setattr(profit_trough, "trough_from_candles", boom)
    client._ohlcv, client.price = BEARISH_OHLCV, BEAR_PRICE
    run_cycle(aid, settings)
    assert the_trade(aid).status == "closed" and the_trade(aid).close_reason == "crossover_exit"  # the exit still happened


def test_a_trade_that_is_not_open_gets_no_trough_and_a_bad_trade_does_not_raise():
    t = SimpleNamespace(status="closed", entry_price=100.0, opened_at=datetime.now(U), side="long", peak_price=None, trough_price=None, id="x")
    trader._track_peak(SimpleNamespace(commit=lambda: None, rollback=lambda: None), t, [], 50.0, now_ms=0)
    assert t.trough_price is None


def test_nothing_in_the_entry_or_exit_path_reads_the_trough():
    """Observation only: no decision function in the bot mentions it. Only the model, the writer and this module do."""
    root = Path(__file__).resolve().parents[1] / "src" / "mba_bot"
    users = sorted(p.name for p in root.rglob("*.py") if "trough_price" in p.read_text() or "profit_trough" in p.read_text())
    assert users == ["models.py", "profit_trough.py", "trader.py"], users
    assert "trough_price" not in "".join(inspect.getsource(getattr(trader, n)) for n in ("_maybe_enter", "_ema_entry_stale") if hasattr(trader, n))
    src = inspect.getsource(trader)
    assert src.count("trough_price") == src.count("trade.trough_price"), "the trader only writes it, inside _track_peak"
    assert "trough_price" in inspect.getsource(trader._track_peak)


# ---------------------------------------------------------------------------------------------- migration
def test_the_migration_adds_one_nullable_column_is_idempotent_and_reversible(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect as sa_inspect, text

    path = next((Path(__file__).resolve().parents[1] / "alembic" / "versions").glob("f6c1d8a3b9e2_*.py"))
    spec = importlib.util.spec_from_file_location("trough_migration", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert mig.down_revision == "c5e8a2f4b7d1"
    eng = create_engine(f"sqlite:///{tmp_path}/m.db")
    with eng.begin() as c:
        c.execute(text("create table trades (id varchar(36) primary key, entry_price float)"))
        c.execute(text("insert into trades values ('t1', 100.0)"))

    def run(fn):
        with eng.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                fn()

    run(mig.upgrade)
    run(mig.upgrade)
    cols = {c["name"]: c for c in sa_inspect(eng).get_columns("trades")}
    assert cols["trough_price"]["nullable"] is True
    with eng.begin() as c:
        assert c.execute(text("select trough_price from trades")).scalar() is None   # an old row stays NULL: no backfill
    run(mig.downgrade)
    run(mig.downgrade)
    assert "trough_price" not in {c["name"] for c in sa_inspect(eng).get_columns("trades")}
