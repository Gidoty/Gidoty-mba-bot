#!/usr/bin/env python3
"""Owner-run check on Binance Futures DEMO TRADING (the testnet) ONLY: what state does Binance report for a stop and a take-profit order AFTER one of them fired and the position is flat?

Why it exists (docs/safety/exchange_take_profit_demo_plan.md, section 9): the bot labels a close `take_profit_market` only when `venue.get_protection` returns the state `filled` or `triggered` for the target
(exchange_target.reason_when_flat), and `exchange_stop_triggered` only when the stop reads `filled` or `triggered` (lifecycle.py, reconcile_trade). Nothing in the repository shows what Binance's algo-order query returns
after a conditional order fires and Binance removes the other closePosition order. If it returns canceled, expired, finished or "not found", the close is booked `externally_closed` and the fresh-signal rule does not apply.

    export DEMO_API_KEY=...        # a Binance Futures DEMO key, typed or pasted by you in your own shell
    export DEMO_API_SECRET=...
    python ops/testnet/check_exchange_target_states.py [--symbol BNB/USDT] [--out report.txt] [--near 0.0004] [--wait 180] [--case target|stop|both]

Same safety as check_exchange_take_profit.py: the keys are read ONLY from those two environment variables, never from arguments or files, never printed, logged or written to the report. The client comes from the bot's own
`exchange.build_exchange_client(..., sandbox=True)`, which proves from the effective URL table that it routes ONLY to Binance Demo Trading. It refuses to start unless the symbol is flat with NO open order (plain or
conditional), uses the minimum size, stops on the first unexpected result, cleans up (cancels what it placed, closes what it opened) and prints a plain results table.

Two cases, one minimum position each, orders placed through the bot's own venue methods with the bot's own client-id format:
  case 1: the TARGET fires (the target rests a few ticks above the price, the stop far below).
  case 2: the STOP fires (the stop rests a few ticks below the price, the target far above).
After the position is flat, for each case it prints:
  * which order filled and how that was decided (the closing fill's price against the two trigger prices; the fills come from the account's trade history through the bot's own `venue.realized_exit`);
  * the target and the stop as the BOT reads them: `venue.get_protection` -> state, filled, average (or "not found");
  * the same two orders read RAW through the client (`fetch_order` with the algo-order route the bot uses): the raw status field and the raw `info` of the answer, so the mapping from Binance's status to the bot's state is visible;
  * what the bot's reason logic returns for the case (`exchange_target.reason_when_flat` for the target; the stop rule of lifecycle.reconcile_trade for the stop) and what the bot SHOULD have returned.
It says plainly when a final state is not `filled` or `triggered`. It changes no bot logic.
Nothing here proves behaviour on the live system: the demo may differ from production.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_exchange_take_profit import KEY_VAR, SECRET_VAR, Report, Unexpected, _describe  # noqa: E402  (reused unchanged: the same report, the same stop rule, the same key variables)

FILLED_STATES = ("filled", "triggered")


async def read_mark(client, symbol: str) -> tuple[float | None, str]:
    """The mark price from the exchange (ccxt `fetch_mark_price`, a read-only public call; the bot itself never makes it). Never raises: (None, why) when it cannot be read, so the check carries on on the last price alone."""
    try:
        t = await client.fetch_mark_price(symbol)
        raw = t.get("markPrice") if isinstance(t, dict) else None
        if raw is None and isinstance(t, dict) and isinstance(t.get("info"), dict):
            raw = t["info"].get("markPrice")
        v = float(raw)
        if not math.isfinite(v) or v <= 0:
            raise ValueError("not a price")
        return v, str(v)
    except Exception as exc:  # noqa: BLE001
        return None, f"unreadable ({type(exc).__name__})"


def stop_basis(last: float, mark: float | None, *, side: str = "long") -> tuple[float, str]:
    """The price the STOP trigger is placed relative to. The stop's workingType is MARK_PRICE, so Binance may compare its trigger with the mark price rather than the last price (a hypothesis, NOT verified on demo).
    For a long the stop goes below the LOWER of mark and last, for a short above the HIGHER, so it is on the safe side of both. The target (CONTRACT_PRICE) keeps the last price. With no mark price: the last price."""
    if mark is None:
        return last, "last (the mark price could not be read)"
    pick = min(last, mark) if side == "long" else max(last, mark)
    return pick, ("last" if pick == last and last != mark else "mark" if pick == mark and last != mark else "last and mark (equal)")


def describe_refusals(seen: list[tuple[float, str, object]]) -> str:
    """What the refused tries showed, without claiming a cause. `seen` rows are (last price, mark text, code)."""
    listing = "; ".join(f"try {i}: last {last}, mark {mark}, code {code}" for i, (last, mark, code) in enumerate(seen, 1))
    lasts = sorted({last for last, _, _ in seen})
    if len(lasts) == 1:
        moved = (f"The last price was the same on every try ({lasts[0]}), so the last price did not move between the reads and the orders. The cause is not shown by the last price. "
                 "Hypothesis, NOT verified: Binance compares a MARK_PRICE stop with the mark price, which can sit below the last price. The mark price read on each try is in the list.")
    else:
        moved = f"The last price changed between tries (from {lasts[0]} to {lasts[-1]}); the market may have moved through the trigger."
    return f"{listing}. {moved}"


@dataclass
class Options:
    near: float = 0.0004  # the firing order rests this far (fraction) from the last price
    far: float = 0.03  # the other order rests this far away
    fill_wait: float = 180.0
    recenter_every: float = 20.0
    settle: float = 3.0  # seconds after the position is flat before the orders are read
    cases: tuple = ("target", "stop")  # which cases run; --case stop runs the stop case alone


def _jsonable(v):
    try:
        return json.loads(json.dumps(v, default=str))
    except Exception:  # noqa: BLE001
        return str(v)


def _short(v, limit: int = 600) -> str:
    s = json.dumps(_jsonable(v), sort_keys=True)
    return s if len(s) <= limit else s[:limit] + "...(cut)"


async def raw_read(client, symbol: str, cid: str) -> dict:
    """The order exactly as the bot's get_protection first asks for it (fetch_order, algo route), but WITHOUT the bot's mapping, so the raw status is visible."""
    try:
        raw = await client.fetch_order(cid, symbol, {"trigger": True, "clientAlgoId": cid})
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__, "detail": _describe(exc)}
    if not isinstance(raw, dict):
        return {"error": "unexpected shape", "detail": type(raw).__name__}
    return {"status": raw.get("status"), "filled": raw.get("filled"), "average": raw.get("average"), "info": _jsonable(raw.get("info"))}


def say_protection(p) -> str:
    if p is None:
        return "not found (get_protection returned None)"
    return f"state={p.state} filled={p.filled} average={p.average}"


def decide_filled(vwap: float | None, target_trigger: float, stop_trigger: float) -> tuple[str, str]:
    """Which order closed the position, from the closing fill's price: the nearer trigger. Both ways of being unable to tell are reported as such."""
    if vwap is None:
        return "unknown", "no closing fill was found in the trade history"
    dt, ds = abs(vwap - target_trigger), abs(vwap - stop_trigger)
    why = f"closing fill vwap {vwap} vs target trigger {target_trigger} (distance {dt:.6g}) and stop trigger {stop_trigger} (distance {ds:.6g})"
    if math.isclose(dt, ds, rel_tol=1e-9, abs_tol=1e-12):
        return "unknown", why + "; equally near"
    return ("target" if dt < ds else "stop"), why


