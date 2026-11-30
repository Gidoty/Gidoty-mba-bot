#!/usr/bin/env python3
"""Owner-run check on Binance Futures DEMO TRADING (the testnet) ONLY: what does Binance do with several isolated-margin positions and several resting stops at the same time? Claude does not run it.

    python ops/testnet/check_multi_position.py [--pairs BTC/USDT,ETH/USDT,BNB/USDT] [--partial] [--out report.txt]

Run it yourself, on the server or your own machine, with your own DEMO keys. The keys are typed at a hidden prompt (nothing is echoed). They are never read from arguments, environment variables or files, never written
anywhere and never printed. The client is built by the bot's own `exchange.build_exchange_client(..., sandbox=True)`, which proves from the effective URL table that it routes ONLY to Binance Demo Trading and refuses to
start otherwise: a real key cannot trade here.

What it does (it prints this plan and asks you to type `yes` before ANY order):
  1. Refuses to start unless the account is in one-way mode, and each of the (up to 3, different) pairs is flat and has nothing resting.
  2. For each pair: sets isolated margin on that pair, opens a minimum-size LONG with a market order, and places a closePosition stop-market with the bot's own venue code (the same call the bot makes), read back resting.
  3. After every step it prints: margin type of each pair, available balance, the number of resting stops, and the used request weight and order counts read from the response headers of the last call.
  4. With --partial: one reduceOnly market order closes half of the first position (it is opened with two lots), and the stop is read back (still resting? what quantity?).
  5. Closes every position with reduceOnly market orders, cancels every order of this script, and confirms every pair is flat with nothing resting. This also runs when a step fails.
It prints a plain report (no key, no signature, no request). The demo system may differ from the production system; what it shows is the first real evidence for the questions listed in docs/safety/live_multi_position.md."""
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

PREFIX = "chkmp"
DEFAULT_PAIRS = ("BTC/USDT", "ETH/USDT", "BNB/USDT")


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


def parse_pairs(raw: str) -> list[str]:
    """Up to 3 different pairs of the service's own list; anything else is refused before a client is built."""
    from mba_bot.config import ALL_KNOWN_PAIRS

    pairs = [p.strip().upper() for p in raw.split(",") if p.strip()]
    if not 1 <= len(pairs) <= 3 or len(set(pairs)) != len(pairs):
        raise SystemExit("give 1 to 3 different pairs, for example BTC/USDT,ETH/USDT,BNB/USDT")
    for p in pairs:
        if p not in ALL_KNOWN_PAIRS:
            raise SystemExit(f"{p} is not a pair of this service")
    return pairs


def headers_text(client) -> str:
    """Used request weight and order counts from the response headers of the LAST call (ccxt keeps them on the client); n/a when the client does not expose them."""
    h = getattr(client, "last_response_headers", None)
    if not isinstance(h, dict):
        return "weight n/a"
    low = {str(k).lower(): v for k, v in h.items()}
    parts = []
    for key in ("x-mbx-used-weight-1m", "x-mbx-order-count-10s", "x-mbx-order-count-1m"):
        if key in low:
            parts.append(f"{key.replace('x-mbx-', '')}={low[key]}")
    return ", ".join(parts) or "no weight headers in the last response"


async def snapshot(client, symbols: list[str], label: str, report: Report) -> None:
    """One line per step: margin type per pair, available balance, resting stops, used weight."""
    margins, stops, total = [], 0, 0
    for sym in symbols:
        try:
            for pos in await client.fetch_positions([sym]) or []:
                if isinstance(pos, dict) and pos.get("symbol") in (sym, None):
                    info = pos.get("info") if isinstance(pos.get("info"), dict) else {}
                    mt = pos.get("marginMode") or info.get("marginType") or ("isolated" if info.get("isolated") in (True, "true") else None)
                    margins.append(f"{sym.split(':')[0]}={mt or '?'}")
        except Exception as exc:  # noqa: BLE001
            margins.append(f"{sym.split(':')[0]}=unreadable({type(exc).__name__})")
        try:
            rest = await client.fetch_open_orders(sym, None, None, {"trigger": True})
            stops += len([o for o in rest or [] if isinstance(o, dict)])
            total += len(await client.fetch_open_orders(sym) or [])
        except Exception as exc:  # noqa: BLE001
            margins.append(f"orders({type(exc).__name__})")
    avail = "?"
    try:
        bal = await client.fetch_balance()
        info = bal.get("info") if isinstance(bal, dict) and isinstance(bal.get("info"), dict) else {}
        avail = info.get("availableBalance") or (bal.get("USDT") or {}).get("free") or (bal.get("free") or {}).get("USDT") or "?"
    except Exception as exc:  # noqa: BLE001
        avail = f"unreadable({type(exc).__name__})"
    report.add(label, f"margin [{', '.join(margins)}]; available balance {avail}; resting stops {stops}; resting regular orders {total}; {headers_text(client)}")


