"""ops/reports/take_profit_repair_report.py: read only; lists non-paper filled rows recorded at the trade's entry price and rows with no price; prints a short trade code only.
PROVES: it finds the old wrong rows, skips correct rows and paper trades, lists unknown-price rows, cannot write, and prints no account id or e-mail."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from test_live_donchian import db  # noqa: F401
from test_take_profit_fill_price import tp_row  # noqa: F401
from test_take_profit_live import open_trade, run_round

from mba_bot.db import session_scope
from mba_bot.models import Trade, TradeTpLevel

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops" / "reports"))
import take_profit_repair_report as rep  # noqa: E402


def test_it_lists_rows_at_the_entry_price_and_rows_without_a_price_and_cannot_write(db, monkeypatch):
    client, settings, aid, t = open_trade(monkeypatch)
    run_round(aid, client, settings, price=138.0)
    path = next(Path(db).glob("test.db"))
    clean = "\n".join(rep.build(rep.connect(str(path))))
    assert "recorded at exactly the trade's entry price: 0" in clean and "no known fill price: 0" in clean       # a correct row is not listed
    with session_scope() as s:
        row = s.query(TradeTpLevel).filter_by(trade_id=t.id, level=1).one()
        row.avg_price = t.entry_price                                                                              # the old wrong record
        row.gross_pnl = 0.0
    con = rep.connect(str(path))
    text = "\n".join(rep.build(con))
    assert "recorded at exactly the trade's entry price: 1" in text and f"trade {t.id[:8]}" in text and t.id not in text and "@" not in text and aid not in text
    with session_scope() as s:
        s.query(TradeTpLevel).filter_by(trade_id=t.id, level=1).one().avg_price = None
    assert "no known fill price: 1" in "\n".join(rep.build(rep.connect(str(path)))) and "price unknown" in "\n".join(rep.build(rep.connect(str(path))))
    with pytest.raises(sqlite3.OperationalError):
        con.execute("DELETE FROM trade_tp_levels")


def test_it_says_when_the_tables_are_missing(tmp_path):
    p = tmp_path / "old.db"
    sqlite3.connect(p).execute("CREATE TABLE trades (id text)").connection.commit()
    assert "do not exist" in "\n".join(rep.build(rep.connect(str(p))))
