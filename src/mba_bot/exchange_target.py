"""The exchange-held 1R take-profit (docs/safety/exchange_take_profit.md, design docs/safety/resting_take_profit_design.md revision 2).

A conditional TAKE_PROFIT_MARKET order with closePosition=true (no quantity, no reduceOnly), placed only AFTER the protective stop is confirmed, at entry plus R (long) or entry minus R (short), R = |entry - initial stop|.
Binance holds it and sends a market order when the trigger is reached. The same code path serves every account: no account, owner or symbol is named anywhere in this module. OFF by default (EXCHANGE_TAKE_PROFIT).

What lives here: the setting gate and its refusal table, the plan written when a trade opens, the every-round invariant check (the stop exists and matches, the target exists and matches, leftovers are cancelled), the placement
failure rule (three tries, then the trade keeps its stop and the owner is alerted), the immediate-trigger rule (a target that would trigger at once closes the position through the exit path instead), the accounting reason of a
fill, and the rule that a take-profit close needs a fresh strategy signal before the next entry. `lifecycle.execute_exit` is NOT changed: the stop-cancelled-before-close finding stays a separate card.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import multi_trade, rsi_mr, take_profit, venue as venue_mod
from .config import Settings
from .models import (
    NON_TERMINAL_TRADE_STATUSES,
    PROTECTION_PROTECTED,
    TRADE_CLOSED,
    TRADE_OPEN,
    Trade,
)

logger = logging.getLogger(__name__)

# Close reasons (Trade.close_reason).
REASON_TARGET = "take_profit_market"  # Binance triggered the target
REASON_IMMEDIATE = "take_profit_immediate"  # the price was already at or beyond the target: closed through the exit path
TARGET_REASONS = (REASON_TARGET, REASON_IMMEDIATE)

# Trade.target_state
STATE_PLANNED = "planned"
STATE_ACTIVE = "active"
STATE_UNAVAILABLE = "take_profit_unavailable"  # three failed tries: the stop stays, the owner was alerted, no more tries

TARGET_R = 1.0  # the target distance in R; fixed by the design
WORKING_TYPE = "CONTRACT_PRICE"  # the owner's decision (2 Dec 2026): the target on the last price, the stop stays on MARK_PRICE
MAX_PLACE_TRIES = 3  # one try per round
LEFTOVER_SWEEP_MINUTES = 10  # a trade that owned a target is still swept for leftovers this long after it closed
UNREADABLE_ROUNDS_BEFORE_ALERT = 2

CODE_IMMEDIATE = (-2021, -4142)  # "Order would immediately trigger" / "REJECT: take profit or stop order will be triggered immediately" (Binance error list)
CODE_SLOT_LIMIT = -4045  # "Reach max stop order limit"
CODE_COEXIST = -4130  # "An open stop or take profit order with GTE and closePosition in the direction is existing."
_IMMEDIATE_TEXT = re.compile(r"immediately trigger|triggered immediately", re.I)

_UNREADABLE: dict[str, int] = {}
_REFUSAL_LOGGED: set[str] = set()


# --- the setting and its refusal table (design section 12) -------------------------------------------------------------------------------------------------------------------------------------------------------


REFUSE_FIVE_STEP = "polled_five_step_ladder"
REFUSE_FULL_CLOSE = "polled_full_close_1r"
REFUSE_LAYER_ON = "polled_layer_on"


def conflict_code(settings: Settings) -> str | None:
    """The refusal table (design section 12). OFF (the default): never a conflict, today's behaviour with any preset. ON with the polled take-profit layer OFF (TAKE_PROFIT_MODE=off): allowed, only the target manages the
    exit. ON with the layer on: refused, because the ladder sends partial reduce-only orders and a closePosition order would close what the ladder manages (example_five_step), because the full_close_1r preset and the
    target both aim at a full close at 1R and would race, and because any other preset on a running layer is the same conflict. Never changes a setting."""
    if not getattr(settings, "exchange_take_profit", False):
        return None
    if getattr(settings, "take_profit_mode", "off") == "off":
        return None
    preset = getattr(settings, "take_profit_preset", "")
    if preset == "example_five_step":
        return REFUSE_FIVE_STEP
    if preset == "full_close_1r":
        return REFUSE_FULL_CLOSE
    return REFUSE_LAYER_ON


_REFUSAL_TEXT = {
    REFUSE_FIVE_STEP: "the example_five_step ladder sends partial reduce-only orders and a closePosition order would close what the ladder manages",
    REFUSE_FULL_CLOSE: "the full_close_1r preset and the exchange-held target both aim at a full close at 1R and would race",
    REFUSE_LAYER_ON: "the polled take-profit layer is on and would race the exchange-held target",
}


def conflict(settings: Settings) -> str | None:
    """The refusal as a sentence for the log, or None."""
    code = conflict_code(settings)
    if code is None:
        return None
    return (
        f"EXCHANGE_TAKE_PROFIT is on but is REFUSED ({code}): {_REFUSAL_TEXT[code]}. It stays off until TAKE_PROFIT_MODE is off "
        f"(now {getattr(settings, 'take_profit_mode', '?')}, preset {getattr(settings, 'take_profit_preset', '?')}). No setting was changed."
    )


def active(settings: Settings) -> bool:
    """True only when the setting is on and nothing in the refusal table applies. Logs a refusal once per process."""
    if not getattr(settings, "exchange_take_profit", False):
        return False
    why = conflict(settings)
    if why is not None:
        if why not in _REFUSAL_LOGGED:
            _REFUSAL_LOGGED.add(why)
            logger.error("%s", why)
        return False
    return True


def validate(settings: Settings) -> list[str]:
    """The config validator's view: a list of problems (empty = fine). Used at start-up and by tests."""
    why = conflict(settings)
    return [why] if why else []


