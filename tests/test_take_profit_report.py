"""ops/reports/take_profit_report.py: read only, no customer data, and it reads the rows the layer writes. PROVES: opens read-only (cannot write), prints a short trade code and no account id or e-mail, shows each level and the remaining size, says so when the tables are missing."""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
from helpers_live import make_settings
from test_take_profit_paper import paper_trade, round_  # noqa: F401
from test_live_donchian import db  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops" / "reports"))
import take_profit_report as rep  # noqa: E402


def test_the_report_shows_levels_remaining_size_and_no_customer_data(db):
    settings, aid, tid = paper_trade()
    round_(settings, aid, tid, 121.0)
    path = next(Path(db).glob("test.db"))
    con = rep.connect(str(path))
    text = "\n".join(rep.build(con))
    assert f"trade {tid[:8]}" in text and "TP1" in text and "filled" in text and "remaining size 0.45" in text and "paper" in text
    assert aid not in text and "@" not in text and "example.com" not in text
    assert "TP1: 1 / 1 / 0 / 0 / 0 / 0" in text and "TP3: 1 / 0 / 0 / 0 / 0 / 1" in text
    with pytest.raises(sqlite3.OperationalError):
        con.execute("DELETE FROM trade_tp_levels")  # read only


def test_the_report_says_when_the_migration_has_not_been_run(tmp_path):
    p = tmp_path / "old.db"
    sqlite3.connect(p).execute("CREATE TABLE trades (id text)").connection.commit()
    assert "has not been run" in "\n".join(rep.build(rep.connect(str(p))))
