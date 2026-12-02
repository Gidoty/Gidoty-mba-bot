"""Card M: the Home and Positions pages value only the part of a trade that is still open, and show the part already banked at a take-profit level. DISPLAY ONLY: nothing here places an order or moves a stop.
PROVES (long and short): open quantity, banked, unrealised, total and the result if stopped from filled rows only; pending, sent, merged, failed, skipped and zero-filled rows do not count; two filled levels add;
all filled gives zero open and no negative quantity; no filled row gives None (the pages keep today's numbers); the three endpoints carry the figures and an unchanged trade comes back as before.
DOES NOT PROVE the frontend (see frontend/src/lib/partialClose.test.js)."""
from __future__ import annotations

import pytest
from test_account_live_data_endpoints import TestClient, _FakeClient, _patch_exchange_client, _signup_with_account, app, session_scope  # noqa: F401

from mba_bot.models import TP_FAILED, TP_FILLED, TP_MERGED, TP_PENDING, TP_SENT, TP_SKIPPED, Customer, Trade, TradeTpLevel
from mba_bot.partial_close import partial_figures

PRICE_NOW = 566.0


def trade(side="long", qty=0.04, entry=562.06, stop=563.30, paper=False):
    return Trade(id="t1", account_id="a1", side=side, is_paper=paper, entry_price=entry, quantity=qty, stop_loss_price=stop, initial_stop_price=555.0, status="open", pair="BNB/USDT")


def row(level, state, filled=None, avg=None, planned=0.0125):
    return TradeTpLevel(trade_id="t1", level=level, target_kind="r", target_value=level, target_price=571.0, close_pct=25.0, stop_action="none", planned_qty=planned, state=state, filled_qty=filled, avg_price=avg)


def close(a, b):
    assert a == pytest.approx(b, abs=1e-9)


def test_one_filled_level_long():
    f = partial_figures(trade(), [row(1, TP_FILLED, 0.01, 571.77), row(2, TP_PENDING)], PRICE_NOW)
    close(f.remaining_quantity, 0.03)
    close(f.closed_quantity, 0.01)
    close(f.original_quantity, 0.04)
    close(f.banked_pnl, 0.01 * (571.77 - 562.06))
    close(f.unrealized_pnl, 0.03 * (PRICE_NOW - 562.06))
    close(f.total_pnl, 0.01 * (571.77 - 562.06) + 0.03 * (PRICE_NOW - 562.06))
    close(f.pnl_if_stopped, 0.01 * (571.77 - 562.06) + 0.03 * (563.30 - 562.06))


def test_one_filled_level_short_has_the_opposite_sign():
    f = partial_figures(trade("short", qty=4.0, entry=100.0, stop=98.0), [row(1, TP_FILLED, 1.0, 95.0)], 97.0)
    close(f.remaining_quantity, 3.0)
    close(f.banked_pnl, 5.0)  # 1 x (95 - 100) x -1
    close(f.unrealized_pnl, 9.0)  # 3 x (97 - 100) x -1
    close(f.total_pnl, 14.0)
    close(f.pnl_if_stopped, 5.0 + 3.0 * 2.0)  # entry 100, stop 98: a short stopped below its entry still gains 2 a unit on the open part


def test_paper_trade_quantity_is_already_the_open_part_so_the_rows_are_not_subtracted_twice():
    # the paper path lowers trades.quantity at every part (take_profit_run: trade.quantity = qty - part): 0.04 opened, 0.01 closed, the column holds 0.03
    f = partial_figures(trade(qty=0.03, paper=True), [row(1, TP_FILLED, 0.01, 571.77), row(2, TP_PENDING)], PRICE_NOW)
    close(f.remaining_quantity, 0.03)
    close(f.closed_quantity, 0.01)
    close(f.original_quantity, 0.04)
    close(f.banked_pnl, 0.01 * (571.77 - 562.06))
    close(f.unrealized_pnl, 0.03 * (PRICE_NOW - 562.06))
    close(f.pnl_if_stopped, 0.01 * (571.77 - 562.06) + 0.03 * (563.30 - 562.06))
    two = partial_figures(trade(qty=0.02, paper=True), [row(1, TP_FILLED, 0.01, 571.77), row(2, TP_FILLED, 0.01, 580.0)], PRICE_NOW)
    close(two.remaining_quantity, 0.02)
    close(two.original_quantity, 0.04)


def test_pending_sent_and_merged_rows_do_not_count_even_with_numbers_on_them():
    rows = [row(1, TP_FILLED, 0.01, 571.77), row(2, TP_PENDING, 0.01, 580.0), row(3, TP_SENT, 0.01, 590.0), row(4, TP_MERGED, 0.01, 600.0)]
    f = partial_figures(trade(), rows, PRICE_NOW)
    close(f.remaining_quantity, 0.03)
    close(f.banked_pnl, 0.01 * (571.77 - 562.06))


def test_failed_skipped_and_zero_filled_rows_do_not_count():
    rows = [row(1, TP_FAILED, 0.01, 571.77), row(2, TP_SKIPPED, 0.01, 580.0), row(3, TP_FILLED, 0.0, 590.0), row(4, TP_FILLED, None, None)]
    assert partial_figures(trade(), rows, PRICE_NOW) is None