def owns_target(trade: Trade) -> bool:
    return trade.target_price is not None


def target_cid(trade: Trade) -> str:
    from . import lifecycle

    return lifecycle.client_id(trade, "target", trade.target_seq or 1)


def closing_side(trade: Trade) -> str:
    return "sell" if trade.side == "long" else "buy"


# --- the plan, written when the trade opens ------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def planned_trigger(venue, trade: Trade) -> float | None:
    r = take_profit.risk_distance(trade.entry_price, trade.initial_stop_price)
    if r is None:
        return None
    raw = trade.entry_price + r * TARGET_R if trade.side == "long" else trade.entry_price - r * TARGET_R
    if raw <= 0:
        return None
    return venue.round_target(raw, side=trade.side)


async def on_protected(ctx, trade: Trade) -> None:
    """Called once, right after a NEW entry is filled and its stop is confirmed (lifecycle._after_entry). Writes the plan and tries the first placement. A trade that is already open when the setting is switched on never reaches
    this function, so it never gets a target; a trade that owns a plan keeps being validated whatever the setting says later."""
    if not active(ctx.settings) or ctx.venue.market_type != "futures" or owns_target(trade):
        return
    if trade.status != TRADE_OPEN or trade.protection_status != PROTECTION_PROTECTED:
        return  # the stop first: nothing is planned on an unprotected trade
    trigger = planned_trigger(ctx.venue, trade)
    if trigger is None:
        logger.warning("account %s: no exchange take-profit planned (R could not be measured)", ctx.account.id)
        return
    from . import lifecycle

    lifecycle._set(ctx.session, trade, target_price=trigger, target_seq=1, target_fails=0, target_state=STATE_PLANNED)
    await check(ctx, trade)