CASES = {"target": ("target",), "stop": ("stop",), "both": ("target", "stop")}
NEAR_MIN, NEAR_MAX = 0.0002, 0.005
WAIT_MIN, WAIT_MAX = 30.0, 900.0
MIN_GAP_TICKS = 2  # a trigger is never placed closer than this to the last price: Binance refuses a trigger that is already met (-2021, -4142)


def validate_options(near: float, wait: float) -> str | None:
    """A plain message when a value is outside its range (checked before any request), else None."""
    if not (NEAR_MIN <= near <= NEAR_MAX):
        return f"--near must be between {NEAR_MIN} and {NEAR_MAX} (a fraction of the price: 0.0004 is 0.04 percent); you gave {near}. Nothing was done."
    if not (WAIT_MIN <= wait <= WAIT_MAX):
        return f"--wait must be between {WAIT_MIN:.0f} and {WAIT_MAX:.0f} seconds; you gave {wait:g}. Nothing was done."
    return None


def guard_triggers(price: float, target: float, stop: float, tick: float) -> tuple[float, float, bool]:
    """The immediate-trigger guard: the target stays at least MIN_GAP_TICKS above the last price and the stop at least MIN_GAP_TICKS below it (long position), so Binance cannot refuse either as already met.
    Returns (target, stop, changed)."""
    gap = MIN_GAP_TICKS * tick
    t = max(target, price + gap)
    st = min(stop, price - gap)
    return t, st, (t != target or st != stop)


