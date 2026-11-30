#!/usr/bin/env python3
"""Owner-run check on Binance Futures DEMO TRADING (the testnet) ONLY: how does Binance treat the orders the take-profit layer sends? Claude does not run it and never sees a key.

    python ops/testnet/check_take_profit.py [--symbol BTC/USDT] [--out report.txt]

Keys are typed at a hidden prompt (nothing echoed), never read from arguments, environment variables or files, never written or printed. The client is built by the bot's own
`exchange.build_exchange_client(..., sandbox=True)`, which proves from the effective URL table that it routes ONLY to Binance Demo Trading and refuses to start otherwise.

What it does (one position of two minimum lots, everything cleaned up also when a step fails):
  1. Refuses to start unless the symbol is flat, nothing rests, and the account is in one-way mode.
  2. Opens a LONG of two minimum lots. Places stop R: a reduceOnly stop-market sized for the WHOLE position (the bot's fallback stop after a stop move).
  3. Partial close: a reduceOnly MARKET order for one lot with a client id like the layer's. Records accepted or the exact refusal.
  4. Reads stop R back: is it still resting, and with what quantity? (Does Binance shrink it, cancel it, or leave it oversized?)
  5. Places stop C, a closePosition stop-market, and lists what rests (is a closePosition stop accepted next to the reduceOnly one and the partial?).
  6. DUPLICATE attempt: sends the SAME client order id again after it has filled. Records accepted or refused. (If accepted, one more lot is closed: the layer therefore reads an order back by its id before any send.)
  7. A reduceOnly order larger than the position: records accepted, trimmed, or refused with the exact code (-2022 expected).
  8. Closes what is left, cancels this script's stops, and confirms the position is flat and nothing rests.
It prints a plain report (no key, no signature, no request). The demo system may differ from the production system; the real confirmation is the paper run followed by the owner's own decision."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

PREFIX = "chktp"


def _cid(tag: str) -> str:
    return f"{PREFIX}-{tag}-{int(time.time()) % 10_000_000}"


class Report:
    def __init__(self, say=print):
        self.say = say
        self.rows: list[tuple[str, str]] = []

    def add(self, step: str, outcome: str) -> None:
        self.rows.append((step, outcome))
        self.say(f"  {step}: {outcome}")

    def text(self) -> str:
        width = max((len(s) for s, _ in self.rows), default=10)
        return "\n".join(f"{s.ljust(width)}  {o}" for s, o in self.rows)


def _describe(exc: BaseException) -> str:
    from mba_bot import venue as venue_mod

    info = venue_mod.exchange_error_info(exc)
    return f"REFUSED  class={info['error_class']} code={info['code']} message={info['msg']!r}"


def _kind(order: dict) -> str:
    info = order.get("info") or {}
    if str(info.get("closePosition")).lower() == "true" or order.get("closePosition") is True:
        return "closePosition"
    if str(info.get("reduceOnly")).lower() == "true" or order.get("reduceOnly") is True:
        return "reduceOnly"
    return "other"


async def _resting(client, symbol: str) -> list[dict]:
    rows = await client.fetch_open_orders(symbol, None, None, {"trigger": True})
    return [o for o in rows or [] if isinstance(o, dict)]


def _list_text(rows: list[dict]) -> str:
    if not rows:
        return "nothing rests"
    return "; ".join(f"{(o.get('clientOrderId') or '?')[-14:]} {_kind(o)} qty={o.get('amount')} trigger={o.get('stopPrice') or o.get('triggerPrice')}" for o in rows)


async def _check_recorded_fill(venue, report: Report, open_id: str, tp_id: str, lot: float) -> None:
    """The take-profit layer records a partial's fill price and commission from the exchange (order read back by its client id, then the order's own fills). This reads them the way the bot does and FAILS when the
    price is missing, zero or only the entry price, or when the commission cannot be read. (The earlier version of this check never exercised the recording code and only looked at whether orders were accepted,
    so a price of 0 in the first order response, recorded by the bot as the entry price, went unnoticed.)"""
    step = "3c recorded partial: fill price and commission"
    try:
        entry_order = await venue.find_order(open_id)
        part = await venue.find_order(tp_id)
        fills = await venue.order_fills(part.order_id, since_ms=int(time.time() * 1000) - 600_000) if part is not None else None
    except Exception as exc:  # noqa: BLE001
        report.add(step, f"FAIL: could not read the partial back ({type(exc).__name__})")
        return
    entry = entry_order.average if entry_order is not None else None
    price = (part.average if part is not None and part.average and part.average > 0 else None) or (fills["price"] if fills else None)
    fee = (fills["fee_quote"] if fills else None)
    if fee is None and part is not None:
        fee = part.fee_quote
    other = (fills or {}).get("other") or {}
    if not price or price <= 0:
        report.add(step, "FAIL: no fill price could be read for the partial (the bot would store 'price unknown')")
    elif entry and abs(price - entry) < 1e-12 and not (fills and abs(fills["price"] - entry) < 1e-12):
        report.add(step, f"FAIL: the price the read-back gives ({price}) equals the entry price but the fills say {fills['price'] if fills else 'nothing'}")
    elif fee is None and not other:
        report.add(step, f"FAIL: price {price} read, but no commission could be read (neither in the quote currency nor in another asset)")
    else:
        note = " (equals the entry price; the fills agree, so the market had not moved)" if entry and abs(price - entry) < 1e-12 else ""
        report.add(step, f"OK price {price}, qty {lot}, commission {fee if fee is not None else 'paid in ' + ','.join(other)}{note}")


async def run_check(client, venue, report: Report, *, confirm=None) -> bool:
    """The whole check against `client` (a demo client). True when it finished and left nothing behind. `confirm`, if given, is called before any order is sent (it returns False to stop)."""
    symbol = venue.symbol
    mine: list[str] = []
    opened = False
    try:
        await venue.prepare()
        rules = venue._require_ready()
        mode = await client.fetch_position_mode(symbol)
        if isinstance(mode, dict) and mode.get("hedged"):
            report.add("start", "ABORTED: the account is in hedge mode; the bot supports one-way mode only. Nothing was sent.")
            return False
        if abs(await venue.signed_position()) > 0:
            report.add("start", "ABORTED: there is already a position on this symbol. Nothing was sent.")
            return False
        if await _resting(client, symbol):
            report.add("start", "ABORTED: conditional orders already rest on this symbol. Nothing was sent.")
            return False
        ticker = await client.fetch_ticker(symbol)
        price = float(ticker["last"])
        floor_qty = max(rules.min_qty, rules.market_min_qty, (rules.min_notional or 0.0) * 1.25 / price)
        lot = float(f"{math.ceil(floor_qty / rules.step - 1e-9) * rules.step:.12g}")
        total = float(f"{2 * lot:.12g}")
        report.add("start", f"flat, one-way mode, nothing resting; {symbol} at about {price}; one lot {lot}, position {total}")
        if confirm is not None and not confirm(symbol, total):
            report.add("start", "stopped by you before any order")
            return False
        open_id = _cid("open")
        await client.create_order(symbol, "market", "buy", total, None, {"clientOrderId": open_id})
        opened = True
        report.add("1 open long", f"position {abs(await venue.signed_position())}")

        def trig(frac: float) -> float:
            return venue.round_stop(price * frac, side="long")

        base = {"workingType": "MARK_PRICE"}
        r_id = _cid("R")
        mine.append(r_id)
        try:
            await client.create_order(symbol, "market", "sell", total, None, {**base, "stopLossPrice": trig(0.97), "clientOrderId": r_id, "reduceOnly": True})
            report.add("2 stop R reduceOnly, quantity = the whole position", "ACCEPTED")
        except Exception as exc:  # noqa: BLE001
            report.add("2 stop R reduceOnly, quantity = the whole position", _describe(exc))
        tp_id = _cid("t10")
        try:
            await client.create_order(symbol, "market", "sell", lot, None, {"reduceOnly": True, "clientOrderId": tp_id})
            report.add("3 partial close, reduceOnly market, one lot", "ACCEPTED")
        except Exception as exc:  # noqa: BLE001
            report.add("3 partial close, reduceOnly market, one lot", _describe(exc))
        await asyncio.sleep(1.5)
        await _check_recorded_fill(venue, report, open_id, tp_id, lot)
        report.add("3b position after the partial", f"{abs(await venue.signed_position())} (expected {lot})")
        report.add("4 what rests after the partial (is stop R still there, and with what quantity?)", _list_text(await _resting(client, symbol)))
        c_id = _cid("C")
        mine.append(c_id)
        try:
            await client.create_order(symbol, "market", "sell", None, None, {**base, "stopLossPrice": trig(0.975), "clientOrderId": c_id, "closePosition": True})
            report.add("5 stop C closePosition next to stop R and the partial", "ACCEPTED")
        except Exception as exc:  # noqa: BLE001
            report.add("5 stop C closePosition next to stop R and the partial", _describe(exc))
        report.add("5b what rests", _list_text(await _resting(client, symbol)))
        before = abs(await venue.signed_position())
        try:
            await client.create_order(symbol, "market", "sell", lot, None, {"reduceOnly": True, "clientOrderId": tp_id})
            await asyncio.sleep(1.0)
            report.add("6 DUPLICATE: the same client order id sent again after it filled", f"ACCEPTED (position {before} -> {abs(await venue.signed_position())}): Binance does not block a reused id, so the layer reads an order back by id before any send")
        except Exception as exc:  # noqa: BLE001
            report.add("6 DUPLICATE: the same client order id sent again after it filled", _describe(exc))
        left = abs(await venue.signed_position())
        try:
            await client.create_order(symbol, "market", "sell", total * 3, None, {"reduceOnly": True, "clientOrderId": _cid("big")})
            await asyncio.sleep(1.0)
            report.add("7 reduceOnly order larger than the position", f"ACCEPTED (position {left} -> {abs(await venue.signed_position())}): Binance trimmed it to the position")
        except Exception as exc:  # noqa: BLE001
            report.add("7 reduceOnly order larger than the position", _describe(exc))
        left = abs(await venue.signed_position())
        if left > 0:
            await client.create_order(symbol, "market", "sell", left, None, {"reduceOnly": True, "clientOrderId": _cid("close")})
            await asyncio.sleep(1.5)
        opened = False
        report.add("8 position after the close", f"{abs(await venue.signed_position())}")
    except Exception as exc:  # noqa: BLE001
        report.add("ERROR", f"the check stopped early: {type(exc).__name__}; cleaning up")
    finally:
        for cid in mine:
            try:
                await client.cancel_order(cid, symbol, {"clientOrderId": cid, "trigger": True})
            except Exception:  # noqa: BLE001
                pass
        try:
            left = abs(await venue.signed_position())
            if opened and left > 0:
                await client.create_order(symbol, "market", "sell", left, None, {"reduceOnly": True, "clientOrderId": _cid("final")})
                await asyncio.sleep(1.0)
        except Exception as exc:  # noqa: BLE001
            report.add("CLEANUP", f"could not close the position: {type(exc).__name__}; close it in the Demo Trading app")
    clean = True
    try:
        flat = abs(await venue.signed_position()) == 0
        rest = await _resting(client, symbol)
        report.add("final", f"position {'flat' if flat else 'NOT FLAT'}; conditional orders: {_list_text(rest)}")
        clean = flat and not rest
    except Exception as exc:  # noqa: BLE001
        report.add("final", f"could not read the final state ({type(exc).__name__}); check the Demo Trading app")
        clean = False
    return clean


async def _main(args) -> int:
    from mba_bot import exchange, log_safety, venue as venue_mod

    log_safety.quiet_http_client_logs()
    print("This checks Binance Futures DEMO TRADING only. Use demo keys; real keys do not work there and are never used here.")
    key = getpass.getpass("Demo API key (hidden): ").strip()
    secret = getpass.getpass("Demo API secret (hidden): ").strip()
    if not key or not secret:
        print("No key entered. Nothing was done.")
        return 2
    client = exchange.build_exchange_client(exchange="binance", market_type="futures", api_key=key, api_secret=secret, sandbox=True)
    del key, secret
    venue = venue_mod.build_venue(client, market_type="futures", pair=args.symbol, entries_allowed=True)
    report = Report()

    def confirm(sym, qty):
        return input(f"Open a position of {qty} on {sym} on the DEMO system now? Type yes: ").strip().lower() == "yes"

    try:
        ok = await run_check(client, venue, report, confirm=confirm)
    finally:
        await client.close()
    print("\n=== REPORT (no key, no signature, no request) ===")
    print(report.text())
    print(f"\nFinished clean: {'yes' if ok else 'NO: look at the lines above and the Demo Trading app'}")
    if args.out:
        Path(args.out).write_text(report.text() + "\n")
        print(f"Report written to {args.out}")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Binance Futures Demo Trading check of the take-profit orders. Keys are typed at a hidden prompt.")
    ap.add_argument("--symbol", default="BTC/USDT", help="pair in the platform's style (default BTC/USDT)")
    ap.add_argument("--out", default=None, help="also write the report to this file")
    return asyncio.run(_main(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
