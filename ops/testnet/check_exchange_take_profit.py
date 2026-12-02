#!/usr/bin/env python3
"""Owner-run check on Binance Futures DEMO TRADING (the testnet) ONLY, for the exchange-held 1R take-profit (docs/safety/exchange_take_profit.md).

Run it yourself with your own DEMO keys. Claude does not run it and never sees a key.

    export DEMO_API_KEY=...        # a Binance Futures DEMO key, typed or pasted by you in your own shell
    export DEMO_API_SECRET=...
    python ops/testnet/check_exchange_take_profit.py [--symbol BTC/USDT] [--out report.txt]

The keys are read ONLY from those two environment variables. They are never taken from arguments or files, never printed, never logged and never written to the report. The client is built by the bot's own
`exchange.build_exchange_client(..., sandbox=True)`, which proves from the effective URL table that it routes ONLY to Binance Demo Trading and refuses to start otherwise.

Each step below is a question this check answers on the real demo system. Nothing here is assumed to be true; every result is read from Binance's answers.
  (a) A stop and a target, both closePosition, rest on ONE position at the same time. IF THIS FAILS THE DESIGN DOES NOT SHIP.
  (e) The working types read back (stop MARK_PRICE, target CONTRACT_PRICE). A sudden spike cannot be forced from a script: the check samples last price against mark price and says so. Spike behaviour stays UNPROVEN.
  (f) The request count, the used-weight header and the latency of the extra open-orders call (one per account every 15 seconds in the recovery loop), and any failure.
  (d) The most conditional orders one symbol accepts (the refusal code and text are recorded; the design expects -4045 and does not assume the limit).
  (c) Whether a closePosition order survives a position closed by hand, and what a newly opened position does with it.
  (b) What happens to the OTHER order when the target (or the stop) fills.
It stops on the FIRST unexpected result, cleans up what it placed, prints a plain results table and exits non-zero. One minimum-size position at a time; everything is closed and cancelled at the end, also after a failure.
Nothing here proves behaviour on the live system: the demo may differ from production. Whatever it prints is what the owner sends back.
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

PREFIX = "chktp"
KEY_VAR = "DEMO_API_KEY"
SECRET_VAR = "DEMO_API_SECRET"


def _cid(tag: str) -> str:
    return f"{PREFIX}-{tag}-{int(time.time() * 1000) % 100_000_000}"


class Unexpected(Exception):
    """The first result that does not match what the design needs. The check stops, cleans up and reports it."""


class Report:
    def __init__(self, say=print):
        self.say = say
        self.rows: list[tuple[str, str, str]] = []

    def add(self, step: str, result: str, outcome: str) -> None:
        self.rows.append((step, result, outcome))
        self.say(f"  [{result}] {step}: {outcome}")

    def table(self) -> str:
        w1 = max((len(s) for s, _, _ in self.rows), default=6)
        w2 = max((len(r) for _, r, _ in self.rows), default=6)
        return "\n".join(f"{s.ljust(w1)}  {r.ljust(w2)}  {o}" for s, r, o in self.rows)

    def stop(self, step: str, outcome: str) -> None:
        self.add(step, "UNEXPECTED", outcome)
        raise Unexpected(step)


@dataclass
class Options:
    probe_cap: int = 25  # the most probe orders placed in (d)
    rate_calls: int = 8  # open-orders calls timed in (f)
    rate_gap: float = 1.5  # seconds between those calls
    mark_samples: int = 10
    mark_gap: float = 2.0
    leftover_watch: float = 30.0  # seconds a new position is watched with a surviving order (c)
    fill_wait: float = 180.0  # seconds (b) waits for the price to reach a trigger
    recenter_every: float = 20.0
    near: float = 0.0004  # (b): triggers this far (fraction) from the last price


def _describe(exc: BaseException) -> str:
    from mba_bot import venue as venue_mod

    info = venue_mod.exchange_error_info(exc)
    return f"REFUSED class={info['error_class']} code={info['code']} message={info['msg']!r}"


def _flag(v) -> bool:
    return str(v).lower() == "true" or v is True


def _row(o: dict) -> dict:
    """One resting conditional order, read tolerantly from what ccxt returns."""
    info = o.get("info") or {}
    otype = str(info.get("orderType") or info.get("type") or o.get("type") or "").upper()
    return {
        "cid": str(o.get("clientOrderId") or info.get("clientAlgoId") or ""),
        "type": otype,
        "close": _flag(info.get("closePosition", o.get("closePosition"))),
        "reduce": _flag(info.get("reduceOnly", o.get("reduceOnly"))),
        "wt": str(info.get("workingType") or "").upper(),
        "trigger": o.get("triggerPrice") or o.get("stopPrice") or info.get("triggerPrice") or info.get("stopPrice"),
    }


async def _resting(client, symbol: str) -> list[dict]:
    rows = await client.fetch_open_orders(symbol, None, None, {"trigger": True})
    return [_row(o) for o in rows or [] if isinstance(o, dict) and str(o.get("clientOrderId") or "").startswith(PREFIX)]


def _text(rows: list[dict]) -> str:
    if not rows:
        return "nothing of this check rests"
    return "; ".join(f"{r['cid'][-14:]} {r['type'] or '?'} {'closePosition' if r['close'] else 'reduceOnly' if r['reduce'] else 'plain'} wt={r['wt'] or '?'} trigger={r['trigger']}" for r in rows)


def _used_weight(client) -> str | None:
    headers = getattr(client, "last_response_headers", None) or {}
    for k, v in headers.items():
        if "used-weight" in str(k).lower():
            return f"{k}={v}"
    return None


class Check:
    def __init__(self, client, venue, report: Report, opts: Options, sleep):
        self.client, self.venue, self.report, self.opts, self.sleep = client, venue, report, opts, sleep
        self.symbol = venue.symbol
        self.mine: list[str] = []
        self.qty = 0.0
        self.opened = False  # True only while a position THIS check opened is open: the check never closes a position it did not open

    async def last(self) -> float:
        return float((await self.client.fetch_ticker(self.symbol))["last"])

    async def position(self) -> float:
        return abs(await self.venue.signed_position())

    async def open_long(self, tag: str) -> None:
        await self.client.create_order(self.symbol, "market", "buy", self.qty, None, {"clientOrderId": _cid(tag)})
        self.opened = True

    async def hand_close(self, tag: str) -> None:
        if not self.opened:
            return
        left = await self.position()
        if left > 0:
            await self.client.create_order(self.symbol, "market", "sell", left, None, {"reduceOnly": True, "clientOrderId": _cid(tag)})
            await self.sleep(2.0)
        self.opened = False

    async def cancel_mine(self) -> None:
        for cid in list(self.mine):
            try:
                await self.client.cancel_order(cid, self.symbol, {"clientOrderId": cid, "trigger": True})
            except Exception:  # noqa: BLE001
                pass
        self.mine.clear()

    async def place_stop(self, trigger: float, tag: str = "stop") -> str:
        cid = _cid(tag)
        self.mine.append(cid)
        await self.client.create_order(self.symbol, "market", "sell", None, None, {"workingType": "MARK_PRICE", "stopLossPrice": self.venue.round_stop(trigger, side="long"), "clientOrderId": cid, "closePosition": True})
        return cid

    async def place_target(self, trigger: float, tag: str = "tgt") -> str:
        cid = _cid(tag)
        self.mine.append(cid)
        await self.client.create_order(self.symbol, "market", "sell", None, None, {"workingType": "CONTRACT_PRICE", "takeProfitPrice": self.venue.round_target(trigger, side="long"), "clientOrderId": cid, "closePosition": True})
        return cid

    # --- the steps ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------

    async def start(self) -> float:
        await self.venue.prepare()
        rules = self.venue._require_ready()
        mode = await self.client.fetch_position_mode(self.symbol)
        if isinstance(mode, dict) and mode.get("hedged"):
            self.report.stop("start", "the account is in hedge mode; the bot supports one-way mode only. Nothing was sent.")
        if await self.position() > 0:
            self.report.stop("start", "there is already a position on this symbol. Nothing was sent.")
        price = await self.last()
        floor_qty = max(rules.min_qty, rules.market_min_qty, (rules.min_notional or 0.0) * 1.25 / price)
        self.qty = float(f"{math.ceil(floor_qty / rules.step - 1e-9) * rules.step:.12g}")
        self.report.add("start", "info", f"flat, one-way mode; {self.symbol} at about {price}; minimum position {self.qty}")
        return price

    async def step_a(self, price: float) -> tuple[str, str]:
        await self.open_long("open1")
        if await self.position() <= 0:
            self.report.stop("(a) open a position", "the market order left no position")
        try:
            s = await self.place_stop(price * 0.97)
        except Exception as exc:  # noqa: BLE001
            self.report.stop("(a) stop, closePosition", _describe(exc))
        try:
            t = await self.place_target(price * 1.03)
        except Exception as exc:  # noqa: BLE001
            self.report.add("(a) stop and target coexist", "FAILED", "the target was refused while the stop rests: " + _describe(exc) + ". THE DESIGN DOES NOT SHIP.")
            raise Unexpected("(a)") from None
        rows = await _resting(self.client, self.symbol)
        both = {r["cid"] for r in rows} >= {s, t}
        if not both:
            self.report.add("(a) stop and target coexist", "FAILED", "both were accepted but not both are listed: " + _text(rows) + ". THE DESIGN DOES NOT SHIP.")
            raise Unexpected("(a)")
        self.report.add("(a) stop and target coexist", "PASS", "both closePosition orders rest on one position: " + _text(rows))
        return s, t

    async def step_e(self, s: str, t: str) -> None:
        rows = {r["cid"]: r for r in await _resting(self.client, self.symbol)}
        if rows[s]["wt"] != "MARK_PRICE" or rows[t]["wt"] != "CONTRACT_PRICE":
            self.report.stop("(e) working types read back", f"stop {rows[s]['wt'] or '?'}, target {rows[t]['wt'] or '?'}; expected MARK_PRICE and CONTRACT_PRICE")
        self.report.add("(e) working types read back", "PASS", "stop MARK_PRICE, target CONTRACT_PRICE")
        gaps = []
        try:
            for _ in range(self.opts.mark_samples):
                last = await self.last()
                mark = float((await self.client.fetch_mark_price(self.symbol))["markPrice"])
                gaps.append(abs(last - mark) / mark * 1e4)
                await self.sleep(self.opts.mark_gap)
        except Exception as exc:  # noqa: BLE001
            self.report.add("(e) last price against mark price", "info", f"could not sample ({type(exc).__name__})")
            gaps = []
        if gaps:
            self.report.add("(e) last price against mark price", "info", f"{len(gaps)} samples, largest gap {max(gaps):.2f} basis points. A sudden spike cannot be forced from a script: how CONTRACT_PRICE reacts to one is UNPROVEN and stays 'must be proven on demo' (watch the first real runs).")

    async def step_f(self) -> None:
        fails, ms, weights = 0, [], []
        names = set()
        for _ in range(self.opts.rate_calls):
            before = _used_weight(self.client)
            t0 = time.perf_counter()
            try:
                await self.client.fetch_open_orders(self.symbol, None, None, {"trigger": True})
            except Exception:  # noqa: BLE001
                fails += 1
            ms.append((time.perf_counter() - t0) * 1000)
            after = _used_weight(self.client)
            if before and after:
                names.add(after.split("=")[0])
                try:
                    weights.append(int(after.split("=")[1]) - int(before.split("=")[1]))
                except ValueError:
                    pass
            await self.sleep(self.opts.rate_gap)
        n = self.opts.rate_calls
        w = f"used-weight change per call (header {', '.join(sorted(names))}): min {min(weights)}, max {max(weights)}" if weights else "no used-weight header was readable, so the weight could NOT be measured"
        res = "PASS" if fails == 0 and weights else "INCOMPLETE"
        self.report.add("(f) extra open-orders call", res, f"{n} calls, {fails} failed; latency ms: median {sorted(ms)[len(ms) // 2]:.0f}, max {max(ms):.0f}; {w}. One call per account every 15 s is {4 * 60} calls an hour per account.")
        if fails:
            self.report.stop("(f) failures", f"{fails} of {n} open-orders calls failed")

    async def step_d(self, price: float) -> None:
        accepted, refusal = 0, None
        for i in range(self.opts.probe_cap):
            cid = _cid(f"pr{i}")
            self.mine.append(cid)
            trig = self.venue.round_stop(price * (0.90 - 0.001 * i), side="long")
            try:
                await self.client.create_order(self.symbol, "market", "sell", self.qty, None, {"workingType": "MARK_PRICE", "stopLossPrice": trig, "clientOrderId": cid, "reduceOnly": True})
                accepted += 1
            except Exception as exc:  # noqa: BLE001
                refusal = _describe(exc)
                break
        if refusal:
            self.report.add("(d) conditional order limit per symbol", "info", f"{accepted} probe orders accepted on top of the stop and target, then {refusal}")
        else:
            self.report.add("(d) conditional order limit per symbol", "info", f"{accepted} probe orders accepted and the probe cap ({self.opts.probe_cap}) was reached without a refusal: the limit is higher than the cap")

    async def step_c(self, price: float) -> None:
        """A closePosition order, a position closed by hand, then a new position."""
        rows = await _resting(self.client, self.symbol)
        await self.hand_close("hand1")
        left = await _resting(self.client, self.symbol)
        survived = [r for r in left if r["close"]]
        self.report.add("(c) closePosition order after a hand close", "info", f"before: {len(rows)} of this check's orders; after the position closed: {'SURVIVED: ' + _text(survived) if survived else 'none of the closePosition orders remain (Binance removed them)'}")
        if not survived:
            return
        await self.open_long("open2")
        t0 = time.time()
        closed = False
        while time.time() - t0 < self.opts.leftover_watch:
            await self.sleep(2.0)
            if await self.position() == 0:
                closed = True
                break
        last = await self.last()
        self.report.add("(c) a NEW position while the leftover rests", "info", ("the new position was CLOSED by the leftover" if closed else f"the new position stayed open for {self.opts.leftover_watch:.0f} s (last {last}); the leftover trigger was not crossed, so what it does when crossed is UNPROVEN"))
        await self.cancel_mine()
        await self.hand_close("hand2")

    async def step_b(self) -> None:
        o = self.opts
        await self.cancel_mine()
        if await self.position() == 0:
            await self.open_long("open3")
        t0 = time.time()
        last_center = 0.0
        s = t = None
        while time.time() - t0 < o.fill_wait:
            if await self.position() == 0:
                break
            if time.time() - last_center >= o.recenter_every:
                await self.cancel_mine()
                price = await self.last()
                s = await self.place_stop(price * (1 - o.near), "stopb")
                t = await self.place_target(price * (1 + o.near), "tgtb")
                last_center = time.time()
            await self.sleep(2.0)
        if await self.position() != 0:
            self.report.add("(b) one fills", "INCONCLUSIVE", f"neither trigger was reached in {o.fill_wait:.0f} s; run it again. Nothing is wrong with the design from this.")
            raise Unexpected("(b)")
        await self.sleep(2.0)
        left = await _resting(self.client, self.symbol)
        which = "the target" if (t and t not in {r['cid'] for r in left}) and (s and s in {r['cid'] for r in left}) else "the stop" if (s and s not in {r['cid'] for r in left}) and (t and t in {r['cid'] for r in left}) else "one of them (or both)"
        self.report.add("(b) one fills", "info", f"the position closed; {which} filled; still resting afterwards: {_text(left)}. If an order still rests, Binance does NOT remove the other one: the design's cancel-on-sight and read-back rules are what removes it.")


async def run_check(client, venue, report: Report, *, confirm=None, sleep=asyncio.sleep, opts: Options | None = None) -> bool:
    """The whole check against `client` (a demo client). True when it finished and left nothing behind. Stops at the first unexpected result."""
    chk = Check(client, venue, report, opts or Options(), sleep)
    finished = False
    try:
        price = await chk.start()
        if confirm is not None and not confirm(chk.symbol, chk.qty):
            report.add("start", "info", "stopped by you before any order")
            return False
        s, t = await chk.step_a(price)
        await chk.step_e(s, t)
        await chk.step_f()
        await chk.step_d(price)
        await chk.step_c(price)
        await chk.step_b()
        finished = True
    except Unexpected:
        pass
    except Exception as exc:  # noqa: BLE001
        report.add("ERROR", "UNEXPECTED", f"the check stopped early: {type(exc).__name__}; cleaning up")
    finally:
        await chk.cancel_mine()
        try:
            await chk.hand_close("final")
        except Exception as exc:  # noqa: BLE001
            report.add("CLEANUP", "UNEXPECTED", f"could not close the position: {type(exc).__name__}; close it in the Demo Trading app")
        try:
            for r in await _resting(client, chk.symbol):  # anything of this check still resting is cancelled by its id
                try:
                    await client.cancel_order(r["cid"], chk.symbol, {"clientOrderId": r["cid"], "trigger": True})
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
    clean = False
    try:
        flat = await chk.position() == 0
        rest = await _resting(client, chk.symbol)
        report.add("final", "info", f"position {'flat' if flat else 'NOT FLAT'}; this check's conditional orders: {_text(rest)}")
        clean = flat and not rest
    except Exception as exc:  # noqa: BLE001
        report.add("final", "UNEXPECTED", f"could not read the final state ({type(exc).__name__}); check the Demo Trading app")
    return finished and clean


async def _main(args) -> int:
    from mba_bot import exchange, log_safety, venue as venue_mod

    log_safety.quiet_http_client_logs()
    key, secret = os.environ.get(KEY_VAR, "").strip(), os.environ.get(SECRET_VAR, "").strip()
    if not key or not secret:
        print(f"Set {KEY_VAR} and {SECRET_VAR} in your shell (Binance Futures DEMO keys) and run again. Nothing was done.")
        return 2
    client = exchange.build_exchange_client(exchange="binance", market_type="futures", api_key=key, api_secret=secret, sandbox=True)
    del key, secret
    venue = venue_mod.build_venue(client, market_type="futures", pair=args.symbol, entries_allowed=True)
    report = Report()

    def confirm(sym, qty):
        return input(f"Open minimum positions of {qty} on {sym} on the DEMO system now? Type yes: ").strip().lower() == "yes"

    print("This checks Binance Futures DEMO TRADING only.")
    try:
        ok = await run_check(client, venue, report, confirm=confirm)
    finally:
        await client.close()
    print("\n=== RESULTS (no key, no signature, no request) ===")
    print(report.table())
    print(f"\nFinished clean and every step answered: {'yes' if ok else 'NO: read the UNEXPECTED, FAILED or INCOMPLETE line, and check the Demo Trading app'}")
    print("Reminder: the demo system may differ from production. Spike behaviour of CONTRACT_PRICE stays unproven until it is seen in real demo runs.")
    if args.out:
        Path(args.out).write_text(report.table() + "\n")
        print(f"Results written to {args.out}")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Binance Futures Demo Trading check of the exchange-held take-profit. Keys come from DEMO_API_KEY and DEMO_API_SECRET only.")
    ap.add_argument("--symbol", default="BTC/USDT", help="pair in the platform's style (default BTC/USDT)")
    ap.add_argument("--out", default=None, help="also write the results table to this file")
    return asyncio.run(_main(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