IMMEDIATE_TRIES = 3  # a trigger Binance refuses as already met (-2021, -4142) is placed again, from a fresh price, this many times in all


def is_immediate_refusal(exc: BaseException) -> bool:
    """True when Binance (or the bot's own fallback after it) refused a trigger because the price had already passed it: code -2021 or -4142, or its text."""
    text = (str(exc) + " " + str(getattr(exc, "protection_diag", ""))).lower()
    return type(exc).__name__ == "OrderImmediatelyFillable" or "-2021" in text or "-4142" in text or "immediately trigger" in text


def stop_reason(stop_prot) -> str:
    """The stop rule of lifecycle.reconcile_trade (lifecycle.py, the `position == 0` branch): the stop fired when its state is filled or triggered."""
    fired = stop_prot is not None and stop_prot.state in FILLED_STATES
    return "exchange_stop_triggered" if fired else "externally_closed"


class Check:
    def __init__(self, client, venue, report: Report, opts: Options, sleep):
        self.client, self.venue, self.report, self.opts, self.sleep = client, venue, report, opts, sleep
        self.symbol = venue.symbol
        self.qty = 0.0
        self.opened = False
        self.mine: list[str] = []
        self.results: dict[str, dict] = {}
        self.widened_noted = False
        self.mismatch_free = True

    async def last(self) -> float:
        return float((await self.client.fetch_ticker(self.symbol))["last"])

    async def position(self) -> float:
        return abs(await self.venue.signed_position())

    async def start(self) -> float:
        await self.venue.prepare()
        rules = self.venue._require_ready()
        mode = await self.client.fetch_position_mode(self.symbol)
        if isinstance(mode, dict) and mode.get("hedged"):
            self.report.stop("start", "the account is in hedge mode; the bot supports one-way mode only. Nothing was sent.")
        if await self.position() > 0:
            self.report.stop("start", "there is already a position on this symbol. Nothing was sent.")
        plain = await self.client.fetch_open_orders(self.symbol)
        cond = await self.client.fetch_open_orders(self.symbol, None, None, {"trigger": True})
        if plain or cond:
            self.report.stop("start", f"{len(plain or [])} open order(s) and {len(cond or [])} conditional order(s) are on this symbol. Cancel them first. Nothing was sent.")
        price = await self.last()
        floor_qty = max(rules.min_qty, rules.market_min_qty, (rules.min_notional or 0.0) * 1.25 / price)
        self.qty = float(f"{math.ceil(floor_qty / rules.step - 1e-9) * rules.step:.12g}")
        self.report.add("start", "info", f"flat, one-way mode, no open orders; {self.symbol} at about {price}; minimum position {self.qty}")
        return price

    async def place_one(self, trade, role: str, which: str, label: str) -> tuple[str, float]:
        """ONE trigger (role "stop" or "target"), placed on the correct side of a price read IMMEDIATELY before the call. A refusal as already met (-2021, -4142) re-reads the price and tries again, three tries in all; after that
        the case is INCONCLUSIVE (the three prices and codes are reported) and the run stops and cleans up. Orders go through the bot's own venue methods with the bot's own client-id format."""
        from mba_bot import exchange_target as et
        from mba_bot import lifecycle
        from mba_bot import venue as venue_mod

        o = self.opts
        tick = self.venue._require_ready().tick
        seen: list[tuple[float, str, object]] = []
        for n in range(1, IMMEDIATE_TRIES + 1):
            price = await self.last()  # fresh: read right before this placement
            mark, mark_text = await read_mark(self.client, self.symbol)  # read on every try, printed next to the last price
            firing = (role == which)
            if role == "target":
                basis, basis_name = price, "last"  # CONTRACT_PRICE: the last traded price
                raw = basis * (1 + (o.near if firing else o.far))
                trig, _, widened = guard_triggers(basis, raw, basis - 10 * tick, tick)
                trig = self.venue.round_target(trig, side="long")
            else:
                basis, basis_name = stop_basis(price, mark, side="long")  # MARK_PRICE stop: below the lower of mark and last
                raw = basis * (1 - (o.near if firing else o.far))
                _, trig, widened = guard_triggers(basis, basis + 10 * tick, raw, tick)
                trig = self.venue.round_stop(trig, side="long")
            self.report.add(label, "info", f"{role} try {n}: last {price}, mark {mark_text}; trigger {trig} placed relative to {basis_name} {basis}")
            if widened and not self.widened_noted:
                self.widened_noted = True
                self.report.add(label, "info", f"a trigger was moved to {MIN_GAP_TICKS} ticks from its reference price {basis} so Binance cannot refuse it as already met")
            if role == "stop":
                trade.stop_attempt += 1  # a cancelled or refused id is never reused
                cid = lifecycle.client_id(trade, "stop", trade.stop_attempt)
            else:
                trade.target_seq += 1
                cid = lifecycle.client_id(trade, "target", trade.target_seq)
            self.mine.append(cid)
            try:
                if role == "stop":
                    await self.venue.place_protection(side="long", quantity=self.qty, stop_price=trig, client_id=cid)
                else:
                    await self.venue.place_take_profit(side="long", trigger_price=trig, client_id=cid, working_type=et.WORKING_TYPE)
            except Exception as exc:  # noqa: BLE001
                if not is_immediate_refusal(exc):
                    raise
                self.mine.remove(cid)
                seen.append((price, mark_text, venue_mod.exchange_error_info(exc).get("code")))
                continue
            return cid, trig
        self.report.add(label, "INCONCLUSIVE", f"Binance refused the {role} trigger as already met {IMMEDIATE_TRIES} times in a row, each time from a fresh price. {describe_refusals(seen)} Run it again with a larger --near, or when the market is calmer. "
                        "Nothing is wrong with the design from this.")
        raise Unexpected(label)

    async def place_pair(self, trade, which: str, label: str) -> tuple[str, str, float, float]:
        stop_cid, s_trig = await self.place_one(trade, "stop", which, label)
        tgt_cid, t_trig = await self.place_one(trade, "target", which, label)
        return stop_cid, tgt_cid, s_trig, t_trig

    async def cancel_mine(self) -> None:
        for cid in list(self.mine):
            try:
                await self.client.cancel_order(cid, self.symbol, {"clientOrderId": cid, "trigger": True})
            except Exception:  # noqa: BLE001
                pass
        self.mine.clear()

    async def hand_close(self, tag: str) -> None:
        if not self.opened:
            return
        left = await self.position()
        if left > 0:
            await self.client.create_order(self.symbol, "market", "sell", left, None, {"reduceOnly": True, "clientOrderId": f"chkst-{tag}-{uuid.uuid4().hex[:12]}"})
            await self.sleep(2.0)
        self.opened = False

    async def run_case(self, which: str) -> None:
        """which is "target" or "stop": the order that is placed a few ticks from the price."""
        from mba_bot import exchange_target as et
        from mba_bot import venue as venue_mod

        o = self.opts
        label = f"case {1 if which == 'target' else 2} ({which} fires)"
        trade = SimpleNamespace(id=str(uuid.uuid4()), side="long", stop_attempt=0, target_seq=0, target_price=None, stop_loss_price=None)
        await self.client.create_order(self.symbol, "market", "buy", self.qty, None, {"clientOrderId": f"chkst-open-{uuid.uuid4().hex[:12]}"})
        self.opened = True
        if await self.position() <= 0:
            self.report.stop(f"{label}: open", "the market order left no position")
        entry_price = await self.last()
        t0 = time.time()
        last_center = -1e9
        placed: tuple[str, str, float, float] | None = None
        shown = False
        while time.time() - t0 < o.fill_wait:
            if await self.position() == 0:
                break
            if time.time() - last_center >= o.recenter_every:
                await self.cancel_mine()
                placed = await self.place_pair(trade, which, label)
                trade.target_price = placed[3]
                trade.stop_loss_price = placed[2]
                if not shown:
                    shown = True
                    await self.show_resting(trade, placed, label, which)
                last_center = time.time()
            await self.sleep(2.0)
        if await self.position() != 0 or placed is None:
            self.report.add(label, "INCONCLUSIVE", f"neither trigger was reached in {o.fill_wait:.0f} s; run it again. Nothing is wrong with the design from this.")
            raise Unexpected(label)
        stop_cid, tgt_cid, s_trig, t_trig = placed
        await self.sleep(o.settle)
        fills = await self.venue.realized_exit(side="long", since_ms=int(t0 * 1000) - 5000, max_quantity=self.qty)
        vwap = fills[1] if fills else None
        filled_which, how = decide_filled(vwap, t_trig, s_trig)
        tgt_prot = await self.venue.get_protection(kind=venue_mod.KIND_FUTURES_TARGET, client_id=tgt_cid)
        stop_prot = await self.venue.get_protection(kind=None, client_id=stop_cid)
        tgt_raw = await raw_read(self.client, self.symbol, tgt_cid)
        stop_raw = await raw_read(self.client, self.symbol, stop_cid)
        ctx = SimpleNamespace(venue=self.venue)
        stop_fired = stop_prot is not None and stop_prot.state in FILLED_STATES
        reason_t = await et.reason_when_flat(ctx, trade, stop_fired=stop_fired)
        bot_reason = reason_t or stop_reason(stop_prot)
        should = "take_profit_market" if filled_which == "target" else "exchange_stop_triggered" if filled_which == "stop" else "(cannot tell)"
        ok = bot_reason == should
        resting = await self._resting_ids()
        self.results[which] = {"filled": filled_which, "bot_reason": bot_reason, "should": should, "mismatch_free": self.mismatch_free, "target_state": tgt_prot.state if tgt_prot else None, "stop_state": stop_prot.state if stop_prot else None}
        self.report.add(f"{label}: which order filled", "info", f"{filled_which}. Decided from: {how}. Entry about {entry_price}.")
        self.report.add(f"{label}: target as the bot reads it", "info", say_protection(tgt_prot))
        self.report.add(f"{label}: stop as the bot reads it", "info", say_protection(stop_prot))
        self.report.add(f"{label}: target raw", "info", f"status={tgt_raw.get('status')!r} error={tgt_raw.get('error')!r} filled={tgt_raw.get('filled')} average={tgt_raw.get('average')} info={_short(tgt_raw.get('info') or tgt_raw.get('detail'))}")
        self.report.add(f"{label}: stop raw", "info", f"status={stop_raw.get('status')!r} error={stop_raw.get('error')!r} filled={stop_raw.get('filled')} average={stop_raw.get('average')} info={_short(stop_raw.get('info') or stop_raw.get('detail'))}")
        self.report.add(f"{label}: still resting afterwards", "info", ", ".join(resting) if resting else "nothing of this check rests")
        self.report.add(f"{label}: the bot's reason logic", "PASS" if ok else "FAIL", f"returns {bot_reason}; the evidence says {should}")
        if not ok:
            fired_state = tgt_prot.state if (filled_which == "target" and tgt_prot) else stop_prot.state if (filled_which == "stop" and stop_prot) else "not found"
            self.report.add(
                f"{label}: PROPOSED FIX", "FAIL",
                f"the order that fired reads as '{fired_state}', not filled or triggered, so the bot would book '{bot_reason}'. Do not rely on get_protection's state alone. Decide the reason from the closing fill (price against the two trigger prices, as above), "
                "or from the raw status shown above if it separates fired from removed. See the plan, section 9, for the proposed card.",
            )
        await self.cancel_mine()
        await self.hand_close(f"c{which}")

    async def show_resting(self, trade, placed, label: str, which: str) -> None:
        """Right after both orders are placed, before the position closes: the RAW resting orders from fetch_open_orders (nothing cut), what the bot's list_open_conditional_bot_orders makes of them, and what
        target_mismatches and stop_mismatches say. Binance reports reduceOnly=true on closePosition orders that finished; this shows whether it does so on RESTING ones, and whether the bot would call a healthy order wrong."""
        from mba_bot import exchange_target as et

        stop_cid, tgt_cid, _, _ = placed
        tick = self.venue._require_ready().tick
        rows = await self.client.fetch_open_orders(self.symbol, None, None, {"trigger": True})
        mine = {str(o.get("clientOrderId")): o for o in rows or [] if isinstance(o, dict) and str(o.get("clientOrderId")) in (stop_cid, tgt_cid)}
        fields = ("orderType", "type", "side", "closePosition", "reduceOnly", "workingType", "priceProtect", "timeInForce", "triggerPrice", "stopPrice", "algoStatus", "quantity")
        for role, cid in (("stop", stop_cid), ("target", tgt_cid)):
            o = mine.get(cid)
            if o is None:
                self.report.add(f"{label}: resting {role} (raw)", "FAIL", "not in fetch_open_orders(trigger=True) right after it was placed")
                continue
            info = o.get("info") if isinstance(o.get("info"), dict) else {}
            shown = ", ".join(f"{f}={info.get(f)!r}" for f in fields if f in info)
            self.report.add(f"{label}: resting {role} (raw)", "info", f"{shown}. Whole raw info: {json.dumps(_jsonable(info), sort_keys=True)}")
        bot = {c.client_id: c for c in await self.venue.list_open_conditional_bot_orders()}
        self.mismatch_free = True
        for role, cid, fn in (("stop", stop_cid, et.stop_mismatches), ("target", tgt_cid, et.target_mismatches)):
            c = bot.get(cid)
            if c is None:
                self.report.add(f"{label}: resting {role} as the bot lists it", "FAIL", "list_open_conditional_bot_orders did not return it")
                self.mismatch_free = False
                continue
            bad = fn(c, trade, tick)
            self.report.add(f"{label}: resting {role} as the bot lists it", "info", f"order_type={c.order_type} side={c.side} trigger={c.trigger_price} close_position={c.close_position} reduce_only={c.reduce_only} working_type={c.working_type}")
            self.report.add(f"{label}: {role}_mismatches on the healthy resting order", "PASS" if not bad else "FAIL", f"{bad or 'none'}" + ("" if not bad else ": the bot would call this healthy order wrong and replace it every round"))
            if bad:
                self.mismatch_free = False

    async def _resting_ids(self) -> list[str]:
        rows = await self.client.fetch_open_orders(self.symbol, None, None, {"trigger": True})
        return [str(o.get("clientOrderId")) for o in rows or [] if isinstance(o, dict) and str(o.get("clientOrderId") or "") in set(self.mine)]


