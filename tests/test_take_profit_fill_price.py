"""The take-profit layer records what a partial close REALLY filled at, from the exchange (live report, trade 5e4ce83f: the row for TP1 held the entry price, so its gross was zero and its net empty).

Cause: the order response of a market order can carry an average price of 0 before the fill is reported; the recording code then used the entry price as the fill price. Now: the response, then the order read
back by its client id, then the account's own fills of that order id; and if none has a price the part is stored as filled with price, gross and net EMPTY, reason fill_price_unknown, one owner alert with a masked
trade tail. The entry price is never a stand-in. The commission is stored when the fills carry it.

PROVES (fake exchange): each of the three sources, the unknown path and its alert, no made-up zero in the remainder or the report, the commission in the net, and that the trade's own result after a partial
counts the partial's gross and fee once. DOES NOT PROVE what Binance returns (ops/testnet/check_take_profit.py checks the recorded fill on Demo)."""
from __future__ import annotations

import asyncio
import copy

import pytest
from helpers_live import run_reconcile, the_trade
from test_live_donchian import db  # noqa: F401  (db is the fixture)
from test_take_profit_live import BASE, L1, L5, open_trade, rows, run_round, take_profit_run, tp_orders

from mba_bot import lifecycle, strategy_guards
from mba_bot.db import session_scope
from mba_bot.models import TP_FILLED, Trade, TradeTpLevel


def blank_response(client, *, read_back=True, fills=True):
    """The market order's FIRST response carries average 0 and no cost (what Binance can return before the fill is reported); optionally the read-back by id and the fills of that order are blanked too."""
    real_create, real_fetch, real_trades = client.create_order, client.fetch_order, client.fetch_my_trades

    def blank(o):
        o = copy.deepcopy(o)
        o["average"], o["cost"] = 0, None
        return o

    async def create(symbol, type, side, amount, price=None, params=None):
        out = await real_create(symbol, type, side, amount, price, params)
        return blank(out) if (params or {}).get("clientOrderId", "")[27:28] == "t" else out

    async def fetch(id, symbol=None, params=None):
        out = await real_fetch(id, symbol, params)
        return blank(out) if (not read_back and str(id)[27:28] == "t") else out

    async def trades(symbol=None, since=None, limit=None, params=None):
        out = await real_trades(symbol, since, limit, params)
        return [] if (not fills and (params or {}).get("orderId") is not None) else out

    client.create_order, client.fetch_order, client.fetch_my_trades = create, fetch, trades


def tp_row(aid, level=1):
    with session_scope() as s:
        t = s.get(Trade, the_trade(aid).id)
        r = next(x for x in take_profit_run.rows_of(s, t.id) if x.level == level)
        return {"state": r.state, "reason": r.reason, "avg": r.avg_price, "qty": r.filled_qty, "gross": r.gross_pnl, "net": r.net_pnl, "fee": r.fee_quote, "fund": r.funding_alloc, "asset": r.fee_asset}


FEE_RATE = 0.001
FILL = L1 + 1   # the price the partial fills at (the fake fills at the price of the round)
QTY = 0.063


def test_a_response_with_average_zero_is_read_back_by_id_and_the_entry_price_is_never_used(db, monkeypatch):
    client, settings, aid, t = open_trade(monkeypatch)
    blank_response(client)   # the first response is blank; the read-back by client id and the fills are true
    run_round(aid, client, settings, price=FILL)
    r = tp_row(aid)
    assert r["state"] == TP_FILLED and r["avg"] == pytest.approx(FILL) and r["avg"] != t.entry_price and r["reason"] is None
    assert r["gross"] == pytest.approx((FILL - t.entry_price) * QTY) and r["gross"] != 0
    assert r["fee"] == pytest.approx(QTY * FILL * FEE_RATE)                       # the commission came from the fills of that order
    assert r["net"] == pytest.approx(r["gross"] - r["fee"] + r["fund"])


def test_when_only_the_fills_carry_the_price_the_volume_weighted_fill_price_and_the_commission_are_used(db, monkeypatch):
    client, settings, aid, t = open_trade(monkeypatch)
    blank_response(client, read_back=False)          # the response and the read-back both say average 0; the account's trades of that order id are true
    run_round(aid, client, settings, price=FILL)
    r = tp_row(aid)
    assert r["avg"] == pytest.approx(FILL) and r["avg"] != t.entry_price and r["gross"] == pytest.approx((FILL - t.entry_price) * QTY)
    assert r["fee"] == pytest.approx(QTY * FILL * FEE_RATE) and r["net"] is not None


def test_a_partial_filled_in_two_pieces_is_priced_at_the_volume_weighted_average(db, monkeypatch):
    client, settings, aid, t = open_trade(monkeypatch)
    blank_response(client, read_back=False)
    real = client.fetch_my_trades

    async def two_fills(symbol=None, since=None, limit=None, params=None):
        out = await real(symbol, since, limit, params)
        if (params or {}).get("orderId") is None:
            return out
        a = dict(out[0]); b = dict(out[0])
        a["amount"], a["price"] = 0.03, 138.0
        b["amount"], b["price"] = 0.033, 140.0
        return [a, b]

    client.fetch_my_trades = two_fills
    run_round(aid, client, settings, price=FILL)
    assert tp_row(aid)["avg"] == pytest.approx((0.03 * 138.0 + 0.033 * 140.0) / 0.063)