def test_two_filled_levels_add():
    f = partial_figures(trade(qty=0.04), [row(1, TP_FILLED, 0.01, 571.77), row(2, TP_FILLED, 0.01, 580.0), row(3, TP_PENDING)], PRICE_NOW)
    close(f.remaining_quantity, 0.02)
    close(f.closed_quantity, 0.02)
    close(f.banked_pnl, 0.01 * (571.77 - 562.06) + 0.01 * (580.0 - 562.06))
    close(f.total_pnl, f.banked_pnl + 0.02 * (PRICE_NOW - 562.06))
    close(f.pnl_if_stopped, f.banked_pnl + 0.02 * (563.30 - 562.06))


def test_all_filled_remaining_zero_is_never_negative_and_divides_nothing():
    rows = [row(1, TP_FILLED, 0.03, 571.0), row(2, TP_FILLED, 0.0100000001, 580.0)]  # a hair more than the quantity
    f = partial_figures(trade(qty=0.04), rows, PRICE_NOW)
    assert f.remaining_quantity == 0.0
    assert f.closed_quantity >= 0.0
    close(f.unrealized_pnl, 0.0)
    close(f.total_pnl, f.banked_pnl)
    close(f.pnl_if_stopped, f.banked_pnl)


def test_no_levels_gives_none_so_the_old_numbers_stay_exactly():
    assert partial_figures(trade(), [], PRICE_NOW) is None
    assert partial_figures(trade(), [row(1, TP_PENDING), row(2, TP_PENDING)], PRICE_NOW) is None


def test_no_price_gives_no_unrealised_and_no_total_but_keeps_banked_and_stop_result():
    f = partial_figures(trade(), [row(1, TP_FILLED, 0.01, 571.77)], None)
    assert f.unrealized_pnl is None and f.total_pnl is None
    close(f.banked_pnl, 0.01 * (571.77 - 562.06))
    assert f.pnl_if_stopped is not None


def _add_open_trade(email, pair, *, side="long", qty=0.04, entry=562.06, stop=563.30, initial=555.0, levels=(), paper=True):
    with session_scope() as s:
        c = s.query(Customer).filter(Customer.email == email).one()
        t = Trade(account_id=c.account.id, side=side, is_paper=paper, entry_price=entry, quantity=qty, stop_loss_price=stop, initial_stop_price=initial, status="open", pair=pair)
        s.add(t)
        s.flush()
        for lv, state, filled, avg in levels:
            s.add(TradeTpLevel(trade_id=t.id, level=lv, target_kind="r", target_value=lv, target_price=571.0, close_pct=25.0, stop_action="none", planned_qty=0.01, state=state, filled_qty=filled, avg_price=avg))
        return t.id


def test_positions_endpoint_carries_the_figures_and_leaves_an_untouched_trade_alone():
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pc1@example.com")
        _add_open_trade("pc1@example.com", "BNB/USDT", paper=False, levels=[(1, TP_FILLED, 0.01, 571.77), (2, TP_PENDING, None, None)])  # live/demo style: the column is the original size
        _add_open_trade("pc1@example.com", "ETH/USDT")
        got = {t["pair"]: t for t in client.get("/api/account/positions").json()["trades"]}
        b = got["BNB/USDT"]
        assert b["quantity"] == 0.04 and b["original_quantity"] == pytest.approx(0.04) and b["remaining_quantity"] == pytest.approx(0.03) and b["closed_quantity"] == pytest.approx(0.01)
        assert b["banked_pnl"] == pytest.approx(0.01 * (571.77 - 562.06))
        assert b["pnl_if_stopped"] == pytest.approx(0.01 * (571.77 - 562.06) + 0.03 * (563.30 - 562.06))
        e = got["ETH/USDT"]
        assert e["quantity"] == 0.04 and e["remaining_quantity"] is None and e["banked_pnl"] is None and e["pnl_if_stopped"] is None


def test_trades_list_carries_the_figures_for_open_trades_only():
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pc2@example.com")
        _add_open_trade("pc2@example.com", "BNB/USDT", qty=0.03, levels=[(1, TP_FILLED, 0.01, 571.77)])  # paper: the column already holds the open part
        body = client.get("/api/trades").json()
        assert body[0]["remaining_quantity"] == pytest.approx(0.03) and body[0]["banked_pnl"] == pytest.approx(0.0971)
        assert body[0]["quantity"] == 0.03 and body[0]["original_quantity"] == pytest.approx(0.04) and body[0]["closed_quantity"] == pytest.approx(0.01)


def test_single_position_endpoint_values_only_the_open_part(monkeypatch):
    with TestClient(app, base_url="https://testserver") as client:
        _signup_with_account(client, "pc3@example.com")
        _add_open_trade("pc3@example.com", "BNB/USDT", paper=False, levels=[(1, TP_FILLED, 0.01, 571.77)])
        _patch_exchange_client(monkeypatch, _FakeClient(ticker_last=PRICE_NOW))
        body = client.get("/api/account/position").json()
        assert body["quantity"] == 0.04 and body["remaining_quantity"] == pytest.approx(0.03)
        assert body["unrealized_pnl"] == pytest.approx(0.03 * (PRICE_NOW - 562.06))
        assert body["total_pnl"] == pytest.approx(0.0971 + 0.03 * (PRICE_NOW - 562.06))