async def run_check(client, venue, report: Report, *, confirm=None, sleep=asyncio.sleep, opts: Options | None = None) -> bool:
    """Both cases against `client` (a demo client). True when both finished, the bot's reason logic agreed with the evidence in both, and nothing is left behind. Stops at the first unexpected result."""
    chk = Check(client, venue, report, opts or Options(), sleep)
    finished = False
    try:
        report.add("options", "info", f"--near {chk.opts.near:g} (triggers {chk.opts.near * 100:.3g} percent from the price), --wait {chk.opts.fill_wait:g} s per case, cases: {' and '.join(chk.opts.cases)}")
        await chk.start()
        if confirm is not None and not confirm(chk.symbol, chk.qty):
            report.add("start", "info", "stopped by you before any order")
            return False
        for which in chk.opts.cases:
            await chk.run_case(which)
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
    clean = False
    try:
        flat = await chk.position() == 0
        rest = await client.fetch_open_orders(chk.symbol, None, None, {"trigger": True})
        mine = [o for o in rest or [] if isinstance(o, dict) and str(o.get("clientOrderId") or "").startswith("mba")]
        for o in mine:  # an order of this check that still rests is cancelled by its id
            cid = str(o.get("clientOrderId"))
            try:
                await client.cancel_order(cid, chk.symbol, {"clientOrderId": cid, "trigger": True})
            except Exception:  # noqa: BLE001
                pass
        rest = await client.fetch_open_orders(chk.symbol, None, None, {"trigger": True})
        left = [str(o.get("clientOrderId")) for o in rest or [] if isinstance(o, dict) and str(o.get("clientOrderId") or "").startswith("mba")]
        report.add("final", "info", f"position {'flat' if flat else 'NOT FLAT'}; this check's conditional orders: {', '.join(left) if left else 'none'}")
        clean = flat and not left
    except Exception as exc:  # noqa: BLE001
        report.add("final", "UNEXPECTED", f"could not read the final state ({type(exc).__name__}); check the Demo Trading app")
    agreed = finished and all(r["bot_reason"] == r["should"] and r.get("mismatch_free", True) for r in chk.results.values())
    return finished and clean and agreed