def test_when_nothing_carries_a_price_the_part_is_filled_with_an_empty_price_gross_and_net_and_one_alert(db, monkeypatch):
    alerts = []

    async def alert(settings, text):
        alerts.append(text)
        return True

    monkeypatch.setattr(strategy_guards, "alert_owner", alert)
    client, settings, aid, t = open_trade(monkeypatch)
    blank_response(client, read_back=False, fills=False)
    notifier = run_round(aid, client, settings, price=FILL)
    r = tp_row(aid)
    assert r["state"] == TP_FILLED and r["qty"] == pytest.approx(QTY) and r["avg"] is None and r["gross"] is None and r["net"] is None and r["reason"] == "fill_price_unknown"
    assert client.position == pytest.approx(0.212 - QTY)                           # the order really filled: the position is smaller and the stop moved
    assert the_trade(aid).stop_loss_price == pytest.approx(90.3) and the_trade(aid).stop_loss_price != t.stop_loss_price
    assert len(alerts) == 1 and f"...{t.id[-4:]}" in alerts[0] and t.id not in alerts[0] and "fill_price_unknown" in alerts[0]
    assert not any("at 90.0000" in x for x in notifier.texts) and any("fill price is being confirmed" in x for x in notifier.texts)  # the customer is not told a made-up price
    run_round(aid, client, settings, price=FILL, now=BASE.replace(minute=30))
    assert len(alerts) == 1                                                        # once per trade and level


def test_the_remainder_after_an_unknown_part_is_not_given_a_made_up_gross(db, monkeypatch):
    async def alert(settings, text):
        return True

    monkeypatch.setattr(strategy_guards, "alert_owner", alert)
    client, settings, aid, t = open_trade(monkeypatch)
    blank_response(client, read_back=False, fills=False)
    run_round(aid, client, settings, price=FILL)
    run_round(aid, client, settings, price=L5 + 5, now=BASE.replace(minute=30))   # gap through the rest: the last level closes everything left
    assert the_trade(aid).status == "closed"
    last = max((x for x in rows(aid)), key=lambda x: x[0])
    assert last[1] == TP_FILLED and last[10] is None            # gross of the remainder: unknown, because a part before it is unknown (not trade gross minus a zero)


def test_the_report_says_price_unknown_and_adds_no_zero(db, monkeypatch, tmp_path):
    import sys
    from pathlib import Path

    async def alert(settings, text):
        return True

    monkeypatch.setattr(strategy_guards, "alert_owner", alert)
    client, settings, aid, t = open_trade(monkeypatch)
    blank_response(client, read_back=False, fills=False)
    run_round(aid, client, settings, price=FILL)
    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root / "ops" / "reports"))
    import take_profit_report as rep

    path = next(Path(db).glob("test.db"))
    text = "\n".join(rep.build(rep.connect(str(path))))
    assert "price unknown" in text and "at 0.0000" not in text and "gross 0.000000" not in text
    assert "parts check: not possible" in text or "parts check" not in text


# ------------------------------------------------------------------------------------------------ the trade-level result after a partial
def test_the_trade_result_after_a_partial_counts_the_partials_gross_and_fee_once(db, monkeypatch):
    """TP1 closes 0.063 at 138; the stop (moved to breakeven plus the buffer) then closes the remaining 0.149 at the stop. trades.pnl is the exchange's own fills of BOTH exits (volume weighted
    over the whole quantity), the exit fee is the commission of both fills, and neither counts the partial twice or drops it."""
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=FILL)
    assert tp_orders(client) and client.position == pytest.approx(0.212 - QTY)
    client.move_price(80.0)        # through the stop at 90.3: Binance closes the rest at the market price
    assert client.position == 0
    run_reconcile(aid, settings)
    tr = the_trade(aid)
    assert tr.status == "closed" and tr.close_reason == "exchange_stop_triggered"
    part_gross = (FILL - t.entry_price) * QTY
    rest_gross = (80.0 - t.entry_price) * (0.212 - QTY)
    assert tr.pnl == pytest.approx(part_gross + rest_gross)                       # the sum of both exits, each once
    assert tr.quantity == pytest.approx(0.212)
    part_fee = QTY * FILL * FEE_RATE
    assert tr.exit_fee_quote == pytest.approx(part_fee)                           # the partial's commission (the fake's stop fill carries none): once, not twice and not missing
    with session_scope() as s:
        r = next(x for x in take_profit_run.rows_of(s, t.id) if x.level == 1)
        assert r.gross_pnl == pytest.approx(part_gross) and r.fee_quote == pytest.approx(part_fee)