# --- matching ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def target_mismatches(order: venue_mod.ConditionalOrder, trade: Trade, tick: float) -> list[str]:
    """What differs between the order the exchange shows and the plan. A field the exchange did not return is not compared (never guessed)."""
    bad: list[str] = []
    if order.order_type is not None and order.order_type != "TAKE_PROFIT_MARKET":
        bad.append("wrong_type")
    if order.side is not None and order.side != closing_side(trade):
        bad.append("wrong_side")
    if order.close_position is False:
        bad.append("not_close_position")  # a quantity-based order (closePosition false, with or without reduceOnly) is NOT the planned target
    # reduceOnly says nothing about a closePosition order: Binance reports reduceOnly=true on closePosition orders the bot sent without it (seen on demo, finished orders). It is not compared.
    if order.trigger_price is not None and trade.target_price is not None and abs(order.trigger_price - trade.target_price) > tick * 1.0001:
        bad.append("wrong_trigger")
    if order.working_type is not None and order.working_type != WORKING_TYPE:
        bad.append("wrong_working_type")
    return bad


def stop_mismatches(order: venue_mod.ConditionalOrder, trade: Trade, tick: float) -> list[str]:
    bad: list[str] = []
    if order.order_type is not None and order.order_type != "STOP_MARKET":
        bad.append("wrong_type")
    if order.side is not None and order.side != closing_side(trade):
        bad.append("wrong_side")
    if order.close_position is False and order.reduce_only is not True:
        bad.append("not_close_position")
    if order.trigger_price is not None and abs(order.trigger_price - trade.stop_loss_price) > tick * 1.0001:
        bad.append("wrong_trigger")
    if order.working_type is not None and order.working_type != "MARK_PRICE":
        bad.append("wrong_working_type")
    return bad


# --- the every-round invariant check ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