async def run_check(client, build_venue, pairs: list[str], report: Report, *, partial: bool = False, confirm=None) -> bool:
    """The whole check against `client` (a demo client). `build_venue(pair)` returns a prepared-able bot venue for that pair. True when it finished and left nothing behind."""
    from mba_bot import exchange

    venues = {p: build_venue(p) for p in pairs}
    symbols = [exchange.exchange_symbol(p, "futures") for p in pairs]
    mine: list[tuple[str, str]] = []   # (symbol, client id) of every order this script placed
    opened: dict[str, float] = {}
    attempted: dict[str, float] = {}   # pairs where this script sent an entry (even if the answer was lost): only these are ever closed by the cleanup, and never more than the script's own quantity
    try:
        for p, v in venues.items():
            await v.prepare()
        mode = await client.fetch_position_mode(symbols[0])
        if isinstance(mode, dict) and mode.get("hedged"):
            report.add("start", "ABORTED: the account is in hedge mode; the bot supports one-way mode only. Nothing was sent.")
            return False
        plan = {}
        for p, v in venues.items():
            if abs(await v.signed_position()) > 0:
                report.add("start", f"ABORTED: there is already a position on {p}. Nothing was sent.")
                return False
            if await client.fetch_open_orders(v.symbol, None, None, {"trigger": True}) or await client.fetch_open_orders(v.symbol):
                report.add("start", f"ABORTED: orders already rest on {p}. Nothing was sent.")
                return False
            rules = v._require_ready()
            price = float((await client.fetch_ticker(v.symbol))["last"])
            floor_qty = max(rules.min_qty, rules.market_min_qty, (rules.min_notional or 0.0) * 1.25 / price)
            lot = float(f"{math.ceil(floor_qty / rules.step - 1e-9) * rules.step:.12g}")
            plan[p] = (lot, price)
        first = pairs[0]
        text = "; ".join(f"{p}: {(2 * lot if (partial and p == first) else lot):g} at about {price:g}" for p, (lot, price) in plan.items())
        report.add("plan", f"isolated margin, one LONG per pair with a closePosition stop at 3 percent below{', one reduceOnly partial on ' + first if partial else ''}: {text}; everything is closed and cancelled at the end")
        if confirm is not None and not confirm(plan):
            report.add("start", "stopped by you before any order")
            return False
        await snapshot(client, symbols, "0 before anything", report)

        for n, p in enumerate(pairs, start=1):
            v = venues[p]
            lot, price = plan[p]
            qty = float(f"{2 * lot if (partial and p == first) else lot:.12g}")
            try:
                await client.set_margin_mode("isolated", v.symbol)
                report.add(f"{n}a {p} set isolated", "done")
            except Exception as exc:  # noqa: BLE001
                text_ = _describe(exc)
                report.add(f"{n}a {p} set isolated", "already isolated (Binance: no change needed)" if "-4046" in text_ else text_)
            oid = _cid(f"o{n}")
            mine.append((v.symbol, oid))
            attempted[p] = qty
            try:
                await client.create_order(v.symbol, "market", "buy", qty, None, {"clientOrderId": oid})
                opened[p] = qty
                report.add(f"{n}b {p} open long {qty:g}", f"position {abs(await v.signed_position()):g}")
            except Exception as exc:  # noqa: BLE001
                report.add(f"{n}b {p} open long {qty:g}", _describe(exc))
                continue
            sid = _cid(f"s{n}")
            mine.append((v.symbol, sid))
            try:
                stop = v.round_stop(price * 0.97, side="long")
                await v.protection_precheck(side="long", stop_price=stop)
                placed = await v.place_protection(side="long", quantity=qty, stop_price=stop, client_id=sid, entry_price=price)
                seen = await v.get_protection(kind=placed.kind, client_id=sid)
                report.add(f"{n}c {p} closePosition stop {stop:g}", f"kind {placed.kind}; read back {'resting' if (seen is not None and seen.is_resting) else 'NOT resting'}")
            except Exception as exc:  # noqa: BLE001
                report.add(f"{n}c {p} closePosition stop", _describe(exc))
            await snapshot(client, symbols, f"{n} after {p}", report)

        if partial and first in opened:
            v = venues[first]
            lot = plan[first][0]
            pid = _cid("part")
            mine.append((v.symbol, pid))
            try:
                await client.create_order(v.symbol, "market", "sell", lot, None, {"reduceOnly": True, "clientOrderId": pid})
                await asyncio.sleep(1.0)
                report.add(f"P {first} partial reduceOnly {lot:g}", f"position {abs(await v.signed_position()):g}")
            except Exception as exc:  # noqa: BLE001
                report.add(f"P {first} partial reduceOnly", _describe(exc))
            await snapshot(client, symbols, "P after the partial (is the stop still resting?)", report)
    except Exception as exc:  # noqa: BLE001
        report.add("ERROR", f"the check stopped early: {type(exc).__name__}; cleaning up")
    finally:
        for sym, cid in mine:
            try:
                await client.cancel_order(cid, sym, {"clientOrderId": cid, "trigger": True})
            except Exception:  # noqa: BLE001
                pass
        for p, v in venues.items():
            if p not in attempted:
                continue   # nothing was sent for this pair: whatever is on it is not this script's and is never touched
            try:
                left = min(abs(await v.signed_position()), attempted[p])
                if left > 0:
                    await client.create_order(v.symbol, "market", "sell", left, None, {"reduceOnly": True, "clientOrderId": _cid(f"c{pairs.index(p)}")})
            except Exception as exc:  # noqa: BLE001
                report.add(f"CLEANUP {p}", f"could not close the position: {type(exc).__name__}; close it in the Demo Trading app")
        await asyncio.sleep(1.0)
    clean = True
    try:
        for p, v in venues.items():
            flat = abs(await v.signed_position()) == 0
            rest = len(await client.fetch_open_orders(v.symbol, None, None, {"trigger": True}) or []) + len(await client.fetch_open_orders(v.symbol) or [])
            report.add(f"final {p}", f"position {'flat' if flat else 'NOT FLAT'}; orders resting {rest}")
            clean = clean and flat and rest == 0
    except Exception as exc:  # noqa: BLE001
        report.add("final", f"could not read the final state ({type(exc).__name__}); check the Demo Trading app")
        clean = False
    return clean


