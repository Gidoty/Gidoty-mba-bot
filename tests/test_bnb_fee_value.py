"""A commission paid in BNB is valued in USDT at the BNBUSDT price at the time of the fill (docs/safety/bnb_fee_value.md).

PROVES (fake exchange, fake public candle source, scratch SQLite): the price is the CLOSE of the 1 minute candle that contains the fill, read once per minute; a BNB commission on an XRP fill, a BNB plus USDT commission
and an entry plus exit pair are valued; the BNBUSDT symbol keeps its existing base-currency path; a failed read, a missing candle, a zero, NaN, negative or infinite price leave the commission unvalued exactly as before with
one journal warning naming the trade and no exception; the entry price read happens after the protective stop is placed; a trade with only BNB fees gets a known net; the report texts say how BNB is valued.
DOES NOT PROVE: what Binance's public candle endpoint returns (the row shape [time, open, high, low, close, volume] is ccxt's unified one), or any strategy result."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from helpers_live import BEAR_PRICE, BEARISH_OHLCV, futures_client, install, make_settings, new_account, run_cycle, the_trade

from mba_bot import exchange, fee_value, lifecycle, reporting, statement, venue as venue_mod
from mba_bot.db import init_db, session_scope
from mba_bot.models import Trade

REAL_FETCH_CLOSE = fee_value._fetch_close  # the conftest fixture replaces fee_value._fetch_close in every test; this is the real one
MINUTE = 60_000
T0 = 1_780_000_000_000 - (1_780_000_000_000 % MINUTE)  # an exact minute


@pytest.fixture
def db(tmp_path):
    init_db(f"sqlite:///{tmp_path}/test.db")


def run(coro):
    return asyncio.run(coro)


def bnb_price(monkeypatch, close, *, client=None, minutes=None):
    """Make the public BNBUSDT candle source answer `close` (a number, or a callable of the minute). Every read is recorded in `reads`, and in `client.calls` when a client is given (to compare the order with its calls)."""
    reads: list[int] = []

    async def fetch(minute_ms):
        reads.append(minute_ms)
        if client is not None:
            client.calls.append(("bnb_price", minute_ms))
        return close(minute_ms) if callable(close) else close

    monkeypatch.setattr(fee_value, "_fetch_close", fetch)
    return reads


def fails(monkeypatch, exc=None):
    reads: list[int] = []

    async def fetch(minute_ms):
        reads.append(minute_ms)
        raise exc or ConnectionError("down")

    monkeypatch.setattr(fee_value, "_fetch_close", fetch)
    return reads


# ---------------------------------------------------------------------------------------------- the price: the close of the candle that contains the fill
class FakePublic:
    """Stands in for the key-less ccxt class: one fetch_ohlcv, then close()."""
    rows: list = []
    calls: list = []
    raises: Exception | None = None

    def __init__(self, config=None):
        assert not (config or {}).get("apiKey") and not (config or {}).get("secret")  # a public client: no key, no secret
        self.config = config

    async def fetch_ohlcv(self, symbol, timeframe=None, since=None, limit=None):
        type(self).calls.append((symbol, timeframe, since, limit))
        if type(self).raises:
            raise type(self).raises
        return type(self).rows

    async def close(self):
        return None


@pytest.fixture
def public(monkeypatch):
    FakePublic.rows, FakePublic.calls, FakePublic.raises = [], [], None
    monkeypatch.setitem(exchange._EXCHANGE_CLASSES, ("binance", "spot"), FakePublic)
    monkeypatch.setattr(fee_value, "_fetch_close", REAL_FETCH_CLOSE)
    return FakePublic


def test_the_price_is_the_close_not_the_open_of_the_candle_that_contains_the_fill(public):
    public.rows = [[T0, 600.0, 640.0, 590.0, 612.5, 10.0], [T0 + MINUTE, 612.5, 613.0, 600.0, 601.0, 9.0]]
    assert run(fee_value.bnb_usdt_price(T0 + 30_000)) == 612.5  # not the open 600.0, not the next candle's close
    assert public.calls == [("BNB/USDT", "1m", T0, 2)]  # the public pair, one minute candles, from the minute of the fill


def test_a_fill_is_priced_from_the_candle_of_its_own_minute_and_one_call_serves_the_minute(public):
    public.rows = [[T0, 600.0, 640.0, 590.0, 612.5, 10.0], [T0 + MINUTE, 612.5, 613.0, 600.0, 601.0, 9.0]]
    assert run(fee_value.bnb_usdt_price(T0 + MINUTE + 5)) == 601.0
    n = len(public.calls)
    assert run(fee_value.bnb_usdt_price(T0 + MINUTE + 59_999)) == 601.0 and len(public.calls) == n  # same minute: cached, no second call


def test_a_missing_candle_a_failed_call_and_a_bad_price_are_no_price(public):
    public.rows = [[T0 - MINUTE, 1.0, 1.0, 1.0, 600.0, 1.0]]  # the answer holds another minute only
    assert run(fee_value.bnb_usdt_price(T0 + 1)) is None
    for n, bad in enumerate((0, -3.0, float("nan"), float("inf"), "x", None), start=1):
        public.rows = [[T0 + n * MINUTE, 1, 1, 1, bad, 1]]
        assert run(fee_value.bnb_usdt_price(T0 + n * MINUTE)) is None, bad
    public.raises = ConnectionError("down")
    assert run(fee_value.bnb_usdt_price(T0 + 99 * MINUTE)) is None
    assert run(fee_value.bnb_usdt_price(None)) is None and run(fee_value.bnb_usdt_price(0)) is None and run(fee_value.bnb_usdt_price("x")) is None


def test_a_slow_price_read_is_cut_off(monkeypatch):
    async def slow(minute_ms):
        await asyncio.sleep(5)
        return 600.0

    monkeypatch.setattr(fee_value, "_fetch_close", slow)
    monkeypatch.setattr(fee_value, "BNB_PRICE_TIMEOUT_SECONDS", 0.05)
    assert run(fee_value.bnb_usdt_price(T0)) is None


# ---------------------------------------------------------------------------------------------- the entries
def test_only_bnb_in_a_usdt_quote_symbol_is_converted(monkeypatch):
    bnb_price(monkeypatch, 600.0)
    fee = [{"currency": "BNB", "cost": 0.001}, {"currency": "USDT", "cost": 0.5}, {"currency": "BNB", "cost": 0}]
    out, unvalued = run(fee_value.value_bnb_entries(fee, quote="USDT", base="XRP", ts_ms=T0))
    assert out[0] == {"currency": "USDT", "cost": pytest.approx(0.6)} and out[1] == fee[1] and out[2] == fee[2] and not unvalued
    same, unvalued = run(fee_value.value_bnb_entries(fee, quote="USDT", base="BNB", ts_ms=T0))
    assert same == fee and not unvalued  # BNBUSDT: BNB is the base asset, the existing base-currency path values it
    same, unvalued = run(fee_value.value_bnb_entries(fee, quote="USDC", base="XRP", ts_ms=T0))
    assert same == fee and not unvalued  # another quote: not valued here, as before


# ---------------------------------------------------------------------------------------------- the venue readers
class Stub:
    def __init__(self, fills):
        self.fills = fills

    async def fetch_my_trades(self, symbol=None, since=None, limit=None, params=None):
        return [dict(f) for f in self.fills]


def xrp_fill(fee, *, ts=T0 + 20_000, side="buy", amount=17.69, price=2.5, order="7"):
    return {"side": side, "amount": amount, "price": price, "timestamp": ts, "order": order, "fees": fee, "fee": fee[0] if fee else None}


def xrp_venue(fills, pair="XRP/USDT"):
    return venue_mod.build_venue(Stub(fills), market_type="futures", pair=pair)


def test_a_bnb_commission_on_an_xrp_fill_is_valued_at_the_candle_close(monkeypatch):
    reads = bnb_price(monkeypatch, 612.5)
    v = xrp_venue([xrp_fill([{"currency": "BNB", "cost": 0.00003601}])])
    got = run(v.order_fills("7", since_ms=0))
    assert got["fee_quote"] == pytest.approx(0.00003601 * 612.5) and got["other"] == {"BNB": pytest.approx(0.00003601)} and got["bnb_unvalued"] is False
    assert reads == [T0]
    fee = run(v.fills_fee_quote(order_side="buy", since_ms=0, max_quantity=17.69))
    assert fee == pytest.approx(0.00003601 * 612.5) and v.last_fee_other == {"BNB": pytest.approx(0.00003601)} and v.last_bnb_unvalued is False


def test_a_bnb_commission_on_a_bnbusdt_fill_keeps_the_existing_path(monkeypatch):
    reads = bnb_price(monkeypatch, 999.0)
    v = xrp_venue([xrp_fill([{"currency": "BNB", "cost": 0.01}], price=600.0, amount=1.0)], pair="BNB/USDT")
    got = run(v.order_fills("7", since_ms=0))
    assert got["fee_quote"] == pytest.approx(0.01 * 600.0)  # BNB is the base asset: valued at the FILL price, as before
    assert reads == [] and got["bnb_unvalued"] is False  # no candle read at all


def test_mixed_bnb_and_usdt_commissions_add_up(monkeypatch):
    bnb_price(monkeypatch, 600.0)
    v = xrp_venue([xrp_fill([{"currency": "BNB", "cost": 0.001}, {"currency": "USDT", "cost": 0.25}])])
    assert run(v.order_fills("7", since_ms=0))["fee_quote"] == pytest.approx(0.85)
    assert run(v.fills_fee_quote(order_side="buy", since_ms=0, max_quantity=17.69)) == pytest.approx(0.85)


def test_fills_in_two_minutes_are_each_valued_at_their_own_minute(monkeypatch):
    reads = bnb_price(monkeypatch, lambda m: 600.0 if m == T0 else 700.0)
    v = xrp_venue([xrp_fill([{"currency": "BNB", "cost": 0.001}], ts=T0 + 1, amount=10.0), xrp_fill([{"currency": "BNB", "cost": 0.001}], ts=T0 + MINUTE + 1, amount=7.69)])
    assert run(v.order_fills("7", since_ms=0))["fee_quote"] == pytest.approx(0.001 * 600.0 + 0.001 * 700.0)
    assert reads == [T0, T0 + MINUTE]


@pytest.mark.parametrize("close", [0.0, float("nan"), -1.0, float("inf"), None])
def test_a_bnb_price_that_is_not_usable_leaves_the_commission_unvalued(monkeypatch, close):
    bnb_price(monkeypatch, close)
    v = xrp_venue([xrp_fill([{"currency": "BNB", "cost": 0.001}, {"currency": "USDT", "cost": 0.25}])])
    got = run(v.order_fills("7", since_ms=0))
    assert got["fee_quote"] is None and got["other"] == {"BNB": pytest.approx(0.001)} and got["bnb_unvalued"] is True  # exactly as before this feature
    assert run(v.fills_fee_quote(order_side="buy", since_ms=0, max_quantity=17.69)) is None and v.last_bnb_unvalued is True


def test_a_failed_price_read_leaves_the_commission_unvalued_and_raises_nothing(monkeypatch):
    fails(monkeypatch)
    v = xrp_venue([xrp_fill([{"currency": "BNB", "cost": 0.001}])])
    got = run(v.order_fills("7", since_ms=0))
    assert got["fee_quote"] is None and got["bnb_unvalued"] is True


def test_a_usdt_only_commission_never_reads_a_price(monkeypatch):
    reads = bnb_price(monkeypatch, 600.0)
    v = xrp_venue([xrp_fill([{"currency": "USDT", "cost": 0.02}])])
    assert run(v.order_fills("7", since_ms=0))["fee_quote"] == pytest.approx(0.02) and reads == []


# ---------------------------------------------------------------------------------------------- the trade lifecycle (fake exchange, real cycles)
def bnb_fills(client, cost=0.002):
    orig = client._add_fill

    def bnb_fill(side, amount, price, order_id=None, fee=None):  # every fill, the entry and the exit, is charged in BNB
        return orig(side, amount, price, order_id, {"currency": "BNB", "cost": cost} if fee else None)

    client._add_fill = bnb_fill


def open_bnb_trade(monkeypatch, *, price=600.0, price_fails=False):
    client = futures_client()
    bnb_fills(client)
    install(monkeypatch, client)
    reads = fails(monkeypatch) if price_fails else bnb_price(monkeypatch, price, client=client)
    settings = make_settings(max_notional_multiplier=100.0, protection_precheck_mode="off")
    aid = new_account(settings, market_type="futures")
    run_cycle(aid, settings)
    return client, settings, aid, reads


def close_trade(client, settings, aid):
    client._ohlcv, client.price = BEARISH_OHLCV, BEAR_PRICE
    run_cycle(aid, settings)
    return the_trade(aid)


def test_the_entry_commission_is_valued_but_only_after_the_protective_stop_is_placed(db, monkeypatch):
    client, settings, aid, reads = open_bnb_trade(monkeypatch)
    t = the_trade(aid)
    assert t.status == "open" and t.entry_fee_quote == pytest.approx(0.002 * 600.0)
    assert t.fee_asset == "BNB" and t.fee_asset_amount == pytest.approx(0.002)  # the raw amount stays as paid
    names = [c[:4] for c in client.calls]
    stop_at = next(i for i, c in enumerate(client.calls) if c[0] == "create_order" and any(k in c[-1] for k in ("stopLossPrice", "triggerPrice", "stopPrice")))  # the protective stop is the conditional order
    price_at = next(i for i, c in enumerate(client.calls) if c[0] == "bnb_price")
    assert stop_at < price_at, names  # the price is read after the stop rests, never before it


def test_a_close_with_the_entry_commission_already_stored_adds_the_exit_and_the_trade_net_is_known(db, monkeypatch):
    client, settings, aid, reads = open_bnb_trade(monkeypatch)
    entry_fee = the_trade(aid).entry_fee_quote
    t = close_trade(client, settings, aid)
    assert t.status == "closed" and t.entry_fee_quote == pytest.approx(entry_fee)  # kept, not read or counted twice
    assert t.exit_fee_quote == pytest.approx(0.002 * 600.0)
    assert t.fee_asset == "BNB" and t.fee_asset_amount == pytest.approx(0.004)  # entry and exit amounts as paid, each once
    row = statement.row_for(t)
    assert row["fees"] != "" and row["net_pnl"] != "" and "BNB valued" not in row["note"] and reporting.BNB_NOTE.rstrip(".") in row["note"]


# ---------------------------------------------------------------------------------------------- the report texts
def _closed(**kw):
    base = dict(status="closed", pnl=1.0, entry_fee_quote=0.1, exit_fee_quote=0.1, funding_quote=0.0, is_paper=False, is_demo=False, fee_asset="BNB", fee_asset_amount=0.004, strategy_id="ema_cross_atr_v1", pair="XRP/USDT",
                side="long", opened_at=None, closed_at=None, entry_price=2.0, exit_price=2.1, quantity=10.0, close_reason="stop", peak_price=None, initial_stop_price=1.9, id="abcdef123456")
    base.update(kw)
    return SimpleNamespace(**base)


def test_the_report_text_says_how_bnb_is_valued_and_the_trade_counts_as_net_known():
    assert "valued in USDT at the BNBUSDT price at the time of the fill" in reporting.FUNDING_NOTE
    total = reporting.build([_closed()])["modes"][0]["total"]
    assert total["fees_complete"] is True and total["net_pnl"] == pytest.approx(0.8)  # a trade with a valued BNB commission is net-known
    unvalued = reporting.build([_closed(entry_fee_quote=None, exit_fee_quote=None)])["modes"][0]["total"]
    assert unvalued["fees_complete"] is False and unvalued["net_pnl"] is None  # an unvalued one is not
    text = reporting.daily_summary_text("2026-12-01", [_closed()], "USDT")
    assert "after fees and funding" in text and reporting.BNB_NOTE in text  # fees known, so net is stated, and how BNB was valued
    assert reporting.BNB_NOTE not in reporting.daily_summary_text("2026-12-01", [_closed(fee_asset=None)], "USDT")
    assert reporting.BNB_NOTE not in reporting.daily_summary_text("2026-12-01", [_closed(entry_fee_quote=None)], "USDT")  # not valued: no note, "before fees"
    row = statement.row_for(_closed(closed_at=None))
    assert row["net_pnl"] != "" and reporting.BNB_NOTE.rstrip(".") in row["note"]
    assert reporting.BNB_NOTE.rstrip(".") not in statement.row_for(_closed(fee_asset=None))["note"]


# ---------------------------------------------------------------------------------------------- the owner-run history report
def _script():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("report_fees_from_history", Path(__file__).resolve().parents[1] / "ops" / "report_fees_from_history.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_history_script_values_bnb_from_the_candle_file_with_the_same_rule(tmp_path, capsys):
    trades = tmp_path / "t.csv"
    trades.write_text("Date(UTC),Symbol,Side,Price,Quantity,Amount,Fee,Fee Coin\n"
                      "2026-11-28 10:00:30,XRPUSDT,BUY,2.5,17.69,44.23,0.00003601,BNB\n"
                      "2026-11-28 10:05:10,XRPUSDT,SELL,2.6,17.69,45.99,0.0184,USDT\n"
                      "2026-11-28 10:07:00,XRPUSDT,SELL,2.6,1,2.6,0.0001,BNB\n"       # no candle for this minute
                      "2026-11-28 10:08:00,XRPUSDT,SELL,2.6,1,2.6,0.5,BUSD\n")         # another coin
    candles = tmp_path / "c.csv"
    candles.write_text("open_time,open,high,low,close\n2026-11-28 10:00:00,600,640,590,612.5\n")
    mod = _script()
    assert mod.main([str(trades), "--candles", str(candles)]) == 0
    out = capsys.readouterr().out
    assert "0.02205613" in out and "612.5000" in out  # 0.00003601 BNB at the candle close, not at the open
    assert "0.01840000" in out
    assert out.count("unvalued: ") == 3 and "valued: 2, unvalued: 2" in out and "0.04045613 USDT" in out
    assert "BNBUSDT price at the time of the fill" in out


def test_the_history_script_takes_a_price_column_and_rejects_bad_prices(tmp_path):
    mod = _script()
    rows = [{"Date(UTC)": "2026-11-28 10:00:30", "Symbol": "XRPUSDT", "Side": "BUY", "Fee": "0.001", "Fee Coin": "BNB", "bnb_price": p} for p in ("600", "0", "nan", "-5", "")]
    got = mod.value_rows(rows, candles=None, price_column="bnb_price")
    assert got[0]["fee_usdt"] == pytest.approx(0.6) and all(r["fee_usdt"] is None for r in got[1:])
    assert mod.value_rows([{"Date(UTC)": "x", "Fee": "0.001", "Fee Coin": "BNB"}], candles={}, price_column=None)[0]["fee_usdt"] is None


def test_the_history_script_uses_no_network_and_no_key():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "ops" / "report_fees_from_history.py").read_text()
    assert not any(word in text for word in ("ccxt", "requests", "urllib", "socket", "http", "os.environ", "apiKey", "secret"))


# ---------------------------------------------------------------------------------------------- the take profit fills use the same helper
def test_a_take_profit_partial_paid_in_bnb_is_valued_and_its_net_is_known(db, monkeypatch):
    from test_live_donchian import db as _db  # noqa: F401
    from test_take_profit_fill_price import FILL, QTY, tp_row
    from test_take_profit_live import open_trade, run_round

    client, settings, aid, t = open_trade(monkeypatch)
    bnb_fills(client, cost=0.003)
    reads = bnb_price(monkeypatch, 600.0, client=client)
    run_round(aid, client, settings, price=FILL)
    r = tp_row(aid)
    assert r["fee"] == pytest.approx(0.003 * 600.0) and r["asset"] == "BNB" and r["gross"] == pytest.approx((FILL - t.entry_price) * QTY)
    assert r["net"] == pytest.approx(r["gross"] - r["fee"] + r["fund"])  # known: the commission is valued
    assert reads


def test_a_take_profit_partial_with_no_bnb_price_stays_unvalued_with_one_warning(db, monkeypatch, caplog):
    from test_take_profit_fill_price import FILL, tp_row
    from test_take_profit_live import open_trade, run_round

    caplog.set_level(logging.WARNING)
    client, settings, aid, t = open_trade(monkeypatch)
    bnb_fills(client, cost=0.003)
    fails(monkeypatch)
    run_round(aid, client, settings, price=FILL)
    r = tp_row(aid)
    assert r["fee"] is None and r["net"] is None and r["asset"] == "BNB" and r["avg"] is not None  # as before this feature: the price of the fill is known, the net is not
    warned = [x for x in caplog.records if "could not be valued" in x.getMessage()]
    assert len(warned) == 1 and t.id[:8] in warned[0].getMessage() and t.id not in warned[0].getMessage()