async def check(ctx, trade: Trade) -> str:
    """One round of the invariant check for an OPEN, protected live trade that owns a target. ONE open-orders call (conditional orders only). The stop keeps priority: the target is never placed or repaired before the stop is
    confirmed. Returns a short outcome word (also used by tests): no_target, stop_first, unreadable, stop_missing, ok, placed, failed, unavailable, target_fired, immediate_close."""
    from . import lifecycle

    if not owns_target(trade):
        return "no_target"
    if trade.status != TRADE_OPEN or trade.protection_status != PROTECTION_PROTECTED or not trade.protection_attempt:
        return "stop_first"
    venue = ctx.venue
    key = str(trade.id)
    try:
        orders = await venue.list_open_conditional_bot_orders()
    except Exception as exc:  # noqa: BLE001 - an unreadable round is not a finding
        n = _UNREADABLE.get(key, 0) + 1
        _UNREADABLE[key] = n
        logger.warning("account %s: exchange take-profit check could not read the open orders (%s), round %d", ctx.account.id, type(exc).__name__, n)
        if n == UNREADABLE_ROUNDS_BEFORE_ALERT:
            await _alert_owner(ctx, f"The exchange take-profit check could not read the open orders on {trade.pair or ctx.account.pair} for {n} rounds in a row (orders_unreadable). The stop is unchanged. The bot keeps trying.")
        return "unreadable"
    _UNREADABLE.pop(key, None)

    tick = venue._require_ready().tick
    stop_cid = lifecycle.client_id(trade, "stop", trade.protection_attempt)
    tgt_cid = target_cid(trade)
    by_id = {o.client_id: o for o in orders}

    # Leftovers: any bot order that is neither this trade's current stop nor its target is cancelled on sight and verified by read-back.
    stale = [o.client_id for o in orders if o.client_id not in (stop_cid, tgt_cid)]
    if stale:
        await _cancel_and_verify(ctx, stale, why="leftover")

    stop = by_id.get(stop_cid)
    if stop is None:
        return "stop_missing"  # the protection recovery of reconcile_trade owns this; no target is placed until the stop is confirmed
    bad_stop = stop_mismatches(stop, trade, tick)
    if bad_stop:
        logger.warning("account %s: the resting stop does not match the trade (%s)", ctx.account.id, ",".join(bad_stop))
        try:
            price = await venue.last_price()
            await lifecycle.move_stop(ctx, trade, new_stop=trade.stop_loss_price, current_price=price, reason="repair", allow_same_level=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("account %s: the stop repair failed (%s)", ctx.account.id, type(exc).__name__)

    if trade.target_state == STATE_UNAVAILABLE and tgt_cid not in by_id:
        return "unavailable"

    existing = by_id.get(tgt_cid)
    if existing is not None:
        bad = target_mismatches(existing, trade, tick)
        if not bad:
            if trade.target_state != STATE_ACTIVE or (trade.target_fails or 0):
                lifecycle._set(ctx.session, trade, target_state=STATE_ACTIVE, target_fails=0)
            return "ok"
        logger.warning("account %s: the resting target does not match the plan (%s): replaced", ctx.account.id, ",".join(bad))
        if not await _cancel_and_verify(ctx, [tgt_cid], why="wrong_target"):
            return "failed"
        _bump_seq(ctx, trade)
        return await _place(ctx, trade)

    # The target is not on the open list: finished, cancelled, or never placed.
    prior = None
    try:
        prior = await venue.get_protection(kind=venue_mod.KIND_FUTURES_TARGET, client_id=tgt_cid)
    except Exception:  # noqa: BLE001 - treated as "unknown": place by the deterministic id below, the exchange refuses a duplicate
        prior = None
    if prior is not None and prior.state in ("filled", "triggered"):
        return await _target_fired(ctx, trade)
    if prior is not None and not prior.is_resting:
        _bump_seq(ctx, trade)  # a cancelled or expired id is never reused
    return await _place(ctx, trade)


async def make_room_for_stop(ctx, trade: Trade, exc: BaseException) -> bool:
    """A stop placement was refused with the slot-limit or the second-closePosition code while the trade owns a target: cancel the target (verified by read-back), number its next id, and say True so the caller retries the
    stop once. False (nothing changed) in every other case. The target is re-placed by the next check; if the exchange keeps refusing it, the failure rule applies and the stop is what stays."""
    from . import lifecycle

    if not owns_target(trade):
        return False
    code = venue_mod.exchange_error_info(exc)["code"]
    if code not in (CODE_SLOT_LIMIT, CODE_COEXIST):
        return False
    logger.warning("account %s: a stop could not be placed (code %s) while the target rests: the target is cancelled so the stop wins", ctx.account.id, code)
    if not await _cancel_and_verify(ctx, [target_cid(trade)], why="stop_wins"):
        return False
    lifecycle._set(ctx.session, trade, target_seq=(trade.target_seq or 1) + 1, target_state=STATE_PLANNED)
    return True


async def light_check(ctx, trade: Trade, before_reconcile=None) -> str:
    """The recovery loop's check of a HEALTHY open trade that owns a target: ONE open-orders call (conditional orders) and ONE position read. Everything in order (the position is held on the right side, the stop and the
    target rest and match, nothing else of the bot rests) costs nothing more. Anything else (a flat position, a missing or wrong order, a leftover, an unreadable answer) goes to the full path, `lifecycle.reconcile_trade`,
    which repairs by deterministic id, books a close, or sets the failure state. The position read is what lets a hand close be seen within one recovery round: the orders alone cannot show it."""
    from . import lifecycle

    venue = ctx.venue
    try:
        orders = await venue.list_open_conditional_bot_orders()
        position = await venue.signed_position()
    except Exception as exc:  # noqa: BLE001
        logger.warning("account %s: the light target check could not read the exchange (%s)", ctx.account.id, type(exc).__name__)
        if before_reconcile is not None:
            await before_reconcile()
        await lifecycle.reconcile_trade(ctx, trade)
        return "reconciled"
    tick = venue._require_ready().tick
    stop_cid = lifecycle.client_id(trade, "stop", trade.protection_attempt or 0)
    tgt_cid = target_cid(trade)
    by_id = {o.client_id: o for o in orders}
    want_long = trade.side == "long"
    healthy = (
        position != 0
        and (position > 0) == want_long
        and set(by_id) <= {stop_cid, tgt_cid}
        and stop_cid in by_id
        and not stop_mismatches(by_id[stop_cid], trade, tick)
        and (
            (tgt_cid in by_id and not target_mismatches(by_id[tgt_cid], trade, tick))
            or (trade.target_state == STATE_UNAVAILABLE and tgt_cid not in by_id)
        )
    )
    if healthy:
        if trade.target_state == STATE_PLANNED or ((trade.target_fails or 0) and trade.target_state != STATE_UNAVAILABLE):
            lifecycle._set(ctx.session, trade, target_state=STATE_ACTIVE, target_fails=0)
        return "ok"
    if before_reconcile is not None:  # the repair path can place or cancel orders: the caller makes sure it runs on freshly loaded market data (recovery_cache.py)
        await before_reconcile()
    await lifecycle.reconcile_trade(ctx, trade)
    return "reconciled"


def _bump_seq(ctx, trade: Trade) -> None:
    from . import lifecycle

    lifecycle._set(ctx.session, trade, target_seq=(trade.target_seq or 1) + 1)


async def _target_fired(ctx, trade: Trade) -> str:
    """The target triggered while the position (or part of it) remains, or the trade is not yet booked: finish through the one exit path with the target's reason."""
    from . import lifecycle

    await lifecycle.execute_exit(ctx, trade, reason=REASON_TARGET)
    return "target_fired"


async def _place(ctx, trade: Trade) -> str:
    from . import lifecycle

    venue = ctx.venue
    cid = target_cid(trade)
    trigger = trade.target_price
    try:
        price = await venue.last_price()
    except Exception as exc:  # noqa: BLE001
        return await _failed(ctx, trade, exc, "price_unreadable")
    reached = price >= trigger if trade.side == "long" else price <= trigger
    if reached:
        return await _immediate(ctx, trade, price, why="price_beyond_target")
    try:
        existing = await venue.get_protection(kind=venue_mod.KIND_FUTURES_TARGET, client_id=cid)
        if existing is not None and existing.is_resting:
            lifecycle._set(ctx.session, trade, target_state=STATE_ACTIVE, target_fails=0)
            return "ok"
        placed = await venue.place_take_profit(side=trade.side, trigger_price=trigger, client_id=cid, working_type=WORKING_TYPE)
        verified = await venue.get_protection(kind=placed.kind, client_id=cid)
        if verified is None or not verified.is_resting:
            raise RuntimeError("the target is not resting after placement")
    except Exception as exc:  # noqa: BLE001
        info = venue_mod.exchange_error_info(exc)
        if info["code"] in CODE_IMMEDIATE or _IMMEDIATE_TEXT.search(str(exc)):
            await _quiet_cancel(venue, cid)
            return await _immediate(ctx, trade, price, why=f"exchange_refused_{info['code']}")
        await _quiet_cancel(venue, cid)  # an order that may have been placed but not verified must not stay unrecorded
        reason = {CODE_SLOT_LIMIT: "slot_limit", CODE_COEXIST: "coexist_refused"}.get(info["code"], "placement_failed")
        return await _failed(ctx, trade, exc, reason)
    lifecycle._set(ctx.session, trade, target_state=STATE_ACTIVE, target_fails=0)
    logger.info("account %s: exchange take-profit placed at %.8g (%s)", ctx.account.id, trigger, WORKING_TYPE)
    return "placed"


async def _failed(ctx, trade: Trade, exc: BaseException, reason: str) -> str:
    """One failed try. After MAX_PLACE_TRIES the trade keeps its stop, the state becomes take_profit_unavailable and the owner is alerted once. No forced market close (owner decision, option A)."""
    from . import lifecycle

    fails = (trade.target_fails or 0) + 1
    diag = getattr(exc, "protection_diag", None) or venue_mod.describe_failure(exc, "take_profit")
    logger.warning("account %s: exchange take-profit placement failed (%s), try %d of %d; %s", ctx.account.id, reason, fails, MAX_PLACE_TRIES, diag)
    if fails >= MAX_PLACE_TRIES:
        lifecycle._set(ctx.session, trade, target_fails=fails, target_state=STATE_UNAVAILABLE)
        await _alert_owner(
            ctx,
            f"take_profit_unavailable: the exchange take-profit could not be placed on {trade.pair or ctx.account.pair} {trade.side} after {fails} tries (reason {reason}). "
            "The trade keeps its protective stop and runs without a target. The bot makes no more tries for this trade and does not close it.",
        )
        return "unavailable"
    lifecycle._set(ctx.session, trade, target_fails=fails)
    return "failed"


async def _immediate(ctx, trade: Trade, price: float, *, why: str) -> str:
    """The price is already at or beyond the target (or Binance says the order would trigger at once): the target is never left on the book. The position is closed through the existing exit path with its own reason."""
    from . import lifecycle

    logger.info("account %s: exchange take-profit would trigger at once (%s): closing through the exit path", ctx.account.id, why)
    await lifecycle.execute_exit(ctx, trade, reason=REASON_IMMEDIATE, price_hint=price)
    return "immediate_close"


async def _quiet_cancel(venue, cid: str) -> None:
    try:
        await venue.cancel_by_client_id(cid, conditional=True)
    except Exception:  # noqa: BLE001
        pass


async def _cancel_and_verify(ctx, cids: list[str], *, why: str) -> bool:
    """Cancel each id and read the open conditional orders back: true only when none of them is still listed."""
    venue = ctx.venue
    for cid in cids:
        logger.warning("account %s: cancelling a bot conditional order (%s)", ctx.account.id, why)
        await _quiet_cancel(venue, cid)
    try:
        left = {o.client_id for o in await venue.list_open_conditional_bot_orders()}
    except Exception:  # noqa: BLE001
        return False
    still = [c for c in cids if c in left]
    if still:
        logger.warning("account %s: %d bot conditional order(s) still listed after the cancel (%s)", ctx.account.id, len(still), why)
        return False
    return True


async def _alert_owner(ctx, text: str) -> None:
    from . import strategy_guards

    await strategy_guards.alert_owner(ctx.settings, text)


# --- closes ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


async def reason_when_flat(ctx, trade: Trade, *, stop_fired: bool) -> str | None:
    """The position is flat on the exchange. If the trade owns a target and it triggered (and the stop did not), the reason is take_profit_market. Both fired: the stop's label stands (the conservative one). None = not the target."""
    if not owns_target(trade) or stop_fired:
        return None
    try:
        tgt = await ctx.venue.get_protection(kind=venue_mod.KIND_FUTURES_TARGET, client_id=target_cid(trade))
    except Exception:  # noqa: BLE001
        return None
    if tgt is not None and tgt.state in ("filled", "triggered"):
        return REASON_TARGET
    return None


def spared_client_ids(ctx, pair: str | None = None, *, except_trade_id: str | None = None) -> set[str]:
    """The ids no sweep may ever cancel: the current stop id and the current target id of every non-terminal, non-paper trade of this account on this pair (also the next stop and next target number, which a stop move or
    a re-placement may have just put on the book before the row records it). A trade that is open on the symbol keeps its protection whatever closed on that symbol a moment ago."""
    from . import lifecycle
    from .db import list_open_trades

    want = pair or ctx.venue.pair
    keep: set[str] = set()
    for t in list_open_trades(ctx.session, ctx.account.id):
        if t.is_paper or str(t.id) == except_trade_id or (t.pair or ctx.account.pair) != want:
            continue  # (the trade being closed is never spared)
        a = t.protection_attempt or 0
        keep |= {lifecycle.client_id(t, "stop", a), lifecycle.client_id(t, "stop", a + 1), lifecycle.client_id(t, "entry")}
        if owns_target(t):
            n = t.target_seq or 1
            keep |= {lifecycle.client_id(t, "target", n), lifecycle.client_id(t, "target", n + 1)}
    return keep


async def sweep_leftovers(ctx, trade: Trade) -> str:
    """Cancel on sight for a trade that is CLOSED (or no longer owns the orders): any bot conditional order on its symbol is cancelled and read back, EXCEPT the current stop and target ids of a trade that is open on that symbol
    (spared_client_ids). ONE open-orders call when nothing is there."""
    try:
        orders = await ctx.venue.list_open_conditional_bot_orders()
    except Exception as exc:  # noqa: BLE001
        logger.warning("account %s: leftover sweep could not read the open orders (%s)", ctx.account.id, type(exc).__name__)
        return "unreadable"
    spare = spared_client_ids(ctx, trade.pair or ctx.account.pair)
    orders = [o for o in orders if o.client_id not in spare]
    if not orders:
        return "clean"
    ok = await _cancel_and_verify(ctx, [o.client_id for o in orders], why="leftover_after_close")
    if not ok:
        await _alert_owner(ctx, f"A bot conditional order is still on the book on {trade.pair or ctx.account.pair} after the trade closed and could not be cancelled (leftover_not_cancelled). It could close a position opened by hand. Cancel it on Binance.")
        return "leftover_not_cancelled"
    logger.warning("account %s: leftover_cancelled: %d bot conditional order(s) on %s after the trade closed", ctx.account.id, len(orders), trade.pair or ctx.account.pair)
    return "leftover_cancelled"


# --- the fresh-signal rule (design section 10) ----------------------------------------------------------------------------------------------------------------------------------------------------------------


def strategy_timeframe_ms(settings: Settings, strategy_id: str) -> int:
    from . import donchian

    if strategy_id == donchian.STRATEGY_ID:
        tf = settings.donchian_timeframe
    elif strategy_id == rsi_mr.STRATEGY_ID:
        tf = settings.rsi_mr_timeframe
    else:
        tf = settings.timeframe
    return rsi_mr.timeframe_ms(rsi_mr.normalize_timeframe(tf)[0])


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def signal_already_used(session: Session, settings: Settings, *, account_id: str, pair: str | None, strategy_id: str, now: datetime) -> bool:
    """True when the last trade of this account, pair and strategy was closed by its take-profit and the candidate entry falls in the SAME candle (of that strategy's timeframe) as that trade's entry. The three strategies
    all act on a signal that is valid only inside the candle in which the entry happened (EMA: the crossover of the latest candle; Donchian and RSI: the last closed candle, valid for the whole next candle), so a new
    candle is the earliest a FRESH signal can exist. Active whatever the setting says now, and inert unless a take-profit close exists."""
    rows = session.scalars(
        select(Trade)
        .where(Trade.account_id == account_id, Trade.status == TRADE_CLOSED, Trade.close_reason.in_(TARGET_REASONS))
        .order_by(Trade.closed_at.desc())
        .limit(20)
    ).all()
    for t in rows:
        if multi_trade.strategy_of(t) != strategy_id or (pair is not None and t.pair is not None and t.pair != pair):
            continue
        opened = _aware(t.opened_at)
        if opened is None:
            return False
        tf_ms = strategy_timeframe_ms(settings, strategy_id)
        return int(opened.timestamp() * 1000) // tf_ms == int(_aware(now).timestamp() * 1000) // tf_ms
    return False


# --- recovery loop selection -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------


def accounts_to_check(session: Session, now: datetime) -> tuple[set[str], set[str]]:
    """(accounts with an open trade that owns a target, accounts whose target trade closed in the last LEFTOVER_SWEEP_MINUTES). Read from the stored plan only: the setting is not consulted, so a trade that owns a target keeps
    being validated after the setting is switched off."""
    live = set(
        session.scalars(
            select(Trade.account_id).where(Trade.status.in_(NON_TERMINAL_TRADE_STATUSES), Trade.is_paper.is_(False), Trade.target_price.is_not(None))
        ).all()
    )
    since = now - timedelta(minutes=LEFTOVER_SWEEP_MINUTES)
    recent = set(
        session.scalars(
            select(Trade.account_id).where(Trade.status == TRADE_CLOSED, Trade.is_paper.is_(False), Trade.target_price.is_not(None), Trade.closed_at >= since)
        ).all()
    )
    return live, recent