async def _main(args) -> int:
    from mba_bot import exchange, log_safety, venue as venue_mod

    pairs = parse_pairs(args.pairs)
    log_safety.quiet_http_client_logs()
    print("This checks Binance Futures DEMO TRADING only. Use demo keys; real keys do not work there and are never used here.")
    key = getpass.getpass("Demo API key (hidden): ").strip()
    secret = getpass.getpass("Demo API secret (hidden): ").strip()
    if not key or not secret:
        print("No key entered. Nothing was done.")
        return 2
    client = exchange.build_exchange_client(exchange="binance", market_type="futures", api_key=key, api_secret=secret, sandbox=True)
    del key, secret
    report = Report()

    def build(pair):
        return venue_mod.build_venue(client, market_type="futures", pair=pair, entries_allowed=True)

    def confirm(plan):
        print("\nI am about to place real orders on the DEMO system: " + ", ".join(f"{p} {lot:g}" for p, (lot, _) in plan.items()))
        return input("Type yes to go on: ").strip().lower() == "yes"

    try:
        ok = await run_check(client, build, pairs, report, partial=args.partial, confirm=confirm)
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
    ap = argparse.ArgumentParser(description="Binance Futures Demo Trading check of several isolated positions with resting stops. Keys are typed at a hidden prompt.")
    ap.add_argument("--pairs", default=",".join(DEFAULT_PAIRS), help="1 to 3 different pairs of the service (default BTC/USDT,ETH/USDT,BNB/USDT)")
    ap.add_argument("--partial", action="store_true", help="also close half of the first position with one reduceOnly order and read the stop back")
    ap.add_argument("--out", default=None, help="also write the report to this file")
    return asyncio.run(_main(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
