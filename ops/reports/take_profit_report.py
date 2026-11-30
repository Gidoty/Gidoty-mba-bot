#!/usr/bin/env python3
"""Take-profit layer audit report: every level hit, every partial close, the remaining size, the stop moves and the net result. READ ONLY. Run by the owner.

    python3 ops/reports/take_profit_report.py --db /path/to/mba_bot.db [--kind paper|demo|live|all] [--since YYYY-MM-DD]

Opens the SQLite database read-only (`mode=ro`, `PRAGMA query_only`): it cannot create, change or lock anything, needs no key and imports nothing from the bot. It prints NO account id, email, key or customer name:
a trade appears under a short code (the first 8 characters of its id). Prints nothing from before the migration c5e8a2f4b7d1 (it says the tables are missing).

For each trade with level rows: side, strategy, entry, initial stop, best price in R, status and close reason, then one line per level: target, state, reason, planned and filled quantity, price, the part's gross and
net result (net is `-` when the fee or the funding of that part is not exactly known), whether it was a late fill, and the stop action state with the stop price. Then the remaining size (the original quantity minus
the filled parts; for a paper trade the stored quantity is already the remainder) and the trade's own totals. At the end: counts per level (rows, filled, merged, skipped, failed) and a check that the parts add up."""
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


def build(con: sqlite3.Connection, kind: str = "all", since: str | None = None) -> list[str]:
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "trade_tp_levels" not in names:
        return ["The take-profit tables do not exist (the migration c5e8a2f4b7d1 has not been run). Nothing to report."]
    where = ["1=1"]
    args: list = []
    if kind == "paper":
        where.append("t.is_paper = 1")
    elif kind == "demo":
        where.append("t.is_paper = 0 AND t.is_demo = 1")
    elif kind == "live":
        where.append("t.is_paper = 0 AND t.is_demo = 0")
    if since:
        where.append("t.opened_at >= ?")
        args.append(since)
    trades = con.execute(f"SELECT DISTINCT t.* FROM trades t JOIN trade_tp_levels l ON l.trade_id = t.id WHERE {' AND '.join(where)} ORDER BY t.opened_at", args).fetchall()
    out = [f"Take-profit report: {len(trades)} trade(s) with level rows (kind: {kind}).", ""]
    per_level: dict[int, dict[str, int]] = {}
    for t in trades:
        k = "paper" if t["is_paper"] else ("demo" if t["is_demo"] else "live")
        entry, stop0, peak = t["entry_price"], t["initial_stop_price"], t["peak_price"]
        r = abs(entry - stop0) if stop0 else None
        peak_r = None
        if r and peak is not None:
            peak_r = ((peak - entry) if t["side"] == "long" else (entry - peak)) / r
        out.append(f"trade {t['id'][:8]}  {k}  {t['side']}  {t['strategy_id'] or 'ema_cross_atr_v1'}  entry {fmt(entry)}  initial stop {fmt(stop0)}  best price {fmt(peak_r, '+.2f')} R  status {t['status']}  reason {t['close_reason'] or '-'}")
        rows = con.execute("SELECT * FROM trade_tp_levels WHERE trade_id = ? ORDER BY level", (t["id"],)).fetchall()
        filled = 0.0
        gross_sum = 0.0
        unknown_parts = 0
        for l in rows:
            d = per_level.setdefault(l["level"], {"rows": 0, "filled": 0, "merged": 0, "skipped": 0, "failed": 0, "pending": 0, "sent": 0})
            d["rows"] += 1
            d[l["state"]] = d.get(l["state"], 0) + 1
            if l["state"] == "filled":
                filled += l["filled_qty"] or 0.0
                if l["gross_pnl"] is None:
                    unknown_parts += 1      # never counted as zero
                else:
                    gross_sum += l["gross_pnl"]
            price = "price unknown" if (l["state"] == "filled" and l["avg_price"] is None) else fmt(l["avg_price"])
            fee = f"  fee {fmt(l['fee_quote'], '.6f')}" if l["fee_quote"] is not None else (f"  fee paid in {l['fee_asset']}" if l["fee_asset"] else "  fee -")
            out.append(f"  TP{l['level']}  target {fmt(l['target_price'])} ({l['target_kind']} {l['target_value']:g})  {l['state']:<7} {l['reason'] or '-':<26} planned {fmt(l['planned_qty'], '.6g')}  filled {fmt(l['filled_qty'], '.6g')} at {price}  gross {fmt(l['gross_pnl'])}  net {fmt(l['net_pnl'])}{fee}  late {bool(l['late'])}  stop {l['stop_action']}:{l['stop_state']} {fmt(l['stop_price'])}")
        remaining = t["quantity"] if t["is_paper"] else max(t["quantity"] - filled, 0.0)
        out.append(f"  remaining size {fmt(remaining, '.6g')} of original {fmt(t['quantity'] + (filled if t['is_paper'] else 0.0), '.6g')}  trade gross {fmt(t['pnl'])}  exit fee {fmt(t['exit_fee_quote'])}  funding {fmt(t['funding_quote'])}  stop now {fmt(t['stop_loss_price'])}")
        if unknown_parts:
            out.append(f"  parts check: not possible, {unknown_parts} filled part(s) have no known fill price (the owner was alerted); no zero is added for them")
        elif t["status"] == "closed" and t["pnl"] is not None:
            out.append(f"  parts check: the parts' gross {gross_sum:.6f}; the trade's own gross {t['pnl']:.6f} (the last part, closed through the exit path, is the remainder: its gross is the difference)")
        out.append("")
    out.append("Per level: rows / filled / merged / skipped / failed / still open")
    for lv in sorted(per_level):
        d = per_level[lv]
        out.append(f"  TP{lv}: {d['rows']} / {d['filled']} / {d['merged']} / {d['skipped']} / {d['failed']} / {d['pending'] + d['sent']}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Read-only take-profit layer report.")
    ap.add_argument("--db", required=True)
    ap.add_argument("--kind", choices=["all", "paper", "demo", "live"], default="all")
    ap.add_argument("--since", default=None)
    a = ap.parse_args(argv)
    con = connect(a.db)
    try:
        print("\n".join(build(con, a.kind, a.since)))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
