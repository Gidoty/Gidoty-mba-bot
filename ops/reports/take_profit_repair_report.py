#!/usr/bin/env python3
"""Repair report for take-profit partial closes recorded with a wrong or missing fill price. READ ONLY. Run by the owner. It fixes nothing and writes nothing.

    python3 ops/reports/take_profit_repair_report.py --db /path/to/mba_bot.db

Background: before the fix, a partial close whose order response carried an average price of 0 was recorded at the trade's ENTRY price, so its gross result was 0 and its net empty. This report lists, for
trades that are not paper trades:
  A. filled rows whose avg_price equals the trade's entry price (the recorded price may be wrong; a real fill exactly at the entry price is possible but rare, so check each against the exchange's trade
     history for that order), and
  B. filled rows with no price at all (stored by the fixed code when the exchange could not tell the price; the owner was alerted).
Per row it prints the short trade code (first 8 characters of the id), level, quantity, recorded price, the trade's entry price and the recorded gross, so the true gross can be worked out by hand from the
exchange's own history. It prints no account id, email, key or customer name. It opens the database `mode=ro` with `PRAGMA query_only` and imports nothing from the bot."""
from __future__ import annotations

import argparse
import sqlite3
import sys


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.execute("PRAGMA query_only = ON")
    con.row_factory = sqlite3.Row
    return con


def fmt(x, p=".4f") -> str:
    return "-" if x is None else format(x, p)


def build(con: sqlite3.Connection) -> list[str]:
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "trade_tp_levels" not in names:
        return ["The take-profit tables do not exist. Nothing to report."]
    base = ("SELECT t.id, t.side, t.entry_price, t.status, t.close_reason, l.level, l.filled_qty, l.avg_price, l.gross_pnl, l.net_pnl, l.fee_quote, l.reason "
            "FROM trade_tp_levels l JOIN trades t ON t.id = l.trade_id WHERE t.is_paper = 0 AND l.state = 'filled'")
    same = con.execute(base + " AND l.avg_price IS NOT NULL AND ABS(l.avg_price - t.entry_price) < 1e-9 ORDER BY t.opened_at, l.level").fetchall()
    unknown = con.execute(base + " AND l.avg_price IS NULL ORDER BY t.opened_at, l.level").fetchall()
    out = ["Take-profit repair report (read only, nothing was changed).", ""]
    out.append(f"A. filled rows recorded at exactly the trade's entry price: {len(same)}")
    for r in same:
        out.append(f"  trade {r['id'][:8]}  {r['side']}  TP{r['level']}  qty {fmt(r['filled_qty'], '.6g')}  recorded price {fmt(r['avg_price'])}  entry {fmt(r['entry_price'])}  gross {fmt(r['gross_pnl'])}  net {fmt(r['net_pnl'])}  fee {fmt(r['fee_quote'], '.6f')}  trade {r['status']} {r['close_reason'] or '-'}")
    out.append("")
    out.append(f"B. filled rows with no known fill price: {len(unknown)}")
    for r in unknown:
        out.append(f"  trade {r['id'][:8]}  {r['side']}  TP{r['level']}  qty {fmt(r['filled_qty'], '.6g')}  price unknown  entry {fmt(r['entry_price'])}  reason {r['reason'] or '-'}  trade {r['status']} {r['close_reason'] or '-'}")
    out.append("")
    out.append("Next step for each row: read the fill price of that partial order in the exchange's trade history (client order id mba<trade>t<level><attempt>) and work out gross = (fill - entry) x qty for a long, (entry - fill) x qty for a short.")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Read-only repair report for take-profit rows recorded at the entry price.")
    ap.add_argument("--db", required=True)
    a = ap.parse_args(argv)
    con = connect(a.db)
    try:
        print("\n".join(build(con)))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