async def _main(args) -> int:
    from mba_bot import exchange, log_safety
    from mba_bot import venue as venue_mod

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
        return input(f"Open two minimum positions of {qty} on {sym} on the DEMO system, one after the other? Type yes: ").strip().lower() == "yes"

    print("This checks Binance Futures DEMO TRADING only.")
    try:
        ok = await run_check(client, venue, report, confirm=confirm, opts=Options(near=args.near, fill_wait=args.wait, cases=CASES[args.case]))
    finally:
        await client.close()
    print("\n=== RESULTS (no key, no signature, no request) ===")
    print(report.table())
    print(f"\nFinished clean and the bot's reason logic matched the evidence in both cases: {'yes' if ok else 'NO: read the FAIL, UNEXPECTED or INCONCLUSIVE lines, and check the Demo Trading app'}")
    print("Reminder: the demo system may differ from production.")
    if args.out:
        Path(args.out).write_text(report.table() + "\n")
        print(f"Results written to {args.out}")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Binance Futures Demo Trading check of the final order states after a stop or a take-profit fires. Keys come from DEMO_API_KEY and DEMO_API_SECRET only.")
    ap.add_argument("--symbol", default="BNB/USDT", help="pair in the platform's style (default BNB/USDT)")
    ap.add_argument("--out", default=None, help="also write the results table to this file")
    ap.add_argument("--near", type=float, default=Options.near, help=f"how far the firing order rests from the price, as a fraction ({NEAR_MIN} to {NEAR_MAX}; default {Options.near}). A SMALLER value fires sooner: the firing trigger is re-placed every {Options.recenter_every:g} s around a fresh price, so the price only has to move that far inside {Options.recenter_every:g} s. A larger value fires later and costs more slippage.")
    ap.add_argument("--case", choices=tuple(CASES), default="both", help="which case to run: target (the target fires), stop (the stop fires) or both (default)")
    ap.add_argument("--wait", type=float, default=Options.fill_wait, help=f"seconds each case waits for a trigger ({WAIT_MIN:.0f} to {WAIT_MAX:.0f}; default {Options.fill_wait:.0f})")
    args = ap.parse_args(argv)
    problem = validate_options(args.near, args.wait)
    if problem:
        print(problem)
        return 2
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
