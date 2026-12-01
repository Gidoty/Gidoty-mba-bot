#!/usr/bin/env python3
"""Owner-run, READ-ONLY: the commission of each fill in a Binance Futures trade-history CSV, in USDT.

  python3 ops/report_fees_from_history.py TRADES.csv [--candles BNBUSDT_1m.csv] [--price-column NAME]

No key, no network, no database, nothing is written (the report goes to the screen). Old trades in the database are NOT changed: this script only re-states what the exported history says.

Same rule as the bot (src/mba_bot/fee_value.py): a commission in USDT counts as it is; a commission in BNB is valued at the BNBUSDT price at the time of the fill, which is the CLOSE of the 1 minute candle that
contains the fill time. The price comes from `--candles` (a CSV with a time column and a close column; the time is epoch milliseconds or an ISO date, the 1 minute candle that opens at that time) or, when that is
not given, from a price column of the trades CSV itself (`--price-column`, default: a column named like bnb_price, bnbusdt_price or bnb price). A commission in any other asset, a BNB commission with no usable
price (missing, not a number, zero, negative) and a row that cannot be read stay UNVALUED: shown as such, never guessed, and left out of the total.

The trades CSV is the one Binance exports (Futures, Trade History): columns Date(UTC), Symbol, Side, Price, Quantity, Amount, Fee, Fee Coin (the names are matched without case, spaces or punctuation)."""
from __future__ import annotations

import argparse
import csv
import math
import re
import sys
from datetime import datetime, timezone

MINUTE_MS = 60_000


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _num(x):
    try:
        v = float(str(x).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _ms(x) -> int | None:
    """Epoch milliseconds from a number (seconds or milliseconds) or an ISO / 'YYYY-MM-DD HH:MM:SS' date taken as UTC."""
    v = _num(x)
    if v is not None:
        return int(v if v > 1e11 else v * 1000) if v > 0 else None
    text = str(x or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return int(datetime.strptime(text.rstrip("Z"), fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        except ValueError:
            continue
    return None


def _column(header: list[str], *candidates: str) -> str | None:
    by_key = {_key(h): h for h in header}
    for c in candidates:
        if _key(c) in by_key:
            return by_key[_key(c)]
    return None


def read_candles(path: str) -> dict[int, float]:
    """{minute open (ms): close} from a candle CSV with a time column (time, open_time, date, timestamp) and a close column. Rows that cannot be read are skipped."""
    out: dict[int, float] = {}
    with open(path, newline="") as fh:
        rd = csv.DictReader(fh)
        tcol = _column(rd.fieldnames or [], "open_time", "time", "timestamp", "date", "dateutc", "opentime")
        ccol = _column(rd.fieldnames or [], "close", "close_price")
        if tcol is None or ccol is None:
            raise SystemExit("the candle file needs a time column (time, open_time, timestamp or date) and a close column")
        for row in rd:
            t, c = _ms(row.get(tcol)), _num(row.get(ccol))
            if t is not None and c is not None:
                out[t - t % MINUTE_MS] = c
    return out


def value_rows(rows: list[dict], *, candles: dict[int, float] | None, price_column: str | None) -> list[dict]:
    """One result per trades row: {"row", "time", "symbol", "side", "fee", "coin", "fee_usdt" (float or None), "price" (the BNB price used or None), "note"}."""
    header = list(rows[0].keys()) if rows else []
    tcol = _column(header, "Date(UTC)", "date", "time", "timestamp")
    scol, dcol = _column(header, "Symbol"), _column(header, "Side")
    fcol, ccol = _column(header, "Fee", "Commission"), _column(header, "Fee Coin", "Fee Asset", "Commission Asset")
    pcol = price_column if price_column in header else _column(header, "bnb_price", "bnbusdt_price", "bnb price", "bnbusdt")
    out = []
    for n, row in enumerate(rows, start=1):
        fee, coin, ts = _num(row.get(fcol)) if fcol else None, (row.get(ccol) or "").strip().upper() if ccol else "", _ms(row.get(tcol)) if tcol else None
        res = {"row": n, "time": row.get(tcol, "") if tcol else "", "symbol": row.get(scol, "") if scol else "", "side": row.get(dcol, "") if dcol else "", "fee": fee, "coin": coin, "fee_usdt": None, "price": None, "note": ""}
        out.append(res)
        if fee is None or fee < 0 or not coin:
            res["note"] = "unvalued: the fee or its coin could not be read"
        elif fee == 0:
            res["fee_usdt"] = 0.0
        elif coin == "USDT":
            res["fee_usdt"] = fee
        elif coin == "BNB":
            price = None
            if candles is not None and ts is not None:
                price = candles.get(ts - ts % MINUTE_MS)
            elif pcol:
                price = _num(row.get(pcol))
            if price is None or not math.isfinite(price) or price <= 0:
                res["note"] = "unvalued: no usable BNBUSDT price for the minute of the fill"
            else:
                res["fee_usdt"], res["price"] = fee * price, price
                res["note"] = "BNB valued at the BNBUSDT price at the fill"
        else:
            res["note"] = f"unvalued: the fee is paid in {coin}"
    return out


def render(results: list[dict]) -> str:
    lines = [f"{'row':>4}  {'time (UTC)':<19}  {'symbol':<10} {'side':<5} {'fee':>14} {'coin':<5} {'BNBUSDT':>10} {'fee USDT':>12}  note"]
    total, valued = 0.0, 0
    for r in results:
        fee_usdt = "-" if r["fee_usdt"] is None else f"{r['fee_usdt']:.8f}"
        fee_text = "-" if r["fee"] is None else "%.8f" % r["fee"]
        price_text = "-" if r["price"] is None else "%.4f" % r["price"]
        lines.append(f"{r['row']:>4}  {str(r['time'])[:19]:<19}  {str(r['symbol']):<10} {str(r['side']):<5} {fee_text:>14} {r['coin']:<5} {price_text:>10} {fee_usdt:>12}  {r['note']}")
        if r["fee_usdt"] is not None:
            total += r["fee_usdt"]
            valued += 1
    lines.append(f"fills: {len(results)}, valued: {valued}, unvalued: {len(results) - valued}, total fee of the valued fills: {total:.8f} USDT")
    lines.append("A commission paid in BNB is valued in USDT at the BNBUSDT price at the time of the fill (the close of that minute's candle). Unvalued fills are not in the total.")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Per-fill commission in USDT from a Binance Futures trade-history CSV (read-only, no keys, no network).")
    ap.add_argument("trades_csv")
    ap.add_argument("--candles", help="BNBUSDT 1 minute candle CSV (a time column and a close column)")
    ap.add_argument("--price-column", help="a column of the trades CSV holding the BNBUSDT price at the fill")
    args = ap.parse_args(argv)
    with open(args.trades_csv, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        print("the trades file has no rows")
        return 1
    candles = read_candles(args.candles) if args.candles else None
    print(render(value_rows(rows, candles=candles, price_column=args.price_column)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
